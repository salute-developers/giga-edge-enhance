"""Compose the streaming discriminative model and residual generator."""

import torch
import torch.nn as nn

from .discriminative import DiscriminativeModel, _load_offline_stage1, _stage1_initial_state
from .generator import OneStepGenerative


class OneStep(nn.Module):
    def __init__(self, discriminative: nn.Module, generative: nn.Module):
        super().__init__()

        if (
            discriminative.num_freqs != generative.num_freqs
            or discriminative.num_mels != generative.num_mels
        ):
            raise ValueError("Both streaming stages must use the same FFT and mel dimensions")
        if not isinstance(discriminative.fb_model.activate_function, nn.Tanh):
            raise ValueError("Hybrid discriminative model must use Tanh output activation")

        self.num_freqs = discriminative.num_freqs
        self.num_mels = discriminative.num_mels
        self.discriminative = discriminative
        self.generative = generative

    @property
    def stage1(self):
        return self.discriminative

    @property
    def stage2(self):
        return self.generative

    @staticmethod
    def _magnitude_from_ri(noisy_real: torch.Tensor, noisy_imag: torch.Tensor) -> torch.Tensor:
        abs_real = torch.abs(noisy_real)
        abs_imag = torch.abs(noisy_imag)
        scale = torch.maximum(abs_real, abs_imag)
        safe_scale = torch.where(scale > 0.0, scale, torch.ones_like(scale))
        normalized_real = noisy_real / safe_scale
        normalized_imag = noisy_imag / safe_scale
        return scale * torch.sqrt(
            normalized_real * normalized_real + normalized_imag * normalized_imag
        )

    @staticmethod
    def _decompress_cirm(compressed_mask: torch.Tensor) -> torch.Tensor:
        compressed_mask = torch.clamp(compressed_mask, -9.9, 9.9)
        return 10.0 * torch.log((10.0 + compressed_mask) / (10.0 - compressed_mask) + 1.0e-8)

    @staticmethod
    def _apply_complex_mask(
        noisy_real: torch.Tensor, noisy_imag: torch.Tensor, mask: torch.Tensor
    ) -> torch.Tensor:
        mask_real = mask[..., 0]
        mask_imag = mask[..., 1]
        discriminative_real = mask_real * noisy_real - mask_imag * noisy_imag
        discriminative_imag = mask_imag * noisy_real + mask_real * noisy_imag
        return torch.stack((discriminative_real, discriminative_imag), dim=-1)

    @staticmethod
    def _generator_features(noisy_ri: torch.Tensor, stage1_ri: torch.Tensor) -> torch.Tensor:
        noisy_mag = torch.linalg.vector_norm(noisy_ri, dim=-1, keepdim=True)
        stage1_mag = torch.linalg.vector_norm(stage1_ri, dim=-1, keepdim=True)
        return torch.cat((noisy_ri, stage1_ri, noisy_mag, stage1_mag), dim=-1)

    def forward(
        self,
        noisy_ri_in: torch.Tensor,
        prev_fb_hidden_in: torch.Tensor,
        prev_fb_snr_noise_psd_in: torch.Tensor,
        prev_fb_snr_prev_gamma_in: torch.Tensor,
        prev_sb_snr_noise_psd_in: torch.Tensor,
        prev_sb_snr_prev_gamma_in: torch.Tensor,
        prev_b1_buf_in: torch.Tensor,
        prev_b3_buf_in: torch.Tensor,
        prev_stage2_hidden_in: torch.Tensor,
    ):
        noisy_real = noisy_ri_in[..., 0]
        noisy_imag = noisy_ri_in[..., 1]
        noisy_magnitude = self._magnitude_from_ri(noisy_real, noisy_imag).unsqueeze(1)

        (
            cur_fb_hidden_out,
            cur_fb_snr_noise_psd_out,
            cur_fb_snr_prev_gamma_out,
            cur_sb_snr_noise_psd_out,
            cur_sb_snr_prev_gamma_out,
            cur_b1_buf_out,
            cur_b3_buf_out,
            compressed_mask_out,
        ) = self.discriminative(
            noisy_magnitude,
            prev_fb_hidden_in,
            prev_fb_snr_noise_psd_in,
            prev_fb_snr_prev_gamma_in,
            prev_sb_snr_noise_psd_in,
            prev_sb_snr_prev_gamma_in,
            prev_b1_buf_in,
            prev_b3_buf_in,
        )
        mask = self._decompress_cirm(compressed_mask_out)
        discriminative_ri = self._apply_complex_mask(noisy_real, noisy_imag, mask)

        features = self._generator_features(noisy_ri_in, discriminative_ri)
        cur_stage2_hidden_out, delta_ri = self.generative(features, prev_stage2_hidden_in)
        predicted_ri_out = discriminative_ri + delta_ri

        return (
            cur_fb_hidden_out,
            cur_fb_snr_noise_psd_out,
            cur_fb_snr_prev_gamma_out,
            cur_sb_snr_noise_psd_out,
            cur_sb_snr_prev_gamma_out,
            cur_b1_buf_out,
            cur_b3_buf_out,
            cur_stage2_hidden_out,
            predicted_ri_out,
        )

    @torch.no_grad()
    def init_stream_state(self, batch_size: int, device: torch.device | None = None):
        return (
            *_stage1_initial_state(self.discriminative, batch_size, device),
            self.generative.init_stream_state(batch_size, device),
        )

    def fuse_special(self):
        """Fuse child operations before moving the graph off CPU/FP32."""

        reference = self.discriminative.fb_model.gru_0.weight_ih_l0
        if reference.device.type != "cpu" or reference.dtype != torch.float32:
            raise RuntimeError("Stage-1 fusion must run on a CPU/FP32 graph before .to(...)")

        self.discriminative.fuse_special()
        return self


class HybridModel(nn.Module):
    """Build the two-stage streaming graph for a composite training checkpoint."""

    def __init__(self, *, stage1, generator, simple_mask=False):
        super().__init__()
        if simple_mask:
            raise ValueError("The streaming hybrid requires simple_mask=False")
        self.one_step = OneStep(
            DiscriminativeModel(**stage1).one_step, OneStepGenerative(**generator)
        )

    def load_composite_state_dict(self, state):
        stage1 = {}
        stage2 = {}
        for name, value in state.items():
            prefix, _, parameter = name.partition(".")
            if prefix == "stage1":
                stage1[parameter] = value
            elif prefix == "stage2":
                stage2[parameter] = value
            else:
                raise ValueError(f"Unexpected composite checkpoint key: {name}")
        _load_offline_stage1(self.one_step.discriminative, stage1)
        self.one_step.generative.load_state_dict(stage2, strict=True)

    def init_stream_state(self, batch_size, device=None):
        return self.one_step.init_stream_state(batch_size, device)
