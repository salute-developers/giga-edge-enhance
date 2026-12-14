"""Predict a complex spectral mask from full-band and subband features."""

import math

import torch
import torchaudio as audio

from core.model.base_model import BaseModel
from core.model.module.sequence_model import SequenceModel


class SNREmbedding(torch.nn.Module):
    """Encode causal per-band SNR estimates as Fourier features."""

    def __init__(
        self,
        n_freq: int,
        embed_dim: int = 128,
        fourier_dim: int = 32,
        reduce_over_freq: bool = True,
        alpha_noise: float = 0.98,
        alpha_xi: float = 0.95,
        spp_k: float = 1.5,
        spp_thresh_db: float = 3.0,
        eps: float = 1e-10,
    ):
        super().__init__()
        self.n_freq = n_freq
        self.embed_dim = embed_dim
        self.fourier_dim = fourier_dim
        self.reduce_over_freq = reduce_over_freq

        self.alpha_noise = alpha_noise
        self.alpha_xi = alpha_xi
        self.spp_k = spp_k
        self.spp_thresh_db = spp_thresh_db
        self.eps = eps

        B_FB_48 = [
            3.168367862701416,
            -0.06050613522529602,
            3.9191572666168213,
            -1.988036036491394,
            -0.2570284903049469,
            0.7846246361732483,
            2.2422733306884766,
            0.9249208569526672,
            -1.0967438220977783,
            -1.5900981426239014,
            3.371458053588867,
            -1.5896762609481812,
            -4.495969772338867,
            -6.155905246734619,
            -0.9833052754402161,
            -1.1766287088394165,
            -1.6198689937591553,
            5.7330708503723145,
            2.8356869220733643,
            3.031027317047119,
            2.086179733276367,
            -0.8527751564979553,
            -0.4192809760570526,
            -2.313786506652832,
            3.2148680686950684,
            -1.0202913284301758,
            3.9113659858703613,
            1.1353611946105957,
            -0.3075927197933197,
            0.18213772773742676,
            3.3589260578155518,
            -1.7464615106582642,
            -5.648263931274414,
            -1.3157685995101929,
            0.11565354466438293,
            -0.7826576232910156,
            2.6932218074798584,
            1.5971437692642212,
            -1.9831628799438477,
            0.12825408577919006,
            -0.5023266673088074,
            1.3891088962554932,
            -0.9702184200286865,
            0.30421173572540283,
            -2.1941463947296143,
            3.648444175720215,
            -2.726524829864502,
            -1.8809894323349,
        ]
        B_SB_32 = [
            -4.326663494110107,
            -2.640465497970581,
            -1.377042293548584,
            -1.0089644193649292,
            -1.767318844795227,
            -1.0073877573013306,
            -2.6926491260528564,
            1.0354498624801636,
            -1.5472561120986938,
            -0.08163676410913467,
            2.276050567626953,
            4.930974960327148,
            2.076383590698242,
            -0.9274373650550842,
            2.170799493789673,
            1.8176287412643433,
            -2.505805253982544,
            -1.0181355476379395,
            -0.7470601797103882,
            0.4826115667819977,
            0.13133643567562103,
            1.5091100931167603,
            -1.7612913846969604,
            3.3825109004974365,
            1.3691368103027344,
            -0.4990546405315399,
            0.2620150148868561,
            1.451535940170288,
            2.0288331508636475,
            -0.7823963761329651,
            0.18010109663009644,
            -0.6241214275360107,
        ]
        if fourier_dim == 48:
            B = B_FB_48
        elif fourier_dim == 32:
            B = B_SB_32
        else:
            raise ValueError(f"Unsupported fourier_dim={fourier_dim}, expected 32 or 48")
        B = torch.tensor(B, dtype=torch.float32)
        assert B.numel() == fourier_dim, f"B length {B.numel()} != fourier_dim {fourier_dim}"
        self.register_buffer("fourier_B", B, persistent=False)

        in_dim = 2 * fourier_dim
        if reduce_over_freq:
            self.proj = torch.nn.Sequential(
                torch.nn.Conv1d(in_dim, embed_dim, kernel_size=1),
                torch.nn.SiLU(),
                torch.nn.Conv1d(embed_dim, embed_dim, kernel_size=1),
            )
        else:
            self.proj = torch.nn.Sequential(
                torch.nn.Conv2d(in_dim, embed_dim, kernel_size=1),
                torch.nn.SiLU(),
                torch.nn.Conv2d(embed_dim, embed_dim, kernel_size=1),
            )

    @staticmethod
    def _power(x, eps=1e-10):
        return (x**2).clamp_min(eps)

    def _step_update(
        self,
        px_t,
        state: dict | None,
    ):
        eps = self.eps

        if (state is None) or ("noise_psd" not in state):
            noise_psd = torch.clamp(px_t, min=eps)
            prev_gamma = torch.ones_like(px_t)
        else:
            noise_psd = state["noise_psd"]
            prev_gamma = state["prev_gamma"]

        gamma = (px_t / torch.clamp(noise_psd, min=eps)).clamp_min(1.0)

        gamma_db_over0 = 10.0 * torch.log10(gamma.clamp_min(eps))
        spp = torch.sigmoid(self.spp_k * (gamma_db_over0 - self.spp_thresh_db))

        xi = self.alpha_xi * prev_gamma + (1 - self.alpha_xi) * (gamma - 1.0).clamp_min(0.0)
        xi = xi.clamp_min(0.0)

        alpha_n = self.alpha_noise
        noise_psd = alpha_n * noise_psd + (1 - alpha_n) * px_t * (1.0 - spp)

        new_state = {"noise_psd": noise_psd.detach(), "prev_gamma": gamma.detach()}
        return gamma, xi, new_state

    def _embed_from_snr(self, snr_lin):
        """Return sine and cosine features of the log-SNR for each band and frame."""
        logsnr = torch.log1p(snr_lin).detach()

        B = self.fourier_B.view(1, -1, 1, 1)
        phase = 2.0 * math.pi * B * logsnr.unsqueeze(1)
        return torch.cat([phase.cos(), phase.sin()], dim=1)

    def forward(self, x, state: dict | None = None, return_state: bool = False):
        """Encode [B, F, T] magnitudes as [B, E, T] or [B, E, F, T], optionally returning the next state."""
        B, F, T = x.shape
        assert F == self.n_freq, f"Expected F={self.n_freq}, got {F}"

        px = self._power(x, eps=self.eps)

        xis = []
        new_state = state
        for t in range(T):
            _, xi_t, new_state = self._step_update(px[:, :, t], new_state)
            xis.append(xi_t.unsqueeze(-1))
        xi = torch.cat(xis, dim=-1)

        feats = self._embed_from_snr(1.0 + xi)

        if self.reduce_over_freq:
            feats_time = feats.mean(dim=2)
            emb = self.proj(feats_time)
        else:
            emb = self.proj(feats)

        if return_state:
            return emb, new_state
        return emb


