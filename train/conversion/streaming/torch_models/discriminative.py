"""Streaming 48 kHz discriminative model with explicit ONNX state tensors."""

import math

import torch
import torch.nn as nn
import torchaudio as audio

from core.model.base_model import BaseModel
from models.discriminative.model import SNREmbedding as TrainingSNREmbedding

from .sequence_model import StreamingSequenceModel


def _merge_kernels(first, second):
    return torch.conv1d(first.permute(1, 0, 2), second, padding=second.size(-1) - 1).permute(
        1, 0, 2
    )


@torch.no_grad()
def _fuse_affine(conv, norm):
    """Fold the channelwise affine transform into a pointwise convolution."""
    scale = torch.diag(norm.gamma.flatten()).unsqueeze(-1)
    fused = nn.Conv1d(conv.in_channels, conv.out_channels, 1)
    fused.weight.copy_(_merge_kernels(conv.weight, scale))
    fused.bias.copy_(
        _merge_kernels(conv.bias[:, None, None], scale).squeeze() + norm.beta.flatten()
    )
    return fused


class SNREmbedding(TrainingSNREmbedding):
    """Carry the noise estimate and previous SNR between frame blocks."""

    @staticmethod
    def _power(x: torch.Tensor, eps: float = 1e-10) -> torch.Tensor:
        eps_t = torch.tensor(eps, device=x.device, dtype=x.dtype)
        return (x**2).clamp_min(eps_t)

    def _step_update(self, px_t, noise_psd=None, prev_gamma=None):
        eps = self.eps
        if noise_psd is None:
            noise_psd = torch.clamp(px_t, min=eps)
        gamma = (px_t / torch.clamp(noise_psd, min=eps)).clamp_min(1.0)
        gamma_db = 10.0 * torch.log10(gamma.clamp_min(eps))
        spp = torch.sigmoid(self.spp_k * (gamma_db - self.spp_thresh_db))

        xi = self.alpha_xi * prev_gamma + (1.0 - self.alpha_xi) * (gamma - 1.0).clamp_min(0.0)
        xi = xi.clamp_min(0.0)
        noise_psd = self.alpha_noise * noise_psd + (1 - self.alpha_noise) * px_t * (1.0 - spp)

        return gamma, xi, noise_psd, gamma

    def _embed_from_snr(self, snr_lin):
        logsnr = torch.log1p(snr_lin).detach()
        B = self.fourier_B.view(1, -1, 1, 1)
        x = logsnr.unsqueeze(1)
        feat_cos = torch.cos(2.0 * math.pi * B * x)
        feat_sin = torch.sin(2.0 * math.pi * B * x)
        feats = torch.cat([feat_cos, feat_sin], dim=1)
        return feats

    def _encode_frame(self, x_t: torch.Tensor, noise_psd: torch.Tensor, prev_gamma: torch.Tensor):
        if x_t.dim() == 3:
            x_t = x_t.squeeze(-1)
        px_t = self._power(x_t, eps=self.eps)
        _, xi_t, noise_psd_new, prev_gamma_new = self._step_update(
            px_t, noise_psd=noise_psd, prev_gamma=prev_gamma
        )
        feats = self._embed_from_snr(1.0 + xi_t.unsqueeze(-1))
        if self.reduce_over_freq:
            feats_time = feats.mean(dim=2)
            emb_t = self.proj(feats_time)
        else:
            emb_t = self.proj(feats)
        return emb_t, noise_psd_new, prev_gamma_new

    def forward(self, x, noise_psd=None, prev_gamma=None):
        B, F, T = x.shape
        if noise_psd is None:
            noise_psd = x.new_full((B, F), 0.0)
        if prev_gamma is None:
            prev_gamma = torch.ones((B, F), device=x.device, dtype=x.dtype)
        embs = []
        for t in range(T):
            emb_t, noise_psd, prev_gamma = self._encode_frame(x[:, :, t], noise_psd, prev_gamma)
            embs.append(emb_t)
        emb = torch.cat(embs, dim=-1)
        return emb, noise_psd, prev_gamma


class SignalNorm1D(nn.Module):
    def __init__(self, feat_num):
        super().__init__()
        self.beta = nn.Parameter(torch.zeros((1, feat_num, 1)))
        self.gamma = nn.Parameter(torch.ones((1, feat_num, 1)))

    def forward(self, x):
        return x * self.gamma + self.beta


