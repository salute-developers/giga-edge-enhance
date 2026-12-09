"""TensorFlow streaming graph of the 48 kHz complex-mask enhancer."""

import math

import numpy as np
import tensorflow as tf

from .sequence_model import StreamingSequenceModel, _to_numpy

keras = tf.keras


def _depthwise_kernel(layer):
    if hasattr(layer, "depthwise_kernel"):
        return layer.depthwise_kernel
    return layer.kernel


class SignalNorm1D(keras.layers.Layer):
    def __init__(self, feat_num, feat_mask=(1, 1, 1), **kwargs):
        super().__init__(**kwargs)
        del feat_mask
        self.feat_num = int(feat_num)
        shape = (1, self.feat_num, 1)
        self.beta = self.add_weight(name="beta", shape=shape, initializer="zeros", trainable=True)
        self.gamma = self.add_weight(name="gamma", shape=shape, initializer="ones", trainable=True)

    def call(self, x):
        return x * self.gamma + self.beta

    def set_w(self, pt_layer):
        self.beta.assign(_to_numpy(pt_layer.beta))
        self.gamma.assign(_to_numpy(pt_layer.gamma))


class BasicResBlock2(keras.layers.Layer):
    def __init__(
        self,
        inplance,
        subplanes,
        outplanes,
        ks1,
        ks2,
        special=False,
        grs=1,
        usual_node=True,
        **kwargs,
    ):
        super().__init__(**kwargs)
        del subplanes, grs
        self.in_channels = int(inplance)
        self.mid_channels = self.in_channels
        self.out_channels = int(outplanes)
        self.ks1 = int(ks1)
        self.ks2 = int(ks2)
        self.look_ahead = self.ks1 - 1
        self.special = bool(special)
        self.usual_node = bool(usual_node)

        self.depthwise1 = keras.layers.DepthwiseConv2D(
            (self.ks1, 1),
            use_bias=False,
            data_format="channels_last",
            name="depthwise1",
        )
        self.pointwise1 = keras.layers.Conv2D(
            self.mid_channels,
            1,
            data_format="channels_last",
            name="pointwise1",
        )
        self.norm1 = SignalNorm1D(self.mid_channels, name="norm1")
        self.act1 = (
            keras.layers.PReLU(shared_axes=[1], name="act1")
            if self.usual_node
            else keras.layers.ReLU(name="act1")
        )

        self.depthwise2 = keras.layers.DepthwiseConv2D(
            (self.ks2, 1),
            use_bias=False,
            data_format="channels_last",
            name="depthwise2",
        )
        self.pointwise2 = keras.layers.Conv2D(
            self.out_channels,
            1,
            data_format="channels_last",
            name="pointwise2",
        )
        self.norm2 = SignalNorm1D(self.out_channels, name="norm2")
        self.act2 = (
            keras.layers.PReLU(shared_axes=[1], name="act2")
            if self.usual_node
            else keras.layers.Activation("sigmoid", name="act2")
        )

        if self.ks2 > 1:
            raise ValueError("ks2 > 1 requires a second temporal buffer")
        if self.out_channels != self.in_channels:
            raise ValueError("Residual BasicResBlock2 requires outplanes == inplance")

    def init_state(self, batch_size, dtype=tf.float32):
        return tf.zeros((batch_size, max(self.ks1 - 1, 0), self.in_channels), dtype=dtype)

    def call(self, x, state=None, return_state=False):
        if state is None:
            state = self.init_state(tf.shape(x)[0], dtype=x.dtype)

        x = tf.transpose(x, [0, 2, 1])
        if self.ks1 > 1:
            x_in = tf.concat([state, x], axis=1)
            state_new = x_in[:, -(self.ks1 - 1) :, :]
            state_new = tf.reshape(state_new, [-1, self.ks1 - 1, self.in_channels])
        else:
            x_in = x
            state_new = state

        x_4d = tf.reshape(x_in, [tf.shape(x_in)[0], tf.shape(x_in)[1], 1, self.in_channels])
        y = self.depthwise1(x_4d)
        y = self.pointwise1(y)
        y = tf.squeeze(y, axis=2)
        y = tf.transpose(y, [0, 2, 1])
        y = self.norm1(y)
        y = tf.transpose(y, [0, 2, 1])
        y = self.act1(y)

        y_4d = tf.reshape(y, [tf.shape(y)[0], tf.shape(y)[1], 1, self.mid_channels])
        y = self.depthwise2(y_4d)
        y = self.pointwise2(y)
        y = tf.squeeze(y, axis=2)
        y = tf.transpose(y, [0, 2, 1])
        y = self.norm2(y)
        y = tf.transpose(y, [0, 2, 1])
        out = self.act2(y + x)
        out = tf.transpose(out, [0, 2, 1])
        return (out, state_new) if return_state else out

    def set_w(self, pt_layer):
        if not self.depthwise1.built:
            self(tf.zeros((1, self.in_channels, 1), dtype=tf.float32))

        for target, source in (
            (self.depthwise1, pt_layer.depthwise1),
            (self.depthwise2, pt_layer.depthwise2),
        ):
            kernel = _to_numpy(source.weight).transpose(2, 1, 0)[..., None]
            _depthwise_kernel(target).assign(kernel)
        for target, source in (
            (self.pointwise1, pt_layer.pointwise1),
            (self.pointwise2, pt_layer.pointwise2),
        ):
            kernel = _to_numpy(source.weight).transpose(2, 1, 0)[:, None]
            target.kernel.assign(kernel)
            target.bias.assign(_to_numpy(source.bias))
        self.norm1.set_w(pt_layer.norm1)
        self.norm2.set_w(pt_layer.norm2)
        if self.usual_node:
            self.act1.alpha.assign(_to_numpy(pt_layer.act1.weight).reshape(1, -1))
            self.act2.alpha.assign(_to_numpy(pt_layer.act2.weight).reshape(1, -1))


