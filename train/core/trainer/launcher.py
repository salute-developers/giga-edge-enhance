"""Launch distributed training and restore experiments from checkpoints."""

import argparse
import datetime
import os
import random
import re
import sys
from pathlib import Path

import numpy as np
import toml
import torch
import torch.distributed as dist
from torch.utils.data import DataLoader, DistributedSampler

from core.dataset.dns_validation import Dataset as ValidationDataset

torch.multiprocessing.set_sharing_strategy("file_system")


def _build_trainer(
    rank, config, resume, only_validation, dataset_class, model_class, trainer_class
):
    seed = config["meta"]["seed"]
    torch.manual_seed(seed)
    np.random.seed(seed)
    random.seed(seed)
    torch.cuda.set_device(rank)
    torch.set_float32_matmul_precision(config["meta"].get("float32_matmul_precision", "medium"))

    # Other ranks wait while rank 0 runs validation.
    dist.init_process_group(backend="nccl", timeout=datetime.timedelta(hours=2))
    global_rank = dist.get_rank()
    config["meta"]["global_rank"] = global_rank
    if not resume:
        run_name = [None]
        if global_rank == 0:
            run_name[0] = f"_{datetime.date.today():%Y_%m_%d}_{config['meta']['experiment_name']}"
        if dist.get_world_size() > 1:
            dist.broadcast_object_list(run_name, src=0)
        config["meta"]["experiment_name"] = run_name[0]
    print(f"Global rank {global_rank} initialized on local CUDA device {rank}.")

    training = config["train_dataset"]
    train_dataset = dataset_class(**training["args"])
    sampler = DistributedSampler(
        train_dataset, rank=global_rank, shuffle=True, seed=training.get("sampler_seed", seed)
    )
    train_dataloader = DataLoader(train_dataset, sampler=sampler, **training["dataloader"])

    validation = config["validation_dataset"]
    valid_dataloader = DataLoader(
        ValidationDataset(**validation["args"]),
        num_workers=0,
        batch_size=1,
    )

    build_model = getattr(model_class, "for_resume", model_class) if resume else model_class
    model = build_model(**config["model"]["args"])
    # AdamW must reference the same parameters that DDP will train.
    model = model.cuda(rank)
    if global_rank == 0:
        print(model)

    trainable_parameters = [p for p in model.parameters() if p.requires_grad]
    if not trainable_parameters:
        raise RuntimeError("The configured model has no trainable parameters.")
    optimizer_config = config["optimizer"]
    optimizer = torch.optim.AdamW(
        trainable_parameters,
        lr=optimizer_config["lr"],
        betas=(optimizer_config["beta1"], optimizer_config["beta2"]),
        eps=optimizer_config.get("eps", 1e-8),
        weight_decay=optimizer_config.get("weight_decay", 0.0),
    )

    # Single-stage trainers take a criterion. The GAN builds its own losses.
    criterion_kwargs = {}
    if "loss_function" in config:
        from core import loss

        criterion = config["loss_function"]
        criterion_kwargs["loss_function"] = getattr(loss, criterion["name"])(**criterion["args"])

    return trainer_class(
        dist=dist,
        rank=rank,
        config=config,
        resume=resume,
        only_validation=only_validation,
        model=model,
        optimizer=optimizer,
        train_dataloader=train_dataloader,
        validation_dataloader=valid_dataloader,
        **criterion_kwargs,
    )


def _resume_directory(resume, save_dir, label):
    if isinstance(resume, str):
        path = Path(resume).expanduser()
        directory = save_dir / path if path.name == resume.rstrip(os.sep) else path
        if not directory.is_dir():
            raise ValueError(f"Run directory does not exist: {directory}")
        return directory.resolve()

    run_name = re.compile(r"_\d{4}_\d{2}_\d{2}_" + re.escape(label))
    matches = sorted(p for p in save_dir.glob("_*") if run_name.fullmatch(p.name) and p.is_dir())
    if not matches:
        raise ValueError(
            f"No run matching {label!r} in {save_dir}. Use --resume PATH for another location."
        )
    if len(matches) > 1:
        names = ", ".join(p.name for p in matches)
        raise ValueError(f"Multiple runs match {label!r}: {names}. Select one with --resume PATH.")
    return matches[0]


