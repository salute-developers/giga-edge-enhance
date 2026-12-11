"""Load paired clean and noisy validation recordings."""

import csv
from pathlib import Path

import librosa

from core.acoustics.feature import load_wav
from core.dataset.base_dataset import BaseDataset


def _directory_pair(directory, noisy):
    file_id = noisy.stem.rsplit("_", 1)[-1]
    candidates = (
        directory / "clean" / noisy.name,
        directory / "clean" / f"clean_fileid_{file_id}.wav",
        directory / "enhanced" / f"{noisy.stem}.wav",
    )
    matches = [path for path in dict.fromkeys(candidates) if path.is_file()]
    if not matches:
        raise FileNotFoundError(
            f"No matching reference for {noisy}. Set pairs_file to pair recordings explicitly."
        )
    if len(matches) > 1:
        raise ValueError(f"Multiple references match {noisy}. Select one explicitly in pairs_file.")
    return noisy, matches[0], directory.name


def _read_pairs_file(pairs_file):
    path = Path(pairs_file).expanduser().absolute()
    fields = ("noisy_path", "clean_path", "group")
    pairs = []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream, delimiter="\t")
        if sorted(rows.fieldnames or []) != sorted(fields):
            raise ValueError(
                f"{path}: expected TSV header with columns noisy_path, clean_path, group"
            )
        for row in rows:
            if None in row or not all((row[field] or "").strip() for field in fields):
                raise ValueError(
                    f"{path}:{rows.line_num}: expected noisy_path, clean_path and group"
                )
            noisy, clean = (
                Path(row[field].strip()).expanduser().absolute() for field in fields[:2]
            )
            for audio_path in (noisy, clean):
                if not audio_path.is_file():
                    raise FileNotFoundError(
                        f"{path}:{rows.line_num}: audio file not found: {audio_path}"
                    )
            pairs.append((noisy, clean, row["group"].strip()))
    if not pairs:
        raise ValueError(f"{path}: no validation pairs")
    return pairs


class Dataset(BaseDataset):
    """Paired validation audio from a user-supplied TSV or directories."""

    def __init__(self, dataset_dir_list=None, sr=48000, *, pairs_file=None):
        super().__init__()
        if isinstance(pairs_file, str):
            pairs_file = pairs_file.strip()
        if pairs_file and dataset_dir_list:
            raise ValueError(
                "Set only one of validation_dataset.args.pairs_file and dataset_dir_list."
            )
        self.sr = sr
        if pairs_file:
            self.pairs = _read_pairs_file(pairs_file)
        elif dataset_dir_list:
            self.pairs = []
            for directory in dataset_dir_list:
                directory = Path(directory).expanduser().absolute()
                for path in librosa.util.find_files(str(directory / "noisy")):
                    self.pairs.append(_directory_pair(directory, Path(path)))
            if not self.pairs:
                raise ValueError(
                    f"No validation recordings found under noisy/ in {dataset_dir_list}"
                )
        else:
            raise ValueError(
                "Set validation_dataset.args.pairs_file to the path of your validation TSV."
            )

    def __len__(self):
        return len(self.pairs)

    def __getitem__(self, item):
        noisy_path, clean_path, group = self.pairs[item]
        noisy = load_wav(str(noisy_path), sr=self.sr)
        clean = load_wav(str(clean_path), sr=self.sr)
        for audio, path in ((noisy, noisy_path), (clean, clean_path)):
            if audio.ndim != 1:
                raise ValueError(f"Validation audio must be mono: {path} (shape {audio.shape})")
        if len(noisy) != len(clean):
            raise ValueError(
                f"Validation pair has different lengths at {self.sr} Hz: "
                f"{noisy_path} ({len(noisy)} samples), {clean_path} ({len(clean)} samples)"
            )
        return noisy, clean, noisy_path.name, group
