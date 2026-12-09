"""Scale-invariant signal-to-distortion ratio."""

import numpy as np

KEYS = ("sisdr",)
PACKAGES = ()


def standard_si_sdr(reference, estimate):
    """SI-SDR in dB without mean subtraction, with the original relative FP64 floor."""
    reference, estimate = np.asarray(reference, dtype=np.float64), np.asarray(
        estimate, dtype=np.float64
    )
    if reference.ndim != 1 or reference.size == 0 or reference.shape != estimate.shape:
        raise ValueError("SI-SDR requires equal, nonempty mono waveforms")
    ref_peak, est_peak = np.max(np.abs(reference)), np.max(np.abs(estimate))
    if not (np.isfinite(ref_peak) and np.isfinite(est_peak) and ref_peak > 0 and est_peak > 0):
        raise ValueError("SI-SDR requires finite, non-silent waveforms")
    reference = reference / ref_peak
    estimate = estimate / est_peak
    projection = reference * (np.dot(estimate, reference) / np.dot(reference, reference))
    residual = estimate - projection
    signal, error = np.dot(projection, projection), np.dot(residual, residual)
    floor = np.finfo(np.float64).eps * max(signal, error)
    return float(10 * np.log10((signal + floor) / (error + floor)))


def score(reference, estimate, sample_rate):
    return {"sisdr": standard_si_sdr(reference, estimate)}
