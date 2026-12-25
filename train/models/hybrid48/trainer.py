"""Train and validate the residual generator and its discriminators."""

import math
import os
from contextlib import contextmanager, nullcontext

import torch
from torch.cuda.amp import autocast
from torch.nn.parallel import DistributedDataParallel
from tqdm import tqdm

from .discriminator import SpectralDiscriminator
from .gan_base_trainer import BaseTrainer
from .gan_losses import (
    discriminator_fake_hinge_loss,
    discriminator_hinge_loss,
    discriminator_real_hinge_loss,
    feature_matching_loss,
    generator_hinge_loss,
    multi_resolution_stft_loss,
)
from .loss_balancer import WaveformLossBalancer

_GENERATOR_METRICS = (
    "generator_total",
    "reconstruction_total",
    "adversarial_raw",
    "adversarial_weighted",
    "feature_matching_raw",
    "feature_matching_weighted",
    "reconstruction_multires_raw",
    "reconstruction_multires_weighted",
)
_DISCRIMINATOR_METRICS = ("discriminator_total", "discriminator_real", "discriminator_fake")


def _generator_metrics(total, raw, weighted):
    multires, adversarial, matching = raw
    reconstruction, weighted_adv, weighted_fm = weighted
    return {
        "generator_total": total,
        "reconstruction_total": reconstruction,
        "adversarial_raw": adversarial,
        "adversarial_weighted": weighted_adv,
        "feature_matching_raw": matching,
        "feature_matching_weighted": weighted_fm,
        "reconstruction_multires_raw": multires,
        "reconstruction_multires_weighted": reconstruction,
    }


