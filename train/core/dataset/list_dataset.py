"""Read speech, noise and optional room impulse responses for training."""

import os
import random

import numpy as np
import soundfile as sf
from joblib import Parallel, delayed
from tqdm import tqdm

from core.acoustics.feature import load_wav, load_wav_aug_resample, rms, subsample
from core.dataset.base_dataset import BaseDataset
from core.utils import expand_path


class StageSaver:
    """Save intermediate audio for one dataset example."""

    ALLOWED = {
        "noise_snr_scaled",
        "noisy_dbfs",
        "noisy_compressed",
        "noisy_declip",
        "noisy_final",
    }

    def __init__(self, out_dir, sr, item, enabled):
        self.enabled = enabled
        self.out_dir = out_dir
        self.sr = sr
        self.item = item
        self.step = 0
        self.snr_db = None
        self.target_dbfs = None

    def save(self, tag, audio):
        if not self.enabled or tag not in self.ALLOWED:
            return
        self.step += 1
        os.makedirs(self.out_dir, exist_ok=True)
        extra = ""
        if self.snr_db is not None:
            extra += f"_snr{self.snr_db:+.1f}dB"
        if tag == "noisy_dbfs" and self.target_dbfs is not None:
            extra += f"_tgt{self.target_dbfs:+.1f}dBFS"
        fname = f"item{self.item:05d}_{self.step:02d}_{tag}{extra}.wav"
        sf.write(os.path.join(self.out_dir, fname), np.asarray(audio, dtype=np.float32), self.sr)


class NullSaver:
    def save(self, *args, **kwargs):
        pass


NULL_SAVER = NullSaver()


