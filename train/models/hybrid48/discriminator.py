"""Multi-resolution PatchGAN on the real and imaginary STFT channels."""

from collections.abc import Sequence

import torch
import torch.nn as nn
from torch.nn.utils import spectral_norm, weight_norm


class SpectralSubDiscriminator(nn.Module):
    """Score one spectrogram and return its five feature maps for feature matching."""

    def __init__(
        self,
        in_channels: int = 2,
        base_channels: int = 16,
        use_spectral_norm: bool = False,
    ):
        super().__init__()
        norm = spectral_norm if use_spectral_norm else weight_norm
        self.layers = nn.ModuleList(
            [
                norm(nn.Conv2d(in_channels, base_channels, (3, 9), padding=(1, 4))),
                norm(
                    nn.Conv2d(
                        base_channels, 2 * base_channels, (3, 9), stride=(1, 2), padding=(1, 4)
                    )
                ),
                norm(
                    nn.Conv2d(
                        2 * base_channels, 4 * base_channels, (3, 9), stride=2, padding=(1, 4)
                    )
                ),
                norm(
                    nn.Conv2d(
                        4 * base_channels, 8 * base_channels, (3, 9), stride=2, padding=(1, 4)
                    )
                ),
                norm(nn.Conv2d(8 * base_channels, 8 * base_channels, 3, padding=1)),
            ]
        )
        self.final = norm(nn.Conv2d(8 * base_channels, 1, 3, padding=1))
        self.activation = nn.LeakyReLU(0.1, inplace=True)

    def forward(self, features: torch.Tensor):
        feature_maps = []
        for layer in self.layers:
            features = self.activation(layer(features))
            feature_maps.append(features)
        return self.final(features), feature_maps


class SpectralDiscriminator(nn.Module):
    """Apply one discriminator per FFT resolution to a batch of mono waveforms."""

    def __init__(
        self,
        n_ffts: Sequence[int] = (256, 512, 1024),
        hop_lengths: Sequence[int] | None = None,
        win_lengths: Sequence[int] | None = None,
        base_channels: int = 16,
        center: bool = True,
        eps: float = 1e-5,
    ):
        super().__init__()
        self.n_ffts = tuple(map(int, n_ffts))
        if hop_lengths is None:
            hop_lengths = [n_fft // 4 for n_fft in self.n_ffts]
        self.hop_lengths = tuple(map(int, hop_lengths))
        self.win_lengths = self.n_ffts if win_lengths is None else tuple(map(int, win_lengths))
        self.center = bool(center)
        self.eps = float(eps)
        if not self.center:
            raise ValueError("The spectral discriminator requires center=True")
        if not self.n_ffts:
            raise ValueError("At least one FFT resolution is required")

        self.discriminators = nn.ModuleList()
        resolutions = zip(self.n_ffts, self.hop_lengths, self.win_lengths, strict=True)
        for index, (n_fft, hop_length, win_length) in enumerate(resolutions):
            if hop_length <= 0 or not 0 < win_length <= n_fft:
                raise ValueError(
                    "Each resolution requires hop_length > 0 and 0 < win_length <= n_fft"
                )
            self.register_buffer(f"window_{index}", torch.hann_window(win_length), persistent=False)
            self.discriminators.append(
                SpectralSubDiscriminator(base_channels=base_channels, use_spectral_norm=index == 0)
            )

    def _spectrogram(self, waveform: torch.Tensor, index: int) -> torch.Tensor:
        n_fft = self.n_ffts[index]
        spectrum = torch.stft(
            waveform,
            n_fft=n_fft,
            hop_length=self.hop_lengths[index],
            win_length=self.win_lengths[index],
            window=getattr(self, f"window_{index}").to(waveform),
            center=self.center,
            pad_mode="reflect" if waveform.shape[-1] > n_fft // 2 else "constant",
            return_complex=True,
        )
        channels = []
        for component in (spectrum.real, spectrum.imag):
            mean = component.mean(dim=(-2, -1), keepdim=True)
            std = component.std(dim=(-2, -1), keepdim=True).clamp_min(self.eps)
            channels.append((component - mean) / std)
        return torch.stack(channels, dim=1)

    def forward(self, waveform: torch.Tensor):
        if waveform.ndim == 3:
            waveform = waveform.squeeze(1)
        if waveform.ndim != 2:
            raise ValueError(
                f"Expected mono audio [B, T] or [B, 1, T], got {tuple(waveform.shape)}"
            )

        logits = []
        feature_maps = []
        for index, discriminator in enumerate(self.discriminators):
            logit, features = discriminator(self._spectrogram(waveform, index))
            logits.append(logit)
            feature_maps.append(features)
        return logits, feature_maps


__all__ = ["SpectralDiscriminator", "SpectralSubDiscriminator"]