class BasicResBlock2(nn.Module):
    def __init__(self, channels, kernel_size, *, subband=False):
        super().__init__()
        self.depthwise1 = nn.Conv1d(channels, channels, kernel_size, groups=channels, bias=False)
        self.pointwise1 = nn.Conv1d(channels, channels, 1)
        self.norm1 = SignalNorm1D(channels)
        self.act1 = nn.ReLU(inplace=True) if subband else nn.PReLU(channels)
        self.depthwise2 = nn.Conv1d(channels, channels, 1, groups=channels, bias=False)
        self.pointwise2 = nn.Conv1d(channels, channels, 1)
        self.norm2 = SignalNorm1D(channels)
        self.act2 = nn.Sigmoid() if subband else nn.PReLU(channels)

    def _fuse_special(self):
        if hasattr(self, "norm1"):
            self.pointwise1 = _fuse_affine(self.pointwise1, self.norm1)
            del self.norm1
        if hasattr(self, "norm2"):
            self.pointwise2 = _fuse_affine(self.pointwise2, self.norm2)
            del self.norm2

    def forward(self, x: torch.Tensor, buf: torch.Tensor | None = None):
        B, Cin, T = x.shape
        k1 = int(self.depthwise1.kernel_size[0])

        if k1 <= 1:
            x_k = x
            buf_new = None
        else:
            if buf is None:
                buf = x.new_zeros(B, Cin, k1 - 1)
            x_k = torch.cat([buf, x], dim=-1)
            buf_new = x_k[..., -(k1 - 1) :].contiguous()
        y = self.depthwise1(x_k)
        y = self.pointwise1(y)
        if hasattr(self, "norm1"):
            y = self.norm1(y)
        y = self.act1(y)
        y2 = self.depthwise2(y)
        y2 = self.pointwise2(y2)
        if hasattr(self, "norm2"):
            y2 = self.norm2(y2)
        out = self.act2(y2 + x)
        return out, buf_new, None


class Blender(nn.Module):
    def __init__(self, num_mels, num_freqs):
        super().__init__()
        self.out_shape = num_freqs
        self.sb_processor = nn.ModuleList([BasicResBlock2(num_mels, 1, subband=True)])
        self.blocks = nn.ModuleList(
            [BasicResBlock2(2 * num_mels, kernel) for kernel in (1, 3, 1, 3, 1)]
        )
        self.final = nn.Conv1d(2 * num_mels, 2 * num_freqs, 1, groups=2)

    def forward(self, noisy_mag_1, fb_out_1, buf_b1, buf_b3):
        sb_out, _, _ = self.sb_processor[0](noisy_mag_1)

        x = torch.stack([fb_out_1, sb_out], dim=2)
        x = x.reshape(fb_out_1.size(0), -1, fb_out_1.size(-1))

        x, _, _ = self.blocks[0](x)
        x, buf_b1_new, _ = self.blocks[1](x, buf_b1)
        x, _, _ = self.blocks[2](x)
        x, buf_b3_new, _ = self.blocks[3](x, buf_b3)
        x, _, _ = self.blocks[4](x)
        x = self.final(x)
        B, C, T = x.shape
        x = x.reshape(B, self.out_shape, 2, T).permute(0, 1, 3, 2).contiguous()
        return x, buf_b1_new, buf_b3_new


