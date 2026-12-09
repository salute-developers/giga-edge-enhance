"""Validate TFLite signatures and create a streaming inference runner."""

import numpy as np
import tensorflow as tf

_STATE_NAMES = (
    "fb_hidden",
    "fb_snr_noise_psd",
    "fb_snr_noise_pg",
    "sb_snr_noise_psd",
    "sb_snr_noise_pg",
    "fb_conv1_buf",
    "fb_conv3_buf",
)


def signature_names(hybrid):
    states = (*_STATE_NAMES, "stage2_hidden") if hybrid else _STATE_NAMES
    inputs = ("noisy_ri_in" if hybrid else "noisy_mag_in", *(f"prev_{s}_in" for s in states))
    outputs = (
        *(f"cur_{s}_out" for s in states),
        "predicted_ri_out" if hybrid else "predicted_mask_out",
    )
    return inputs, outputs


def tflite_runner(model):
    interpreter = tf.lite.Interpreter(model_content=model)
    interpreter.allocate_tensors()
    for detail in interpreter.get_tensor_details():
        dtype = detail["dtype"]
        if np.issubdtype(dtype, np.floating) and dtype != np.float32:
            raise ValueError(f"TFLite tensor {detail['name']} has dtype {dtype}, expected float32")
    signature = interpreter.get_signature_list()["serving_default"]
    inputs, outputs = signature_names("noisy_ri_in" in signature["inputs"])
    if set(signature["inputs"]) != set(inputs) or set(signature["outputs"]) != set(outputs):
        raise ValueError(f"Unexpected TFLite signature: {signature}")
    return interpreter.get_signature_runner("serving_default"), inputs, outputs
