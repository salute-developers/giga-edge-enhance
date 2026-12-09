"""PESQ at 16 kHz wideband, or narrowband for 8 kHz input."""

KEYS = ("pesq",)
PACKAGES = ("pesq",)


def score(reference, estimate, sample_rate):
    import librosa
    from pesq import pesq

    rate = 8000 if sample_rate == 8000 else 16000
    if rate != sample_rate:
        reference = librosa.resample(
            reference, orig_sr=sample_rate, target_sr=rate, res_type="soxr_hq"
        )
        estimate = librosa.resample(
            estimate, orig_sr=sample_rate, target_sr=rate, res_type="soxr_hq"
        )
    return {"pesq": float(pesq(rate, reference, estimate, "nb" if rate == 8000 else "wb"))}
