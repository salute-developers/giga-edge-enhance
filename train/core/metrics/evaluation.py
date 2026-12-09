"""Full-utterance evaluation of enhanced WAV files at their native level."""

import csv
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path

import numpy as np
import soundfile as sf
from filelock import FileLock
from tqdm.auto import tqdm

from . import dnsmos, estoi, nisqa, pesq, sigmos, sisdr
from .common import file_sha256

METRICS = {
    "estoi": estoi,
    "pesq": pesq,
    "sisdr": sisdr,
    "dnsmos": dnsmos,
    "sigmos": sigmos,
    "nisqa": nisqa,
}
METRIC_KEYS = {name: module.KEYS for name, module in METRICS.items()}
REFERENCE_METRICS = ("estoi", "pesq", "sisdr")
CSV_FIELDS = (
    "filename",
    "protocol",
    "audio_sha256",
    "clean_sha256",
    "evaluator_fingerprint",
    *(key for keys in METRIC_KEYS.values() for key in keys),
)


@dataclass(frozen=True)
class EvaluationConfig:
    enhanced_dir: Path
    results_csv: Path
    clean_dir: Path | None = None
    metrics: tuple[str, ...] = ("dnsmos", "sigmos", "nisqa")
    protocol: str = "whole_file"
    expected_audio_sr: int = 48000
    delay_samples: int = 0
    nisqa_segment_seconds: float = 50.0
    sigmos_model_dir: Path = Path.home() / ".cache" / "sigmos_v1"
    resume_from_csv: bool = True
    filenames: tuple[str | Path, ...] | None = None

    def __post_init__(self):
        if (
            not self.metrics
            or set(self.metrics) - METRIC_KEYS.keys()
            or len(set(self.metrics)) != len(self.metrics)
        ):
            raise ValueError(f"Select distinct metrics from {', '.join(METRIC_KEYS)}")
        if self.needs_reference and self.clean_dir is None:
            raise ValueError("A clean directory is required for ESTOI, PESQ and SI-SDR")
        if not self.protocol.strip():
            raise ValueError("The metric protocol must have a name")
        if not isinstance(self.expected_audio_sr, int) or self.expected_audio_sr <= 0:
            raise ValueError("expected_audio_sr must be a positive integer")
        if not isinstance(self.delay_samples, int) or self.delay_samples < 0:
            raise ValueError("delay_samples must be a nonnegative integer")
        if not np.isfinite(self.nisqa_segment_seconds) or self.nisqa_segment_seconds <= 0:
            raise ValueError("nisqa_segment_seconds must be finite and positive")

    @property
    def needs_reference(self):
        return bool(set(self.metrics).intersection(REFERENCE_METRICS))

    @property
    def score_keys(self):
        return tuple(key for metric in self.metrics for key in METRIC_KEYS[metric])


def _read_waveform(path, sample_rate):
    audio, actual_rate = sf.read(path, dtype="float32", always_2d=True)
    if actual_rate != sample_rate:
        raise ValueError(f"{path} has sample rate {actual_rate}, expected {sample_rate}")
    audio = audio.mean(axis=1, dtype=np.float32)
    if not audio.size or not np.isfinite(audio).all():
        raise ValueError(f"{path} is empty or contains non-finite samples")
    return np.ascontiguousarray(audio)


def _metric_resources(config):
    weights = {}
    packages = {"numpy", "scipy", "librosa", "soxr", "soundfile"}
    scorers = {}
    for name in config.metrics:
        module = METRICS[name]
        packages.update(module.PACKAGES)
        if name in REFERENCE_METRICS:
            scorers[name] = module.score
            continue
        if name == "dnsmos":
            scorer, hashes = dnsmos.prepare()
        elif name == "sigmos":
            scorer, hashes = sigmos.prepare(config.sigmos_model_dir)
        else:
            scorer, hashes = nisqa.prepare(config.nisqa_segment_seconds)
        scorers[name] = scorer
        weights.update(hashes)
    sources = {path.name: file_sha256(path) for path in Path(__file__).parent.glob("*.py")}
    settings = [
        sources,
        config.protocol,
        sorted(config.metrics),
        config.expected_audio_sr,
        config.delay_samples,
        config.nisqa_segment_seconds,
        weights,
        {package: version(package) for package in sorted(packages)},
    ]
    fingerprint = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    return fingerprint, scorers


def _measure(config, enhanced, clean, scorers):
    rate = config.expected_audio_sr
    if clean is not None:
        if clean.size != enhanced.size:
            raise ValueError(
                f"Clean and enhanced lengths differ ({clean.size} and {enhanced.size} samples)"
            )
        delay = config.delay_samples
        if delay >= clean.size:
            raise ValueError("The reference delay exceeds the available audio")
        reference = clean[: clean.size - delay]
        aligned = enhanced[delay:]
    scores = {}
    for name, scorer in scorers.items():
        try:
            if name in REFERENCE_METRICS:
                scores.update(scorer(reference, aligned, rate))
            else:
                scores.update(scorer(enhanced, rate))
        except Exception as error:
            raise ValueError(f"{name}: {error}") from error
    if not np.isfinite(list(scores.values())).all():
        raise ValueError("A metric returned a non-finite score")
    return scores