class Blender(keras.layers.Layer):
    def __init__(self, inplanes, subplanes_1, subplanes_2, outplanes, **kwargs):
        super().__init__(**kwargs)
        self.inplanes = int(inplanes)
        self.out_shape = int(outplanes) // 2
        self.sb_processor = [
            BasicResBlock2(
                inplanes, inplanes, inplanes, 1, 1, usual_node=False, name="sb_processor_0"
            )
        ]
        self.blocks = [
            BasicResBlock2(inplanes * 2, subplanes_2, subplanes_1, 1, 1, name="block_0"),
            BasicResBlock2(subplanes_1, subplanes_2, subplanes_1, 3, 1, name="block_1"),
            BasicResBlock2(subplanes_1, subplanes_2, subplanes_1, 1, 1, name="block_2"),
            BasicResBlock2(subplanes_1, subplanes_2, subplanes_1, 3, 1, name="block_3"),
            BasicResBlock2(subplanes_1, subplanes_2, inplanes * 2, 1, 1, name="block_4"),
        ]
        self.final = keras.layers.Conv1D(
            filters=int(outplanes),
            kernel_size=1,
            groups=2,
            use_bias=True,
            padding="valid",
            data_format="channels_last",
            name="final",
        )

    def call(self, noisy_mag_1, fb_out_1, buf_b1=None, buf_b3=None):
        sb_out = self.sb_processor[0](noisy_mag_1)
        x = tf.stack([fb_out_1, sb_out], axis=2)
        batch = tf.shape(fb_out_1)[0]
        frames = tf.shape(fb_out_1)[2]
        x = tf.reshape(x, [batch, -1, frames])
        x = self.blocks[0](x)
        buf_b1 = tf.transpose(buf_b1, [0, 2, 1]) if buf_b1 is not None else None
        x, buf_b1_new = self.blocks[1](x, state=buf_b1, return_state=True)
        x = self.blocks[2](x)
        buf_b3 = tf.transpose(buf_b3, [0, 2, 1]) if buf_b3 is not None else None
        x, buf_b3_new = self.blocks[3](x, state=buf_b3, return_state=True)
        x = self.blocks[4](x)
        buf_b1_new = tf.transpose(buf_b1_new, [0, 2, 1])
        buf_b3_new = tf.transpose(buf_b3_new, [0, 2, 1])
        x = tf.transpose(x, [0, 2, 1])
        x = self.final(x)
        x = tf.transpose(x, [0, 2, 1])
        x = tf.reshape(x, [batch, self.out_shape, 2, frames])
        x = tf.transpose(x, [0, 1, 3, 2])
        return x, buf_b1_new, buf_b3_new

    def set_w(self, pt_layer):
        if not self.final.built:
            dummy = tf.zeros((1, self.inplanes, 1), dtype=tf.float32)
            state = tf.zeros((1, self.inplanes * 2, 2), dtype=tf.float32)
            self(dummy, dummy, state, state)

        self.sb_processor[0].set_w(pt_layer.sb_processor[0])
        for tf_block, pt_block in zip(self.blocks, pt_layer.blocks):
            tf_block.set_w(pt_block)
        self.final.kernel.assign(np.transpose(_to_numpy(pt_layer.final.weight), (2, 1, 0)))
        self.final.bias.assign(_to_numpy(pt_layer.final.bias))


