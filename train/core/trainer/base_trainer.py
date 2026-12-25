"""Training, validation and checkpoint management shared by both recipes."""

import os
import shutil
from contextlib import nullcontext
from datetime import datetime, timezone
from functools import partial
from inspect import getfile
from pathlib import Path

import librosa
import librosa.display
import matplotlib.pyplot as plt
import numpy as np
import toml
import torch
from joblib import Parallel, delayed
from rich import print
from rich.console import Console
from torch.cuda.amp import GradScaler
from torch.nn.parallel import DistributedDataParallel
from torch.utils.tensorboard import SummaryWriter

from core.acoustics.feature import istft, stft
from core.acoustics.utils import transform_pesq_range
from core.metrics import training as metrics
from core.utils import load_training_checkpoint, prepare_empty_dir

plt.switch_backend("agg")
console = Console()


class EMA:
    """Track exponential moving averages of model parameters and buffers."""

    def __init__(
        self, model: torch.nn.Module, decay: float = 0.999, *, device: str = "cpu"
    ) -> None:
        if not 0.0 <= decay < 1.0:
            raise ValueError("decay must be in [0, 1).")
        self.decay = decay
        self.device = torch.device(device)
        self.model = model

        self.shadow = {
            n: p.detach().to(self.device).clone()
            for n, p in model.named_parameters()
            if p.requires_grad
        }
        self.buffer_shadow = {
            n: b.detach().to(self.device).clone() for n, b in model.named_buffers()
        }

        self.backup = {}

    @torch.no_grad()
    def reset_from_model(self):
        for name, parameter in self.model.named_parameters():
            if name in self.shadow:
                self.shadow[name].copy_(parameter)
        for name, buffer in self.model.named_buffers():
            self.buffer_shadow[name].copy_(buffer)

    @torch.no_grad()
    def update(self) -> None:
        for n, p in self.model.named_parameters():
            if not p.requires_grad:
                continue
            s = self.shadow[n]
            s.mul_(self.decay).add_(p.to(self.device), alpha=1.0 - self.decay)
        for n, b in self.model.named_buffers():
            s = self.buffer_shadow[n]
            s.copy_(b.to(self.device))

    def __enter__(self):
        self._swap_in()
        return self

    def __exit__(self, *_):
        self._restore()

    def _swap_in(self):
        self.backup = {}
        for n, p in self.model.named_parameters():
            if n in self.shadow:
                self.backup[n] = p.data.clone()
                p.data.copy_(self.shadow[n].to(p.device))
        for n, b in self.model.named_buffers():
            self.backup[n] = b.data.clone()
            b.data.copy_(self.buffer_shadow[n].to(b.device))

    def _restore(self):
        for n, p in self.model.named_parameters():
            if n in self.backup:
                p.data.copy_(self.backup[n].to(p.device))
        for n, b in self.model.named_buffers():
            if n in self.backup:
                b.data.copy_(self.backup[n].to(b.device))
        self.backup.clear()