def _filenames(config, root):
    if config.filenames is None:
        if not root.is_dir():
            raise NotADirectoryError(root)
        names = [
            path.relative_to(root)
            for path in root.rglob("*")
            if path.is_file() and path.suffix.lower() == ".wav"
        ]
    else:
        names = [Path(name) for name in config.filenames]
    if not names:
        raise ValueError(f"No WAV files to score in {root}")
    if any(n.is_absolute() or ".." in n.parts or n.suffix.lower() != ".wav" for n in names):
        raise ValueError("Expected relative WAV paths within the enhanced directory")
    if len(set(names)) != len(names):
        raise ValueError("The evaluation file list contains duplicates")
    return sorted(n.as_posix() for n in names)


def _cached_rows(path, *, partial=False):
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as file:
        # A terminated record is the journal's commit marker.
        lines = (line for line in file if line.endswith(("\r", "\n"))) if partial else file
        reader = csv.DictReader(lines, strict=True)
        if reader.fieldnames is None and partial:
            return {}
        if tuple(reader.fieldnames or ()) != CSV_FIELDS:
            raise ValueError(f"Unrecognized metric CSV header in {path}")
        rows = {}
        try:
            for row in reader:
                if None in row or None in row.values():
                    raise ValueError(f"Malformed metric CSV at {path}, line {reader.line_num}")
                rows[row["filename"]] = row
        except csv.Error as error:
            if not (partial and str(error) == "unexpected end of data"):
                raise
        return rows


def _write_snapshot(path, rows):
    with tempfile.NamedTemporaryFile(
        mode="w", newline="", encoding="utf-8", dir=path.parent, delete=False
    ) as file:
        staging = Path(file.name)
        try:
            writer = csv.DictWriter(file, fieldnames=CSV_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)


def _cached_scores(row, identity, score_keys):
    if not all(row.get(key) == value for key, value in identity.items()):
        return None
    try:
        values = {key: float(row[key]) for key in score_keys}
    except (ValueError, KeyError, TypeError):
        return None
    return values if np.isfinite(list(values.values())).all() else None


def evaluate_folder(config: EvaluationConfig) -> dict[str, list[float]]:
    """Score full WAVs and publish one row per selected file after complete coverage."""
    root = Path(config.enhanced_dir).expanduser().resolve()
    clean_dir = Path(config.clean_dir).expanduser().resolve() if config.needs_reference else None
    if clean_dir is not None and not clean_dir.is_dir():
        raise NotADirectoryError(clean_dir)
    names = _filenames(config, root)
    csv_path = Path(config.results_csv).expanduser().resolve()
    if csv_path.suffix.lower() != ".csv":
        raise ValueError("results_csv must point to a CSV file")
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    partial = csv_path.with_suffix(".partial.csv")
    fingerprint, scorers = _metric_resources(config)
    completed = []
    with FileLock(str(csv_path) + ".lock"):
        if not config.resume_from_csv and (csv_path.exists() or partial.exists()):
            raise FileExistsError(f"Choose a new results_csv or enable resume: {csv_path}")
        cached = _cached_rows(csv_path)
        journal_rows = _cached_rows(partial, partial=True)
        cached.update(journal_rows)
        _write_snapshot(partial, journal_rows.values())
        with partial.open("a", encoding="utf-8", newline="") as journal:
            writer = csv.DictWriter(journal, fieldnames=CSV_FIELDS)
            for name in tqdm(names, desc="Scoring WAVs", unit="file"):
                try:
                    path = root / name
                    clean_path = clean_dir / name if clean_dir is not None else None
                    identity = {
                        "filename": name,
                        "protocol": config.protocol,
                        "audio_sha256": file_sha256(path),
                        "clean_sha256": file_sha256(clean_path) if clean_path else "",
                        "evaluator_fingerprint": fingerprint,
                    }
                    values = _cached_scores(cached.get(name, {}), identity, config.score_keys)
                    if values is None:
                        enhanced = _read_waveform(path, config.expected_audio_sr)
                        clean = (
                            _read_waveform(clean_path, config.expected_audio_sr)
                            if clean_path
                            else None
                        )
                        values = _measure(config, enhanced, clean, scorers)
                        if file_sha256(path) != identity["audio_sha256"] or (
                            clean_path and file_sha256(clean_path) != identity["clean_sha256"]
                        ):
                            raise ValueError("Input file changed during evaluation")
                        writer.writerow({**identity, **values})
                        journal.flush()
                        os.fsync(journal.fileno())
                except (OSError, RuntimeError, ValueError) as error:
                    print(f"{name}: {error}")
                    continue
                completed.append({**identity, **values})
        if len(completed) != len(names):
            raise RuntimeError(
                f"Scored {len(completed)}/{len(names)} files. Retry with {partial} in place."
            )
        _write_snapshot(csv_path, completed)
        partial.unlink()
    scores = {key: [row[key] for row in completed] for key in config.score_keys}
    for key, values in scores.items():
        print(f"{key}: {np.mean(values):.4f} ± {np.std(values):.4f} (n={len(values)})")
    return scores
