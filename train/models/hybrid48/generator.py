"""Mel residual generator with three frequency blocks and two causal GRUs."""

import torch
import torch.nn as nn
import torchaudio.functional as audio_functional


def _mel_matrices(
    num_freqs: int,
    num_mels: int,
    sample_rate: int,
    mel_scale: str,
):
    """Build the FFT-to-mel analysis matrix and initial mel-to-FFT weights."""
    analysis = audio_functional.melscale_fbanks(
        n_freqs=num_freqs,
        f_min=0.0,
        f_max=float(sample_rate) / 2.0,
        n_mels=num_mels,
        sample_rate=sample_rate,
        norm=None,
        mel_scale=mel_scale,
    )
    # Bins outside the triangles (including DC) map to the nearest mel band.
    nearest_mel = torch.linspace(0, num_mels - 1, num_freqs).round().long()
    fallback = torch.nn.functional.one_hot(nearest_mel, num_mels).to(analysis)
    analysis = torch.where(analysis.sum(dim=1, keepdim=True) <= 1e-8, fallback, analysis)
    analysis = analysis / analysis.sum(dim=0, keepdim=True).clamp_min(1e-8)
    row_sum = analysis.sum(dim=1, keepdim=True)
    decode = torch.where(row_sum <= 1e-8, fallback, analysis / row_sum.clamp_min(1e-8))
    return analysis, decode


class NarrowBandGRUBlock(nn.Module):
    """Shared causal GRU with independent memory per mel band."""

    def __init__(
        self,
        feature_channels: int,
        temporal_hidden_size: int,
        dropout: float,
    ):
        super().__init__()
        self.norm = nn.LayerNorm(feature_channels)
        self.gru = nn.GRU(
            input_size=feature_channels,
            hidden_size=temporal_hidden_size,
            batch_first=True,
        )
        self.proj = nn.Linear(temporal_hidden_size, feature_channels)
        self.dropout = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        batch, mel_bands, frames, channels = x.shape
        sequence = self.norm(x).reshape(batch * mel_bands, frames, channels)
        sequence, _ = self.gru(sequence)
        return x + self.dropout(self.proj(sequence)).reshape_as(x)


class CrossBandFrequencyBlock(nn.Module):
    """Depthwise frequency convolution followed by a per-band MLP."""

    def __init__(
        self,
        feature_channels: int,
        frequency_inner_channels: int,
        frequency_kernel_size: int,
        dropout: float,
    ):
        super().__init__()
        self.norm = nn.LayerNorm(feature_channels)
        self.depthwise = nn.Conv1d(
            in_channels=feature_channels,
            out_channels=feature_channels,
            kernel_size=frequency_kernel_size,
            padding=frequency_kernel_size // 2,
            groups=feature_channels,
        )
        self.pointwise = nn.Sequential(
            nn.Linear(feature_channels, frequency_inner_channels),
            nn.SiLU(),
            nn.Dropout(dropout),
            nn.Linear(frequency_inner_channels, feature_channels),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        batch, mel_bands, frames, channels = x.shape
        residual = x
        x = self.norm(x)
        x = x.permute(0, 2, 3, 1).reshape(batch * frames, channels, mel_bands)
        x = self.depthwise(x)
        x = x.reshape(batch, frames, channels, mel_bands).permute(0, 3, 1, 2)
        return residual + self.pointwise(x)


class ResidualTFGenerator(nn.Module):
    """Map [B, F, T, 6] FFT features to a complex spectral residual [B, F, T]."""

    def __init__(
        self,
        *,
        num_freqs: int,
        num_mels: int,
        sample_rate: int,
        feature_channels: int,
        temporal_hidden_size: int,
        frequency_inner_channels: int,
        frequency_kernel_size: int,
        dropout: float,
        mel_scale: str = "htk",
        num_blocks: int = 2,  # Older training configs pass this for the fixed two-GRU network.
    ):
        super().__init__()
        mel_analysis, mel_decode = _mel_matrices(
            num_freqs, num_mels, sample_rate, mel_scale.lower()
        )
        self.register_buffer("mel_analysis", mel_analysis)
        self.input_projection = nn.Linear(6, feature_channels)
        self.blocks = nn.Sequential(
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
        )
        self.output_norm = nn.LayerNorm(feature_channels)
        self.output_projection = nn.Linear(feature_channels, 2)
        self.mel_to_linear = nn.Linear(num_mels, num_freqs, bias=False)
        with torch.no_grad():
            self.mel_to_linear.weight.copy_(mel_decode)
        nn.init.normal_(self.output_projection.weight, mean=0.0, std=1e-3)
        nn.init.zeros_(self.output_projection.bias)

    def forward(self, features: torch.Tensor) -> torch.Tensor:
        x = features.to(dtype=self.input_projection.weight.dtype)
        mel = torch.matmul(x.permute(0, 2, 3, 1), self.mel_analysis)
        x = self.input_projection(mel.permute(0, 3, 1, 2))
        x = self.blocks(x)
        delta_mel = self.output_projection(self.output_norm(x))
        delta = self.mel_to_linear(delta_mel.permute(0, 2, 3, 1))
        delta = delta.permute(0, 3, 1, 2).to(dtype=features.dtype)
        return torch.complex(delta[..., 0], delta[..., 1])
