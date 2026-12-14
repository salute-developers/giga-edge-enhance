"""Build and apply real and complex spectral masks."""

import torch

from core.constant import EPSILON


def build_complex_ideal_ratio_mask(noisy_real, noisy_imag, clean_real, clean_imag) -> torch.Tensor:
    """Build a compressed complex ratio mask with real and imaginary components on the last axis.

    See https://ieeexplore.ieee.org/document/7364200.
    """
    denominator = torch.square(noisy_real) + torch.square(noisy_imag) + EPSILON

    mask_real = (noisy_real * clean_real + noisy_imag * clean_imag) / denominator
    mask_imag = (noisy_real * clean_imag - noisy_imag * clean_real) / denominator

    complex_ratio_mask = torch.stack((mask_real, mask_imag), dim=-1)
    return compress_cIRM(complex_ratio_mask, K=10, C=0.1)


def build_complex_ideal_ratio_simple_mask(noisy_mag, clean_mag) -> torch.Tensor:
    """Build a compressed magnitude ratio mask with shape [B, F, T, 1]."""

    mask = clean_mag / (noisy_mag + EPSILON)
    complex_ratio_mask = torch.unsqueeze(mask, -1)

    return compress_cIRM(complex_ratio_mask, K=10, C=0.1)


def compress_cIRM(x, K=10.0, C=None, clip=100.0):
    if C is None:
        C = 1.0 / K
    x = torch.clamp(x, -clip, clip)
    return K * (1 - torch.exp(-C * x)) / (1 + torch.exp(-C * x))


def decompress_cIRM(y, K=10.0, C=None, limit_ratio=0.99, eps=1e-8):
    if C is None:
        C = 1.0 / K
    limit = limit_ratio * K
    y = torch.clamp(y, -limit, limit)
    return (1.0 / C) * torch.log((K + y) / (K - y) + eps)


def complex_mul(noisy_r, noisy_i, mask_r, mask_i):
    r = noisy_r * mask_r - noisy_i * mask_i
    i = noisy_r * mask_i + noisy_i * mask_r
    return r, i
