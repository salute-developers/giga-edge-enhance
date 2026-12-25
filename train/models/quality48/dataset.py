"""Build training mixtures for the discriminative model."""

import random
from dataclasses import dataclass

import numpy as np
from scipy import signal

from core.acoustics.feature import (
    LEVEL_BANDS,
    SNR_BANDS,
    active_rms,
    add_dither,
    norm_amplitude,
    prevent_clipping_pair,
    sample_snr,
    sample_target_dbfs,
    scale_to_dbfs,
    tailor_dB_FS,
)
from core.dataset.filter import (
    apply_channel_coloration,
    apply_codec_aug_pair,
    apply_compressor_aug_fast,
    apply_device_aug_pair,
    apply_noise_floor_aug,
)
from core.dataset.list_dataset import NULL_SAVER, AudioListDataset


def _discriminative_rms(y, eps=1e-8):
    """RMS used to normalize mixtures in the original single-stage recipe."""
    return np.sqrt(np.mean(y**2) + eps)


@dataclass(frozen=True)
class Mixing:
    level_reference: str = "mixture"
    snr_rms: str = "active"
    snr_bands: tuple = SNR_BANDS
    level_bands: tuple = LEVEL_BANDS
    dither_dbfs: float | None = None
    clip_threshold: float = 0.99
    clamp_output: bool = False
    eps: float = 1e-8

    def __post_init__(self):
        if self.level_reference not in ("clean", "mixture") or self.snr_rms not in (
            "full",
            "active",
        ):
            raise ValueError(
                "level_reference must be clean or mixture, and snr_rms must be full or active"
            )
        for bands in (self.snr_bands, self.level_bands):
            if bands and (
                any(p <= 0 or lo > hi for p, lo, hi in bands)
                or not np.isclose(sum(p for p, _, _ in bands), 1.0)
            ):
                raise ValueError(
                    "Each distribution needs ordered ranges with positive weights adding up to one"
                )
        if self.level_reference == "mixture" and not self.level_bands:
            raise ValueError("level_bands must be set for mixture level normalization")

    def rms(self, y, eps):
        if self.snr_rms == "active":
            return active_rms(y, eps=eps, rms_fn=_discriminative_rms)
        return max((y**2).mean() ** 0.5, eps)


class Dataset(AudioListDataset):
    """Single-stage clean/noise/RIR mixing with microphone coloration."""

    def __init__(
        self,
        *args,
        snr_range=(-5, 20),
        target_dB_FS=-25,
        target_dB_FS_floating_value=10,
        mixing=None,
        match_rir_resampler=False,
        compressor_proportion=None,
        **kwargs,
    ):
        super().__init__(*args, compressor_proportion=compressor_proportion, **kwargs)
        self.snr_list = self._parse_snr_range(snr_range)
        self.mixing = Mixing(**(mixing or {}))
        self.match_rir_resampler = match_rir_resampler
        self.target_dB_FS = target_dB_FS
        self.target_dB_FS_floating_value = target_dB_FS_floating_value

    def _build_item(self, item):
        res_type = self._select_resampler()
        clean, noise, floor_noise = self._load_sources(item, res_type)
        snr = random.choice(self.snr_list)
        use_reverb = np.random.random() < self.reverb_proportion
        use_compress = (
            self.compressor_proportion is not None
            and np.random.random() < self.compressor_proportion
        )
        rir = None
        if use_reverb:
            rir = self._load_rir(item, res_type if self.match_rir_resampler else None)
        saver = self._debug_saver(item)
        noisy, target = self.snr_mix(
            clean,
            noise,
            snr_db=None if self.mixing.snr_bands else snr,
            rir=rir,
            mixing=self.mixing,
            target_dB_FS=self.target_dB_FS,
            target_dB_FS_floating_value=self.target_dB_FS_floating_value,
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
        eps=None,
        speech_rms_threshold=1e-5,
        noise_only_probability=0.10,
        saver=None,
        use_compress=False,
        sr=24000,
        device_aug_cfg=None,
        codec_aug_cfg=None,
        noise_floor_aug_cfg=None,
        floor_noise_y=None,
        mixing=Mixing(),
        target_dB_FS=-25,
        target_dB_FS_floating_value=10,
    ):
        saver = saver or NULL_SAVER
        eps = mixing.eps if eps is None else eps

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

        clean_y, noise_y = apply_channel_coloration(clean_y, noise_y)

        if mixing.level_reference == "clean":
            clean_y, _ = norm_amplitude(clean_y)
            noise_y, _ = norm_amplitude(noise_y)
            target_dbfs = np.random.randint(
                target_dB_FS - target_dB_FS_floating_value,
                target_dB_FS + target_dB_FS_floating_value + 1,
            )
            clean_y, _, _ = tailor_dB_FS(clean_y, target_dbfs)
            noise_y, _, _ = tailor_dB_FS(noise_y, target_dbfs)

        noise_only = noise_only_probability > 0 and np.random.rand() < noise_only_probability
        speech_r = mixing.rms(clean_y, eps) if not noise_only else 0
        paired = False
        if noise_only or (mixing.snr_rms == "active" and speech_r < speech_rms_threshold):
            noisy_y, clean_y = noise_y, np.zeros_like(clean_y)
        else:
            if snr_db is None:
                snr_db = sample_snr(mixing.snr_bands)
            saver.snr_db = snr_db
            noise_r = mixing.rms(noise_y, eps)
            if noise_r < eps:
                noisy_y = clean_y.copy()
            else:
                paired = True
                desired_noise_r = speech_r / (10 ** (snr_db / 20))
                noise_y = noise_y * (desired_noise_r / (noise_r + eps))
                saver.save("noise_snr_scaled", noise_y)
                noisy_y = clean_y + noise_y

        if mixing.level_reference == "mixture":
            target_dbfs = sample_target_dbfs(mixing.level_bands)
            noisy_y, scalar = scale_to_dbfs(noisy_y, target_dbfs, eps, rms_fn=_discriminative_rms)
            clean_y = clean_y * scalar
        saver.target_dbfs = target_dbfs
        saver.save("noisy_dbfs", noisy_y)

        if mixing.dither_dbfs is not None:
            noisy_y = add_dither(noisy_y, mixing.dither_dbfs)
        if paired and use_compress:
            noisy_y = apply_compressor_aug_fast(noisy_y, sr=sr)
            saver.save("noisy_compressed", noisy_y)

        noisy_y, clean_y = prevent_clipping_pair(
            noisy_y, clean_y, eps=eps, threshold=mixing.clip_threshold
        )
        saver.save("noisy_declip", noisy_y)
        if mixing.clamp_output:
            noisy_y = np.clip(noisy_y, -1.0 + eps, 1.0 - eps)
            clean_y = np.clip(clean_y, -1.0 + eps, 1.0 - eps)
        if not paired:
            return noisy_y.astype(np.float32), clean_y.astype(np.float32)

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
                rms_fn=_discriminative_rms,
            )

        return noisy_y.astype(np.float32), clean_y.astype(np.float32)