class SignalNorm(torch.nn.Module):
    def __init__(self, feat_num, axis, feat_mask=[1, 1, 1, 1]):
        super().__init__()
        feats_order = feat_mask[:]
        feats_order[axis] = feat_num
        self.beta = torch.nn.Parameter(torch.zeros(feats_order))
        self.gamma = torch.nn.Parameter(torch.ones(feats_order))

    def forward(self, x):
        return x * self.gamma + self.beta


class BasicResBlock2(torch.nn.Module):
    def __init__(
        self, inplance, subplanes, outplanes, ks1, ks2, special=False, grs=1, usual_node=True
    ):
        super().__init__()
        subplanes = inplance
        self.depthwise1 = torch.nn.Conv1d(
            inplance, inplance, kernel_size=ks1, groups=inplance, bias=False
        )
        self.pointwise1 = torch.nn.Conv1d(inplance, subplanes, kernel_size=1, bias=True)
        self.norm1 = SignalNorm(subplanes, 1, [1, 1, 1])

        if usual_node:
            self.act1 = torch.nn.PReLU(num_parameters=subplanes)
        else:
            self.act1 = torch.nn.ReLU(inplace=True)
        self.depthwise2 = torch.nn.Conv1d(
            subplanes, subplanes, kernel_size=ks2, groups=subplanes, bias=False
        )
        self.pointwise2 = torch.nn.Conv1d(subplanes, outplanes, kernel_size=1, bias=True)
        self.norm2 = SignalNorm(outplanes, 1, [1, 1, 1])
        if usual_node:
            self.act2 = torch.nn.PReLU(num_parameters=outplanes)
        else:
            self.act2 = torch.nn.Sigmoid()
        self.look_ahead = ks1 - 1
        self.special = special

    def forward(self, x):
        identity = x
        k1 = int(self.depthwise1.kernel_size[0])
        if k1 > 1:
            x1 = torch.nn.functional.pad(x, (k1 - 1, 0))
        else:
            x1 = x
        basicblock = self.depthwise1(x1)
        basicblock = self.pointwise1(basicblock)
        basicblock = self.norm1(basicblock)
        y = self.act1(basicblock)
        k2 = int(self.depthwise2.kernel_size[0])
        if k2 > 1:
            y1 = torch.nn.functional.pad(y, (k2 - 1, 0))
        else:
            y1 = y
        basicblock = self.depthwise2(y1)
        basicblock = self.pointwise2(basicblock)
        basicblock = self.norm2(basicblock)
        return self.act2(basicblock + identity)


