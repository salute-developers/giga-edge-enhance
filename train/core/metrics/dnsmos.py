"""Non-personalized DNSMOS P.835 and P.808 scores."""

from pathlib import Path

import numpy as np

from .common import file_sha256, named_scores

KEYS = ("dnsmos_p808", "dnsmos_sig", "dnsmos_bak", "dnsmos_ovrl")
PACKAGES = ("torch", "torchmetrics", "onnxruntime")


def score(audio, sample_rate):
    import torch
    from torchmetrics.functional.audio import deep_noise_suppression_mean_opinion_score

    with torch.inference_mode():
        values = deep_noise_suppression_mean_opinion_score(
            torch.from_numpy(audio),
            fs=sample_rate,
            personalized=False,
            device="cpu",
            num_threads=1,
            cache_session=True,
        )
    return named_scores(values.cpu().numpy(), KEYS)


def prepare():
    from torchmetrics.functional.audio.dnsmos import DNSMOS_DIR

    directory = Path(DNSMOS_DIR).expanduser() / "DNSMOS"
    files = [directory / name for name in ("model_v8.onnx", "sig_bak_ovr.onnx")]
    if not all(path.is_file() for path in files):
        score(np.zeros(160000, dtype=np.float32), 16000)
    return score, {path.name: file_sha256(path) for path in files}
