"""Loss functions for training speech enhancement models."""

import torch
import torch.nn as nn
import torch.nn.functional as F

l1_loss = torch.nn.L1Loss
mse_loss = torch.nn.MSELoss


def si_snr_loss():
    def si_snr(x, s, eps=1e-8):
        """Compute the negative mean scale-invariant signal-to-noise ratio."""

        def l2norm(mat, keep_dim=False):
            return torch.norm(mat, dim=-1, keepdim=keep_dim)

        if x.shape != s.shape:
            raise RuntimeError(f"Dimension mismatch when calculate si_snr, {x.shape} vs {s.shape}")

        x_zm = x - torch.mean(x, dim=-1, keepdim=True)
        s_zm = s - torch.mean(s, dim=-1, keepdim=True)

        t = (
            torch.sum(x_zm * s_zm, dim=-1, keepdim=True)
            * s_zm
            / (l2norm(s_zm, keep_dim=True) ** 2 + eps)
        )

        return -torch.mean(20 * torch.log10(eps + l2norm(t) / (l2norm(x_zm - t) + eps)))

    return si_snr


class STFT(nn.Module):
    def __init__(self, fft_size, hop_size, win_length):
        super().__init__()
        self.fft_size = fft_size
        self.hop_size = hop_size
        self.win_length = win_length
        window = torch.hann_window(win_length)
        self.register_buffer("window", window)

    def transform(self, x):
        x_stft = torch.stft(
            x,
            n_fft=self.fft_size,
            hop_length=self.hop_size,
            win_length=self.win_length,
            window=self.window,
            center=True,
            pad_mode="reflect",
            normalized=False,
            return_complex=False,
        )
        real = x_stft[..., 0]
        imag = x_stft[..., 1]
        mag = torch.sqrt(real**2 + imag**2 + 1e-9)
        return mag, real, imag


class MultiResSTFTLoss(nn.Module):
    def __init__(
        self,
        fft_sizes=[512, 1024, 2048],
        hop_sizes=[128, 256, 512],
        win_lengths=[512, 1024, 2048],
        eps=1e-8,
    ):
        super().__init__()
        self.stfts = nn.ModuleList(
            [STFT(f, h, w) for f, h, w in zip(fft_sizes, hop_sizes, win_lengths)]
        )
        self.eps = eps

    def forward(self, y, y_hat):
        y = y.float()
        y_hat = y_hat.float()

        total_sc = 0.0
        total_mag = 0.0

        for stft in self.stfts:
            y_mag, _, _ = stft.transform(y)
            y_hat_mag, _, _ = stft.transform(y_hat)

            sc_loss = torch.norm(y_mag - y_hat_mag, p="fro") / (
                torch.norm(y_mag, p="fro") + self.eps
            )

            mag_loss = F.l1_loss(y_mag, y_hat_mag)

            total_sc += sc_loss
            total_mag += mag_loss

        total_sc /= len(self.stfts)
        total_mag /= len(self.stfts)

        return total_sc + total_mag
