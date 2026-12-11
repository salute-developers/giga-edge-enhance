"""Reconstruction and adversarial losses for the hybrid model."""

from collections.abc import Sequence

import torch
import torch.nn.functional as F

_AURALOSS_MRSTFT_CACHE = {}


def _auraloss_mrstft(
    fft_sizes: tuple[int, ...],
    eps: float,
    device: torch.device,
) -> torch.nn.Module:
    """Reuse auraloss modules instead of rebuilding four STFT losses per batch."""
    key = (fft_sizes, float(eps), str(device))
    loss = _AURALOSS_MRSTFT_CACHE.get(key)
    if loss is None:
        import auraloss

        loss = auraloss.freq.MultiResolutionSTFTLoss(
            fft_sizes=list(fft_sizes),
            hop_sizes=[n_fft // 4 for n_fft in fft_sizes],
            win_lengths=list(fft_sizes),
            window="hann_window",
            w_sc=1.0,
            w_log_mag=1.0,
            w_lin_mag=0.0,
            w_phs=0.0,
            eps=float(eps),
        )
        _AURALOSS_MRSTFT_CACHE[key] = loss
    return loss


def _mono(waveform: torch.Tensor) -> torch.Tensor:
    if waveform.ndim == 3 and waveform.shape[1] == 1:
        return waveform.squeeze(1)
    if waveform.ndim != 2:
        raise ValueError(f"Expected [B, T] or [B, 1, T], got {tuple(waveform.shape)}")
    return waveform


def multi_resolution_stft_loss(
    estimate: torch.Tensor,
    target: torch.Tensor,
    fft_sizes: Sequence[int],
    *,
    eps: float = 1e-8,
) -> torch.Tensor:
    estimate = _mono(estimate)
    target = _mono(target)
    fft_sizes = tuple(int(n_fft) for n_fft in fft_sizes)
    if not fft_sizes:
        raise ValueError("fft_sizes must not be empty")

    # Keep the loss numerically independent of the outer FP16/BF16 autocast.
    # Gradients still propagate through the casts back to the trainable model.
    with torch.autocast(device_type=estimate.device.type, enabled=False):
        estimate_fp32 = estimate.float().unsqueeze(1)
        target_fp32 = target.float().unsqueeze(1)
        loss = _auraloss_mrstft(
            fft_sizes=fft_sizes,
            eps=eps,
            device=estimate.device,
        )
        return loss(estimate_fp32, target_fp32)


def discriminator_real_hinge_loss(logits: Sequence[torch.Tensor]) -> torch.Tensor:
    return sum(F.relu(1.0 - value).mean() for value in logits) / float(len(logits))


def discriminator_fake_hinge_loss(logits: Sequence[torch.Tensor]) -> torch.Tensor:
    return sum(F.relu(1.0 + value).mean() for value in logits) / float(len(logits))


def discriminator_hinge_loss(
    real_logits: Sequence[torch.Tensor],
    fake_logits: Sequence[torch.Tensor],
) -> tuple[torch.Tensor, torch.Tensor]:
    if not real_logits or len(real_logits) != len(fake_logits):
        raise ValueError("real_logits and fake_logits must contain matching scales")
    return discriminator_real_hinge_loss(real_logits), discriminator_fake_hinge_loss(fake_logits)


def generator_hinge_loss(fake_logits: Sequence[torch.Tensor]) -> torch.Tensor:
    if not fake_logits:
        raise ValueError("fake_logits must not be empty")
    return sum(-value.mean() for value in fake_logits) / float(len(fake_logits))


def feature_matching_loss(
    real_features,
    fake_features,
) -> torch.Tensor:
    """Average feature matching over layers, then discriminator heads."""
    if not real_features or len(real_features) != len(fake_features):
        raise ValueError("real_features and fake_features must contain matching scales")

    head_losses = []
    for real_scale, fake_scale in zip(real_features, fake_features):
        if not real_scale or len(real_scale) != len(fake_scale):
            raise ValueError("Feature-map counts differ between real and fake")
        layer_losses = [
            F.l1_loss(fake, real.detach()) for real, fake in zip(real_scale, fake_scale)
        ]
        head_losses.append(torch.stack(layer_losses).mean())
    return torch.stack(head_losses).mean()


__all__ = [
    "discriminator_fake_hinge_loss",
    "discriminator_hinge_loss",
    "discriminator_real_hinge_loss",
    "feature_matching_loss",
    "generator_hinge_loss",
    "multi_resolution_stft_loss",
]
