"""Train Fast8 with a level loss on speech-dominated time-frequency bins."""

from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path

import numpy as np
import torch
from auraloss.time import SISDRLoss
from tqdm import tqdm

from core.acoustics.feature import spec_augment_mag_tf
from core.acoustics.mask import (
    build_complex_ideal_ratio_mask,
    build_complex_ideal_ratio_simple_mask,
    complex_mul,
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
            raise ValueError("Fast8 supports pruning = 'none'.")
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
            self.train_forward = torch.compile(self.model, fullgraph=False, dynamic=False)
        self.sisdr_loss = SISDRLoss()
        if not resume:
            self.init_save_dir()

    def _level_loss(self, cRM, clean_mag, noisy_mag, eps: float = 1e-8):
        if noisy_mag.ndim == 4:
            noisy_mag = noisy_mag.squeeze(1)
        if clean_mag.ndim == 4:
            clean_mag = clean_mag.squeeze(1)
        magnitude = torch.sqrt(cRM[..., 0] ** 2 + cRM[..., 1] ** 2 + eps)
        speech = (clean_mag / noisy_mag.clamp_min(eps) > 0.6).float()
        weight = speech.sum() + eps
        predicted = magnitude * noisy_mag
        error = (predicted.clamp_min(eps).log() - clean_mag.clamp_min(eps).log()).abs()
        spectral = (speech * error).sum() / weight
        prior = (speech * (magnitude - 1.0).abs()).sum() / weight
        return 0.8 * spectral + 0.2 * prior

    def _forward_loss(self, noisy, clean, *, training):
        noisy_mag, _, noisy_real, noisy_imag = self.torch_stft(noisy)
        if training and noisy_mag.mean() > 1e-3 and np.random.rand() < 0.1:
            noisy_mag = spec_augment_mag_tf(
                noisy_mag, sr=self.sample_rate, hop_length=self.hop_length
            )
        clean_mag, _, clean_real, clean_imag = self.torch_stft(clean)
        simple_mask = self.config["model"]["simple_mask"]
        if simple_mask:
            target = build_complex_ideal_ratio_simple_mask(noisy_mag, clean_mag)
        else:
            target = build_complex_ideal_ratio_mask(noisy_real, noisy_imag, clean_real, clean_imag)

        # Only rank zero validates, so bypass the distributed wrapper during validation.
        forward = self.train_forward if training else self.model.module
        weights = self.config["loss_function"]
        with torch.autocast("cuda", enabled=training and self.use_amp, dtype=self.amp_dtype):
            mask = forward(noisy_mag.unsqueeze(1)).permute(0, 2, 3, 1)
            mask_loss = self.loss_function(target, mask)
            level_loss = self._level_loss(mask, clean_mag, noisy_mag)
            real, imag = decompress_cIRM(mask, K=10, C=0.1).unbind(-1)
            if simple_mask:
                spectrum = real * noisy_real, real * noisy_imag
            else:
                spectrum = complex_mul(noisy_real, noisy_imag, real, imag)
            enhanced = self.torch_istft(spectrum, length=noisy.size(-1), input_type="real_imag")
            sisdr = weights["alpha"] * self.sisdr_loss(enhanced, clean)
            mask_loss = weights["beta"] * mask_loss
            level_loss = weights["gamma"] * level_loss
            loss = sisdr + mask_loss + level_loss

            norms = ()
            if training and self.log_gradients:
                norms = tuple(
                    torch.autograd.grad(term, output, retain_graph=True)[0].norm()
                    for term, output in ((sisdr, enhanced), (mask_loss, mask), (level_loss, mask))
                )
        return enhanced, loss, norms

    def _train_epoch(self, epoch):
        batches = len(self.train_dataloader)
        if not batches:
            raise ValueError(
                "No training batches. Check the dataset size, batch_size and drop_last."
            )

        loss_total = 0.0
        gradnorm_total = {"sisdr": 0.0, "mask": 0.0, "level": 0.0}
        pending = []
        pbar = tqdm(self.train_dataloader, "Training") if self.rank == 0 else self.train_dataloader
        for step, (noisy, clean) in enumerate(pbar, start=1):
            noisy = noisy.to(self.device, non_blocking=self.non_blocking)
            clean = clean.to(self.device, non_blocking=self.non_blocking)
            _, loss, norms = self._forward_loss(noisy, clean, training=True)
            self.scaler.scale(loss).backward()
            self.scaler.unscale_(self.optimizer)
            torch.nn.utils.clip_grad_norm_(self.model.parameters(), self.clip_grad_norm_value)
            self.scaler.step(self.optimizer)
            self.scaler.update()
            self.optimizer.zero_grad()
            if self.ema and epoch >= self.ema_start and (step % self.ema_update_every == 0):
                self.ema.update()
            if self.rank != 0:
                continue

            pending.append(torch.stack((loss.detach(), *norms)))
            if step % self.progress_interval and step != batches:
                continue
            for value, *gradients in torch.stack(pending).cpu().tolist():
                loss_total += value
                for name, norm in zip(gradnorm_total, gradients):
                    gradnorm_total[name] += norm
            pending.clear()
            pbar.set_description(f"epoch: {epoch}, loss {loss_total / step:.3f}")

        if self.rank == 0:
            average = loss_total / batches
            with (Path(self.save_dir) / "log.txt").open("a") as log:
                log.write(f"{epoch} Loss/Train: {average:.4f}\n")
            self.writer.add_scalar("Loss/Train", average, epoch)
            for name, total in gradnorm_total.items():
                self.writer.add_scalar(f"GradNorm/{name}_loss", total / batches, epoch)

    @torch.no_grad()
    def _validation_epoch(self, epoch):
        visualization_n_samples = self.visualization_config["n_samples"]
        visualization_num_workers = self.visualization_config["num_workers"]
        visualization_metrics = self.visualization_config["metrics"]
        loss_total = 0.0
        loss_list = defaultdict(float)
        groups = defaultdict(list)

        self.model.eval()
        for noisy, clean, name, speech_type in tqdm(self.valid_dataloader, desc="Validation"):
            assert len(name) == 1, "The batch size for the validation stage must be one."
            name = name[0]
            speech_type = speech_type[0]
            noisy = noisy.to(self.device)
            clean = clean.to(self.device)
            enhanced, loss, _ = self._forward_loss(noisy, clean, training=False)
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
        return combined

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
