"""Enhance recordings with an 8 kHz or 48 kHz PyTorch checkpoint."""

import argparse
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

import librosa
import numpy as np
import soundfile as sf
import toml
import torch
from tqdm.auto import tqdm

from core.acoustics.mask import complex_mul, decompress_cIRM
from models.discriminative.model import Model as DiscriminativeModel
from models.fast8.model import Model as Fast8Model
from models.hybrid.model import Model as HybridModel

ROOT = Path(__file__).resolve().parent
AUDIO_EXTENSIONS = {".wav", ".flac", ".ogg", ".mp3", ".m4a"}
MODELS = {
    "discriminative": (DiscriminativeModel, "train_48_discriminative.toml"),
    "hybrid": (HybridModel.for_resume, "train_48_hybrid.toml"),
    "fast8": (Fast8Model, "train_8_fast.toml"),
}


class WholeFileEnhancer:
    """Load a PyTorch model for inference on complete mono recordings."""

    def __init__(
        self,
        model: str,
        *,
        checkpoint: str | Path,
        config: str | Path | None = None,
        device: str = "auto",
    ):
        if model not in MODELS:
            raise ValueError(f"Unknown model: {model}")
        self.kind = model
        if device == "auto":
            device = (
                "cuda"
                if torch.cuda.is_available()
                else "mps" if torch.backends.mps.is_available() else "cpu"
            )
        self.device = torch.device(device)
        build_model, default_config = MODELS[model]
        self.config_path = (
            Path(config or ROOT / "models" / model / default_config).expanduser().resolve()
        )
        self.checkpoint_path = Path(checkpoint).expanduser().resolve()
        settings = toml.load(str(self.config_path))
        args = settings["model"]["args"]
        acoustics = settings["acoustics"]
        self.sample_rate = acoustics["sr"]
        self.hop_length = acoustics["hop_length"]
        self.simple_mask = settings["model"]["simple_mask"]
        torch.set_float32_matmul_precision("highest")
        torch.backends.cudnn.enabled = settings["meta"]["cudnn_enable"]
        torch.backends.cudnn.allow_tf32 = False
        self.model = build_model(**args)
        if model == "hybrid":
            self.hop_length = self.model.stage1_hop_length
        else:
            self.grid = dict(
                n_fft=acoustics["n_fft"],
                hop_length=self.hop_length,
                win_length=acoustics["win_length"],
                window=torch.hann_window(acoustics["win_length"], device=self.device),
            )
        weights = torch.load(self.checkpoint_path, map_location="cpu", weights_only=True)
        self.model.load_state_dict(weights, strict=True)
        self.model.to(self.device).eval()

    @torch.inference_mode()
    def enhance(
        self, samples: np.ndarray, *, return_stage1: bool = False
    ) -> tuple[np.ndarray, np.ndarray | None]:
        samples = np.asarray(samples, dtype=np.float32)
        if samples.ndim != 1 or not samples.size or not np.isfinite(samples).all():
            raise ValueError("Expected a nonempty mono waveform with finite samples.")
        original_length = len(samples)
        # Fast8 uses the original recording boundaries for its centered STFT.
        padding = -original_length % self.hop_length
        if padding and self.kind != "fast8":
            samples = np.pad(samples, (0, padding))
        noisy = torch.from_numpy(np.ascontiguousarray(samples)).unsqueeze(0).to(self.device)

        stage1 = None
        if self.kind == "hybrid":
            outputs = self.model(noisy, stage1_amp_enabled=False)
            enhanced = outputs["enhanced_waveform"]
            if return_stage1:
                stage1 = self.model.stage1_istft(
                    outputs["stage1_native_spec"], length=noisy.shape[-1]
                )
        else:
            pad_mode = "reflect" if noisy.shape[-1] > self.grid["n_fft"] // 2 else "constant"
            spectrum = torch.stft(noisy, **self.grid, return_complex=True, pad_mode=pad_mode)
            compressed = self.model(spectrum.abs().unsqueeze(1)).permute(0, 2, 3, 1)
            mask = decompress_cIRM(compressed, K=10, C=0.1)
            if self.simple_mask:
                predicted = torch.complex(
                    spectrum.real * mask[..., 0], spectrum.imag * mask[..., 0]
                )
            else:
                if self.kind == "discriminative":
                    magnitude = torch.linalg.vector_norm(mask, dim=-1, keepdim=True)
                    mask = mask / magnitude.clamp_min(1.0)
                predicted = torch.complex(
                    *complex_mul(spectrum.real, spectrum.imag, mask[..., 0], mask[..., 1])
                )
            enhanced = torch.istft(predicted, **self.grid, length=noisy.shape[-1])

        def waveform(value):
            result = value[0, :original_length].float().cpu().contiguous().numpy()
            if len(result) != original_length or not np.isfinite(result).all():
                raise FloatingPointError("Invalid enhanced waveform length or non-finite samples.")
            return result

        return waveform(enhanced), waveform(stage1) if stage1 is not None else None