class AudioListDataset(BaseDataset):
    """I/O and sample validation for stochastic clean/noise/RIR datasets."""

    def __init__(
        self,
        clean_dataset,
        clean_dataset_limit,
        clean_dataset_offset,
        noise_dataset,
        noise_dataset_limit,
        noise_dataset_offset,
        rir_dataset=None,
        rir_dataset_limit=None,
        rir_dataset_offset=0,
        reverb_proportion=0.0,
        compressor_proportion=0.0,
        silence_length=0.2,
        sub_sample_length=3.072,
        sr=48000,
        pre_load_clean_dataset=False,
        pre_load_noise=False,
        pre_load_rir=False,
        num_workers=1,
        noise_only_probability=0.10,
        debug_save=False,
        debug_dir="debug_audio",
        debug_max_items=3,
        device_aug=None,
        codec_aug=None,
        noise_floor_aug=None,
        min_clean_rms=1e-3,
        max_sample_attempts=8,
    ):
        super().__init__()
        self.sr = sr
        self.num_workers = num_workers
        self.clean_dataset_list = self._read_manifest(
            clean_dataset,
            clean_dataset_offset,
            clean_dataset_limit,
            pre_load_clean_dataset,
            "clean",
        )
        self.noise_dataset_list = self._read_manifest(
            noise_dataset, noise_dataset_offset, noise_dataset_limit, pre_load_noise, "noise"
        )
        assert 0 <= reverb_proportion <= 1, "reverberation proportion should be in [0, 1]"
        self.rir_dataset_list = []
        if reverb_proportion > 0:
            if not rir_dataset:
                raise ValueError("rir_dataset is required when reverb_proportion > 0")
            self.rir_dataset_list = self._read_manifest(
                rir_dataset, rir_dataset_offset, rir_dataset_limit, pre_load_rir, "rir"
            )
        if compressor_proportion is not None:
            assert 0 <= compressor_proportion <= 1, "compressor proportion should be in [0, 1]"
        assert 0 <= noise_only_probability <= 1, "noise-only probability should be in [0, 1]"
        self.reverb_proportion = reverb_proportion
        self.compressor_proportion = compressor_proportion
        self.noise_only_probability = float(noise_only_probability)
        self.min_clean_rms = float(min_clean_rms)
        self.max_sample_attempts = int(max_sample_attempts)
        if self.min_clean_rms < 0.0:
            raise ValueError("min_clean_rms must be non-negative")
        if self.max_sample_attempts <= 0:
            raise ValueError("max_sample_attempts must be positive")
        self.silence_length = silence_length
        self.sub_sample_length = sub_sample_length

        self.length = len(self.clean_dataset_list)

        self.debug_save = debug_save
        self.debug_dir = debug_dir
        self.debug_max_items = debug_max_items

        self.device_aug_cfg = device_aug or {}
        self.codec_aug_cfg = codec_aug or {}
        self.noise_floor_aug_cfg = noise_floor_aug or {}

    def __len__(self):
        return self.length

    def _load_audio(self, source, res_type=None, *, item, role):
        if res_type is None:
            return load_wav(source, sr=self.sr)
        return load_wav_aug_resample(source, res_type, sr=self.sr)

    def _read_manifest(self, path, offset, limit, preload, role):
        if not path or not str(path).strip():
            raise ValueError(
                f"Set train_dataset.args.{role}_dataset to the path of your {role} audio list."
            )
        with open(expand_path(path), encoding="utf-8") as file:
            files = [line.rstrip("\n") for line in file if line.strip()]
        files = self._offset_and_limit(files, offset, limit)
        if not files:
            raise ValueError(
                f"No {role} files selected from {path!r} (offset={offset}, limit={limit})"
            )
        if preload:
            waveforms = Parallel(n_jobs=self.num_workers)(
                delayed(load_wav)(file_path, sr=self.sr)
                for file_path in tqdm(files, desc=str(path))
            )
            return list(zip(files, waveforms))
        return files

    @staticmethod
    def _assert_finite_audio(audio, *, role, item=None, source=None):
        """Fail at the first dataset boundary that produces NaN or Inf."""
        array = np.asarray(audio)
        finite = np.isfinite(array)
        if finite.all():
            return

        bad_mask = ~finite
        first_flat_index = int(np.flatnonzero(bad_mask.reshape(-1))[0])
        first_index = tuple(int(index) for index in np.unravel_index(first_flat_index, array.shape))
        first_value = array.reshape(-1)[first_flat_index]
        if isinstance(source, (list, tuple)) and len(source) == 2:
            source = source[0]

        raise ValueError(
            f"Non-finite audio at {role}: item={item}, source={source!r}, "
            f"shape={array.shape}, dtype={array.dtype}, "
            f"first_bad_index={first_index}, first_bad_value={first_value!r}, "
            f"non_finite_count={int(bad_mask.sum())}, "
            f"nan_count={int(np.isnan(array).sum())}, "
            f"inf_count={int(np.isinf(array).sum())}"
        )

    def _select_noise_y(
        self,
        res_type,
        target_length,
        *,
        item=None,
        role="noise/load",
    ):
        noise_y = np.zeros(0, dtype=np.float32)
        silence = np.zeros(int(self.sr * self.silence_length), dtype=np.float32)
        remaining_length = target_length

        while remaining_length > 0:
            noise_file = random.choice(self.noise_dataset_list)
            noise_new_added = self._load_audio(noise_file, res_type, item=item, role=role)
            if not noise_new_added.size and not len(silence):
                raise ValueError(
                    f"Empty noise source cannot fill a training segment: {noise_file!r}"
                )
            noise_y = np.append(noise_y, noise_new_added)
            remaining_length -= noise_new_added.size

            if remaining_length > 0:
                silence_len = min(remaining_length, len(silence))
                noise_y = np.append(noise_y, silence[:silence_len])
                remaining_length -= silence_len

        if len(noise_y) > target_length:
            idx_start = np.random.randint(len(noise_y) - target_length)
            noise_y = noise_y[idx_start : idx_start + target_length]

        return noise_y

    def _debug_saver(self, item):
        enabled = self.debug_save and item < self.debug_max_items
        directory = os.path.join(self.debug_dir, f"item_{item:05d}")
        return StageSaver(directory, self.sr, item, enabled=enabled)

    @staticmethod
    def _select_resampler():
        return random.choice(("soxr_vhq", "soxr_hq", "soxr_mq", "soxr_lq"))

    def _load_sources(self, item, res_type=None):
        res_type = res_type or self._select_resampler()
        clean_file = self.clean_dataset_list[item]
        clean = self._load_audio(clean_file, res_type, item=item, role="clean/load")
        clean = subsample(clean, sub_sample_length=int(self.sub_sample_length * self.sr))
        noise = self._select_noise_y(res_type, len(clean), item=item)
        floor_noise = None
        if self.noise_floor_aug_cfg.get("enabled", False):
            floor_noise = self._select_noise_y(
                res_type, len(clean), item=item, role="floor_noise/load"
            )
        return clean, noise, floor_noise

    def _load_rir(self, item, res_type=None):
        path = random.choice(self.rir_dataset_list)
        return self._load_audio(path, res_type, item=item, role="rir/load")

    def __getitem__(self, item):
        """Build a mixture, retrying quiet clean targets unless noise-only examples are enabled."""
        requested_item = int(item)
        rejected = []
        for attempt in range(self.max_sample_attempts):
            candidate_item = requested_item if attempt == 0 else random.randrange(self.length)
            noisy_y, clean_y = self._build_item(candidate_item)
            clean_file = self.clean_dataset_list[candidate_item]
            self._assert_finite_audio(
                noisy_y, role="final/noisy", item=candidate_item, source=clean_file
            )
            self._assert_finite_audio(
                clean_y, role="final/clean", item=candidate_item, source=clean_file
            )
            clean_rms = rms(clean_y)
            if self.noise_only_probability > 0.0 or clean_rms >= self.min_clean_rms:
                return noisy_y, clean_y
            rejected.append((candidate_item, self.clean_dataset_list[candidate_item], clean_rms))

        raise RuntimeError(
            "Unable to build a non-silent clean target after "
            f"{self.max_sample_attempts} attempts: requested_item={requested_item}, "
            f"min_clean_rms={self.min_clean_rms}, rejected={rejected}"
        )
