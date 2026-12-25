"""Distributed training, checkpointing and validation for the hybrid model."""

from pathlib import Path

import numpy as np
import torch
from joblib import Parallel, delayed
from torch.cuda.amp import GradScaler
from torch.nn.parallel import DistributedDataParallel

from core.metrics import training as validation_metrics
from core.trainer.base_trainer import BaseTrainer as AudioZenBaseTrainer
from core.utils import load_training_checkpoint as load_checkpoint


def _score_validation_sample(
    reference,
    noisy,
    stage1,
    enhanced,
    metric_names,
    sample_rate,
    target_sample_rate,
):
    """Evaluate every requested metric while each waveform is in one worker."""
    scores = {}
    for metric_name in metric_names:
        metric = validation_metrics.REGISTERED_METRICS[metric_name]
        scores[metric_name] = (
            metric(reference, noisy, sample_rate, target_sample_rate),
            metric(reference, stage1, sample_rate, target_sample_rate),
            metric(reference, enhanced, sample_rate, target_sample_rate),
        )
    return scores


class GeneratorEMA:
    """Track trainable generator parameters on-device with the torch_ema warm-up schedule."""

    def __init__(self, module, decay, device):
        self.decay = float(decay)
        if not 0.0 <= self.decay < 1.0:
            raise ValueError("EMA decay must be in [0, 1)")
        self.device = torch.device(device)
        self.num_updates = 0
        parameters = {name: p for name, p in module.named_parameters() if p.requires_grad}
        self._parameters = tuple(parameters.values())
        self.shadow = {
            name: p.detach().to(self.device, copy=True) for name, p in parameters.items()
        }
        self._averages = tuple(self.shadow.values())

    @torch.no_grad()
    def update(self):
        self.num_updates += 1
        decay = min(self.decay, (1 + self.num_updates) / (10 + self.num_updates))
        torch._foreach_mul_(self._averages, decay)
        torch._foreach_add_(self._averages, self._parameters, alpha=1.0 - decay)

    @torch.no_grad()
    def reset_from_model(self):
        torch._foreach_copy_(self._averages, self._parameters)
        self.num_updates = 0

    @torch.no_grad()
    def restore(self, state, *, strict):
        """Use live weights for parameters absent from a weights-only checkpoint."""
        self.num_updates = 0
        state = state if isinstance(state, dict) else {}
        prefixes = ("", "module.", "stage2.", "module.stage2.")
        missing = []
        for (name, average), parameter in zip(self.shadow.items(), self._parameters):
            keys = (prefix + name for prefix in prefixes)
            source = next((state[key] for key in keys if key in state), None)
            if not isinstance(source, torch.Tensor) or source.shape != average.shape:
                missing.append(name)
                source = parameter
            average.copy_(source)
        if strict and missing:
            raise RuntimeError(
                "EMA-G state is incomplete or incompatible; missing=" + str(missing[:10])
            )
        return len(self.shadow) - len(missing)

    @torch.no_grad()
    def __enter__(self):
        self._backup = [p.clone() for p in self._parameters]
        torch._foreach_copy_(self._parameters, self._averages)
        return self

    @torch.no_grad()
    def __exit__(self, *_):
        torch._foreach_copy_(self._parameters, self._backup)
        del self._backup


