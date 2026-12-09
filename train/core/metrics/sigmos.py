"""Microsoft SigMOS inference with the ICASSP 2024 frontend."""

import shutil
import tempfile
import urllib.request
from functools import partial
from pathlib import Path

import numpy as np

from .common import file_sha256, named_scores

KEYS = (
    "sigmos",
    "sigmos_col",
    "sigmos_disc",
    "sigmos_loud",
    "sigmos_noise",
    "sigmos_reverb",
    "sigmos_sig",
)
PACKAGES = ("onnxruntime",)
SIGMOS_MODEL_NAME = "model-sigmos_1697718653_41d092e8-epo-200.onnx"
SIGMOS_MODEL_URL = (
    "https://media.githubusercontent.com/media/microsoft/SIG-Challenge/main/ICASSP2024/sigmos/"
    + SIGMOS_MODEL_NAME
)
SIGMOS_MODEL_SHA256 = "f939dcc1945055a435565b4369e27dafd0f87df3cea4e2ff6eb81225e52cc53b"


# Reference frontend: Microsoft SIG-Challenge/SigMOS.
# https://github.com/microsoft/SIG-Challenge/blob/main/ICASSP2024/sigmos/sigmos.py
# MIT License
#
# Copyright (c) Microsoft Corporation.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
_SIGMOS_WINDOW = np.sqrt(np.hanning(961)[:-1]).astype(np.float32)
_SIGMOS_DIMENSIONS = ("col", "disc", "loud", "noise", "reverb", "sig", "ovrl")


def _sigmos_features(audio, sample_rate):
    import librosa
    from scipy.fft import rfft

    if sample_rate != 48000:
        audio = librosa.resample(audio, orig_sr=sample_rate, target_sr=48000, res_type="fft")
    tail = audio.size % 480 or 480
    frames = librosa.util.frame(
        np.pad(audio, (480, 960 - tail)), frame_length=960, hop_length=480, axis=0
    )
    spectrum = rfft(frames * _SIGMOS_WINDOW, axis=-1).astype(np.complex64)
    parts = spectrum.view(np.float32).reshape(spectrum.shape + (2,)).swapaxes(-1, -2)
    power = np.maximum(np.sum(parts * parts, axis=-2, keepdims=True), 1e-12)
    features = np.concatenate((power**0.15, power**-0.35 * parts), axis=-2)
    return features.transpose(1, 0, 2)[None]


def _sigmos_model(directory):
    path = Path(directory).expanduser() / SIGMOS_MODEL_NAME
    if path.is_file() and file_sha256(path) == SIGMOS_MODEL_SHA256:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
    try:
        with (
            urllib.request.urlopen(SIGMOS_MODEL_URL, timeout=180) as response,
            temporary.open("wb") as stream,
        ):
            shutil.copyfileobj(response, stream)
        if file_sha256(temporary) != SIGMOS_MODEL_SHA256:
            raise ValueError("Unexpected SHA-256 for the Microsoft SigMOS model")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def score(audio, sample_rate, *, session):
    features = _sigmos_features(audio, sample_rate)
    values = session.run(None, {session.get_inputs()[0].name: features})[0]
    dimensions = named_scores(values[0], _SIGMOS_DIMENSIONS)
    scores = {"sigmos": dimensions.pop("ovrl")}
    scores.update({f"sigmos_{k}": value for k, value in dimensions.items()})
    return scores


def prepare(directory):
    import onnxruntime as ort

    path = _sigmos_model(directory)
    options = ort.SessionOptions()
    options.inter_op_num_threads = options.intra_op_num_threads = 1
    session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
    return partial(score, session=session), {"sigmos": SIGMOS_MODEL_SHA256}
