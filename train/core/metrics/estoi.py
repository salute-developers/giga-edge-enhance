"""Extended short-time objective intelligibility (ESTOI)."""

import warnings

import numpy as np

KEYS = ("estoi",)
PACKAGES = ("pystoi",)


def score(reference, estimate, sample_rate):
    from pystoi import stoi

    if not np.any(reference) or not np.any(estimate):
        raise ValueError("ESTOI is undefined for a silent reference or estimate")
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "error", message=r"Not enough STFT frames.*", category=RuntimeWarning
        )
        return {"estoi": float(stoi(reference, estimate, sample_rate, extended=True))}