def _run_config(args, default_config):
    config_path = (args.configuration or default_config).expanduser().resolve()
    config = toml.load(str(config_path))
    parts = [args.exp_name] if args.version is None else [args.version, args.exp_name]
    if any(not part or part in (".", "..") or Path(part).name != part for part in parts):
        raise ValueError("The experiment name and version must each be a single directory name.")
    label = "_".join(parts)

    if args.resume:
        save_dir = Path(config["meta"]["save_dir"]).expanduser()
        directory = _resume_directory(args.resume, save_dir, label)
        checkpoints = directory / "checkpoints"
        by_name = args.resume == directory.name
        if not (checkpoints / "latest_model.tar").is_file():
            if not by_name or not any(checkpoints.glob("model_[0-9]*.pth")):
                raise ValueError(
                    f"No full training checkpoint at {checkpoints / 'latest_model.tar'}."
                )
        if args.configuration is None:
            snapshot = max(
                directory.glob("config.resume-*.toml"), default=directory / "config.toml"
            )
            if snapshot.is_file():
                config = toml.load(str(snapshot))
                config_path = Path(config["meta"].get("config_path", snapshot))
            elif not by_name:
                raise ValueError(
                    f"No saved configuration in {directory}. Supply the training TOML with -C."
                )
        if Path(config["meta"]["save_dir"]).expanduser().resolve() != directory.parent.resolve():
            config["meta"]["save_dir"] = str(directory.parent.resolve())
        label = directory.name

    meta = config["meta"]
    meta["experiment_name"] = label
    meta["config_path"] = str(config_path)
    meta["preloaded_model_path"] = (
        None if args.resume else args.preloaded_model_path or meta.get("preloaded_model_path")
    )
    return config


def launch(default_config, *, dataset_class, model_class, trainer_class):
    recipe = default_config.parent.name
    parser = argparse.ArgumentParser(description=f"Train the {recipe} model")
    parser.add_argument(
        "--gpus", type=int, metavar="N", help="Number of GPUs on this machine (default: 1)."
    )
    parser.add_argument(
        "-C",
        "--configuration",
        "--config",
        type=Path,
        help="Recipe settings (*.toml). Defaults to the saved config on resume.",
    )
    checkpoint = parser.add_mutually_exclusive_group()
    checkpoint.add_argument(
        "-R",
        "--resume",
        nargs="?",
        const=True,
        metavar="RUN",
        help="Resume the matching experiment, or select its directory explicitly.",
    )
    checkpoint.add_argument("-P", "--preloaded_model_path", help="Model weights for a warm start.")
    parser.add_argument("-V", "--only_validation", action="store_true", help="Only run validation.")
    parser.add_argument("--exp_name", default=recipe, help="Experiment name.")
    parser.add_argument(
        "--version", help="Experiment version to include in the run name, e.g. v001."
    )
    args = parser.parse_args()

    if args.gpus is not None and args.gpus < 1:
        parser.error("--gpus must be a positive integer.")
    if "LOCAL_RANK" not in os.environ:
        os.execv(
            sys.executable,
            [
                sys.executable,
                "-m",
                "torch.distributed.run",
                f"--nproc-per-node={args.gpus or 1}",
                "--rdzv-backend=c10d",
                "--rdzv-endpoint=127.0.0.1:0",
                "--local-addr=127.0.0.1",
                *sys.argv,
            ],
        )
    if args.gpus is not None and args.gpus != int(os.environ["LOCAL_WORLD_SIZE"]):
        parser.error("--gpus must match the number of local workers started by torchrun.")

    try:
        configuration = _run_config(args, default_config)
    except ValueError as error:
        parser.error(str(error))
    try:
        trainer = _build_trainer(
            int(os.environ["LOCAL_RANK"]),
            configuration,
            bool(args.resume),
            args.only_validation,
            dataset_class,
            model_class,
            trainer_class,
        )
        trainer.train()
    finally:
        if dist.is_initialized():
            dist.destroy_process_group()
