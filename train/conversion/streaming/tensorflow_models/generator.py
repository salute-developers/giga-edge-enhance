"""TensorFlow residual generator for the 48 kHz streaming hybrid."""

import tensorflow as tf

from .sequence_model import _to_numpy, set_gru_weights


def _set_layer_norm(tf_layer, torch_layer):
    tf_layer.set_weights([_to_numpy(torch_layer.weight), _to_numpy(torch_layer.bias)])


def _set_dense(tf_layer, torch_layer):
    weights = [_to_numpy(torch_layer.weight).T]
    if torch_layer.bias is not None:
        weights.append(_to_numpy(torch_layer.bias))
    tf_layer.set_weights(weights)


class NarrowBandGRUBlock(tf.keras.layers.Layer):
    """Run a shared causal GRU independently for every Mel band."""

    def __init__(self, feature_channels: int, temporal_hidden_size: int, dropout: float, name=None):
        super().__init__(name=name)
        self.feature_channels = int(feature_channels)
        self.temporal_hidden_size = int(temporal_hidden_size)

        self.norm = tf.keras.layers.LayerNormalization(axis=-1, epsilon=1e-5, name="norm")
        self.gru = tf.keras.layers.GRU(
            self.temporal_hidden_size,
            return_sequences=True,
            return_state=True,
            name="gru",
        )
        self.proj = tf.keras.layers.Dense(self.feature_channels, use_bias=True, name="proj")
        self.dropout = tf.keras.layers.Dropout(float(dropout), name="dropout")

    def call(self, x, prev_hidden_in, training=False):
        batch = tf.shape(x)[0]
        mel_bands = tf.shape(x)[1]
        frames = tf.shape(x)[2]
        residual = x

        x = self.norm(x)
        x = tf.reshape(x, [-1, frames, self.feature_channels])
        hidden_in = tf.reshape(prev_hidden_in, [-1, self.temporal_hidden_size])

        x, hidden_out = self.gru(x, initial_state=hidden_in, training=training)
        x = self.proj(x)
        x = self.dropout(x, training=training)
        x = tf.reshape(x, [batch, mel_bands, frames, self.feature_channels])
        hidden_out = tf.reshape(hidden_out, [batch, mel_bands, self.temporal_hidden_size])

        return residual + x, hidden_out

    def set_w(self, torch_block):
        _set_layer_norm(self.norm, torch_block.norm)
        set_gru_weights(self.gru, torch_block.gru)
        _set_dense(self.proj, torch_block.proj)


class CrossBandFrequencyBlock(tf.keras.layers.Layer):
    """Mix neighboring Mel bands independently within every frame."""

    def __init__(
        self,
        feature_channels: int,
        frequency_inner_channels: int,
        frequency_kernel_size: int,
        dropout: float,
        name=None,
    ):
        super().__init__(name=name)
        if frequency_kernel_size % 2 == 0:
            raise ValueError("frequency_kernel_size must be odd")

        self.feature_channels = int(feature_channels)
        self.norm = tf.keras.layers.LayerNormalization(axis=-1, epsilon=1e-5, name="norm")
        self.depthwise = tf.keras.layers.DepthwiseConv2D(
            (int(frequency_kernel_size), 1),
            padding="same",
            data_format="channels_last",
            name="depthwise",
        )
        self.pointwise = tf.keras.Sequential(
            [
                tf.keras.layers.Dense(int(frequency_inner_channels)),
                tf.keras.layers.Activation(tf.nn.silu),
                tf.keras.layers.Dropout(float(dropout)),
                tf.keras.layers.Dense(self.feature_channels),
            ],
            name="pointwise",
        )

    def call(self, x, training=False):
        batch = tf.shape(x)[0]
        mel_bands = tf.shape(x)[1]
        frames = tf.shape(x)[2]
        residual = x

        x = self.norm(x)
        x = tf.transpose(x, [0, 2, 1, 3])
        x = tf.reshape(x, [-1, mel_bands, 1, self.feature_channels])
        x = self.depthwise(x)
        x = tf.reshape(x, [batch, frames, mel_bands, self.feature_channels])
        x = tf.transpose(x, [0, 2, 1, 3])
        x = self.pointwise(x, training=training)

        return residual + x

    def set_w(self, torch_block):
        _set_layer_norm(self.norm, torch_block.norm)

        kernel = _to_numpy(torch_block.depthwise.weight).transpose(2, 1, 0)[..., None]
        self.depthwise.set_weights([kernel, _to_numpy(torch_block.depthwise.bias)])

        _set_dense(self.pointwise.layers[0], torch_block.pointwise[0])
        _set_dense(self.pointwise.layers[3], torch_block.pointwise[3])


