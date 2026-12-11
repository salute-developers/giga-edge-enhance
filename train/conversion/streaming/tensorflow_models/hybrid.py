"""Streaming hybrid step for the FP32 TFLite graph."""

import tensorflow as tf

from .discriminative import DiscriminativeModel
from .generator import OneStepGenerative


class HybridModel(tf.keras.Model):
    """Apply the enhancement mask and add the generator's residual spectrum."""

    def __init__(self, *, stage1, generator, simple_mask=False):
        super().__init__(name="one_step")
        if simple_mask:
            raise ValueError("The streaming hybrid requires a complex mask")
        self.discriminative = DiscriminativeModel(**stage1, hybrid=True).one_step
        self.generative = OneStepGenerative(**generator)
        if self.discriminative.num_freqs != self.generative.num_freqs:
            raise ValueError("Both stages must use the same number of FFT bins")
        if self.discriminative.num_mels != self.generative.num_mels:
            raise ValueError("Both stages must use the same number of Mel bands")

    @staticmethod
    def _magnitude_from_ri(noisy_real, noisy_imag):
        abs_real = tf.abs(noisy_real)
        abs_imag = tf.abs(noisy_imag)
        scale = tf.maximum(abs_real, abs_imag)
        safe_scale = tf.where(scale > 0.0, scale, tf.ones_like(scale))
        normalized_real = noisy_real / safe_scale
        normalized_imag = noisy_imag / safe_scale
        return scale * tf.sqrt(
            normalized_real * normalized_real + normalized_imag * normalized_imag
        )

    @staticmethod
    def _decompress_cirm(compressed_mask):
        compressed_mask = tf.clip_by_value(compressed_mask, -9.9, 9.9)
        return 10.0 * tf.math.log((10.0 + compressed_mask) / (10.0 - compressed_mask) + 1.0e-8)

    @staticmethod
    def _apply_complex_mask(noisy_real, noisy_imag, mask):
        mask_real = mask[..., 0]
        mask_imag = mask[..., 1]
        discriminative_real = mask_real * noisy_real - mask_imag * noisy_imag
        discriminative_imag = mask_imag * noisy_real + mask_real * noisy_imag
        return tf.stack((discriminative_real, discriminative_imag), axis=-1)

    @staticmethod
    def _generator_features(noisy_ri, stage1_ri):
        noisy_mag = tf.sqrt(tf.reduce_sum(tf.square(noisy_ri), axis=-1, keepdims=True))
        stage1_mag = tf.sqrt(tf.reduce_sum(tf.square(stage1_ri), axis=-1, keepdims=True))
        return tf.concat((noisy_ri, stage1_ri, noisy_mag, stage1_mag), axis=-1)

    def init_stream_state(self, batch_size, dtype=tf.float32):
        discriminative_state = self.discriminative.init_stream_state(batch_size, dtype=dtype)
        generative_state = self.generative.init_stream_state(batch_size, dtype=dtype)
        return (*discriminative_state, generative_state)

    def call(
        self,
        noisy_ri_in,
        prev_fb_hidden_in,
        prev_fb_snr_noise_psd_in,
        prev_fb_snr_prev_gamma_in,
        prev_sb_snr_noise_psd_in,
        prev_sb_snr_prev_gamma_in,
        prev_b1_buf_in,
        prev_b3_buf_in,
        prev_stage2_hidden_in,
        training=False,
    ):
        noisy_real = noisy_ri_in[..., 0]
        noisy_imag = noisy_ri_in[..., 1]
        noisy_magnitude = self._magnitude_from_ri(noisy_real, noisy_imag)

        stage1 = self.discriminative(
            noisy_magnitude,
            prev_fb_hidden_in,
            prev_fb_snr_noise_psd_in,
            prev_fb_snr_prev_gamma_in,
            prev_sb_snr_noise_psd_in,
            prev_sb_snr_prev_gamma_in,
            prev_b1_buf_in,
            prev_b3_buf_in,
        )

        mask = self._decompress_cirm(stage1[-1])
        discriminative_ri = self._apply_complex_mask(noisy_real, noisy_imag, mask)
        features = self._generator_features(noisy_ri_in, discriminative_ri)
        cur_stage2_hidden_out, delta_ri = self.generative(
            features, prev_stage2_hidden_in, training=training
        )
        predicted_ri_out = discriminative_ri + delta_ri

        return (*stage1[:-1], cur_stage2_hidden_out, predicted_ri_out)

    def set_w(self, torch_one_step):
        self.discriminative.set_w(torch_one_step.discriminative)
        self.generative.set_w(torch_one_step.generative)
