"""Verify metric resources and map predictions to named scores."""

import hashlib
from pathlib import Path

import numpy as np


def file_sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def named_scores(values, keys):
    array = np.asarray(values, dtype=np.float64)
    if array.shape != (len(keys),) or not np.isfinite(array).all():
        raise ValueError(f"Invalid scores for {', '.join(keys)}: {array}")
    return dict(zip(keys, map(float, array), strict=True))
