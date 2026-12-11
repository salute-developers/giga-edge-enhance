"""Reference metrics for validation during training."""

import librosa
import numpy as np
from mir_eval.separation import bss_eval_sources
from pesq import pesq
from pystoi.stoi import stoi


def _scale_bss_eval(references, estimate, idx, compute_sir_sar=True):
    """Compute scale-dependent and scale-invariant separation scores for one source."""
    source = references[..., idx]
    source_energy = (source**2).sum()

    alpha = source @ estimate / source_energy

    e_true = source
    e_res = estimate - e_true

    signal = (e_true**2).sum()
    noise = (e_res**2).sum()

    snr = 10 * np.log10(signal / noise)

    e_true = source * alpha
    e_res = estimate - e_true

    signal = (e_true**2).sum()
    noise = (e_res**2).sum()

    si_sdr = 10 * np.log10(signal / noise)

    srr = -10 * np.log10((1 - (1 / alpha)) ** 2)
    sd_sdr = snr + 10 * np.log10(alpha**2)

    si_sir = np.nan
    si_sar = np.nan

    if compute_sir_sar:
        references_projection = references.T @ references

        references_onto_residual = np.dot(references.transpose(), e_res)
        b = np.linalg.solve(references_projection, references_onto_residual)

        e_interf = np.dot(references, b)
        e_artif = e_res - e_interf

        si_sir = 10 * np.log10(signal / (e_interf**2).sum())
        si_sar = 10 * np.log10(signal / (e_artif**2).sum())

    return si_sdr, si_sir, si_sar, sd_sdr, snr, srr


def SDR(reference, estimation, sr=16000):
    sdr, _, _, _ = bss_eval_sources(reference[None, :], estimation[None, :])
    return sdr


def SI_SDR(reference, estimation, src_sr, tgt_sr):
    """Compute SI-SDR after resampling to the target sample rate.

    See https://www.merl.com/publications/docs/TR2019-013.pdf.
    """
    reference = librosa.resample(reference, orig_sr=src_sr, target_sr=tgt_sr)
    estimation = librosa.resample(estimation, orig_sr=src_sr, target_sr=tgt_sr)

    estimation, reference = np.broadcast_arrays(estimation, reference)
    reference_energy = np.sum(reference**2, axis=-1, keepdims=True)

    optimal_scaling = np.sum(reference * estimation, axis=-1, keepdims=True) / reference_energy

    projection = optimal_scaling * reference

    noise = estimation - projection

    ratio = np.sum(projection**2, axis=-1) / np.sum(noise**2, axis=-1)
    return 10 * np.log10(ratio)


def STOI(ref, est, src_sr, tgt_sr):
    ref = librosa.resample(ref, orig_sr=src_sr, target_sr=tgt_sr)
    est = librosa.resample(est, orig_sr=src_sr, target_sr=tgt_sr)
    sr = tgt_sr
    return stoi(ref, est, sr, extended=False)


def _pesq_at_rate(ref, est, src_sr, rate, mode):
    ref = librosa.resample(ref, orig_sr=src_sr, target_sr=rate)
    est = librosa.resample(est, orig_sr=src_sr, target_sr=rate)
    return pesq(rate, ref, est, mode)


def WB_PESQ(ref, est, src_sr, tgt_sr):
    return _pesq_at_rate(ref, est, src_sr, 16000, "wb")


def NB_PESQ(ref, est, src_sr, tgt_sr):
    return _pesq_at_rate(ref, est, src_sr, 8000, "nb")


REGISTERED_METRICS = {"SI_SDR": SI_SDR, "STOI": STOI, "WB_PESQ": WB_PESQ, "NB_PESQ": NB_PESQ}