class Trainer(BaseTrainer):
    def __init__(
        self,
        dist,
        rank,
        config,
        resume,
        only_validation,
        model,
        optimizer,
        train_dataloader,
        validation_dataloader,
    ):
        discriminator = config["discriminator"]
        self.adv_start_epoch = int(discriminator["adv_start_epoch"])
        self.d_update_ratio = int(discriminator["d_update_ratio"])
        self.global_step_counter = 0
        self._configure_losses(config["generator_loss"], config["loss_balancer"], dist)
        self._init_discriminator(discriminator, rank)
        logging = config["trainer"]["logging"]
        self.scalar_log_interval = max(1, int(logging["scalar_interval"]))
        self.gradient_log_interval = max(1, int(logging["gradient_interval"]))
        self.progress_interval = max(1, int(logging["progress_interval"]))
        self._init_schedulers(optimizer, config["scheduler"])
        super().__init__(dist, rank, config, resume, only_validation, model, optimizer)

        self.train_dataloader = train_dataloader
        self.valid_dataloader = validation_dataloader
        self.last_validation_reconstruction = float("inf")
        model = self._unwrapped_model
        self.generator_parameters = tuple(p for p in model.stage2.parameters() if p.requires_grad)
        if any(p.requires_grad for p in model.stage1.parameters()) or not self.generator_parameters:
            raise RuntimeError(
                "Only residual-generator parameters may be trainable in the hybrid model"
            )
        if self.rank == 0:
            self._log_setup()

    def _configure_losses(self, generator, balancer, dist):
        self.generator_loss_config = generator
        unknown = set(generator) - {"gamma_multires", "lambda_adv", "lambda_fm", "multires_ffts"}
        if unknown:
            raise ValueError(f"Unknown generator_loss entries: {sorted(unknown)}")
        self.multires_ffts = generator["multires_ffts"]
        self.multires_weight = float(generator["gamma_multires"])
        self.lambda_adv = float(generator["lambda_adv"])
        self.lambda_fm = float(generator["lambda_fm"])
        fixed_weights = (self.multires_weight, self.lambda_adv, self.lambda_fm)
        if any(not math.isfinite(w) or w < 0 for w in fixed_weights):
            raise ValueError("Loss coefficients must be finite and nonnegative")

        self.loss_balancer = None
        if balancer["enabled"]:
            weights = balancer["weights"]
            unknown = set(weights) - {"multires", "adversarial", "feature_matching"}
            if unknown:
                raise ValueError(f"Unknown loss_balancer.weights entries: {sorted(unknown)}")
            self.loss_balancer = WaveformLossBalancer(
                weights=weights,
                ema_decay=float(balancer["ema_decay"]),
                total_norm=float(balancer["total_norm"]),
                epsilon=float(balancer["epsilon"]),
                dist=dist,
            )
            enabled = self.loss_balancer.weights
            self.multires_weight = (self.multires_weight or 1.0) if "multires" in enabled else 0.0
            self.lambda_adv = (self.lambda_adv or 1.0) if "adversarial" in enabled else 0.0
            self.lambda_fm = (self.lambda_fm or 1.0) if "feature_matching" in enabled else 0.0

        self.gan_enabled = bool(self.lambda_adv or self.lambda_fm)
        if not self.gan_enabled and not self.multires_weight:
            raise ValueError("At least one generator loss must be enabled")
        if self.gan_enabled and self.d_update_ratio < 1:
            raise ValueError("d_update_ratio must be at least 1")
        if self.gan_enabled and not self.multires_weight and self.adv_start_epoch > 1:
            raise ValueError(
                "GAN-only training has no reconstruction warm-up loss; "
                "set discriminator.adv_start_epoch = 0 (or 1)."
            )

    def _init_discriminator(self, config, rank):
        self.discriminator_learning_rate = float(config["learning_rate"])
        self.discriminator_clip = float(config["clip_grad_norm"])
        self.ema_discriminator_decay = float(config["ema_decay"])
        self.ema_discriminator_num_updates = 0
        self.gan_discriminator = None
        self.discriminator_optimizer = None
        self.ema_discriminator = None
        self.discriminator_parameters = ()
        if not self.gan_enabled:
            return

        args = {
            "n_ffts": tuple(config["n_ffts"]),
            "base_channels": int(config["base_channels"]),
            "center": bool(config["center"]),
        }
        for name in ("hop_lengths", "win_lengths"):
            lengths = config.get(name)
            args[name] = tuple(lengths) if lengths is not None else None
        self.discriminator_spectral_arguments = args
        discriminator = SpectralDiscriminator(**args).cuda(rank)
        self.gan_discriminator = DistributedDataParallel(
            discriminator, device_ids=[rank], broadcast_buffers=False
        )
        self.discriminator_parameters = tuple(discriminator.parameters())
        self.discriminator_optimizer = torch.optim.AdamW(
            self.discriminator_parameters,
            lr=self.discriminator_learning_rate,
            betas=(float(config["beta1"]), float(config["beta2"])),
            eps=float(config["eps"]),
            weight_decay=float(config["weight_decay"]),
        )
        self.ema_discriminator = SpectralDiscriminator(**args).cuda(rank).eval()
        self.ema_discriminator.load_state_dict(discriminator.state_dict(), strict=True)
        self.ema_discriminator.requires_grad_(False)
        self.ema_discriminator_parameters = tuple(self.ema_discriminator.parameters())

    def _init_schedulers(self, optimizer, config):
        factor = float(config["factor"])
        self.generator_scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(
            optimizer,
            mode="min",
            factor=factor,
            patience=int(config["patience"]),
            min_lr=float(config["generator_min_lr"]),
        )
        self.lr_scheduler = self.generator_scheduler
        self.discriminator_scheduler = None
        if self.gan_enabled:
            self.discriminator_scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(
                self.discriminator_optimizer,
                mode="min",
                factor=factor,
                patience=int(config["discriminator_patience"]),
                min_lr=float(config["discriminator_min_lr"]),
            )

    def _log_setup(self):
        generator_size = sum(p.numel() for p in self.generator_parameters)
        discriminator_size = sum(p.numel() for p in self.discriminator_parameters)
        ema_d_device = (
            next(self.ema_discriminator.parameters()).device if self.gan_enabled else "disabled"
        )
        print(
            f"hybrid GAN initialized: G={generator_size:,} trainable parameters, "
            f"D={discriminator_size:,} parameters, EMA-G={self.ema.device if self.ema else 'disabled'}, "
            f"EMA-D={ema_d_device}, gradient_log_interval={self.gradient_log_interval}, "
            f"Stage2=mel-band, Spectral-D={'enabled' if self.gan_enabled else 'disabled'}, "
            f"D-lr={self.discriminator_learning_rate:g}"
        )
        if self.loss_balancer is not None:
            print(
                f"Waveform loss balancer enabled from epoch 1: {self.loss_balancer.config_metadata()}. "
                "During warm-up the full gradient budget goes to multires. Validation uses unit coefficients."
            )
        if not self.multires_weight:
            print(
                "No reconstruction loss: plateau LR schedulers are disabled "
                "because their reconstruction monitor would be identically zero."
            )

    @property
    def _discriminator_module(self):
        return self.gan_discriminator.module if self.gan_discriminator is not None else None

    @staticmethod
    @torch.no_grad()
    def _clip_grad_norm_fp64(parameters, max_norm):
        max_norm = float(max_norm)
        if not math.isfinite(max_norm) or max_norm < 0:
            raise ValueError("max_norm must be finite and nonnegative")
        gradients = [p.grad for p in parameters if p.grad is not None]
        if not gradients:
            return parameters[0].new_zeros((), dtype=torch.float64)

        norms = [
            torch.linalg.vector_norm(gradient.detach(), dtype=torch.float64)
            for gradient in gradients
        ]
        total_norm = torch.linalg.vector_norm(torch.stack(norms), dtype=torch.float64)
        coefficient = torch.clamp(max_norm / (total_norm + 1e-6), max=1.0)
        coefficient = torch.where(
            torch.isfinite(total_norm), coefficient, torch.ones_like(coefficient)
        )
        for gradient in gradients:
            scaled = gradient.detach().to(torch.float64)
            scaled.mul_(coefficient)
            gradient.copy_(scaled)
        return total_norm

    @staticmethod
    def _tensors_are_finite(*values: torch.Tensor) -> torch.Tensor:
        return torch.stack([torch.isfinite(value.detach()).all() for value in values]).all()

    def _all_ranks_true(self, local_value: torch.Tensor) -> bool:
        decision = local_value.detach().to(dtype=torch.int32).reshape(())
        self.dist.all_reduce(decision, op=self.dist.ReduceOp.MIN)
        return bool(decision.item())

    def _set_models_to_train_mode(self):
        self.model.train()
        if self.gan_enabled:
            self.gan_discriminator.train()
            self.ema_discriminator.eval()

    def _set_models_to_eval_mode(self):
        self.model.eval()
        if self.gan_enabled:
            self.gan_discriminator.eval()
            self.ema_discriminator.eval()

    @contextmanager
    def _frozen_live_discriminator(self):
        discriminator = self._discriminator_module
        discriminator.requires_grad_(False)
        try:
            yield discriminator
        finally:
            discriminator.requires_grad_(True)

    @torch.no_grad()
    def _update_discriminator_ema(self) -> None:
        self.ema_discriminator_num_updates += 1
        decay = min(
            self.ema_discriminator_decay,
            (1.0 + float(self.ema_discriminator_num_updates))
            / (10.0 + float(self.ema_discriminator_num_updates)),
        )
        ema_values = self.ema_discriminator_parameters
        torch._foreach_mul_(ema_values, decay)
        torch._foreach_add_(ema_values, self.discriminator_parameters, alpha=1.0 - decay)

        for ema_buffer, live_buffer in zip(
            self.ema_discriminator.buffers(), self._discriminator_module.buffers()
        ):
            ema_buffer.copy_(live_buffer)

    def _loss_gradient_norm(self, loss: torch.Tensor, references) -> torch.Tensor:
        if not loss.requires_grad:
            return loss.detach().new_zeros((), dtype=torch.float32)
        gradients = torch.autograd.grad(
            loss,
            references,
            retain_graph=True,
            allow_unused=True,
        )
        squared_norm = loss.detach().new_zeros((), dtype=torch.float32)
        for gradient in gradients:
            if gradient is None:
                continue
            if torch.is_complex(gradient):
                gradient = torch.view_as_real(gradient)
            squared_norm = squared_norm + gradient.detach().float().square().sum()
        return squared_norm.sqrt()

    def _reduce_and_log_scalars(self, values, prefix, step):
        packed = torch.stack([value.detach().float() for value in values.values()])
        self.dist.all_reduce(packed, op=self.dist.ReduceOp.SUM)
        packed.div_(float(self.dist.get_world_size()))
        if self.rank != 0:
            return None
        reduced = dict(zip(values, packed.cpu().tolist()))
        for name, value in reduced.items():
            self.writer.add_scalar(f"{prefix}/{name}", value, step)
        return reduced

    def _generator_loss_gradient_norms(self, metrics, fixed_total, probe):
        losses = {
            "reconstruction_multires": metrics["reconstruction_multires_weighted"],
            "adversarial": metrics["adversarial_weighted"],
            "feature_matching": metrics["feature_matching_weighted"],
            "generator_total": fixed_total,
        }
        norms = {name: self._loss_gradient_norm(loss, probe) for name, loss in losses.items()}
        norms["reconstruction_total"] = norms["reconstruction_multires"]
        return norms

    def _multires_loss(self, clean, enhanced):
        if self.multires_weight:
            return multi_resolution_stft_loss(enhanced, clean, self.multires_ffts)
        return enhanced.new_zeros(())

    def _generator_gan_losses(self, clean, enhanced):
        if self.lambda_adv:
            with self._frozen_live_discriminator() as discriminator:
                fake_logits = discriminator(enhanced)[0]
            adversarial = generator_hinge_loss(fake_logits)
        else:
            adversarial = enhanced.new_zeros(())

        if self.lambda_fm:
            self.ema_discriminator.train()
            with torch.no_grad():
                real_features = self.ema_discriminator(clean)[1]
            self.ema_discriminator.eval()
            fake_features = self.ema_discriminator(enhanced)[1]
            matching = feature_matching_loss(real_features, fake_features)
        else:
            matching = enhanced.new_zeros(())
        return adversarial, matching

    def _validation_gan_losses(self, clean, enhanced):
        real_logits = self._discriminator_module(clean)[0]
        fake_logits = self._discriminator_module(enhanced)[0]
        adversarial = (
            generator_hinge_loss(fake_logits) if self.lambda_adv else enhanced.new_zeros(())
        )
        d_real, d_fake = discriminator_hinge_loss(real_logits, fake_logits)

        if self.lambda_fm:
            real_features = self.ema_discriminator(clean)[1]
            fake_features = self.ema_discriminator(enhanced)[1]
            matching = feature_matching_loss(real_features, fake_features)
        else:
            matching = enhanced.new_zeros(())
        return adversarial, matching, d_real, d_fake

    def _validate_with_ema(self, epoch):
        context = self.ema if self.ema and epoch >= self.ema_start else nullcontext()
        with context:
            return self._validation_epoch(epoch)

    def _step_schedulers(self):
        loss = torch.tensor(
            self.last_validation_reconstruction, device=self.device, dtype=torch.float64
        )
        self.dist.broadcast(loss, src=0)
        self.last_validation_reconstruction = loss.item()
        if self.multires_weight:
            self.generator_scheduler.step(self.last_validation_reconstruction)
            if self.discriminator_scheduler is not None:
                self.discriminator_scheduler.step(self.last_validation_reconstruction)

    def train(self):
        if not self.resume:
            self.init_save_dir(resume=False)
        self.dist.barrier()

        if self.only_validation:
            epoch = max(1, self.start_epoch - 1) if self.resume else self.start_epoch
            self._set_models_to_eval_mode()
            self.dist.barrier()
            if self.rank == 0:
                self._validate_with_ema(epoch)
                self.writer.flush()
            self.dist.barrier()
            return

        for epoch in range(self.start_epoch, self.epochs + 1):
            self._set_models_to_train_mode()
            self._train_epoch(epoch)
            self.dist.barrier()

            is_best = False
            if epoch % self.validation_interval == 0:
                if self.rank == 0:
                    self._set_models_to_eval_mode()
                    score = self._validate_with_ema(epoch)
                    is_best = self._is_best_epoch(
                        score, save_max_metric_score=self.save_max_metric_score
                    )
                self._step_schedulers()

            if self.rank == 0:
                if epoch % self.save_checkpoint_interval == 0 or is_best:
                    self._save_checkpoint(epoch, is_best_epoch=is_best)
                self.writer.flush()
            self.dist.barrier()

    def _train_epoch(self, epoch: int) -> None:
        self.train_dataloader.sampler.set_epoch(epoch)
        gan_active = self.gan_enabled and epoch >= self.adv_start_epoch
        if self.gan_enabled:
            self.discriminator_optimizer.zero_grad(set_to_none=True)

        names = _GENERATOR_METRICS
        if self.loss_balancer is not None:
            names += ("generator_fixed_weight_total",)
        device = torch.device("cuda", self.local_rank)
        totals = {
            name: torch.zeros((), device=device, dtype=torch.float64)
            for name in names + _DISCRIMINATOR_METRICS
        }
        steps = discriminator_steps = 0
        batches = self.train_dataloader
        if self.rank == 0:
            batches = tqdm(batches, desc=f"Training epoch {epoch}")

        for noisy, clean in batches:
            step = self.global_step_counter
            log_gradients = step % self.gradient_log_interval == 0
            noisy = noisy.to(self.local_rank, non_blocking=True)
            clean = clean.to(self.local_rank, non_blocking=True)
            self.optimizer.zero_grad(set_to_none=True)
            with autocast(enabled=self.use_amp, dtype=self.amp_dtype):
                outputs = self.model(noisy)
                del outputs["stage1_native_spec"]

            d_losses, d_norm = {}, None
            if gan_active and step % self.d_update_ratio == 0:
                d_losses, d_norm = self._train_discriminator(
                    clean, outputs["enhanced_waveform"], log_gradients
                )
                if d_losses:
                    discriminator_steps += 1
                    for name, value in d_losses.items():
                        totals[name].add_(value.detach().double())

            losses, g_norm, balance = self._train_generator(
                clean, outputs, gan_active, log_gradients, epoch
            )
            if losses:
                steps += 1
                for name, value in losses.items():
                    totals[name].add_(value.detach().double())
                self._log_train_step(batches, losses, d_losses, g_norm, d_norm, balance)
            self.global_step_counter += 1

        self._log_train_epoch(totals, steps, discriminator_steps, epoch)

    def _backward_discriminator_logits(self, loss, logits, log_gradients):
        finite = self._tensors_are_finite(*logits)
        logit_norm = self._loss_gradient_norm(loss, logits) if log_gradients else None
        self.scaler.scale(loss).backward()
        return finite, logit_norm

    def _train_discriminator(self, clean, enhanced, log_gradients):
        with self.gan_discriminator.no_sync():
            with autocast(enabled=self.use_amp, dtype=self.amp_dtype):
                real_logits = self.gan_discriminator(clean)[0]
                real = discriminator_real_hinge_loss(real_logits)
            real_finite, real_norm = self._backward_discriminator_logits(
                real, real_logits, log_gradients
            )
        with autocast(enabled=self.use_amp, dtype=self.amp_dtype):
            fake_logits = self.gan_discriminator(enhanced.detach())[0]
            fake = discriminator_fake_hinge_loss(fake_logits)
            total = real + fake
        fake_finite, fake_norm = self._backward_discriminator_logits(
            fake, fake_logits, log_gradients
        )
        self.scaler.unscale_(self.discriminator_optimizer)
        norm = self._clip_grad_norm_fp64(self.discriminator_parameters, self.discriminator_clip)
        finite = real_finite & fake_finite & self._tensors_are_finite(real, fake, total, norm)
        losses = {}
        if self._all_ranks_true(finite):
            self.scaler.step(self.discriminator_optimizer)
            self._update_discriminator_ema()
            losses = {
                "discriminator_total": total,
                "discriminator_real": real,
                "discriminator_fake": fake,
            }
            if log_gradients:
                norms = {
                    "Discriminator/ByLoss/real_logits": real_norm,
                    "Discriminator/ByLoss/fake_logits": fake_norm,
                }
                self._reduce_and_log_scalars(norms, "GradNorm", self.global_step_counter)
        self.discriminator_optimizer.zero_grad(set_to_none=True)
        return losses, norm

    def _generator_objective(self, clean, enhanced, gan_active):
        with autocast(enabled=self.use_amp, dtype=self.amp_dtype):
            multires = self._multires_loss(clean, enhanced)
            reconstruction = self.multires_weight * multires
            if gan_active:
                adversarial, matching = self._generator_gan_losses(clean, enhanced)
            else:
                adversarial = matching = reconstruction.new_zeros(())
        raw = (multires, adversarial, matching)
        weighted = (reconstruction, self.lambda_adv * adversarial, self.lambda_fm * matching)
        fixed_total = weighted[0] + weighted[1] + weighted[2]
        if self.loss_balancer is None:
            return _generator_metrics(fixed_total, raw, weighted), {}

        terms = {"multires": multires, "adversarial": adversarial, "feature_matching": matching}
        active = {
            name: terms[name]
            for name in self.loss_balancer.weights
            if gan_active or name == "multires"
        }
        with autocast(enabled=False):
            total, balance = self.loss_balancer.balance(
                active, enhanced, grad_scale=self.scaler.get_scale(), active_names=active.keys()
            )
        metrics = _generator_metrics(total, raw, weighted)
        metrics["generator_fixed_weight_total"] = fixed_total
        return metrics, balance

    def _train_generator(self, clean, outputs, gan_active, log_gradients, epoch):
        enhanced = outputs["enhanced_waveform"]
        losses, balance = self._generator_objective(clean, enhanced, gan_active)
        total = losses["generator_total"]
        if log_gradients:
            fixed_total = losses.get("generator_fixed_weight_total", total)
            norms = self._generator_loss_gradient_norms(losses, fixed_total, outputs["delta_spec"])
            tag = "FixedWeightsByLoss" if self.loss_balancer is not None else "ByLoss"
            self._reduce_and_log_scalars(
                norms, f"GradNorm/Generator/{tag}", self.global_step_counter
            )

        self.scaler.scale(total).backward()
        self.scaler.unscale_(self.optimizer)
        norm = self._clip_grad_norm_fp64(self.generator_parameters, self.clip_grad_norm_value)
        finite = self._tensors_are_finite(
            enhanced,
            outputs["delta_spec"],
            outputs["predicted_spec"],
            losses["reconstruction_total"],
            losses["adversarial_raw"],
            losses["feature_matching_raw"],
            total,
            norm,
            losses["reconstruction_multires_raw"],
        )
        if balance:
            finite &= balance["valid"].bool()
        if not self._all_ranks_true(finite):
            self.optimizer.zero_grad(set_to_none=True)
            if balance:
                self.loss_balancer.discard()
            self.scaler.update()
            return {}, norm, balance

        self.scaler.step(self.optimizer)
        if balance:
            self.loss_balancer.commit()
        self.scaler.update()

        if (
            self.ema
            and epoch >= self.ema_start
            and self.global_step_counter % self.ema_update_every == 0
        ):
            self.ema.update()
        return losses, norm, balance

    def _log_learning_rates(self, step, suffix=""):
        self.writer.add_scalar(
            f"LearningRate/Generator{suffix}", self.optimizer.param_groups[0]["lr"], step
        )
        if self.discriminator_optimizer is not None:
            lr = self.discriminator_optimizer.param_groups[0]["lr"]
            self.writer.add_scalar(f"LearningRate/Discriminator{suffix}", lr, step)

    def _log_train_step(self, batches, losses, d_losses, g_norm, d_norm, balance):
        step = self.global_step_counter
        logged = None
        if step % self.scalar_log_interval == 0:
            if balance:
                self._reduce_and_log_scalars(balance, "LossBalancer", step)
            logged = self._reduce_and_log_scalars(losses | d_losses, "Loss/TrainStep", step)
            norms = {"Generator/TotalPreClip": g_norm}
            if d_losses:
                norms["Discriminator/TotalPreClip"] = d_norm
            self._reduce_and_log_scalars(norms, "GradNorm", step)
            if self.rank == 0:
                self._log_learning_rates(step, suffix="Step")

        if self.rank == 0 and step % self.progress_interval == 0:
            if logged is None:
                g = losses["generator_total"].detach().float()
                d = (
                    d_losses["discriminator_total"].detach().float()
                    if d_losses
                    else g.new_zeros(())
                )
                g_value, d_value = torch.stack((g, d)).cpu().tolist()
            else:
                g_value = logged["generator_total"]
                d_value = logged.get("discriminator_total", 0.0)
            batches.set_postfix(g=f"{g_value:.3f}", d=f"{d_value:.3f}" if d_losses else "n/a")

    def _log_train_epoch(self, totals, steps, discriminator_steps, epoch):
        counts = next(iter(totals.values())).new_tensor([steps, discriminator_steps])
        aggregate = torch.cat((torch.stack(list(totals.values())), counts))
        self.dist.all_reduce(aggregate, op=self.dist.ReduceOp.SUM)
        *values, steps, discriminator_steps = aggregate.cpu().tolist()
        if not steps:
            raise RuntimeError("Training dataloader produced no generator steps")
        if self.rank == 0:
            averages = {}
            for name, value in zip(totals, values, strict=True):
                count = discriminator_steps if name in _DISCRIMINATOR_METRICS else steps
                averages[name] = value / count if count else 0.0
                self.writer.add_scalar(f"Loss/TrainEpoch/{name}", averages[name], epoch)
            self._log_learning_rates(epoch)
            self._write_epoch_log(epoch, "train", averages)

    def _write_epoch_log(self, epoch, phase, averages, suffix=""):
        fields = [f"{name}={value:.6f}" for name, value in averages.items()]
        if suffix:
            fields.append(suffix)
        with open(os.path.join(self.save_dir, "log.txt"), "a") as handle:
            handle.write(f"{epoch} GAN {phase} {' '.join(fields)}\n")

    def _validation_batch(self, model, noisy, clean, gan_active):
        with autocast(enabled=False):
            outputs = model(noisy, stage1_amp_enabled=False)
            enhanced = outputs["enhanced_waveform"]
            stage1 = model.stage1_istft(outputs["stage1_native_spec"], length=noisy.shape[-1])
            reconstruction = self._multires_loss(clean, enhanced)
            if gan_active:
                adversarial, matching, d_real, d_fake = self._validation_gan_losses(clean, enhanced)
            else:
                adversarial = matching = d_real = d_fake = reconstruction.new_zeros(())
            raw = (reconstruction, adversarial, matching)
            metrics = _generator_metrics(reconstruction + adversarial + matching, raw, raw)
            metrics.update(
                discriminator_total=d_real + d_fake,
                discriminator_real=d_real,
                discriminator_fake=d_fake,
            )
        return metrics, stage1, enhanced

    @torch.no_grad()
    def _validation_epoch(self, epoch: int) -> float:
        config = self.visualization_config
        n_samples = int(config["n_samples"])
        model = self._unwrapped_model
        gan_active = self.gan_enabled and epoch >= self.adv_start_epoch
        metric_names = _GENERATOR_METRICS + _DISCRIMINATOR_METRICS
        totals = {
            name: torch.zeros((), device=self.device, dtype=torch.float64) for name in metric_names
        }
        groups = {}
        steps = 0

        for noisy, clean, (name,), (group,) in tqdm(self.valid_dataloader, desc="Validation"):
            noisy, clean = noisy.to(self.local_rank), clean.to(self.local_rank)
            losses, stage1, enhanced = self._validation_batch(model, noisy, clean, gan_active)
            for key, loss in losses.items():
                totals[key].add_(loss.detach().double())
            steps += 1

            clean, noisy, stage1, enhanced = (
                wave[0].float().cpu().numpy() for wave in (clean, noisy, stage1, enhanced)
            )
            samples = groups.setdefault(group, [])
            samples.append((clean, noisy, stage1, enhanced))
            if len(samples) <= n_samples:
                self.spec_audio_visualization(
                    noisy, enhanced, clean, name, epoch, mark=group, stage1=stage1
                )

        if not steps:
            raise RuntimeError("Validation dataloader is empty")
        means = torch.stack(list(totals.values())).div_(float(steps)).cpu().tolist()
        averages = dict(zip(metric_names, means))
        self.last_validation_reconstruction = averages["reconstruction_total"]
        for name, value in averages.items():
            self.writer.add_scalar(f"Loss/Validation/{name}", value, epoch)

        workers = int(config["num_workers"])
        scores = {
            group: self._score_validation_group(
                samples, config["metrics"], epoch, workers, mark=group
            )
            for group, samples in groups.items()
        }
        primary = self._primary_validation_group(scores)
        if primary not in scores:
            raise ValueError(
                f"Primary validation group {primary!r} missing; available={list(scores)}"
            )
        score = scores[primary]
        self._write_epoch_log(
            epoch, "validation", averages, f"primary={primary} si_sdr={score:.6f}"
        )
        return score

    @staticmethod
    def _cpu_state_dict(module):
        if module is None:
            return None
        return {key: value.detach().cpu().clone() for key, value in module.state_dict().items()}

    def _discriminator_checkpoint_metadata(self):
        if not self.gan_enabled:
            return {"family": "disabled", "lambda_adv": 0.0, "lambda_fm": 0.0}
        return {
            "family": "spectral_v1",
            "loss_layout": "spectral_heads_mean_hinge_nested_mean_fm_v2",
            "spectral": self.discriminator_spectral_arguments,
            "objective": {
                "lambda_adv": self.lambda_adv,
                "lambda_fm": self.lambda_fm,
                "d_update_ratio": self.d_update_ratio,
                "adv_start_epoch": self.adv_start_epoch,
                "clip_grad_norm": self.discriminator_clip,
                "learning_rate": self.discriminator_learning_rate,
            },
        }

    def _checkpoint_state(self, epoch):
        model = self._unwrapped_model
        model_state = self._cpu_state_dict(model)
        ema_state = None
        if self.ema:
            ema_state = {
                f"stage2.{name}": tensor.detach().cpu().clone()
                for name, tensor in self.ema.shadow.items()
            }
        export_state = model_state.copy()
        export_uses_ema = bool(self.ema and epoch >= self.ema_start)
        if export_uses_ema:
            export_state.update({key: value.clone() for key, value in ema_state.items()})

        def optional_state(component):
            return component.state_dict() if component is not None else None

        return {
            "generator_family": "factorized_gru",
            "discriminator_metadata": self._discriminator_checkpoint_metadata(),
            "training_loss_metadata": self._training_loss_metadata(),
            "spectral_frontend": model.spectral_frontend,
            "stage1_checkpoint_path": model.stage1_checkpoint_path,
            "epoch": int(epoch),
            "best_score": self.best_score,
            "global_step_counter": self.global_step_counter,
            "model": model_state,
            "discriminator": self._cpu_state_dict(self._discriminator_module),
            "optimizer": self.optimizer.state_dict(),
            "discriminator_optimizer": optional_state(self.discriminator_optimizer),
            "generator_scheduler": self.generator_scheduler.state_dict(),
            "discriminator_scheduler": optional_state(self.discriminator_scheduler),
            "scaler": self.scaler.state_dict(),
            "loss_balancer": optional_state(self.loss_balancer),
            "ema": ema_state,
            "ema_num_updates": self.ema.num_updates if self.ema else 0,
            "ema_decay": self.ema.decay if self.ema else None,
            "ema_discriminator": self._cpu_state_dict(self.ema_discriminator),
            "ema_discriminator_num_updates": self.ema_discriminator_num_updates,
            "ema_discriminator_decay": self.ema_discriminator_decay,
            "inference_model": export_state,
            "inference_model_uses_ema": export_uses_ema,
        }

    def _save_checkpoint(self, epoch: int, is_best_epoch: bool = False) -> None:
        state = self._checkpoint_state(epoch)
        export = state["inference_model"]
        generator = {
            key.removeprefix("stage2."): tensor
            for key, tensor in export.items()
            if key.startswith("stage2.")
        }
        latest_path = self.checkpoints_dir / "latest_model.tar"
        self._atomic_torch_save(state, latest_path)
        self._atomic_torch_save(export, self.checkpoints_dir / f"model_{epoch:04d}.pth")
        self._atomic_torch_save(generator, self.checkpoints_dir / f"generator_{epoch:04d}.pth")
        if is_best_epoch:
            self._atomic_torch_save(state, self.checkpoints_dir / "best_model.tar")
        print(f"Saved hybrid GAN checkpoint for epoch {epoch}: {latest_path}")

    def _training_loss_metadata(self):
        return {
            "reconstruction_config": {
                name: value
                for name, value in self.generator_loss_config.items()
                if name in {"gamma_multires", "multires_ffts"}
            },
            "effective_reconstruction_weights": {"multires": self.multires_weight},
            "gan_enabled": self.gan_enabled,
            "balancer_start_epoch": 1 if self.loss_balancer is not None else None,
            "balancer_warmup": "active_reconstruction" if self.loss_balancer is not None else None,
            "validation_loss_weights": "unit_for_enabled_terms",
            "plateau_scheduler_enabled": bool(self.multires_weight),
        }

    def _check_resume_state(self, checkpoint):
        required = {
            "epoch",
            "best_score",
            "optimizer",
            "scaler",
            "generator_scheduler",
            "global_step_counter",
            "discriminator_metadata",
            "training_loss_metadata",
        }
        if self.gan_enabled:
            required.update(
                {
                    "discriminator",
                    "discriminator_optimizer",
                    "discriminator_scheduler",
                    "ema_discriminator",
                }
            )
        if self.ema:
            required.add("ema")
        missing = sorted(key for key in required if checkpoint.get(key) is None)
        if missing:
            raise RuntimeError(
                "latest_model.tar is not a complete hybrid GAN checkpoint; "
                f"missing={missing}. Use -P for a weights warm-start instead of -R."
            )
        if not isinstance(checkpoint["epoch"], int):
            raise RuntimeError("GAN checkpoint field 'epoch' must be an integer")

        if checkpoint["training_loss_metadata"] != self._training_loss_metadata():
            raise RuntimeError(
                "Checkpoint and training loss configurations differ. "
                "Use the run's loss configuration with -R or load weights with -P."
            )

        saved_balancer = checkpoint.get("loss_balancer")
        if self.loss_balancer is not None and saved_balancer is None:
            raise RuntimeError("Full resume with loss balancing requires saved balancer state.")
        if self.loss_balancer is None and saved_balancer is not None:
            raise RuntimeError(
                "Checkpoint uses loss balancing but config disables it. "
                "Restore its balancing configuration for a full resume."
            )

        expected = self._discriminator_checkpoint_metadata()
        saved = checkpoint["discriminator_metadata"]
        if saved != expected:
            raise RuntimeError(
                "Discriminator checkpoint topology/configuration mismatch: "
                f"saved={saved}, configured={expected}. Use -P for "
                "an intentional generator-only warm start."
            )

    def _resume_checkpoint(self) -> None:
        checkpoint, weights_only, _ = super()._resume_checkpoint()
        if weights_only:
            if self.rank == 0:
                print(
                    "[resume][WARN] Resumed from a weights-only model export; "
                    "GAN discriminator/optimizer state starts fresh."
                )
            return

        self._check_resume_state(checkpoint)
        if self.loss_balancer is not None:
            self.loss_balancer.load_state_dict(checkpoint["loss_balancer"])
        if self.gan_enabled:
            self._discriminator_module.load_state_dict(checkpoint["discriminator"], strict=True)
            self.discriminator_optimizer.load_state_dict(checkpoint["discriminator_optimizer"])
            self.ema_discriminator.load_state_dict(checkpoint["ema_discriminator"], strict=True)
            self.ema_discriminator_num_updates = int(
                checkpoint.get("ema_discriminator_num_updates", 0)
            )
            saved_decay = checkpoint.get("ema_discriminator_decay")
            if saved_decay is not None:
                self.ema_discriminator_decay = float(saved_decay)
            self.discriminator_scheduler.load_state_dict(checkpoint["discriminator_scheduler"])
        self.generator_scheduler.load_state_dict(checkpoint["generator_scheduler"])
        self.global_step_counter = int(checkpoint["global_step_counter"])
        if self.rank == 0:
            print(
                f"Restored training state at global step {self.global_step_counter}; "
                f"GAN={'enabled' if self.gan_enabled else 'disabled'}, "
                f"EMA-D updates={self.ema_discriminator_num_updates}"
            )


__all__ = ["Trainer"]
