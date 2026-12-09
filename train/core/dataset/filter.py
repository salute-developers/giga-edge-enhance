"""Audio filters and codec augmentations for training mixtures."""

import os
import subprocess
import tempfile

import numpy as np
import soundfile as sf
from numba import njit

from core.acoustics.feature import active_rms, prevent_clipping_pair, rms

# Range from the RNNoise paper: r_i ~ Uniform(-3/8, 3/8)
R = 3.0 / 8.0


def _is_stable_den(a1: float, a2: float) -> bool:
    """Return whether both denominator poles lie inside the unit circle."""
    roots = np.roots([1.0, a1, a2])
    return np.all(np.abs(roots) < 1.0)


def random_mic_filter(
    rng: np.random.Generator | None = None, max_tries: int = 20_000
) -> tuple[np.ndarray, np.ndarray]:
    """Sample RNNoise-style biquad coefficients with a stable denominator."""
    rng = np.random.default_rng() if rng is None else rng

    for _ in range(max_tries):
        r1, r2, r3, r4 = rng.uniform(-R, R, size=4)
        if _is_stable_den(r3, r4):
            b = np.array([1.0, r1, r2], dtype=np.float64)
            a = np.array([1.0, r3, r4], dtype=np.float64)
            return b, a

    raise RuntimeError("Failed to sample a stable filter. Increase max_tries.")


@njit(cache=True, fastmath=False)
def _filter_1d(x1d, b0, b1, b2, a1, a2):
    T = x1d.shape[0]
    y1d = np.empty_like(x1d, dtype=np.float64)

    x_1 = 0.0
    x_2 = 0.0
    y_1 = 0.0
    y_2 = 0.0

    for t in range(T):
        xt = float(x1d[t])
        yt = b0 * xt + b1 * x_1 + b2 * x_2 - a1 * y_1 - a2 * y_2
        y1d[t] = yt

        x_2, x_1 = x_1, xt
        y_2, y_1 = y_1, yt

    return y1d


def iir_biquad_lfilter_np(x: np.ndarray, b: np.ndarray, a: np.ndarray) -> np.ndarray:
    """Apply a direct-form I biquad to mono audio shaped [T] or [B, T]."""
    x = np.asarray(x, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64).reshape(3)
    a = np.asarray(a, dtype=np.float64).reshape(3)

    b0, b1, b2 = b
    a0, a1, a2 = a
    if not np.isclose(a0, 1.0):
        b0, b1, b2 = b0 / a0, b1 / a0, b2 / a0
        a1, a2 = a1 / a0, a2 / a0

    if x.ndim == 1:
        return _filter_1d(x, b0, b1, b2, a1, a2)

    if x.ndim == 2:
        B, T = x.shape
        y = np.empty_like(x, dtype=np.float64)
        for i in range(B):
            y[i] = _filter_1d(x[i], b0, b1, b2, a1, a2)
        return y

    raise ValueError(f"Unsupported input shape {x.shape}. Expected (T,) or (B,T).")


def apply_channel_coloration(clean_speech: np.ndarray, noise: np.ndarray, seed: int | None = None):
    rng = np.random.default_rng(seed)
    b_s, a_s = random_mic_filter(rng)
    b_n, a_n = random_mic_filter(rng)

    speech_f = iir_biquad_lfilter_np(clean_speech, b_s, a_s)
    noise_f = iir_biquad_lfilter_np(noise, b_n, a_n)
    return speech_f, noise_f


