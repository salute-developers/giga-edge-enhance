"""Streaming residual generator for six-channel spectral features."""

import torch
import torch.nn as nn

from models.hybrid48.generator import CrossBandFrequencyBlock, _mel_matrices
from models.hybrid48.generator import NarrowBandGRUBlock as TrainingGRUBlock


class NarrowBandGRUBlock(TrainingGRUBlock):
    def __init__(self, feature_channels: int, temporal_hidden_size: int, dropout: float):
        super().__init__(feature_channels, temporal_hidden_size, dropout)
        self.temporal_hidden_size = temporal_hidden_size

    def forward(
        self, x: torch.Tensor, prev_hidden: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor]:
        batch, mel_bands, frames, channels = x.shape
        residual = x
        x = self.norm(x).reshape(batch * mel_bands, frames, channels)
        hidden_in = prev_hidden.reshape(1, batch * mel_bands, self.temporal_hidden_size)
        x, hidden_out = self.gru(x, hidden_in)
        x = self.dropout(self.proj(x)).reshape(batch, mel_bands, frames, channels)
        hidden_out = hidden_out.reshape(batch, mel_bands, self.temporal_hidden_size)
        return residual + x, hidden_out


class OneStepGenerative(nn.Module):
    """Predict a spectral residual and update both per-band GRU states."""

    def __init__(
        self,
        *,
        num_freqs: int,
        num_mels: int,
        sample_rate: int,
        feature_channels: int,
        temporal_hidden_size: int,
        frequency_inner_channels: int,
        num_blocks: int,
        frequency_kernel_size: int,
        dropout: float,
        mel_scale: str = "htk",
    ):
        super().__init__()
        if frequency_kernel_size <= 0 or frequency_kernel_size % 2 == 0:
            raise ValueError("frequency_kernel_size must be positive and odd")
        if not 0 <= dropout < 1:
            raise ValueError("dropout must be in [0, 1)")
        self.num_freqs = num_freqs
        self.num_mels = num_mels
        self.temporal_hidden_size = temporal_hidden_size
        mel_analysis, mel_decode = _mel_matrices(
            num_freqs, num_mels, sample_rate, mel_scale.lower()
        )
        self.register_buffer("mel_analysis", mel_analysis)
        self.input_projection = nn.Linear(6, feature_channels)
        self.blocks = nn.ModuleList(
            [
                CrossBandFrequencyBlock(
                    feature_channels, frequency_inner_channels, frequency_kernel_size, dropout
                ),
                NarrowBandGRUBlock(feature_channels, temporal_hidden_size, dropout),
                CrossBandFrequencyBlock(
                    feature_channels, frequency_inner_channels, frequency_kernel_size, dropout
                ),
                NarrowBandGRUBlock(feature_channels, temporal_hidden_size, dropout),
                CrossBandFrequencyBlock(
                    feature_channels, frequency_inner_channels, frequency_kernel_size, dropout
                ),
            ]
        )
        self.output_norm = nn.LayerNorm(feature_channels)
        self.output_projection = nn.Linear(feature_channels, 2)
        self.mel_to_linear = nn.Linear(num_mels, num_freqs, bias=False)
        with torch.no_grad():
            self.mel_to_linear.weight.copy_(mel_decode)
        nn.init.normal_(self.output_projection.weight, mean=0.0, std=1e-3)
        nn.init.zeros_(self.output_projection.bias)

    def init_stream_state(
        self, batch_size: int, device: torch.device | None = None
    ) -> torch.Tensor:
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        return self.input_projection.weight.new_zeros(
            (2, batch_size, self.num_mels, self.temporal_hidden_size), device=device
        )

    def forward(
        self,
        features_in: torch.Tensor,
        prev_hidden_in: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        dtype = self.input_projection.weight.dtype
        features = features_in.to(dtype=dtype)
        hidden = prev_hidden_in.to(dtype=dtype)
        analysis = self.mel_analysis.to(dtype=features.dtype)
        mel = torch.matmul(features.permute(0, 2, 3, 1), analysis)
        x = self.input_projection(mel.permute(0, 3, 1, 2))

        x = self.blocks[0](x)
        x, first_hidden = self.blocks[1](x, hidden[0])
        x = self.blocks[2](x)
        x, second_hidden = self.blocks[3](x, hidden[1])
        x = self.blocks[4](x)

        delta_mel = self.output_projection(self.output_norm(x))
        delta = self.mel_to_linear(delta_mel.permute(0, 2, 3, 1))
        delta_ri_out = delta.permute(0, 3, 1, 2).to(dtype=features_in.dtype)
        cur_hidden_out = torch.stack((first_hidden, second_hidden), dim=0).to(dtype=dtype)
        return cur_hidden_out, delta_ri_out
