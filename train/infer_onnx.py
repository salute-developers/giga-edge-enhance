"""Enhance PCM16 or float32 WAV files with the GigaEdge Enhance ONNX CLI."""

import argparse
import platform
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parents[1]
MODELS = ("hybrid48", "quality48", "fast8")


def _find_cli(path: Path | None) -> Path:
    if path is not None:
        return path.expanduser().resolve(strict=True)
    if sys.platform == "darwin":
        preset = f"macos-{platform.machine()}-release-onnx"
        local = ROOT / "out" / "build" / preset / "core/cli/demo/giga-edge-enhance"
        if local.is_file():
            return local
    installed = shutil.which("giga-edge-enhance")
    if installed:
        return Path(installed).resolve()
    raise FileNotFoundError("Pass --cli with the path to the ONNX build of giga-edge-enhance.")


def _output_paths(source: Path, output: Path) -> list[tuple[Path, Path]]:
    if source.is_file() and source.suffix.lower() == ".wav":
        if output.is_dir() or output.suffix.lower() != ".wav":
            output = output / source.name
        return [(source, output)]
    if not source.is_dir():
        raise ValueError(f"Expected a WAV file or directory: {source}")
    if output == source or output.is_file():
        raise ValueError("Choose a separate output directory for a folder of WAV files.")
    files = sorted(
        path for path in source.iterdir() if path.suffix.lower() == ".wav" and path.is_file()
    )
    if not files:
        raise ValueError(f"No WAV files in {source}")
    return [(path, output / path.name) for path in files]


def _cli_input(wav: Path, temporary_path: Path) -> Path:
    with sf.SoundFile(wav) as source:
        if source.subtype == "PCM_16":
            return wav
        if source.subtype != "FLOAT":
            raise ValueError(f"Expected a PCM16 or float32 WAV file: {wav}")
        with sf.SoundFile(
            temporary_path,
            "w",
            samplerate=source.samplerate,
            channels=source.channels,
            subtype="PCM_16",
        ) as target:
            for samples in source.blocks(blocksize=65536, dtype="float64"):
                if not np.isfinite(samples).all():
                    raise ValueError(f"Non-finite samples in {wav}")
                pcm = np.floor(samples * 32768.0 + 0.5)
                target.write(np.clip(pcm, -32768, 32767).astype(np.int16))
    return temporary_path


def enhance(
    model: str, source: Path, output: Path, *, cli: Path | None = None, jobs: int = 1
) -> int:
    """Process a WAV or a directory of WAV files and return the number written."""
    if jobs < 1:
        raise ValueError("--jobs must be at least 1")
    executable = _find_cli(cli)
    model_dir = ROOT / "models" / model / "onnx"
    pairs = _output_paths(source.expanduser().resolve(strict=True), output.expanduser().resolve())
    output_dir = pairs[0][1].parent
    output_dir.mkdir(parents=True, exist_ok=True)

    def process(pair: tuple[Path, Path]) -> None:
        wav, target = pair
        if target.exists() and target.samefile(wav):
            raise ValueError(f"Input and output point to the same file: {wav}")
        with TemporaryDirectory(dir=target.parent) as tmp:
            wav = _cli_input(wav, Path(tmp) / "input.wav")
            result = Path(tmp) / "output.wav"
            subprocess.run(
                [
                    executable,
                    "denoise",
                    "--config",
                    "config.yaml",
                    "--input",
                    wav,
                    "--output",
                    result,
                ],
                cwd=model_dir,
                check=True,
            )
            result.replace(target)

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        list(pool.map(process, pairs))
    return len(pairs)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, choices=MODELS)
    parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Input WAV file or directory of WAV files (one level).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Output directory, or a WAV path for a single file.",
    )
    parser.add_argument("--cli", type=Path, help="Path to the ONNX CLI executable.")
    parser.add_argument(
        "--jobs", type=int, default=1, help="Files to process in parallel (default: %(default)s)."
    )
    args = parser.parse_args()
    try:
        count = enhance(args.model, args.input, args.output, cli=args.cli, jobs=args.jobs)
    except (OSError, ValueError, sf.SoundFileError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    print(f"Enhanced {count} recording(s) with {args.model}.")


if __name__ == "__main__":
    main()