class OneStepGenerative(tf.keras.Model):
    """Predict a complex spectral residual from six features and two GRU states."""

    def __init__(
        self,
        *,
        num_freqs,
        num_mels,
        sample_rate,
        feature_channels,
        temporal_hidden_size,
        frequency_inner_channels,
        num_blocks,
        frequency_kernel_size,
        dropout,
        mel_scale="htk",
        name="one_step_generative",
    ):
        super().__init__(name=name)
        self.num_freqs = int(num_freqs)
        self.num_mels = int(num_mels)
        self.temporal_hidden_size = int(temporal_hidden_size)
        channels = int(feature_channels)

        self.mel_analysis = self.add_weight(
            name="mel_analysis",
            shape=(self.num_freqs, self.num_mels),
            dtype=tf.float32,
            initializer="zeros",
            trainable=False,
        )
        self.input_projection = tf.keras.layers.Dense(channels, name="input_projection")

        def frequency(index):
            return CrossBandFrequencyBlock(
                channels,
                frequency_inner_channels,
                frequency_kernel_size,
                dropout,
                name=f"block_{index}",
            )

        def temporal(index):
            return NarrowBandGRUBlock(
                channels, self.temporal_hidden_size, dropout, name=f"block_{index}"
            )

        self.blocks = [frequency(0), temporal(1), frequency(2), temporal(3), frequency(4)]
        self.output_norm = tf.keras.layers.LayerNormalization(epsilon=1e-5, name="output_norm")
        self.output_projection = tf.keras.layers.Dense(2, name="output_projection")
        self.mel_to_linear = tf.keras.layers.Dense(
            self.num_freqs, use_bias=False, name="mel_to_linear"
        )

    def init_stream_state(self, batch_size, dtype=tf.float32):
        return tf.zeros((2, batch_size, self.num_mels, self.temporal_hidden_size), dtype=dtype)

    def _linear_to_mel(self, features):
        x = tf.transpose(features, [0, 2, 3, 1])
        x = tf.matmul(x, tf.cast(self.mel_analysis, x.dtype))
        return tf.transpose(x, [0, 3, 1, 2])

    def _decode_to_linear(self, delta_mel):
        x = self.mel_to_linear(tf.transpose(delta_mel, [0, 2, 3, 1]))
        return tf.transpose(x, [0, 3, 1, 2])

    def call(self, features, prev_hidden_in, training=False):
        x = tf.cast(features, self.input_projection.compute_dtype)
        hidden = tf.cast(prev_hidden_in, self.input_projection.compute_dtype)
        x = self.input_projection(self._linear_to_mel(x))
        x = self.blocks[0](x, training=training)
        x, h0 = self.blocks[1](x, hidden[0], training=training)
        x = self.blocks[2](x, training=training)
        x, h1 = self.blocks[3](x, hidden[1], training=training)
        x = self.blocks[4](x, training=training)
        delta_mel = self.output_projection(self.output_norm(x))
        delta_ri = tf.cast(self._decode_to_linear(delta_mel), features.dtype)
        return tf.stack((h0, h1), axis=0), delta_ri

    def set_w(self, torch_model):
        if len(torch_model.blocks) != 5 or torch_model.input_projection.in_features != 6:
            raise ValueError(
                "Expected the current 6-feature Mel generator with 3 frequency blocks and 2 GRUs"
            )
        self.mel_analysis.assign(_to_numpy(torch_model.mel_analysis))
        _set_dense(self.input_projection, torch_model.input_projection)
        for layer, source in zip(self.blocks, torch_model.blocks, strict=True):
            layer.set_w(source)
        _set_layer_norm(self.output_norm, torch_model.output_norm)
        _set_dense(self.output_projection, torch_model.output_projection)
        _set_dense(self.mel_to_linear, torch_model.mel_to_linear)
