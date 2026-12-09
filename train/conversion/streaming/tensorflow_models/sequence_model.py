"""Streaming GRU layers and PyTorch-to-Keras gate conversion."""

import numpy as np
import tensorflow as tf

keras = tf.keras


def _to_numpy(value):
    return value.detach().cpu().numpy()


def set_gru_weights(tf_gru, torch_gru):
    """Transfer reset/update/new PyTorch gates to a reset-after Keras GRU."""

    def keras_gates(tensor):
        reset, update, new = np.split(_to_numpy(tensor), 3)
        return np.concatenate((update, reset, new))

    kernel = keras_gates(torch_gru.weight_ih_l0).T
    recurrent_kernel = keras_gates(torch_gru.weight_hh_l0).T
    bias = np.stack((keras_gates(torch_gru.bias_ih_l0), keras_gates(torch_gru.bias_hh_l0)))
    tf_gru.set_weights([kernel, recurrent_kernel, bias])


class StreamingSequenceModel(keras.layers.Layer):
    def __init__(
        self,
        input_size,
        hidden_size,
        output_size,
        num_layers=2,
        output_activate_function="Tanh",
        **kwargs,
    ):
        super().__init__(**kwargs)
        if int(num_layers) != 2:
            raise ValueError("StreamingSequenceModel supports exactly two GRU layers")
        self.input_size = int(input_size)
        self.hidden_size = int(hidden_size)
        self.output_size = int(output_size)
        self.num_layers = int(num_layers)
        self.layer_norm1 = keras.layers.LayerNormalization(epsilon=1e-5, name="layer_norm1")
        self.layer_norm2 = keras.layers.LayerNormalization(epsilon=1e-5, name="layer_norm2")
        self.gru_0 = keras.layers.GRU(
            self.hidden_size, return_sequences=True, return_state=True, name="gru_0"
        )
        self.gru_1 = keras.layers.GRU(
            self.hidden_size, return_sequences=True, return_state=True, name="gru_1"
        )
        self.fc_output_layer = keras.layers.Dense(self.output_size, name="fc_output_layer")

        if output_activate_function == "Tanh":
            self.activate_function = keras.layers.Activation("tanh", name="activate_function")
        elif output_activate_function == "ReLU":
            self.activate_function = keras.layers.ReLU(name="activate_function")
        elif output_activate_function == "PReLU":
            self.activate_function = keras.layers.PReLU(
                shared_axes=[1, 2], name="activate_function"
            )
        elif output_activate_function is None:
            self.activate_function = keras.layers.Activation("linear", name="activate_function")
        else:
            raise NotImplementedError(f"Unknown activation: {output_activate_function}")

    def init_state(self, batch_size, dtype=tf.float32):
        return tf.zeros((self.num_layers, batch_size, self.hidden_size), dtype=dtype)

    def call(self, x, state=None):
        if state is None:
            state = self.init_state(tf.shape(x)[0], dtype=x.dtype)
        x = tf.transpose(x, [0, 2, 1])
        x = self.layer_norm1(x)
        x, hidden_0 = self.gru_0(x, initial_state=state[0])
        x, hidden_1 = self.gru_1(x, initial_state=state[1])
        x = self.fc_output_layer(x)
        x = self.activate_function(x)
        x = self.layer_norm2(x)
        return tf.transpose(x, [0, 2, 1]), tf.stack([hidden_0, hidden_1], axis=0)

    def set_w(self, pt_layer):
        if not self.gru_0.built:
            self(tf.zeros((1, self.input_size, 1), dtype=tf.float32), self.init_state(1))
        self.layer_norm1.gamma.assign(_to_numpy(pt_layer.layer_norm1.weight))
        self.layer_norm1.beta.assign(_to_numpy(pt_layer.layer_norm1.bias))
        self.layer_norm2.gamma.assign(_to_numpy(pt_layer.layer_norm2.weight))
        self.layer_norm2.beta.assign(_to_numpy(pt_layer.layer_norm2.bias))
        set_gru_weights(self.gru_0, pt_layer.gru_0)
        set_gru_weights(self.gru_1, pt_layer.gru_1)
        self.fc_output_layer.kernel.assign(_to_numpy(pt_layer.fc_output_layer.weight).T)
        self.fc_output_layer.bias.assign(_to_numpy(pt_layer.fc_output_layer.bias))
        if isinstance(self.activate_function, keras.layers.PReLU):
            self.activate_function.alpha.assign(
                _to_numpy(pt_layer.activate_function.weight).reshape(
                    self.activate_function.alpha.shape
                )
            )