class BaseTrainer(AudioZenBaseTrainer):
    """Set up distributed training and restore the hybrid model and generator EMA."""

    def __init__(
        self,
        dist,
        rank,
        config,
        resume,
        only_validation,
        model,
        optimizer,
    ):
        self.local_rank = int(rank)
        self.global_rank = int(config.get("meta", {}).get("global_rank", rank))
        preloaded_model_path = config.get("meta", {}).get("preloaded_model_path")

        # Defer checkpoint loading until DDP and generator EMA have been initialized.
        base_config = dict(config, meta={**config["meta"], "preloaded_model_path": None})
        base_config.pop("ema", None)
        super().__init__(
            dist,
            rank,
            base_config,
            False,
            only_validation,
            model,
            loss_function=None,
            optimizer=optimizer,
        )

        self.rank = self.global_rank
        self.config = config
        self.resume = bool(resume)

        ema_config = config.get("ema") or {}
        self.ema_start = int(ema_config.get("start_epoch", 0))
        self.ema_update_every = max(1, int(ema_config.get("update_every", 1)))
        if ema_config:
            self.ema = GeneratorEMA(
                self._unwrapped_model.stage2,
                decay=ema_config.get("decay", 0.999),
                device=torch.device("cuda", self.local_rank),
            )

        amp_dtype_name = str(config.get("meta", {}).get("amp_dtype", "float16")).strip().lower()
        amp_dtype_aliases = {
            "float16": torch.float16,
            "fp16": torch.float16,
            "half": torch.float16,
            "bfloat16": torch.bfloat16,
            "bf16": torch.bfloat16,
        }
        if amp_dtype_name not in amp_dtype_aliases:
            raise ValueError("meta.amp_dtype must be one of: float16, fp16, " "bfloat16, bf16")
        self.amp_dtype = amp_dtype_aliases[amp_dtype_name]
        scaler_enabled = bool(self.use_amp and self.amp_dtype == torch.float16)
        scaler_init = float(config.get("meta", {}).get("amp_init_scale", 65536.0))
        if scaler_init <= 0:
            raise ValueError("meta.amp_init_scale must be positive")
        self.scaler = GradScaler(
            enabled=scaler_enabled,
            init_scale=scaler_init,
        )
        if self.global_rank == 0:
            precision = str(self.amp_dtype).removeprefix("torch.") if self.use_amp else "float32"
            stage1_precision = str(self._unwrapped_model.stage1_amp_dtype).removeprefix("torch.")
            print(
                f"Hybrid precision: Stage1={stage1_precision}, "
                f"Stage2/GAN={precision}; "
                f"GradScaler {'enabled' if scaler_enabled else 'disabled'}"
            )

        if self.resume:
            self._resume_checkpoint()
        elif preloaded_model_path:
            self._preload_model(Path(preloaded_model_path))

    def _print_networks(self, models):
        if self.global_rank == 0:
            AudioZenBaseTrainer._print_networks(models)

    @property
    def _unwrapped_model(self):
        if isinstance(self.model, DistributedDataParallel):
            return self.model.module
        return self.model

    def _preload_model(self, model_path: Path) -> None:
        """Warm-start either a complete composite model or generator export."""
        model_path = model_path.expanduser().absolute()
        if not model_path.is_file():
            raise FileNotFoundError(f"Preloaded model does not exist: {model_path}")
        checkpoint = load_checkpoint(model_path)
        state = self._extract_state_dict_from_ckpt(checkpoint)

        model = self._unwrapped_model
        is_composite = any(key.startswith("stage1.") for key in state)
        deferred = not model._composite_weights_loaded
        if deferred and not is_composite:
            raise ValueError("Deferred Stage 1 requires a full composite checkpoint")
        if is_composite:
            target = model
        else:
            state = {model._strip_generator_prefixes(key): value for key, value in state.items()}
            target = model.stage2
        allow_partial = self.config.get("meta", {}).get("allow_partial_preload", False)
        missing, unexpected = target.load_state_dict(state, strict=deferred or not allow_partial)
        if missing and len(missing) == len(target.state_dict()):
            raise RuntimeError(f"No compatible tensors in preloaded model {model_path}")
        if self.ema:
            self.ema.reset_from_model()
        if self.rank == 0:
            print(
                f"Preloaded {'composite model' if is_composite else 'generator'} "
                f"from {model_path}; missing={len(missing)}, "
                f"unexpected={len(unexpected)}"
            )

    def _restore_generator_ema(self, checkpoint, *, strict: bool) -> None:
        if not self.ema:
            return
        if not self.config.get("ema", {}).get("resume_ema", True):
            self.ema.reset_from_model()
            if self.rank == 0:
                print("[resume] EMA-G reset from live weights by configuration.")
            return

        restored = self.ema.restore(checkpoint.get("ema"), strict=strict)
        self.ema.num_updates = int(checkpoint.get("ema_num_updates", 0))
        saved_decay = checkpoint.get("ema_decay")
        if saved_decay is not None:
            self.ema.decay = float(saved_decay)

        if self.rank == 0:
            if restored:
                print(
                    f"[resume] EMA-G restored {restored}/{len(self.ema.shadow)} "
                    f"parameters on {self.ema.device}; "
                    f"updates={self.ema.num_updates}."
                )
            else:
                print("[resume] EMA-G initialized from loaded live weights.")

    def _resume_checkpoint(self):
        """Restore the two-stage generator, its optimizer and its EMA state."""
        self.init_save_dir(resume=True)
        if self.dist.is_available() and self.dist.is_initialized():
            self.dist.barrier()

        tar_path = (self.checkpoints_dir / "latest_model.tar").absolute()
        weights_only = False
        if tar_path.is_file():
            checkpoint_path = tar_path
        else:
            candidates = sorted(self.checkpoints_dir.glob("model_*.pth"))
            if not candidates:
                raise FileNotFoundError(f"No checkpoint found in {self.checkpoints_dir}")
            checkpoint_path = candidates[-1]
            weights_only = True

        checkpoint = load_checkpoint(checkpoint_path)
        if not isinstance(checkpoint, dict):
            raise TypeError(f"Unsupported checkpoint content: {type(checkpoint)}")
        generator_family = checkpoint.get("generator_family")
        if generator_family not in (None, "factorized_gru"):
            raise RuntimeError(
                f"Checkpoint generator family {generator_family!r} is not "
                "compatible with the configured GRU generator"
            )
        model = self._unwrapped_model
        expected_frontend = model.spectral_frontend
        checkpoint_frontend = checkpoint.get("spectral_frontend")
        if not weights_only and checkpoint_frontend != expected_frontend:
            raise RuntimeError(
                "Checkpoint spectral frontend "
                f"{checkpoint_frontend!r} is not compatible with "
                f"{expected_frontend!r}. Use -P for an intentional Stage-2 "
                "warm start; do not resume optimizer state across the "
                "Hamming/waveform-bridge to direct-Hann architecture change."
            )
        state = self._extract_state_dict_from_ckpt(checkpoint)
        model.load_state_dict(state, strict=True)
        if "stage1_checkpoint_path" in checkpoint:
            model.stage1_checkpoint_path = checkpoint["stage1_checkpoint_path"]

        if weights_only:
            try:
                self.start_epoch = int(checkpoint_path.stem.rsplit("_", 1)[1]) + 1
            except (IndexError, ValueError):
                self.start_epoch = 1
                if self.rank == 0:
                    print("[resume][WARN] Could not infer epoch from filename.")
        else:
            if isinstance(checkpoint.get("epoch"), int):
                self.start_epoch = checkpoint["epoch"] + 1
            if "best_score" in checkpoint:
                self.best_score = checkpoint["best_score"]

            if checkpoint.get("optimizer") is not None:
                self.optimizer.load_state_dict(checkpoint["optimizer"])
            scaler_state = checkpoint.get("scaler")
            if scaler_state:
                self.scaler.load_state_dict(scaler_state)
            elif self.scaler.is_enabled() and self.rank == 0:
                print(
                    "[resume][WARN] Checkpoint has no active GradScaler state; "
                    "starting the configured FP16 scaler from its initial scale."
                )

        self._restore_generator_ema(checkpoint, strict=not weights_only)

        if weights_only and hasattr(self, "lr_scheduler"):
            self.lr_scheduler.last_epoch = max(self.start_epoch - 1, 0)
        if self.rank == 0:
            print(
                f"[resume] Model restored from {checkpoint_path}; " f"next epoch={self.start_epoch}"
            )
        return checkpoint, weights_only, checkpoint_path

    def _score_validation_group(self, samples, metrics_list, epoch, num_workers, mark):
        """Log all configured metrics and return enhanced SI-SDR for model selection."""
        required = {"STOI", "WB_PESQ", "SI_SDR"}
        if not required.issubset(metrics_list):
            raise ValueError(f"Validation metrics must include {sorted(required)}")
        sample_rate = self.config["validation_dataset"]["args"]["sr"]
        target_sample_rate = self.config["validation_dataset"]["test_sr"]
        sample_scores = Parallel(n_jobs=num_workers)(
            delayed(_score_validation_sample)(
                *sample, metrics_list, sample_rate, target_sample_rate
            )
            for sample in samples
        )
        signals = ("Noisy", "Stage1", "Enhanced")
        means = {}
        for metric_name in metrics_list:
            means[metric_name] = {
                signal: float(np.mean([scores[metric_name][i] for scores in sample_scores]))
                for i, signal in enumerate(signals)
            }
            self.writer.add_scalars(f"Metrics/{mark}/{metric_name}", means[metric_name], epoch)

        with open(self.save_dir + "/log.txt", "a") as handle:
            fields = [f"{epoch} {mark}"]
            for signal in signals:
                scores = " | ".join(
                    f"{name}: {values[signal]:.3f}" for name, values in means.items()
                )
                fields.append(f"{signal.lower()}: {scores}")
            handle.write(" ".join(fields) + "\n")
        return means["SI_SDR"]["Enhanced"]


__all__ = ["BaseTrainer", "GeneratorEMA"]