def _audio_files(folder, exclude=()):
    if not folder.is_dir():
        raise NotADirectoryError(folder)
    files = sorted(
        path
        for path in folder.rglob("*")
        if path.suffix.lower() in AUDIO_EXTENSIONS
        and path.is_file()
        and not any(path.resolve().is_relative_to(root) for root in exclude)
    )
    if not files:
        raise ValueError(f"No supported audio files in {folder}")
    return files


def _read_audio(path: Path, sample_rate: int) -> np.ndarray:
    samples, _ = librosa.load(path, sr=sample_rate, mono=True, dtype=np.float32, res_type="soxr_hq")
    return samples


def _write_output(target, write):
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, suffix=target.suffix, delete=False) as handle:
        temp = Path(handle.name)
    try:
        write(temp)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)


def _write_wav(root, relative, samples, sample_rate):
    target = root / relative
    if not target.parent.resolve().is_relative_to(root):
        raise ValueError(f"Output directory points outside {root}: {target.parent}")
    _write_output(target, lambda temp: sf.write(temp, samples, sample_rate, subtype="FLOAT"))


def enhance_folder(
    model: str,
    input_dir: str | Path,
    output_dir: str | Path,
    *,
    checkpoint: str | Path,
    config: str | Path | None = None,
    device: str = "auto",
    stage1_output_dir: str | Path | None = None,
) -> dict:
    """Enhance each recording once and preserve its relative path with a WAV suffix."""
    source = Path(input_dir).expanduser().resolve()
    output = Path(output_dir).expanduser().resolve()
    destinations = [output]
    if stage1_output_dir is not None:
        if model != "hybrid":
            raise ValueError("A separate stage 1 output applies only to the hybrid model.")
        stage1_output = Path(stage1_output_dir).expanduser().resolve()
        if output.is_relative_to(stage1_output) or stage1_output.is_relative_to(output):
            raise ValueError("Enhanced and stage 1 output directories must be separate.")
        destinations.append(stage1_output)
    if any(source.is_relative_to(dest) for dest in destinations):
        raise ValueError("An output directory would overlap the input recordings.")
    files = _audio_files(source, exclude=destinations)
    relative = [path.relative_to(source).with_suffix(".wav") for path in files]
    if len({path.as_posix().casefold() for path in relative}) != len(relative):
        raise ValueError(
            "Input filenames collide after conversion to WAV. Give each recording a unique relative stem."
        )

    engine = WholeFileEnhancer(model, config=config, checkpoint=checkpoint, device=device)
    for path, target in tqdm(zip(files, relative), total=len(files), desc=f"{model} inference"):
        enhanced, stage1 = engine.enhance(
            _read_audio(path, engine.sample_rate), return_stage1=stage1_output_dir is not None
        )
        _write_wav(output, target, enhanced, engine.sample_rate)
        if stage1 is not None:
            _write_wav(stage1_output, target, stage1, engine.sample_rate)
    manifest = {
        "model": model,
        "checkpoint": str(engine.checkpoint_path),
        "config": str(engine.config_path),
        "device": str(engine.device),
        "sample_rate": engine.sample_rate,
        "hop_length": engine.hop_length,
        "protocol": "whole_file",
        "num_files": len(files),
        "files": [p.as_posix() for p in relative],
    }
    _write_output(
        output / "inference_manifest.json",
        lambda temp: temp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8"),
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", choices=MODELS)
    parser.add_argument(
        "--input-dir", required=True, type=Path, help="Recordings to enhance, searched recursively."
    )
    parser.add_argument(
        "--output-dir", required=True, type=Path, help="Directory for enhanced FLOAT WAV files."
    )
    parser.add_argument(
        "--checkpoint", type=Path, required=True, help="Path to the PyTorch model weights (.pth)."
    )
    parser.add_argument(
        "-C", "--config", type=Path, help="Training TOML. Defaults to the selected model's config."
    )
    parser.add_argument("--device", default="auto", help="auto, cpu, mps or cuda[:index].")
    parser.add_argument(
        "--stage1-output-dir", type=Path, help="Also save the hybrid's first-stage audio."
    )
    args = parser.parse_args()
    manifest = enhance_folder(
        args.model,
        args.input_dir,
        args.output_dir,
        config=args.config,
        checkpoint=args.checkpoint,
        device=args.device,
        stage1_output_dir=args.stage1_output_dir,
    )
    print(f"Enhanced {manifest['num_files']} recording(s) in {args.output_dir}")


if __name__ == "__main__":
    main()
