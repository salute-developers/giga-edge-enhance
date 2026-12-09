"""Non-intrusive speech quality assessment with a long-file fallback."""

from functools import partial
from pathlib import Path

import numpy as np

from .common import file_sha256, named_scores

KEYS = ("nisqa_mos", "nisqa_noisiness", "nisqa_discontinuity", "nisqa_coloration", "nisqa_loudness")
PACKAGES = ("torch", "torchmetrics")


def score(audio, sample_rate, segment_seconds):
    import torch
    from torchmetrics.functional.audio import non_intrusive_speech_quality_assessment

    def evaluate(segment):
        with torch.inference_mode():
            values = non_intrusive_speech_quality_assessment(
                torch.from_numpy(segment), fs=sample_rate
            )
        return named_scores(values.cpu().numpy(), KEYS)

    try:
        return evaluate(audio)
    except RuntimeError as error:
        if "Maximum number of mel spectrogram windows exceeded" not in str(error):
            raise
    max_samples = max(1, round(segment_seconds * sample_rate))
    n_segments = (audio.size + max_samples - 1) // max_samples
    if n_segments == 1:
        raise ValueError(
            "The NISQA segment exceeds the model limit. Use a smaller nisqa_segment_seconds."
        )
    totals = dict.fromkeys(KEYS, 0.0)
    for segment in np.array_split(audio, n_segments):
        for key, value in evaluate(segment).items():
            totals[key] += value * segment.size
    return {key: value / audio.size for key, value in totals.items()}


def prepare(segment_seconds):
    from torchmetrics.functional.audio.nisqa import NISQA_DIR

    scorer = partial(score, segment_seconds=segment_seconds)
    path = Path(NISQA_DIR).expanduser() / "nisqa.tar"
    if not path.is_file():
        scorer(np.zeros(16000, dtype=np.float32), 16000)
    return scorer, {"nisqa": file_sha256(path)}
