"""Single-stage training with the discriminative recipe's three losses."""

from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path

import numpy as np
import torch
from auraloss.freq import MultiResolutionSTFTLoss
from auraloss.time import SISDRLoss
from torch.cuda.amp import autocast
from tqdm import tqdm

from core.acoustics.feature import spec_augment_mag_tf
from core.acoustics.mask import (
    build_complex_ideal_ratio_mask,
    build_complex_ideal_ratio_simple_mask,
    decompress_cIRM,
)
from core.trainer.base_trainer import BaseTrainer


class Trainer(BaseTrainer):
    def __init__(
        self,
        dist,
        rank,
        config,
        resume,
        only_validation,
        model,
        loss_function,
        optimizer,
        train_dataloader,
        validation_dataloader,
    ):
        dtype = {"float16": torch.float16, "bfloat16": torch.bfloat16}[
            config["meta"].get("amp_dtype", "float16")
        ]
        super().__init__(
            dist,
            rank,
            config,
            resume,
            only_validation,
            model,
            loss_function,
            optimizer,
            amp_dtype=dtype,
        )
        if self.prune_config["pruning"] != "none":
            raise ValueError("This discriminative recipe supports pruning = 'none'.")
        self.train_dataloader = train_dataloader
        self.valid_dataloader = validation_dataloader
        self.non_blocking = train_dataloader.pin_memory
        self.log_gradients = self.rank == 0 or not self.train_config.get("rank0_diagnostics", False)
        self.progress_interval = self.train_config.get("progress_interval", 1)
        if self.use_amp and self.amp_dtype == torch.bfloat16 and not torch.cuda.is_bf16_supported():
            raise RuntimeError(
                "BF16 requires a compatible GPU. Set meta.amp_dtype to float16 on this device."
            )
        self.train_forward = self.model
        if config["meta"].get("compile_model", False) and not only_validation:
            from torch._dynamo import disable

            # Keep the two 193-frame SNR recurrences out of the compiled graph.
            for block in (model.snr_emb_fb, model.snr_emb_sb):
                block.forward = disable(block.forward)
            self.train_forward = torch.compile(self.model, fullgraph=False, dynamic=False)
        self.sisdr_loss = SISDRLoss()
        # Initializing the auxiliary filters advances the RNG used to seed DataLoader workers.
        if config["loss_function"].get("initialize_mrstft", True):
            self.mrstft_loss = MultiResolutionSTFTLoss(
                fft_sizes=[512, 1024, 2048, 4096],
                hop_sizes=[128, 256, 512, 1024],
                win_lengths=[512, 1024, 2048, 4096],
                sample_rate=48000,
                perceptual_weighting=True,
            )
        if not resume:
            self.init_save_dir()

    def _level_loss(self, cRM, clean_mag, noisy_mag, eps: float = 1e-8):
        if noisy_mag.ndim == 4:
            noisy_mag = noisy_mag.squeeze(1)
        if clean_mag.ndim == 4:
            clean_mag = clean_mag.squeeze(1)
        m = torch.sqrt(cRM[..., 0] ** 2 + cRM[..., 1] ** 2 + eps)
        ratio = clean_mag / noisy_mag.clamp_min(eps)
        F = ratio.shape[-2]
        f = torch.linspace(0, 1, F, device=ratio.device).view(1, F, 1)
        thr_low = 0.60
        thr_high = 0.45
        thr = thr_low + (thr_high - thr_low) * f
        k = 12.0
        speech_w = torch.sigmoid(k * (ratio - thr))
        speech_w = (0.05 + 0.95 * speech_w).clamp(0.0, 1.0)
        pred_mag = m * noisy_mag
        l_spec = (
            speech_w * (pred_mag.clamp_min(eps).log() - clean_mag.clamp_min(eps).log()).abs()
        ).sum()
        l_spec = l_spec / (speech_w.sum() + 1e-8)
        non_speech_w = 1.0 - speech_w
        l_prior_speech = (speech_w * (m - 1.0).abs()).sum() / (speech_w.sum() + 1e-8)
        l_prior_noise = (non_speech_w * (m - 0.0).abs()).sum() / (non_speech_w.sum() + 1e-8)
        l_prior = 0.7 * l_prior_speech + 0.3 * l_prior_noise
        return 0.8 * l_spec + 0.2 * l_prior

    def _train_epoch(self, epoch):
        loss_total = 0.0
        gradnorm_log = {"sisdr": [], "mask": [], "level": []}
        pending = []
        if not len(self.train_dataloader):
            raise ValueError(
                "No training batches. Check the dataset size, batch_size and drop_last."
            )

        pbar = tqdm(self.train_dataloader, "Training") if self.rank == 0 else self.train_dataloader
        for step, (noisy, clean) in enumerate(pbar, start=1):
            noisy = noisy.to(self.device, non_blocking=self.non_blocking)
            clean = clean.to(self.device, non_blocking=self.non_blocking)
            noisy_mag, _, noisy_real, noisy_imag = self.torch_stft(noisy)
            if noisy_mag.mean() > 1e-3 and np.random.rand() < 0.1:
                noisy_mag = spec_augment_mag_tf(
                    noisy_mag, sr=self.sample_rate, hop_length=self.acoustic_config["hop_length"]
                )
            clean_mag, _, clean_real, clean_imag = self.torch_stft(clean)
            if self.config["model"]["simple_mask"]:
                cIRM = build_complex_ideal_ratio_simple_mask(noisy_mag, clean_mag)
            else:
                cIRM = build_complex_ideal_ratio_mask(
                    noisy_real, noisy_imag, clean_real, clean_imag
                )
            with autocast(enabled=self.use_amp, dtype=self.amp_dtype):
                noisy_mag = noisy_mag.unsqueeze(1)
                cRM = self.train_forward(noisy_mag)
                cRM = cRM.permute(0, 2, 3, 1)
                alpha = self.config["loss_function"]["alpha"]
                beta = self.config["loss_function"]["beta"]
                gamma = self.config["loss_function"]["gamma"]
                loss_mask = self.loss_function(cIRM, cRM)
                loss_level = self._level_loss(cRM, clean_mag, noisy_mag)
                cRM_dec = decompress_cIRM(cRM, K=10, C=0.1)
                if self.config["model"]["simple_mask"]:
                    enhanced_real = cRM_dec[..., 0] * noisy_real
                    enhanced_imag = cRM_dec[..., 0] * noisy_imag
                else:
                    enhanced_real = cRM_dec[..., 0] * noisy_real - cRM_dec[..., 1] * noisy_imag
                    enhanced_imag = cRM_dec[..., 1] * noisy_real + cRM_dec[..., 0] * noisy_imag
                enhanced = self.torch_istft(
                    (enhanced_real, enhanced_imag), length=noisy.size(-1), input_type="real_imag"
                )
                loss_sisdr = self.sisdr_loss(enhanced, clean)
                loss = alpha * loss_sisdr + beta * loss_mask + gamma * loss_level
                if self.log_gradients:
                    grad_sisdr = torch.autograd.grad(
                        alpha * loss_sisdr, enhanced, retain_graph=True
                    )[0]
                    grad_mask = torch.autograd.grad(beta * loss_mask, cRM, retain_graph=True)[0]
                    grad_level = torch.autograd.grad(gamma * loss_level, cRM, retain_graph=True)[0]
                    if self.progress_interval == 1:
                        gradnorm_log["sisdr"].append(grad_sisdr.norm().item())
                        gradnorm_log["mask"].append(grad_mask.norm().item())
                        gradnorm_log["level"].append(grad_level.norm().item())
                    else:
                        pending.append(
                            torch.stack(
                                (
                                    loss.detach(),
                                    grad_sisdr.norm(),
                                    grad_mask.norm(),
                                    grad_level.norm(),
                                )
                            )
                        )
                    del grad_sisdr, grad_mask, grad_level
            self.scaler.scale(loss).backward()
            self.scaler.unscale_(self.optimizer)
            torch.nn.utils.clip_grad_norm_(self.model.parameters(), self.clip_grad_norm_value)
            self.scaler.step(self.optimizer)
            self.scaler.update()
            self.optimizer.zero_grad()
            if self.ema and epoch >= self.ema_start and (step % self.ema_update_every == 0):
                self.ema.update()
            if not self.log_gradients:
                continue
            if self.progress_interval == 1:
                loss_total += loss.item()
            else:
                if step % self.progress_interval and step != len(self.train_dataloader):
                    continue
                for loss_value, *norms in torch.stack(pending).cpu().tolist():
                    loss_total += loss_value
                    for values, norm in zip(gradnorm_log.values(), norms):
                        values.append(norm)
                pending.clear()
            if self.rank == 0:
                pbar.set_description(f"epoch: {epoch}, loss {loss_total / step:.3f}")

        if self.rank == 0:
            average = loss_total / len(self.train_dataloader)
            with (Path(self.save_dir) / "log.txt").open("a") as log:
                log.write(f"{epoch} Loss/Train: {average:.4f}\n")
            self.writer.add_scalar("Loss/Train", average, epoch)
            for name, norms in gradnorm_log.items():
                self.writer.add_scalar(f"GradNorm/{name}_loss", sum(norms) / len(norms), epoch)

    @torch.no_grad()
    def _validation_epoch(self, epoch):
        visualization_n_samples = self.visualization_config["n_samples"]
        visualization_num_workers = self.visualization_config["num_workers"]
        visualization_metrics = self.visualization_config["metrics"]
        loss_total = 0.0
        loss_list = defaultdict(float)
        groups = defaultdict(list)

        self.model.eval()
        validation_model = self.model.module
        for noisy, clean, name, speech_type in tqdm(self.valid_dataloader, desc="Validation"):
            assert len(name) == 1, "The batch size for the validation stage must be one."
            name = name[0]
            speech_type = speech_type[0]
            noisy = noisy.to(self.device)
            clean = clean.to(self.device)
            noisy_mag, _, noisy_real, noisy_imag = self.torch_stft(noisy)
            clean_mag, _, clean_real, clean_imag = self.torch_stft(clean)
            if self.config["model"]["simple_mask"]:
                cIRM = build_complex_ideal_ratio_simple_mask(noisy_mag, clean_mag)
            else:
                cIRM = build_complex_ideal_ratio_mask(
                    noisy_real, noisy_imag, clean_real, clean_imag
                )
            noisy_mag = noisy_mag.unsqueeze(1)
            cRM = validation_model(noisy_mag)
            cRM = cRM.permute(0, 2, 3, 1)
            alpha = self.config["loss_function"]["alpha"]
            beta = self.config["loss_function"]["beta"]
            gamma = self.config["loss_function"]["gamma"]
            loss_mask = self.loss_function(cIRM, cRM)
            loss_level = self._level_loss(cRM, clean_mag, noisy_mag)
            cRM_dec = decompress_cIRM(cRM, K=10, C=0.1)
            if self.config["model"]["simple_mask"]:
                enhanced_real = cRM_dec[..., 0] * noisy_real
                enhanced_imag = cRM_dec[..., 0] * noisy_imag
            else:
                enhanced_real = cRM_dec[..., 0] * noisy_real - cRM_dec[..., 1] * noisy_imag
                enhanced_imag = cRM_dec[..., 1] * noisy_real + cRM_dec[..., 0] * noisy_imag
            enhanced = self.torch_istft(
                (enhanced_real, enhanced_imag), length=noisy.size(-1), input_type="real_imag"
            )
            loss_sisdr = self.sisdr_loss(enhanced, clean)
            loss = alpha * loss_sisdr + beta * loss_mask + gamma * loss_level
            noisy = noisy.detach().squeeze(0).cpu().numpy()
            clean = clean.detach().squeeze(0).cpu().numpy()
            enhanced = enhanced.detach().squeeze(0).cpu().numpy()
            assert len(noisy) == len(clean) == len(enhanced)
            loss_total += loss
            loss_list[speech_type] += loss
            groups[speech_type].append((noisy, clean, enhanced))
            if len(groups[speech_type]) <= visualization_n_samples:
                self.spec_audio_visualization(noisy, enhanced, clean, name, epoch, mark=speech_type)

        if not groups:
            raise ValueError("No validation recordings were found.")
        self.model.train()
        average = loss_total / len(self.valid_dataloader)
        self.writer.add_scalar("Loss/Validation_Total", average, epoch)
        scores = {}
        for speech_type, samples in groups.items():
            self.writer.add_scalar(
                f"Loss/{speech_type}", loss_list[speech_type] / len(samples), epoch
            )
            noisy, clean, enhanced = zip(*samples)
            scores[speech_type] = self.metrics_visualization(
                noisy,
                clean,
                enhanced,
                visualization_metrics,
                epoch,
                visualization_num_workers,
                mark=speech_type,
            )

        primary = self._primary_validation_group(scores)
        if primary not in scores:
            raise ValueError(
                f"Validation group {primary!r} is missing. Available groups: {list(scores)}"
            )
        combined, _, _, sisdr = scores[primary]
        with (Path(self.save_dir) / "log.txt").open("a") as log:
            log.write(f"{epoch} Loss/Valid: {average:.3f}\n")
            log.write(
                f"{epoch} primary_validation={primary} avg_stoi_pesq={combined:.3f} si_sdr={sisdr:.3f}\n"
            )
        return sisdr

    def _validate(self, epoch):
        self._set_models_to_eval_mode()
        context = self.ema if self.ema and epoch >= self.ema_start else nullcontext()
        with context:
            return self._validation_epoch(epoch)

    def train(self):
        if self.only_validation:
            if self.rank == 0:
                epoch = max(1, self.start_epoch - 1) if self.resume else self.start_epoch
                self._validate(epoch)
            self.dist.barrier()
            return

        for epoch in range(self.start_epoch, self.epochs + 1):
            self._set_models_to_train_mode()
            self._train_epoch(epoch)
            if self.rank == 0:
                if epoch % self.save_checkpoint_interval == 0:
                    self._save_checkpoint(epoch)
                if epoch % self.validation_interval == 0:
                    score = self._validate(epoch)
                    if self._is_best_epoch(score, self.save_max_metric_score):
                        # The EMA context has restored the ordinary weights for model_XXXX.pth.
                        self._save_checkpoint(epoch, is_best_epoch=True)
            self.dist.barrier()