class BaseTrainer:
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
        *,
        amp_dtype=torch.float16,
    ):
        # Buffer broadcasts are disabled for the composite model with frozen frontend buffers.
        self.model = DistributedDataParallel(
            model.cuda(rank), device_ids=[rank], broadcast_buffers=False
        )
        self.optimizer = optimizer
        self.loss_function = loss_function

        self.dist = dist
        self.local_rank = int(rank)
        self.rank = dist.get_rank() if dist.is_initialized() else self.local_rank
        self.device = next(self.model.parameters()).device

        torch.backends.cudnn.enabled = config["meta"]["cudnn_enable"]

        self.use_amp = config["meta"]["use_amp"]
        self.amp_dtype = amp_dtype
        self.scaler = GradScaler(enabled=self.use_amp and self.amp_dtype == torch.float16)

        self.acoustic_config = config["acoustics"]
        self.sample_rate = config["acoustics"]["sr"]
        self.n_fft = self.acoustic_config["n_fft"]
        self.hop_length = self.acoustic_config["hop_length"]
        win_length = self.acoustic_config["win_length"]

        self.torch_stft = partial(
            stft, n_fft=self.n_fft, hop_length=self.hop_length, win_length=win_length
        )
        self.torch_istft = partial(
            istft, n_fft=self.n_fft, hop_length=self.hop_length, win_length=win_length
        )
        self.librosa_stft = partial(
            librosa.stft, n_fft=self.n_fft, hop_length=self.hop_length, win_length=win_length
        )
        self.librosa_istft = partial(
            librosa.istft, hop_length=self.hop_length, win_length=win_length
        )

        self.prune_config = config["trainer"]["pruning"]
        self.train_config = config["trainer"]["train"]
        self.epochs = self.train_config["epochs"]
        self.save_checkpoint_interval = self.train_config["save_checkpoint_interval"]
        self.clip_grad_norm_value = self.train_config["clip_grad_norm_value"]
        assert (
            self.save_checkpoint_interval >= 1
        ), "Check the 'save_checkpoint_interval' parameter in the config. It should be large than one."

        self.validation_config = config["trainer"]["validation"]
        self.validation_interval = self.validation_config["validation_interval"]
        self.save_max_metric_score = self.validation_config["save_max_metric_score"]
        assert (
            self.validation_interval >= 1
        ), "Check the 'validation_interval' parameter in the config. It should be large than one."

        self.visualization_config = config["trainer"]["visualization"]

        self.start_epoch = 1
        self.best_score = -np.inf if self.save_max_metric_score else np.inf
        self.save_dir = (
            Path(config["meta"]["save_dir"]).expanduser().absolute()
            / config["meta"]["experiment_name"]
        )
        self.checkpoints_dir = self.save_dir / "checkpoints"
        self.logs_dir = self.save_dir / "logs"
        self.save_dir = self.save_dir.as_posix()

        self.resume = resume
        self.config = config
        self.valid_scores = {}
        ema_cfg = self.config.get("ema", {})
        self.ema = None
        if ema_cfg and (self.rank == 0 or not ema_cfg.get("rank0_only", False)):
            device = self.device if ema_cfg.get("device") == "cuda" else "cpu"
            self.ema = EMA(self.model, decay=ema_cfg.get("decay", 0.999), device=device)
            self.ema_start = ema_cfg.get("start_epoch", 0)
            self.ema_update_every = max(1, ema_cfg.get("update_every", 1))
        if resume:
            self._resume_checkpoint()

        self.only_validation = only_validation

        if config["meta"]["preloaded_model_path"]:
            self._preload_model(Path(config["meta"]["preloaded_model_path"]))
            if self.ema:
                self.ema.reset_from_model()

        if self.rank == 0:
            self._print_networks([self.model])

    def init_save_dir(self, resume=False):
        if not resume:
            exists = torch.zeros((), dtype=torch.int32, device=self.device)
            if self.rank == 0:
                try:
                    Path(self.save_dir).mkdir(parents=True, exist_ok=False)
                except FileExistsError:
                    exists.fill_(1)
            if self.dist.is_initialized():
                self.dist.broadcast(exists, src=0)
            if exists.item():
                raise FileExistsError(f"Experiment directory already exists: {self.save_dir}")

        if self.rank == 0:
            prepare_empty_dir([self.checkpoints_dir, self.logs_dir], resume=self.resume)

            config_text = toml.dumps(self.config)
            self._save_run_config(config_text)
            self.writer = SummaryWriter(self.logs_dir.as_posix(), max_queue=5, flush_secs=30)
            self.writer.add_text(
                tag="Configuration", text_string=f"<pre>  \n{config_text}  \n</pre>", global_step=1
            )
            if resume:
                return

            print("The configurations are as follows: ")
            print(self.config)

            self._snapshot_recipe()

    def _save_run_config(self, config_text):
        directory = Path(self.save_dir)
        path = directory / "config.toml"
        if path.exists():
            previous = max(directory.glob("config.resume-*.toml"), default=path)
            if previous.read_text(encoding="utf-8") == config_text:
                return
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            path = directory / f"config.resume-{timestamp}.toml"

        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            temporary.write_text(config_text, encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _snapshot_recipe(self):
        """Keep the package layout so a saved recipe can import its dependencies."""
        library_dir = Path(__file__).resolve().parents[1]
        project_dir = library_dir.parent
        recipe_dir = Path(getfile(type(self))).resolve().parent
        sources = [project_dir / "requirements.txt"]
        sources.extend((project_dir / "models").glob("*.py"))
        sources.extend(library_dir.rglob("*.py"))
        for directory in {project_dir / "models" / "quality48", recipe_dir}:
            sources.extend(directory.glob("*.py"))
            sources.extend(directory.glob("*.toml"))

        destination = Path(self.save_dir) / "code"
        for source in sources:
            target = destination / source.relative_to(project_dir)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)

    @staticmethod
    def _is_state_dict_like(d):
        from collections import OrderedDict

        return isinstance(d, (dict, OrderedDict)) and all(
            isinstance(k, str) and isinstance(v, torch.Tensor) for k, v in d.items()
        )

    @staticmethod
    def _extract_state_dict_from_ckpt(ckpt):
        """Extract model weights from a checkpoint and strip the DDP prefix."""
        from collections import OrderedDict

        if BaseTrainer._is_state_dict_like(ckpt):
            sd = ckpt
        elif isinstance(ckpt, (dict, OrderedDict)):
            if "model" in ckpt and isinstance(ckpt["model"], (dict, OrderedDict)):
                sd = ckpt["model"]
            elif "state_dict" in ckpt and isinstance(ckpt["state_dict"], (dict, OrderedDict)):
                sd = ckpt["state_dict"]
            elif "net" in ckpt and isinstance(ckpt["net"], (dict, OrderedDict)):
                sd = ckpt["net"]
            elif BaseTrainer._is_state_dict_like(ckpt):
                sd = ckpt
            else:
                keys = list(ckpt.keys())[:10]
                raise KeyError(f"Could not find model state in checkpoint. Keys: {keys}")
        else:
            raise TypeError(f"Unsupported checkpoint content: {type(ckpt)}")

        return {(k[7:] if k.startswith("module.") else k): v for k, v in sd.items()}

    def _preload_model(self, model_path):
        model_path = model_path.expanduser().resolve()
        state = self._extract_state_dict_from_ckpt(load_training_checkpoint(model_path))
        self.model.module.load_state_dict(state, strict=True)
        if self.rank == 0:
            print(f"Model preloaded successfully from {model_path}.")

    def _resume_checkpoint(self):
        """Restore the full checkpoint or fall back to the latest epoch weights."""
        from collections import OrderedDict

        self.init_save_dir(resume=True)

        tar_path = (self.checkpoints_dir / "latest_model.tar").expanduser().absolute()
        weights_only = False
        if tar_path.exists():
            ckpt_path = tar_path
        else:
            pths = [
                p
                for p in self.checkpoints_dir.glob("model_*.pth")
                if p.stem.removeprefix("model_").isdigit()
            ]
            if not pths:
                raise FileNotFoundError(f"No checkpoint found in {self.checkpoints_dir}")
            ckpt_path = max(pths, key=lambda p: int(p.stem.removeprefix("model_")))
            self.start_epoch = int(ckpt_path.stem.removeprefix("model_")) + 1
            weights_only = True

        self.dist.barrier()

        ckpt = load_training_checkpoint(ckpt_path)

        sd = self._extract_state_dict_from_ckpt(ckpt)
        target = (
            self.model.module
            if isinstance(self.model, torch.nn.parallel.DistributedDataParallel)
            else self.model
        )
        target.load_state_dict(sd, strict=True)
        print(f"[resume] model loaded from {ckpt_path.name}.")

        if isinstance(ckpt, (dict, OrderedDict)):
            if "epoch" in ckpt and isinstance(ckpt["epoch"], int):
                self.start_epoch = ckpt["epoch"] + 1
            if "best_score" in ckpt:
                self.best_score = ckpt["best_score"]

        if not weights_only and isinstance(ckpt, (dict, OrderedDict)) and "optimizer" in ckpt:
            self.optimizer.load_state_dict(ckpt["optimizer"])
            print("[resume] optimizer loaded.")
        else:
            print(
                "[resume] no optimizer in checkpoint (weights-only or absent). Using fresh optimizer."
            )

        if isinstance(ckpt, dict) and ckpt.get("scaler") and self.scaler.is_enabled():
            self.scaler.load_state_dict(ckpt["scaler"])
            print("[resume] AMP scaler loaded.")

        if self.ema:
            self.ema.reset_from_model()
        if self.ema and self.config["ema"].get("resume_ema", True) and ckpt.get("ema") is not None:
            ema_src = ckpt["ema"]
            restored = 0
            for n, t in list(self.ema.shadow.items()):
                value = ema_src.get(n, ema_src.get(n.removeprefix("module.")))
                if isinstance(value, torch.Tensor) and value.shape == t.shape:
                    t.copy_(value)
                    restored += 1
            print(f"[resume] EMA restored {restored}/{len(self.ema.shadow)} tensors.")
        elif self.ema:
            print("[resume] EMA initialized from the restored model.")

        if hasattr(self, "lr_scheduler") and hasattr(self, "start_epoch"):
            try:
                self.lr_scheduler.last_epoch = max(self.start_epoch - 1, 0)
                print(f"[resume] scheduler.last_epoch = {self.lr_scheduler.last_epoch}")
            except Exception as e:
                print(f"[resume][WARN] scheduler not aligned: {e}")

        if self.rank == 0:
            print(f"Model checkpoint loaded. Training will begin at epoch {self.start_epoch}.")

    @staticmethod
    def _atomic_torch_save(payload, path: Path) -> None:
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            torch.save(payload, temporary)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _save_checkpoint(self, epoch, is_best_epoch=False):
        """Save the run state and epoch weights, plus the best checkpoint when requested."""
        name = self.save_dir.strip("/").split("/")[-1]
        print(f"\t Saving {epoch} epoch {name} checkpoint...")

        state_dict = {
            "epoch": epoch,
            "best_score": self.best_score,
            "optimizer": self.optimizer.state_dict(),
            "scaler": self.scaler.state_dict(),
            "ema": (
                {name: value.cpu() for name, value in self.ema.shadow.items()} if self.ema else None
            ),
        }

        if isinstance(self.model, torch.nn.parallel.DistributedDataParallel):
            state_dict["model"] = self.model.module.state_dict()
        else:
            state_dict["model"] = self.model.state_dict()

        self._atomic_torch_save(state_dict, self.checkpoints_dir / "latest_model.tar")

        self._atomic_torch_save(
            state_dict["model"], self.checkpoints_dir / f"model_{epoch:04d}.pth"
        )

        if is_best_epoch:
            print(f"\t :smiley: Found a best score in the {epoch} epoch, saving...")
            self._atomic_torch_save(state_dict, self.checkpoints_dir / "best_model.tar")

    def _is_best_epoch(self, score, save_max_metric_score=True):
        """Check if the current model got the best metric score"""
        if save_max_metric_score and score >= self.best_score:
            self.best_score = score
            return True
        elif not save_max_metric_score and score <= self.best_score:
            self.best_score = score
            return True
        else:
            return False

    @staticmethod
    def _print_networks(models: list):
        print(f"This project contains {len(models)} models, the number of the parameters is: ")

        params_of_all_networks = 0
        for idx, model in enumerate(models, start=1):
            params_of_network = 0
            for param in model.parameters():
                params_of_network += param.numel()

            print(f"\tNetwork {idx}: {params_of_network / 1e6} million.")
            params_of_all_networks += params_of_network

        print(f"The amount of parameters in the project is {params_of_all_networks / 1e6} million.")

    def _set_models_to_train_mode(self):
        self.model.train()

    def _set_models_to_eval_mode(self):
        self.model.eval()

    def _primary_validation_group(self, scores) -> str:
        primary = self.config["validation_dataset"].get("primary_speech_type")
        if primary:
            return primary
        if len(scores) == 1:
            return next(iter(scores))
        directories = self.config["validation_dataset"]["args"].get("dataset_dir_list")
        if directories:
            return Path(directories[0]).expanduser().absolute().name
        raise ValueError(
            "validation_dataset.primary_speech_type is required when "
            f"the validation TSV contains multiple groups: {list(scores)}"
        )

    def spec_audio_visualization(self, noisy, enhanced, clean, name, epoch, mark="", stage1=None):
        sr = self.sample_rate
        waveforms = {
            "Noisy": np.asarray(noisy),
            "Stage1": None if stage1 is None else np.asarray(stage1),
            "Enhanced": np.asarray(enhanced),
            "Clean": np.asarray(clean),
        }
        for label, waveform in waveforms.items():
            if waveform is None:
                continue
            self.writer.add_audio(
                f"Audio/{mark}/{name}/{label}",
                np.clip(waveform, -1.0, 1.0)[np.newaxis, :],
                epoch,
                sample_rate=sr,
            )

        visible = [
            (label, waveform) for label, waveform in waveforms.items() if waveform is not None
        ]
        fig, axes = plt.subplots(len(visible), 1, figsize=(8, 2.6 * len(visible)))
        axes = np.atleast_1d(axes)
        for axis, (label, waveform) in zip(axes, visible):
            magnitude, _ = librosa.magphase(self.librosa_stft(waveform))
            axis.set_title(
                f"{label} | "
                f"mean: {np.mean(magnitude):.3f}, "
                f"std: {np.std(magnitude):.3f}, "
                f"max: {np.max(magnitude):.3f}, "
                f"min: {np.min(magnitude):.3f}"
            )
            librosa.display.specshow(
                librosa.amplitude_to_db(magnitude, ref=np.max),
                cmap="magma",
                y_axis="linear",
                x_axis="time",
                ax=axis,
                sr=sr,
                hop_length=self.hop_length,
            )
        plt.tight_layout()
        self.writer.add_figure(f"Spectrogram/{mark}/{name}", fig, epoch)
        plt.close(fig)

    def metrics_visualization(
        self, noisy_list, clean_list, enhanced_list, metrics_list, epoch, num_workers=10, mark=""
    ):
        """Log mean evaluation scores for noisy and enhanced audio."""
        assert (
            "STOI" in metrics_list and "WB_PESQ" in metrics_list
        ), "'STOI' and 'WB_PESQ' must be exist."
        assert "SI_SDR" in metrics_list, "'SI_SDR' must be exist"

        for i in metrics_list:
            assert (
                i in metrics.REGISTERED_METRICS.keys()
            ), f"{i} is not registered, please check 'util.metrics' file."

        stoi_mean = 0.0
        wb_pesq_mean = 0.0
        si_sdr_mean = 0.0
        mean_metrics = {}
        for metric_name in metrics_list:
            sr_src = self.config["validation_dataset"]["args"]["sr"]
            sr_dst = self.config["validation_dataset"]["test_sr"]
            cache_key = (mark, metric_name)
            if cache_key not in self.valid_scores:
                score_on_noisy = Parallel(n_jobs=num_workers)(
                    delayed(metrics.REGISTERED_METRICS[metric_name])(ref, est, sr_src, sr_dst)
                    for ref, est in zip(clean_list, noisy_list)
                )
                self.valid_scores[cache_key] = score_on_noisy
            else:
                score_on_noisy = self.valid_scores[cache_key]
            score_on_enhanced = Parallel(n_jobs=num_workers)(
                delayed(metrics.REGISTERED_METRICS[metric_name])(ref, est, sr_src, sr_dst)
                for ref, est in zip(clean_list, enhanced_list)
            )

            mean_score_on_noisy = np.mean(score_on_noisy)
            mean_score_on_enhanced = np.mean(score_on_enhanced)
            self.writer.add_scalars(
                f"{mark}_Validation/{metric_name}",
                {"Noisy": mean_score_on_noisy, "Enhanced": mean_score_on_enhanced},
                epoch,
            )
            mean_metrics[metric_name] = (mean_score_on_noisy, mean_score_on_enhanced)

            if metric_name == "STOI":
                stoi_mean = mean_score_on_enhanced

            if metric_name == "WB_PESQ":
                wb_pesq_mean = transform_pesq_range(mean_score_on_enhanced)

            if metric_name == "SI_SDR":
                si_sdr_mean = mean_score_on_enhanced

        with open(self.save_dir + "/log.txt", "a") as f:
            to_write = " | ".join([f"{k}: {v[0]:.3f}" for k, v in mean_metrics.items()])
            f.write(f"{epoch} {mark}/Noisy: {to_write}")

            to_write = " | ".join([f"{k}: {v[1]:.3f}" for k, v in mean_metrics.items()])
            f.write(f" {mark}/Enhanced: {to_write}\n")

        return (stoi_mean + wb_pesq_mean) / 2, stoi_mean, wb_pesq_mean, si_sdr_mean

    def train(self):
        for epoch in range(self.start_epoch, self.epochs + 1):
            if self.only_validation and self.rank == 0:
                self._set_models_to_eval_mode()
                with self.ema if self.ema and epoch >= self.ema_start else nullcontext():
                    metric_score = self._validation_epoch(epoch)

                if self._is_best_epoch(
                    metric_score, save_max_metric_score=self.save_max_metric_score
                ):
                    self._save_checkpoint(epoch, is_best_epoch=True)

                continue

            self._set_models_to_train_mode()
            self._train_epoch(epoch)

            if (
                self.rank == 0
                and self.save_checkpoint_interval != 0
                and (epoch % self.save_checkpoint_interval == 0)
            ):
                self._save_checkpoint(epoch)

            if self.rank == 0 and (epoch % self.validation_interval == 0):
                self._set_models_to_eval_mode()
                with self.ema if self.ema and epoch >= self.ema_start else nullcontext():
                    metric_score = self._validation_epoch(epoch)

                if self._is_best_epoch(
                    metric_score, save_max_metric_score=self.save_max_metric_score
                ):
                    self._save_checkpoint(epoch, is_best_epoch=True)

    def _train_epoch(self, epoch):
        raise NotImplementedError

    def _validation_epoch(self, epoch):
        raise NotImplementedError
