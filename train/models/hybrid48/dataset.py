"""Build training mixtures for the hybrid model."""

import numpy as np
from scipy import signal

from core.acoustics.feature import (
    SNR_BANDS,
    active_rms,
    prevent_clipping_pair,
    sample_snr,
    sample_target_dbfs,
    scale_to_dbfs,
)
from core.dataset.filter import (
    apply_codec_aug_pair,
    apply_compressor_aug_fast,
    apply_device_aug_pair,
    apply_noise_floor_aug,
)
from core.dataset.list_dataset import NULL_SAVER, AudioListDataset


class Dataset(AudioListDataset):
    """Hybrid clean/noise/RIR mixing with true RMS normalization."""

    def __init__(self, *args, snr_bands=SNR_BANDS, **kwargs):
        super().__init__(*args, **kwargs)
        if any(p <= 0 or lo > hi for p, lo, hi in snr_bands) or not np.isclose(
            sum(p for p, _, _ in snr_bands), 1.0
        ):
            raise ValueError("Invalid SNR distribution")
        self.snr_bands = snr_bands

    def _load_audio(self, source, res_type=None, *, item, role):
        audio = super()._load_audio(source, res_type, item=item, role=role)
        self._assert_finite_audio(audio, role=role, item=item, source=source)
        return audio

    def _build_item(self, item):
        clean, noise, floor_noise = self._load_sources(item)
        use_reverb = np.random.random() < self.reverb_proportion
        use_compress = np.random.random() < self.compressor_proportion
        saver = self._debug_saver(item)
        noisy, target = self.snr_mix(
            clean,
            noise,
            rir=self._load_rir(item) if use_reverb else None,
            snr_bands=self.snr_bands,
            noise_only_probability=self.noise_only_probability,
            saver=saver,
            use_compress=use_compress,
            sr=self.sr,
            device_aug_cfg=self.device_aug_cfg,
            codec_aug_cfg=self.codec_aug_cfg,
            noise_floor_aug_cfg=self.noise_floor_aug_cfg,
            floor_noise_y=floor_noise,
        )
        saver.save("noisy_final", noisy)
        return noisy, target

    @staticmethod
    def snr_mix(
        clean_y,
        noise_y,
        snr_db=None,
        rir=None,
        eps=1e-8,
        speech_rms_threshold=1e-5,
        noise_only_probability=0.10,
        saver=None,
        use_compress=False,
        sr=24000,
        device_aug_cfg=None,
        codec_aug_cfg=None,
        noise_floor_aug_cfg=None,
        floor_noise_y=None,
        snr_bands=SNR_BANDS,
    ):
        saver = saver or NULL_SAVER

        clean_y = np.asarray(clean_y, dtype=np.float32).copy()
        noise_y = np.asarray(noise_y, dtype=np.float32).copy()

        assert len(clean_y) == len(
            noise_y
        ), f"Length mismatch: clean={len(clean_y)}, noise={len(noise_y)}"

        if rir is not None:
            rir = np.asarray(rir, dtype=np.float32)
            if rir.ndim > 1:
                rir_idx = np.random.randint(0, rir.shape[0])
                rir = rir[rir_idx]
            clean_y = signal.fftconvolve(clean_y, rir)[: len(clean_y)]
            clean_y = clean_y.astype(np.float32)

        if np.random.rand() < noise_only_probability:
            clean_target = np.zeros_like(clean_y)
            target_dbfs = sample_target_dbfs()
            noisy_y, _ = scale_to_dbfs(noise_y, target_dbfs, eps)
            noisy_y, clean_target = prevent_clipping_pair(noisy_y, clean_target, peak=0.99, eps=eps)
            return noisy_y.astype(np.float32), clean_target.astype(np.float32)

        speech_r = active_rms(clean_y, eps=eps)
        if speech_r < speech_rms_threshold:
            clean_target = np.zeros_like(clean_y)
            target_dbfs = sample_target_dbfs()
            noisy_y, _ = scale_to_dbfs(noise_y, target_dbfs, eps)
            noisy_y, clean_target = prevent_clipping_pair(noisy_y, clean_target, peak=0.99, eps=eps)
            return noisy_y.astype(np.float32), clean_target.astype(np.float32)

        if snr_db is None:
            snr_db = sample_snr(bands=snr_bands)
        saver.snr_db = snr_db

        noise_r = active_rms(noise_y, eps=eps)
        if noise_r < eps:
            noisy_y = clean_y.copy()
            target_dbfs = sample_target_dbfs()
            noisy_y, scalar = scale_to_dbfs(noisy_y, target_dbfs, eps)
            clean_y = clean_y * scalar
            noisy_y, clean_y = prevent_clipping_pair(noisy_y, clean_y, peak=0.99, eps=eps)
            return noisy_y.astype(np.float32), clean_y.astype(np.float32)

        desired_noise_r = speech_r / (10 ** (snr_db / 20))
        noise_y = noise_y * (desired_noise_r / (noise_r + eps))
        saver.save("noise_snr_scaled", noise_y)

        noisy_y = clean_y + noise_y

        target_dbfs = sample_target_dbfs()
        noisy_y, scalar = scale_to_dbfs(noisy_y, target_dbfs, eps)
        clean_y = clean_y * scalar
        saver.target_dbfs = target_dbfs
        saver.save("noisy_dbfs", noisy_y)

        if use_compress:
            noisy_y = apply_compressor_aug_fast(noisy_y, sr=sr)
            saver.save("noisy_compressed", noisy_y)

        noisy_y, clean_y = prevent_clipping_pair(noisy_y, clean_y, peak=0.99, eps=eps)
        saver.save("noisy_declip", noisy_y)

        if device_aug_cfg and device_aug_cfg.get("enabled", False):
            noisy_y, clean_y = apply_device_aug_pair(noisy_y, clean_y, sr=sr, cfg=device_aug_cfg)

        if codec_aug_cfg and codec_aug_cfg.get("enabled", False):
            noisy_y, clean_y = apply_codec_aug_pair(noisy_y, clean_y, sr=sr, cfg=codec_aug_cfg)

        if noise_floor_aug_cfg and noise_floor_aug_cfg.get("enabled", False):
            noisy_y, clean_y = apply_noise_floor_aug(
                noisy_y,
                clean_y,
                floor_noise_y,
                sr=sr,
                cfg=noise_floor_aug_cfg,
                eps=eps,
            )

        return noisy_y.astype(np.float32), clean_y.astype(np.float32)