def apply_compressor_aug_fast(
    signal: np.ndarray, sr: int, eps: float = 1e-8, clip_eps: float = 1e-6
) -> np.ndarray:
    """Apply a randomized feed-forward peak compressor to the noisy signal."""

    threshold_db = np.random.uniform(-10, -1)
    ratio = np.random.uniform(1.5, 8.0)
    attack_ms = np.random.uniform(1, 30)
    release_ms = np.random.uniform(50, 400)

    threshold_lin = 10 ** (threshold_db / 20)

    attack_coef = np.exp(-np.log(9) / (sr * attack_ms / 1000.0))
    release_coef = np.exp(-np.log(9) / (sr * release_ms / 1000.0))

    level = np.abs(signal)

    knee_width_db = np.random.uniform(0, 6)
    knee_lin = 10 ** (knee_width_db / 20)
    lower = threshold_lin / knee_lin
    upper = threshold_lin * knee_lin
    in_knee = (level > lower) & (level <= upper)
    above = level > upper
    t = np.clip((level - lower) / (upper - lower + eps), 0.0, 1.0)
    knee_ratio = 1.0 + (ratio - 1.0) * t
    gc = np.where(
        above,
        (threshold_lin * (level / (threshold_lin + eps)) ** (1.0 / ratio)) / (level + eps),
        np.where(
            in_knee,
            (threshold_lin * (level / (threshold_lin + eps)) ** (1.0 / knee_ratio)) / (level + eps),
            1.0,
        ),
    )

    gain = np.ones_like(gc)
    g = 1.0
    for i in range(len(gc)):
        coef = attack_coef if gc[i] < g else release_coef
        g = coef * g + (1.0 - coef) * gc[i]
        gain[i] = g

    out = signal * gain
    return np.clip(out, -1.0 + clip_eps, 1.0 - clip_eps)


def apply_resample_pair(noisy, clean, sr):
    import scipy.signal

    target_sr = np.random.choice([8000, 12000, 16000, 24000, 32000])
    if target_sr >= sr:
        return noisy, clean

    def resample_roundtrip(x):
        y = scipy.signal.resample_poly(x, target_sr, sr)
        y = scipy.signal.resample_poly(y, sr, target_sr)
        return y[: len(x)] if len(y) >= len(x) else np.pad(y, (0, len(x) - len(y)))

    return resample_roundtrip(noisy), resample_roundtrip(clean)


def apply_bandlimit_pair(noisy, clean, sr):
    from scipy import signal

    cutoff = np.random.choice([3800, 6000, 8000, 12000, 16000])
    sos = signal.butter(4, cutoff, btype="lowpass", fs=sr, output="sos")

    return (
        signal.sosfilt(sos, noisy).astype(np.float32),
        signal.sosfilt(sos, clean).astype(np.float32),
    )


def apply_quantize_pair(noisy, clean):
    bits = np.random.choice([8, 10, 12, 14])
    levels = 2 ** (bits - 1)

    def q(x):
        return np.round(np.clip(x, -1, 1) * levels) / levels

    return q(noisy).astype(np.float32), q(clean).astype(np.float32)


def apply_soft_clip_pair(noisy, clean):
    drive = np.random.uniform(1.0, 3.0)

    def clip(x):
        return np.tanh(drive * x) / np.tanh(drive)

    return clip(noisy).astype(np.float32), clip(clean).astype(np.float32)


def apply_device_aug_pair(noisy_y, clean_y, sr, cfg):
    if np.random.rand() > cfg.get("prob", 0.0):
        return noisy_y, clean_y

    if np.random.rand() < cfg.get("resample_prob", 0.0):
        noisy_y, clean_y = apply_resample_pair(noisy_y, clean_y, sr)

    if np.random.rand() < cfg.get("bandlimit_prob", 0.0):
        noisy_y, clean_y = apply_bandlimit_pair(noisy_y, clean_y, sr)

    if np.random.rand() < cfg.get("quantize_prob", 0.0):
        noisy_y, clean_y = apply_quantize_pair(noisy_y, clean_y)

    if np.random.rand() < cfg.get("soft_clip_prob", 0.0):
        noisy_y, clean_y = apply_soft_clip_pair(noisy_y, clean_y)

    return noisy_y.astype(np.float32), clean_y.astype(np.float32)


def _align_length(x, target_len):
    x = np.asarray(x, dtype=np.float32).reshape(-1)
    if len(x) >= target_len:
        return x[:target_len]
    return np.pad(x, (0, target_len - len(x)))