class SNREmbedding(keras.layers.Layer):
    def __init__(
        self,
        n_freq,
        embed_dim=128,
        fourier_dim=32,
        reduce_over_freq=True,
        alpha_noise=0.98,
        alpha_xi=0.95,
        spp_k=1.5,
        spp_thresh_db=3.0,
        eps=1e-10,
        hybrid=False,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.n_freq = int(n_freq)
        self.hybrid = hybrid
        self.embed_dim = int(embed_dim)
        self.fourier_dim = int(fourier_dim)
        self.reduce_over_freq = bool(reduce_over_freq)
        self.alpha_noise = float(alpha_noise)
        self.alpha_xi = float(alpha_xi)
        self.spp_k = float(spp_k)
        self.spp_thresh_db = float(spp_thresh_db)
        self.eps = float(eps)
        self.fourier_B = self.add_weight(
            name="fourier_B",
            shape=(self.fourier_dim,),
            dtype=tf.float32,
            initializer="zeros",
            trainable=False,
        )
        conv = keras.layers.Conv1D if self.reduce_over_freq else keras.layers.Conv2D
        self.proj = keras.Sequential(
            [
                conv(self.embed_dim, 1, data_format="channels_last"),
                keras.layers.Activation("swish"),
                conv(self.embed_dim, 1, data_format="channels_last"),
            ],
            name="proj",
        )

    def _step_update(self, px_t, noise_psd, prev_gamma):
        eps = self.eps
        gamma = tf.maximum(px_t / tf.maximum(noise_psd, eps), 1.0)
        gamma_db = 10.0 * (
            tf.math.log(tf.maximum(gamma, eps)) / tf.math.log(tf.constant(10.0, dtype=gamma.dtype))
        )
        spp = tf.sigmoid(self.spp_k * (gamma_db - self.spp_thresh_db))
        xi = self.alpha_xi * prev_gamma + (1.0 - self.alpha_xi) * tf.maximum(gamma - 1.0, 0.0)
        if self.hybrid:
            xi = tf.maximum(xi, 0.0)
        noise_psd_new = self.alpha_noise * noise_psd + (1.0 - self.alpha_noise) * px_t * (1.0 - spp)
        return noise_psd_new, gamma, xi

    def call(self, x, noise_psd=None, prev_gamma=None):
        x = tf.convert_to_tensor(x)
        B = tf.shape(x)[0]
        F = self.n_freq
        T = tf.shape(x)[2]

        if noise_psd is None:
            noise_psd = tf.zeros((B, F), dtype=x.dtype)
        if prev_gamma is None:
            prev_gamma = tf.ones((B, F), dtype=x.dtype)

        x_tbf = tf.transpose(x, [2, 0, 1])
        px = tf.maximum(x_tbf**2, self.eps)

        def scan_fn(state_packed, px_t):
            npsd = state_packed[:, :F]
            pg = state_packed[:, F : 2 * F]
            return tf.concat(self._step_update(px_t, npsd, pg), axis=-1)

        init_state = tf.concat([noise_psd, prev_gamma, tf.zeros((B, F), dtype=x.dtype)], axis=-1)

        all_states = tf.scan(scan_fn, px, initializer=init_state)

        npsd_f = all_states[-1, :, :F]
        pg_f = all_states[-1, :, F : 2 * F]
        xi_all = all_states[:, :, 2 * F :]

        snr_lin = 1.0 + xi_all
        snr_lin_4d = tf.expand_dims(snr_lin, axis=-1)
        feats = self._embed_from_snr_batched(snr_lin_4d)

        if self.reduce_over_freq:
            feats = tf.reduce_mean(feats, axis=3)
            feats = tf.squeeze(feats, axis=-1)
            feats_flat = tf.reshape(feats, [T * B, 2 * self.fourier_dim, 1])
            emb_flat = tf.transpose(self.proj(tf.transpose(feats_flat, [0, 2, 1])), [0, 2, 1])
            emb_flat = tf.squeeze(emb_flat, axis=-1)
            emb = tf.reshape(emb_flat, [T, B, self.embed_dim])
            emb = tf.transpose(emb, [1, 2, 0])
        else:
            feats = tf.squeeze(feats, axis=-1)
            feats_flat = tf.reshape(feats, [T * B, 2 * self.fourier_dim, F, 1])
            emb_flat = tf.transpose(self.proj(tf.transpose(feats_flat, [0, 2, 3, 1])), [0, 3, 1, 2])
            emb_flat = tf.squeeze(emb_flat, axis=-1)
            emb = tf.reshape(emb_flat, [T, B, self.embed_dim, F])
            emb = tf.transpose(emb, [1, 2, 3, 0])

        return emb, npsd_f, pg_f

    def _embed_from_snr_batched(self, snr_lin):
        log_snr = tf.stop_gradient(tf.math.log1p(snr_lin))
        frequencies = 2.0 * math.pi * tf.reshape(self.fourier_B, (1, 1, -1, 1, 1))
        x = tf.expand_dims(log_snr, axis=2)
        if self.hybrid:
            shape = tf.stack([tf.shape(x)[0], tf.shape(x)[1], self.fourier_dim, self.n_freq, 1])
            frequencies = tf.broadcast_to(frequencies, shape)
            x = tf.broadcast_to(x, shape)
        angles = frequencies * x
        return tf.concat([tf.cos(angles), tf.sin(angles)], axis=2)

    def set_w(self, pt_layer):
        if not self.proj.layers[0].built:
            zeros = tf.zeros((1, self.n_freq), dtype=tf.float32)
            ones = tf.ones((1, self.n_freq), dtype=tf.float32)
            self(tf.expand_dims(zeros, -1), ones, ones)
        self.fourier_B.assign(_to_numpy(pt_layer.fourier_B))
        tf_convs = [
            layer
            for layer in self.proj.layers
            if isinstance(layer, (keras.layers.Conv1D, keras.layers.Conv2D))
        ]
        pt_convs = [
            layer for layer in pt_layer.proj if layer.__class__.__name__ in ("Conv1d", "Conv2d")
        ]
        for tf_layer, pt_conv in zip(tf_convs, pt_convs):
            weight = _to_numpy(pt_conv.weight)
            if isinstance(tf_layer, keras.layers.Conv1D):
                tf_layer.kernel.assign(np.transpose(weight[:, :, 0], (1, 0))[None, :, :])
            else:
                tf_layer.kernel.assign(np.transpose(weight, (2, 3, 1, 0)))
            tf_layer.bias.assign(_to_numpy(pt_conv.bias))


class MelScaleTF(keras.layers.Layer):
    def __init__(
        self,
        fb_np=None,
        n_mels=None,
        sample_rate=None,
        f_min=0.0,
        f_max=None,
        n_stft=None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        del sample_rate, f_min, f_max
        if fb_np is not None:
            filterbank = np.asarray(fb_np, dtype=np.float32)
            self.num_mels, self.num_freqs = filterbank.shape
        else:
            self.num_mels = int(n_mels)
            self.num_freqs = int(n_stft)
            filterbank = np.zeros((self.num_mels, self.num_freqs), dtype=np.float32)
        self.fb = self.add_weight(
            name="fb",
            shape=(self.num_mels, self.num_freqs),
            dtype=tf.float32,
            initializer=keras.initializers.Constant(filterbank),
            trainable=False,
        )

    def call(self, spec):
        B = tf.shape(spec)[0]
        F = tf.shape(spec)[1]
        T = tf.shape(spec)[2]
        spec_bt_f = tf.reshape(tf.transpose(spec, [0, 2, 1]), [B * T, F])
        mel_bt_m = tf.matmul(spec_bt_f, self.fb, transpose_b=True)
        mel = tf.reshape(mel_bt_m, [B, T, self.num_mels])
        return tf.transpose(mel, [0, 2, 1])

    def set_w(self, pt_layer):
        self.fb.assign(_to_numpy(pt_layer.fb).T)


class OneStepDiscriminative(keras.layers.Layer):
    def __init__(
        self,
        num_freqs,
        num_mels,
        fb_model_hidden_size,
        fb_bottleneck_size=128,
        sample_rate=48000,
        f_min=0.0,
        f_max=24000.0,
        n_stft=None,
        fb_output_activate_function="ReLU",
        hybrid=False,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.num_freqs = int(num_freqs)
        self.num_mels = int(num_mels)
        self.fb_model_hidden_size = int(fb_model_hidden_size)
        self.n_stft = int(n_stft) if n_stft is not None else 769
        self.fb_norm = SignalNorm1D(self.num_mels, name="fb_norm")
        self.mel_scale = MelScaleTF(
            n_mels=self.num_mels,
            sample_rate=sample_rate,
            f_min=f_min,
            f_max=f_max,
            n_stft=self.n_stft,
            name="mel_scale",
        )
        self.fb_model = StreamingSequenceModel(
            self.num_mels,
            self.fb_model_hidden_size,
            self.num_mels,
            num_layers=2,
            output_activate_function=fb_output_activate_function,
            name="fb_model",
        )
        self.snr_emb_fb = SNREmbedding(
            self.num_mels,
            embed_dim=64,
            fourier_dim=48,
            reduce_over_freq=True,
            hybrid=hybrid,
            name="snr_emb_fb",
        )
        self.fb_film = keras.layers.Conv1D(
            2 * self.num_mels, 1, data_format="channels_last", name="fb_film"
        )
        self.snr_emb_sb = SNREmbedding(
            self.num_mels,
            embed_dim=32,
            fourier_dim=32,
            reduce_over_freq=False,
            hybrid=hybrid,
            name="snr_emb_sb",
        )
        self.sb_film = keras.layers.Conv2D(
            2, 1, padding="valid", data_format="channels_last", use_bias=True, name="sb_film"
        )
        self.blender = Blender(
            self.num_mels, self.num_mels * 2, fb_bottleneck_size, self.num_freqs * 2, name="blender"
        )

    def init_stream_state(self, batch_size, dtype=tf.float32):
        return (
            tf.zeros((2, batch_size, self.fb_model_hidden_size), dtype=dtype),
            tf.fill((batch_size, self.num_mels), tf.cast(-1.0, dtype)),
            tf.fill((batch_size, self.num_mels), tf.cast(-1.0, dtype)),
            tf.fill((batch_size, self.num_mels), tf.cast(-1.0, dtype)),
            tf.fill((batch_size, self.num_mels), tf.cast(-1.0, dtype)),
            tf.zeros((batch_size, self.num_mels * 2, 2), dtype=dtype),
            tf.zeros((batch_size, self.num_mels * 2, 2), dtype=dtype),
        )

    def call(
        self,
        noisy_mag_1_in,
        prev_fb_hidden_in,
        prev_fb_snr_noise_psd_in,
        prev_fb_snr_prev_gamma_in,
        prev_sb_snr_noise_psd_in,
        prev_sb_snr_prev_gamma_in,
        prev_b1_buf_in,
        prev_b3_buf_in,
    ):
        mel = self.mel_scale(noisy_mag_1_in)
        mel = self.fb_norm(mel)

        eps = self.snr_emb_fb.eps
        px0 = tf.maximum(mel[:, :, 0] ** 2, eps)

        prev_fb_snr_noise_psd_in = tf.where(
            prev_fb_snr_noise_psd_in < 0.0, px0, prev_fb_snr_noise_psd_in
        )
        prev_sb_snr_noise_psd_in = tf.where(
            prev_sb_snr_noise_psd_in < 0.0, px0, prev_sb_snr_noise_psd_in
        )
        _ones = tf.ones(tf.shape(px0), dtype=px0.dtype)
        prev_fb_snr_prev_gamma_in = tf.where(
            prev_fb_snr_prev_gamma_in < 0.0, _ones, prev_fb_snr_prev_gamma_in
        )
        prev_sb_snr_prev_gamma_in = tf.where(
            prev_sb_snr_prev_gamma_in < 0.0, _ones, prev_sb_snr_prev_gamma_in
        )

        snr_fb, fb_noise_psd_new, fb_prev_gamma_new = self.snr_emb_fb(
            mel, prev_fb_snr_noise_psd_in, prev_fb_snr_prev_gamma_in
        )
        film_fb = tf.transpose(self.fb_film(tf.transpose(snr_fb, [0, 2, 1])), [0, 2, 1])
        gamma_fb, beta_fb = tf.split(film_fb, 2, axis=1)
        mel_fb_in = mel * (1.0 + gamma_fb) + beta_fb

        fb_out, fb_hidden_out = self.fb_model(mel_fb_in, prev_fb_hidden_in)

        snr_sb, sb_noise_psd_new, sb_prev_gamma_new = self.snr_emb_sb(
            mel, prev_sb_snr_noise_psd_in, prev_sb_snr_prev_gamma_in
        )
        film_sb = tf.transpose(self.sb_film(tf.transpose(snr_sb, [0, 2, 3, 1])), [0, 3, 1, 2])
        gamma_sb = film_sb[:, 0, :, :]
        beta_sb = film_sb[:, 1, :, :]

        mel_mod = mel * (1.0 + gamma_sb) + beta_sb
        fb_mod = fb_out * (1.0 + gamma_sb) + beta_sb

        out_mask, b1_buf_new, b3_buf_new = self.blender(
            mel_mod, fb_mod, prev_b1_buf_in, prev_b3_buf_in
        )

        return (
            fb_hidden_out,
            fb_noise_psd_new,
            fb_prev_gamma_new,
            sb_noise_psd_new,
            sb_prev_gamma_new,
            b1_buf_new,
            b3_buf_new,
            out_mask,
        )

    def set_w(self, pt_layer):
        if not self.fb_film.built:
            self(tf.zeros((1, self.num_freqs, 1), dtype=tf.float32), *self.init_stream_state(1))
        self.fb_norm.set_w(pt_layer.fb_norm)
        self.mel_scale.set_w(pt_layer.mel_scale)
        self.fb_model.set_w(pt_layer.fb_model)
        self.snr_emb_fb.set_w(pt_layer.snr_emb_fb)
        self.snr_emb_sb.set_w(pt_layer.snr_emb_sb)
        self.fb_film.kernel.assign(np.transpose(_to_numpy(pt_layer.fb_film.weight), (2, 1, 0)))
        self.fb_film.bias.assign(_to_numpy(pt_layer.fb_film.bias))
        self.sb_film.kernel.assign(np.transpose(_to_numpy(pt_layer.sb_film.weight), (2, 3, 1, 0)))
        self.sb_film.bias.assign(_to_numpy(pt_layer.sb_film.bias))
        self.blender.set_w(pt_layer.blender)


class DiscriminativeModel(keras.Model):
    """Streaming model configured with the discriminative trainer's model args."""

    def __init__(
        self,
        *,
        num_freqs,
        num_mels,
        fb_model_hidden_size,
        fb_output_activate_function,
        bottleneck_size=128,
        hybrid=False,
        **training_args,
    ):
        super().__init__()
        self.one_step = OneStepDiscriminative(
            num_freqs=num_freqs,
            num_mels=num_mels,
            fb_model_hidden_size=fb_model_hidden_size,
            fb_bottleneck_size=bottleneck_size,
            n_stft=num_freqs,
            fb_output_activate_function=fb_output_activate_function,
            name="one_step",
            hybrid=hybrid,
        )

    def init_stream_state(self, batch_size, dtype=tf.float32):
        return self.one_step.init_stream_state(batch_size, dtype)

    def call(self, noisy_mag):
        outputs = self.one_step(
            noisy_mag, *self.init_stream_state(tf.shape(noisy_mag)[0], noisy_mag.dtype)
        )
        return outputs[-1]

    def set_w(self, torch_model):
        self.one_step.set_w(torch_model.one_step)
