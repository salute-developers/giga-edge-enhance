"""Two-stage enhancement with a frozen discriminative model and a residual spectral generator."""

from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path

import torch
import torch.nn as nn
from torch.cuda.amp import autocast

from core.acoustics.mask import decompress_cIRM
from core.utils import load_training_checkpoint as load_checkpoint
from models.discriminative.model import Model as DiscriminativeModel

from .generator import ResidualTFGenerator

_RECIPE_DIR = Path(__file__).resolve().parent
_PROJECT_DIR = _RECIPE_DIR.parents[1]


class Model(nn.Module):
    """Add the predicted spectral residual to the frozen first-stage estimate before waveform synthesis."""

    spectral_frontend = "direct_hann_v1"

    @classmethod
    def for_resume(cls, **args):
        args.update(stage1_checkpoint=None, generator_checkpoint="", initialize_from_composite=True)
        return cls(**args)

    def __init__(
        self,
        stage1: Mapping,
        generator: Mapping,
        stage1_checkpoint: str | None = None,
        stage1_use_ema: bool = True,
        stage1_strict: bool = True,
        generator_checkpoint: str = "",
        generator_use_ema: bool = False,
        generator_strict: bool = True,
        simple_mask: bool = False,
        stage1_n_fft: int = 1536,
        stage1_hop_length: int = 768,
        stage1_win_length: int = 1536,
        initialize_from_composite: bool = False,
    ):
        super().__init__()
        initialize_from_composite = bool(initialize_from_composite)
        if stage1_checkpoint and initialize_from_composite:
            raise ValueError(
                "stage1_checkpoint and initialize_from_composite=true are " "mutually exclusive"
            )
        if not stage1_checkpoint and not initialize_from_composite:
            raise ValueError(
                "model.args.stage1_checkpoint is required for training. "
                "For strict loading of a complete Stage1+Stage2 state_dict, "
                "explicitly set initialize_from_composite=true."
            )

        self.simple_mask = bool(simple_mask)
        self._composite_weights_loaded = not initialize_from_composite
        # The frozen first stage uses the native FP16 GRU backend from its training run.
        self.stage1_amp_dtype = torch.float16
        self.stage1_n_fft = int(stage1_n_fft)
        self.stage1_hop_length = int(stage1_hop_length)
        self.stage1_win_length = int(stage1_win_length)

        self.stage1 = DiscriminativeModel(**dict(stage1))
        if stage1_checkpoint:
            self.stage1_checkpoint_path = self._load_stage1_checkpoint(
                stage1_checkpoint,
                use_ema=bool(stage1_use_ema),
                strict=bool(stage1_strict),
            )
        else:
            self.stage1_checkpoint_path = None
        self.stage1.requires_grad_(False)
        self.stage1.eval()

        self.stage2 = ResidualTFGenerator(**dict(generator))
        if generator_checkpoint and generator_checkpoint.lower() not in {
            "none",
            "null",
            "false",
        }:
            self._load_generator_checkpoint(
                generator_checkpoint,
                use_ema=bool(generator_use_ema),
                strict=bool(generator_strict),
            )

        self.register_buffer(
            "stage1_window",
            torch.hann_window(self.stage1_win_length, periodic=True),
            persistent=False,
        )

    def load_state_dict(self, state_dict, strict: bool = True, assign: bool = False):
        """Mark a deferred composite initialization ready after a strict load."""
        if assign:
            incompatible = super().load_state_dict(state_dict, strict=strict, assign=True)
        else:
            incompatible = super().load_state_dict(state_dict, strict=strict)

        if strict:
            self._composite_weights_loaded = True
        return incompatible

    @staticmethod
    def _resolve_path(value: str) -> Path:
        raw = Path(value).expanduser()
        candidates = (
            [raw]
            if raw.is_absolute()
            else [
                Path.cwd() / raw,
                _RECIPE_DIR / raw,
                _PROJECT_DIR / raw,
            ]
        )
        for candidate in candidates:
            candidate = candidate.resolve()
            if candidate.is_file():
                return candidate
        raise FileNotFoundError(
            f"Checkpoint {value!r} was not found. Tried: "
            + ", ".join(str(candidate.resolve()) for candidate in candidates)
        )

    @staticmethod
    def _state_dict_from_checkpoint(checkpoint) -> Mapping:
        if not isinstance(checkpoint, Mapping):
            raise TypeError(f"Unsupported checkpoint object: {type(checkpoint)}")
        for key in ("model", "state_dict"):
            state = checkpoint.get(key)
            if isinstance(state, Mapping):
                return state
        if all(isinstance(key, str) for key in checkpoint):
            return checkpoint
        raise KeyError("Checkpoint does not contain model/state_dict weights")

    @staticmethod
    def _strip_stage_prefixes(key: str, prefixes: tuple) -> str:
        while key.startswith(prefixes):
            key = key.split(".", 1)[1]
        return key

    @classmethod
    def _stage1_tensors(cls, state):
        prefixes = ("module.", "model.", "stage1.", "discriminative.")
        return {
            cls._strip_stage_prefixes(key, prefixes): value
            for key, value in state.items()
            if isinstance(value, torch.Tensor)
        }

    def _load_stage1_checkpoint(
        self,
        checkpoint_value: str,
        *,
        use_ema: bool,
        strict: bool,
    ) -> str:
        checkpoint_path = self._resolve_path(checkpoint_value)
        checkpoint = load_checkpoint(checkpoint_path)
        state = self._stage1_tensors(self._state_dict_from_checkpoint(checkpoint))

        expected = self.stage1.state_dict()
        compatible = {
            key: value
            for key, value in state.items()
            if key in expected and expected[key].shape == value.shape
        }
        missing, unexpected = self.stage1.load_state_dict(compatible, strict=False)
        if strict and (missing or unexpected or len(state) != len(compatible)):
            skipped = sorted(state.keys() - compatible.keys())
            raise RuntimeError(
                "Stage-1 checkpoint is incompatible: "
                f"missing={list(missing)}, unexpected={list(unexpected)}, "
                f"skipped={skipped[:10]}"
            )

        named_parameters = dict(self.stage1.named_parameters())
        ema_applied = 0
        if use_ema:
            ema_state = checkpoint.get("ema")
            if not isinstance(ema_state, Mapping):
                raise RuntimeError(
                    "stage1_use_ema=true, but the Stage-1 checkpoint has no EMA state"
                )
            normalized_ema = self._stage1_tensors(ema_state)
            missing_ema_parameters = []
            with torch.no_grad():
                for name, parameter in named_parameters.items():
                    value = normalized_ema.get(name)
                    if value is None or value.shape != parameter.shape:
                        missing_ema_parameters.append(name)
                        continue
                    parameter.copy_(value)
                    ema_applied += 1
            if strict and missing_ema_parameters:
                raise RuntimeError(
                    "EMA does not cover every Stage-1 parameter: "
                    + ", ".join(missing_ema_parameters[:10])
                )

        if not (named_parameters.keys() & compatible.keys()) and not ema_applied:
            raise RuntimeError(f"No Stage-1 parameters loaded from {checkpoint_path}")

        print(
            f"Loaded frozen discriminative model from {checkpoint_path} "
            f"({len(compatible)} tensors, EMA parameters applied: {ema_applied})"
        )
        return str(checkpoint_path)

    @classmethod
    def _strip_generator_prefixes(cls, key: str) -> str:
        return cls._strip_stage_prefixes(key, ("module.", "model.", "stage2.", "generative."))

    def _load_generator_checkpoint(
        self,
        checkpoint_value: str,
        *,
        use_ema: bool,
        strict: bool,
    ) -> None:
        checkpoint_path = self._resolve_path(checkpoint_value)
        checkpoint = load_checkpoint(checkpoint_path)
        state = self._state_dict_from_checkpoint(checkpoint)
        expected = self.stage2.state_dict()
        compatible = {}
        for key, value in state.items():
            normalized = self._strip_generator_prefixes(key)
            if normalized in expected and expected[normalized].shape == value.shape:
                compatible[normalized] = value

        ema_applied = 0
        if use_ema:
            ema_state = checkpoint.get("ema")
            if not isinstance(ema_state, Mapping):
                raise RuntimeError(
                    "generator_use_ema=true, but the generator checkpoint has no EMA state"
                )
            # Static buffers come from ordinary weights unless supplied by the EMA checkpoint.
            overrides = {}
            for key, value in ema_state.items():
                name = self._strip_generator_prefixes(key)
                if (
                    name in expected
                    and isinstance(value, torch.Tensor)
                    and value.shape == expected[name].shape
                ):
                    overrides.setdefault(name, value)
            if strict:
                missing_ema = [
                    name for name, _ in self.stage2.named_parameters() if name not in overrides
                ]
                if missing_ema:
                    raise RuntimeError(
                        "EMA does not cover every generator parameter: "
                        + ", ".join(missing_ema[:10])
                    )
            compatible.update(overrides)
            ema_applied = len(overrides)

        if not compatible or (strict and len(compatible) != len(expected)):
            missing_expected = sorted(expected.keys() - compatible.keys())
            raise RuntimeError(
                f"Generator checkpoint {checkpoint_path} is incompatible: "
                f"loaded={len(compatible)}, missing={missing_expected[:10]}"
            )
        missing, unexpected = self.stage2.load_state_dict(compatible, strict=False)
        print(
            f"Loaded generator from {checkpoint_path} ({len(compatible)} tensors, "
            f"EMA tensors applied={ema_applied}, missing={len(missing)}, "
            f"unexpected={len(unexpected)})"
        )

    def train(self, mode: bool = True):
        super().train(mode)
        self.stage1.eval()
        return self

    def stage1_stft(self, waveform: torch.Tensor) -> torch.Tensor:
        if waveform.ndim == 3:
            waveform = waveform.squeeze(1)
        pad_mode = "reflect" if waveform.shape[-1] > self.stage1_n_fft // 2 else "constant"
        return torch.stft(
            waveform,
            n_fft=self.stage1_n_fft,
            hop_length=self.stage1_hop_length,
            win_length=self.stage1_win_length,
            window=self.stage1_window.to(waveform.device, waveform.dtype),
            center=True,
            pad_mode=pad_mode,
            return_complex=True,
        )

    def stage1_istft(self, spectrum: torch.Tensor, length: int) -> torch.Tensor:
        return torch.istft(
            spectrum,
            n_fft=self.stage1_n_fft,
            hop_length=self.stage1_hop_length,
            win_length=self.stage1_win_length,
            window=self.stage1_window.to(spectrum.device, spectrum.real.dtype),
            center=True,
            length=int(length),
        )

    @torch.no_grad()
    def _stage1_forward(self, noisy: torch.Tensor, stage1_amp_enabled: bool = False):
        """Return the noisy spectrum, its magnitude and the frozen Stage-1 spectrum."""
        if not self._composite_weights_loaded:
            raise RuntimeError(
                "Model was created with initialize_from_composite=true but "
                "has not received a strict complete Stage1+Stage2 state_dict."
            )
        stage1_amp_context = (
            autocast(dtype=self.stage1_amp_dtype)
            if noisy.is_cuda and stage1_amp_enabled
            else nullcontext()
        )
        stage1_backend_context = (
            torch.backends.cudnn.flags(enabled=False) if noisy.is_cuda else nullcontext()
        )
        with stage1_backend_context, stage1_amp_context:
            noisy_spec = self.stage1_stft(noisy)
            noisy_mag = noisy_spec.abs()
            compressed_mask = self.stage1(noisy_mag.unsqueeze(1))
            mask = decompress_cIRM(compressed_mask.permute(0, 2, 3, 1), K=10, C=0.1)
            if self.simple_mask:
                stage1_spec = torch.complex(
                    mask[..., 0] * noisy_spec.real,
                    mask[..., 0] * noisy_spec.imag,
                )
            else:
                stage1_spec = torch.complex(
                    mask[..., 0] * noisy_spec.real - mask[..., 1] * noisy_spec.imag,
                    mask[..., 1] * noisy_spec.real + mask[..., 0] * noisy_spec.imag,
                )
        return noisy_spec, noisy_mag, stage1_spec

    def forward(
        self, noisy: torch.Tensor, stage1_amp_enabled: bool = True
    ) -> dict[str, torch.Tensor]:
        noisy_spec, noisy_mag, stage1_spec = self._stage1_forward(noisy, stage1_amp_enabled)
        features = torch.stack(
            (
                noisy_spec.real,
                noisy_spec.imag,
                stage1_spec.real,
                stage1_spec.imag,
                noisy_mag,
                stage1_spec.abs(),
            ),
            dim=-1,
        )
        delta_spec = self.stage2(features)
        predicted_spec = stage1_spec + delta_spec
        enhanced_waveform = self.stage1_istft(predicted_spec, length=noisy.shape[-1])

        return {
            "stage1_native_spec": stage1_spec,
            "delta_spec": delta_spec,
            "predicted_spec": predicted_spec,
            "enhanced_waveform": enhanced_waveform,
        }

    @torch.no_grad()
    def enhance(self, waveform: torch.Tensor, stage1_only: bool = False) -> torch.Tensor:
        input_dimensions = waveform.ndim
        if input_dimensions == 1:
            waveform = waveform.unsqueeze(0)
        was_training = self.training
        self.eval()
        try:
            if stage1_only:
                _, _, stage1_spec = self._stage1_forward(waveform, stage1_amp_enabled=True)
                enhanced = self.stage1_istft(stage1_spec, length=waveform.shape[-1])
            else:
                enhanced = self.forward(waveform)["enhanced_waveform"]
        finally:
            if was_training:
                self.train()
        if input_dimensions == 1:
            enhanced = enhanced.squeeze(0)
        elif input_dimensions == 3:
            enhanced = enhanced.unsqueeze(1)
        return enhanced


__all__ = ["Model"]