def _sample_codec_params(cfg):
    opus_prob = float(cfg.get("opus_prob", 0.0))
    aac_prob = float(cfg.get("aac_prob", 0.0))
    mp3_prob = float(cfg.get("mp3_prob", 0.0))
    total = opus_prob + aac_prob + mp3_prob
    if total <= 0.0:
        return "opus", int(np.random.choice(cfg.get("opus_bitrates", [32000])))

    r = np.random.rand() * total
    if r < opus_prob:
        codec = "opus"
        bitrates = cfg.get("opus_bitrates", [32000])
    elif r < opus_prob + aac_prob:
        codec = "aac"
        bitrates = cfg.get("aac_bitrates", [48000])
    else:
        codec = "mp3"
        bitrates = cfg.get("mp3_bitrates", [64000])
    return codec, int(np.random.choice(bitrates))


def _codec_roundtrip(x, sr, codec, bitrate):
    x = np.asarray(x, dtype=np.float32).reshape(-1)
    orig_len = len(x)

    codec_cfg = {
        "opus": ("libopus", "opus", ["-application", "audio"]),
        "aac": ("aac", "aac", []),
        "mp3": ("libmp3lame", "mp3", []),
    }
    encoder, ext, extra = codec_cfg[codec]

    with tempfile.TemporaryDirectory() as tmp:
        inp = os.path.join(tmp, "in.wav")
        encoded = os.path.join(tmp, f"enc.{ext}")
        out = os.path.join(tmp, "out.wav")

        sf.write(inp, x, sr, subtype="FLOAT")
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                inp,
                "-c:a",
                encoder,
                *extra,
                "-b:a",
                str(bitrate),
                encoded,
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                encoded,
                "-ar",
                str(sr),
                "-ac",
                "1",
                out,
            ],
            check=True,
            capture_output=True,
        )

        y, _ = sf.read(out, dtype="float32")
        if y.ndim > 1:
            y = y.mean(axis=1)
        return _align_length(y, orig_len)


def apply_codec_aug_pair(noisy_y, clean_y, sr, cfg):
    if np.random.rand() > cfg.get("prob", 0.0):
        return noisy_y, clean_y

    codec, bitrate = _sample_codec_params(cfg)
    try:
        noisy_y = _codec_roundtrip(noisy_y, sr, codec, bitrate)
        clean_y = _codec_roundtrip(clean_y, sr, codec, bitrate)
    except (subprocess.CalledProcessError, OSError, ValueError):
        return np.asarray(noisy_y, dtype=np.float32), np.asarray(clean_y, dtype=np.float32)

    return noisy_y.astype(np.float32), clean_y.astype(np.float32)


def apply_noise_floor_aug(noisy_y, clean_y, floor_y, sr, cfg, eps=1e-8, *, rms_fn=rms):
    """Add a stationary noise floor to the noisy signal."""
    if np.random.rand() > cfg.get("prob", 0.0):
        return noisy_y, clean_y

    if floor_y is None:
        return noisy_y, clean_y

    noisy_y = np.asarray(noisy_y, dtype=np.float32).copy()
    clean_y = np.asarray(clean_y, dtype=np.float32)
    floor_y = np.asarray(floor_y, dtype=np.float32).reshape(-1)

    n = min(len(noisy_y), len(clean_y), len(floor_y))
    noisy_y = noisy_y[:n]
    clean_y = clean_y[:n]
    floor_y = floor_y[:n]

    speech_r = active_rms(clean_y, eps=eps, rms_fn=rms_fn)
    if speech_r < eps:
        return noisy_y, clean_y

    floor_r = active_rms(floor_y, eps=eps, rms_fn=rms_fn)
    if floor_r < eps:
        return noisy_y, clean_y

    snr_min = float(cfg.get("snr_min", 25.0))
    snr_max = float(cfg.get("snr_max", 45.0))
    snr_db = np.random.uniform(snr_min, snr_max)

    desired_floor_r = speech_r / (10 ** (snr_db / 20.0))
    floor_y = floor_y * (desired_floor_r / (floor_r + eps))
    noisy_y = noisy_y + floor_y

    peak = float(cfg.get("peak", 0.99))
    noisy_y, clean_y = prevent_clipping_pair(noisy_y, clean_y, peak=peak, eps=eps)
    return noisy_y.astype(np.float32), clean_y.astype(np.float32)