class OneStepDiscriminative(nn.Module):
    """Map a magnitude spectrum and seven state tensors to a mask and updated state."""

    def __init__(
        self,
        num_freqs: int,
        num_mels: int,
        fb_model_hidden_size: int,
        sample_rate: int = 48000,
        f_min: float = 0.0,
        f_max: float = 24000.0,
        n_stft: int | None = None,
        fb_output_activate_function: str = "ReLU",
    ):
        super().__init__()
        self.num_freqs = num_freqs
        self.num_mels = num_mels

        self.n_stft = int(n_stft) if n_stft is not None else 769

        self.fb_norm = SignalNorm1D(num_mels)

        self.mel_scale = audio.transforms.MelScale(
            n_mels=num_mels,
            sample_rate=sample_rate,
            f_min=f_min,
            f_max=f_max,
            n_stft=self.n_stft,
        )

        self.fb_model = StreamingSequenceModel(
            input_size=num_mels,
            hidden_size=fb_model_hidden_size,
            output_size=num_mels,
            num_layers=2,
            output_activate_function=fb_output_activate_function,
        )

        self.snr_emb_fb = SNREmbedding(
            n_freq=num_mels, embed_dim=64, fourier_dim=48, reduce_over_freq=True
        )
        self.fb_film = nn.Conv1d(64, 2 * num_mels, kernel_size=1)
        self.snr_emb_sb = SNREmbedding(
            n_freq=num_mels, embed_dim=32, fourier_dim=32, reduce_over_freq=False
        )
        self.sb_film = nn.Conv2d(32, 2, kernel_size=1)

        self.blender = Blender(num_mels, num_freqs)

    def fuse_special(self):
        for module in self.modules():
            if isinstance(module, BasicResBlock2):
                module._fuse_special()
        return self

    def forward(
        self,
        noisy_mag_1_in: torch.Tensor,
        prev_fb_hidden_in: torch.Tensor,
        prev_fb_snr_noise_psd_in: torch.Tensor,
        prev_fb_snr_prev_gamma_in: torch.Tensor,
        prev_sb_snr_noise_psd_in: torch.Tensor,
        prev_sb_snr_prev_gamma_in: torch.Tensor,
        prev_b1_buf_in: torch.Tensor,
        prev_b3_buf_in: torch.Tensor,
    ):
        mel = self.mel_scale(noisy_mag_1_in)
        mel = self.fb_norm(mel).squeeze(1)

        eps = self.snr_emb_fb.eps
        px0 = (mel[:, :, 0] ** 2).clamp_min(eps)

        prev_fb_snr_noise_psd_in = torch.where(
            prev_fb_snr_noise_psd_in < 0.0, px0, prev_fb_snr_noise_psd_in
        )
        prev_sb_snr_noise_psd_in = torch.where(
            prev_sb_snr_noise_psd_in < 0.0, px0, prev_sb_snr_noise_psd_in
        )
        _ones = torch.ones(px0.shape[0], px0.shape[1], dtype=px0.dtype, device=px0.device)
        prev_fb_snr_prev_gamma_in = torch.where(
            prev_fb_snr_prev_gamma_in < 0.0, _ones, prev_fb_snr_prev_gamma_in
        )
        prev_sb_snr_prev_gamma_in = torch.where(
            prev_sb_snr_prev_gamma_in < 0.0, _ones, prev_sb_snr_prev_gamma_in
        )

        snr_fb, fb_noise_psd_new, fb_prev_gamma_new = self.snr_emb_fb(
            mel,
            prev_fb_snr_noise_psd_in,
            prev_fb_snr_prev_gamma_in,
        )
        film_fb = self.fb_film(snr_fb)
        gamma_fb, beta_fb = torch.chunk(film_fb, 2, dim=1)
        mel_fb_in = mel * (1.0 + gamma_fb) + beta_fb

        fb_out, fb_hidden_out = self.fb_model(mel_fb_in, prev_fb_hidden_in)

        snr_sb, sb_noise_psd_new, sb_prev_gamma_new = self.snr_emb_sb(
            mel,
            prev_sb_snr_noise_psd_in,
            prev_sb_snr_prev_gamma_in,
        )
        film_sb = self.sb_film(snr_sb)
        gamma_sb = film_sb[:, 0, :, :]
        beta_sb = film_sb[:, 1, :, :]

        mel_mod = mel * (1.0 + gamma_sb) + beta_sb
        fb_mod = fb_out * (1.0 + gamma_sb) + beta_sb

        out_mask, b1_buf_new, b3_buf_new = self.blender(
            mel_mod, fb_mod, prev_b1_buf_in, prev_b3_buf_in
        )
        return (
            fb_hidden_out,
            fb_noise_psd_new,
            fb_prev_gamma_new,
            sb_noise_psd_new,
            sb_prev_gamma_new,
            b1_buf_new,
            b3_buf_new,
            out_mask,
        )


def _load_offline_stage1(model, state):
    """Map the training GRU layers and affine norm to their streaming representations."""
    mapped = dict(state)
    for layer in range(2):
        for part in ("weight_ih", "weight_hh", "bias_ih", "bias_hh"):
            source = f"fb_model.sequence_model.{part}_l{layer}"
            target = f"fb_model.gru_{layer}.{part}_l0"
            if target in mapped or source not in mapped:
                raise RuntimeError(f"Expected offline GRU parameter {source}")
            mapped[target] = mapped.pop(source)
    for key in ("fb_norm.beta", "fb_norm.gamma"):
        if key in mapped:
            expected = (1, 1, model.num_mels, 1)
            if tuple(mapped[key].shape) != expected:
                raise RuntimeError(
                    f"Expected shape {expected} for {key}, got {tuple(mapped[key].shape)}"
                )
            mapped[key] = mapped[key].squeeze(1)
    model.load_state_dict(mapped, strict=True)


def _stage1_initial_state(model, batch_size, device):
    reference = model.fb_model.gru_0.weight_ih_l0
    hidden = reference.new_zeros((2, batch_size, model.fb_model.hidden_size), device=device)
    snr = reference.new_full((batch_size, model.num_mels), -1.0, device=device)
    buffer = reference.new_zeros((batch_size, model.num_mels * 2, 2), device=device)
    return hidden, snr, snr.clone(), snr.clone(), snr.clone(), buffer, buffer.clone()


class DiscriminativeModel(BaseModel):
    """Build the streaming graph from discriminative model arguments."""

    def __init__(
        self,
        num_freqs,
        look_ahead,
        num_mels,
        sequence_model,
        fb_num_neighbors,
        sb_num_neighbors,
        fb_output_activate_function,
        sb_output_activate_function,
        fb_model_hidden_size,
        sb_model_hidden_size,
        norm_type="offline_laplace_norm",
        num_groups_in_drop_band=2,
        weight_init=True,
    ):
        super().__init__()
        if sequence_model != "GRU":
            raise ValueError("The streaming discriminative model requires GRU")
        self.one_step = OneStepDiscriminative(
            num_freqs=num_freqs,
            num_mels=num_mels,
            fb_model_hidden_size=fb_model_hidden_size,
            n_stft=769,
            fb_output_activate_function=fb_output_activate_function,
        )
        if weight_init:
            self.apply(self.weight_init)

    def load_offline_state_dict(self, state):
        _load_offline_stage1(self.one_step, state)

    def init_stream_state(self, batch_size, device=None):
        return _stage1_initial_state(self.one_step, batch_size, device)