class Blender(torch.nn.Module):
    def __init__(self, inplanes, subplanes_1, subplanes_2, outplanes):
        super().__init__()

        self.sb_processor = torch.nn.Sequential(
            BasicResBlock2(inplanes, inplanes, inplanes, 1, 1, grs=8, usual_node=False)
        )
        self.blocks = torch.nn.Sequential(
            BasicResBlock2(subplanes_1, subplanes_2, subplanes_1, 1, 1, grs=8),
            BasicResBlock2(subplanes_1, subplanes_2, subplanes_1, 3, 1, grs=8),
            BasicResBlock2(subplanes_1, subplanes_2, subplanes_1, 1, 1, grs=8),
            BasicResBlock2(subplanes_1, subplanes_2, subplanes_1, 3, 1, grs=8),
            BasicResBlock2(subplanes_1, subplanes_2, inplanes * 2, 1, 1, grs=8),
        )
        self.final = torch.nn.Conv1d(inplanes * 2, outplanes, 1, groups=2)
        self.outplanes = outplanes

    def forward(self, noisy_mag, fb_out):
        sb_out = self.sb_processor(noisy_mag)
        blender_in = torch.stack([fb_out, sb_out], dim=2)
        blender_in = blender_in.reshape(fb_out.size(0), -1, fb_out.size(-1))
        return self.final(self.blocks(blender_in))


class Model(BaseModel):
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
        """Build the 48 kHz discriminative model with a mel-domain recurrent mask estimator."""
        super().__init__()
        assert sequence_model in (
            "GRU",
            "LSTM",
        ), f"{self.__class__.__name__} only support GRU and LSTM."
        self.num_mels = num_mels
        self.fb_model = SequenceModel(
            input_size=num_mels,
            output_size=num_mels,
            hidden_size=fb_model_hidden_size,
            num_layers=2,
            bidirectional=False,
            sequence_model=sequence_model,
            output_activate_function=fb_output_activate_function,
        )

        self.sb_num_neighbors = sb_num_neighbors
        self.fb_num_neighbors = fb_num_neighbors
        self.look_ahead = look_ahead
        self.norm = self.norm_wrapper(norm_type)

        self.fb_norm = SignalNorm(num_mels, 2)

        self.mel_scale = audio.transforms.MelScale(
            n_mels=num_mels, sample_rate=48000, f_min=0, f_max=24000, n_stft=769
        )

        self.blender = Blender(num_mels, num_mels * 2, 128, num_freqs * 2)

        if weight_init:
            self.apply(self.weight_init)

        self.snr_emb_fb = SNREmbedding(
            n_freq=num_mels,
            embed_dim=64,
            fourier_dim=48,
            reduce_over_freq=True,
            alpha_noise=0.98,
            alpha_xi=0.95,
            spp_k=1.5,
            spp_thresh_db=3.0,
        )

        self.fb_film = torch.nn.Conv1d(64, 2 * num_mels, kernel_size=1)

        self.snr_emb_sb = SNREmbedding(
            n_freq=num_mels,
            embed_dim=32,
            fourier_dim=32,
            reduce_over_freq=False,
            alpha_noise=0.98,
            alpha_xi=0.95,
            spp_k=1.5,
            spp_thresh_db=3.0,
        )

        self.sb_film = torch.nn.Conv2d(32, 2, kernel_size=1)

    def forward(self, noisy_mag, snr_state_fb=None, snr_state_sb=None):
        """Map noisy magnitudes [B, 1, F, T] to a compressed complex mask [B, 2, F, T]."""
        assert noisy_mag.dim() == 4
        batch_size, num_channels, _, num_frames = noisy_mag.size()
        assert num_channels == 1, f"{self.__class__.__name__} takes the mag feature as inputs."

        mel_spec = self.mel_scale(noisy_mag.squeeze(1))
        mel_spec = mel_spec.unsqueeze(1)
        mel_spec = self.fb_norm(mel_spec)

        snr_t = self.snr_emb_fb(mel_spec.squeeze(1), state=snr_state_fb)
        fb_input = mel_spec.reshape(batch_size, -1, num_frames)
        film_fb = self.fb_film(snr_t)
        gamma_fb, beta_fb = torch.chunk(film_fb, 2, dim=1)
        fb_input = fb_input * (1.0 + gamma_fb) + beta_fb

        fb_output = self.fb_model(fb_input).reshape(batch_size, 1, -1, num_frames)

        snr_ft = self.snr_emb_sb(mel_spec.squeeze(1), state=snr_state_sb)
        film_sb = self.sb_film(snr_ft)
        gamma_sb, beta_sb = film_sb[:, 0:1], film_sb[:, 1:2]
        mel_spec = mel_spec * (1.0 + gamma_sb) + beta_sb
        fb_output = fb_output * (1.0 + gamma_sb) + beta_sb

        sb_mask = self.blender(mel_spec.squeeze(1), fb_output.squeeze(1))
        return sb_mask.reshape(batch_size, -1, 2, num_frames).permute(0, 2, 1, 3).contiguous()
