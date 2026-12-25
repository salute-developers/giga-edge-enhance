"""Build Fast8 training pairs at a random speech level and signal-to-noise ratio."""

import random
from dataclasses import dataclass

import numpy as np
from scipy import signal

from core.acoustics.feature import add_dither, norm_amplitude, prevent_clipping_pair, tailor_dB_FS
from core.dataset.list_dataset import AudioListDataset


@dataclass(frozen=True)
class Mixing:
    level_reference: str = "clean"
    snr_rms: str = "full"
    snr_bands: tuple = ()
    channel_coloration: bool = False
    dither_dbfs: float | None = -65.0
    clip_threshold: float = 0.999
    clamp_output: bool = True
    eps: float = 1e-6

    def __post_init__(self):
        if self.level_reference != "clean" or self.snr_rms != "full":
            raise ValueError("Fast8 uses the clean speech level and full-segment RMS.")
        if self.snr_bands or self.channel_coloration:
            raise ValueError("Fast8 uses snr_range with channel coloration disabled.")


class Dataset(AudioListDataset):
    """Mix speech and noise using the same resampler for each source in a pair."""

    def __init__(
        self,
        *args,
        snr_range=(-5, 20),
        target_dB_FS=-25,
        target_dB_FS_floating_value=10,
        mixing=None,
        match_rir_resampler=True,
        noise_only_probability=0.0,
        **kwargs,
    ):
        super().__init__(*args, noise_only_probability=noise_only_probability, **kwargs)
        self.snr_list = self._parse_snr_range(snr_range)
        self.target_dB_FS = target_dB_FS
        self.target_dB_FS_floating_value = target_dB_FS_floating_value
        self.mixing = Mixing(**(mixing or {}))
        self.match_rir_resampler = match_rir_resampler

    def _build_item(self, item):
        res_type = self._select_resampler()
        clean, noise, _ = self._load_sources(item, res_type)
        snr = random.choice(self.snr_list)
        rir = None
        if np.random.random() < self.reverb_proportion:
            rir = self._load_rir(item, res_type if self.match_rir_resampler else None)
        saver = self._debug_saver(item)
        noisy, target = self.snr_mix(clean, noise, snr, rir, saver)
        saver.save("noisy_final", noisy)
        return noisy, target

    def snr_mix(self, clean_y, noise_y, snr, rir, saver):
        mixing = self.mixing
        eps = mixing.eps
        clean_y = np.asarray(clean_y, dtype=np.float32)
        noise_y = np.asarray(noise_y, dtype=np.float32)
        if clean_y.shape != noise_y.shape:
            raise ValueError(f"Shape mismatch: clean={clean_y.shape}, noise={noise_y.shape}")

        if rir is not None:
            if rir.ndim > 1:
                rir = rir[np.random.randint(0, rir.shape[0])]
            clean_y = signal.fftconvolve(clean_y, rir)[: len(clean_y)].astype(np.float32)

        clean_y, _ = norm_amplitude(clean_y)
        noise_y, _ = norm_amplitude(noise_y)
        level = np.random.randint(
            self.target_dB_FS - self.target_dB_FS_floating_value,
            self.target_dB_FS + self.target_dB_FS_floating_value + 1,
        )
        clean_y, _, _ = tailor_dB_FS(clean_y, level)
        noise_y, _, _ = tailor_dB_FS(noise_y, level)

        if self.noise_only_probability > 0 and np.random.rand() < self.noise_only_probability:
            noisy_y, clean_y = noise_y, np.zeros_like(clean_y)
        else:
            clean_rms = max((clean_y**2).mean() ** 0.5, eps)
            noise_rms = max((noise_y**2).mean() ** 0.5, eps)
            desired_noise_rms = clean_rms / (10 ** (snr / 20))
            noise_y = noise_y * (desired_noise_rms / (noise_rms + eps))
            saver.snr_db = snr
            saver.save("noise_snr_scaled", noise_y)
            noisy_y = clean_y + noise_y

        saver.target_dbfs = level
        saver.save("noisy_dbfs", noisy_y)
        if mixing.dither_dbfs is not None:
            noisy_y = add_dither(noisy_y, mixing.dither_dbfs)
        noisy_y, clean_y = prevent_clipping_pair(
            noisy_y, clean_y, eps=eps, threshold=mixing.clip_threshold
        )
        saver.save("noisy_declip", noisy_y)
        if mixing.clamp_output:
            noisy_y = np.clip(noisy_y, -1.0 + eps, 1.0 - eps)
            clean_y = np.clip(clean_y, -1.0 + eps, 1.0 - eps)
        return noisy_y.astype(np.float32), clean_y.astype(np.float32)
