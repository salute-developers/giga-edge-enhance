"""Train the 48 kHz discriminative enhancer from clean, noise and RIR lists."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.trainer.launcher import launch
from models.quality48.dataset import Dataset
from models.quality48.model import Model
from models.quality48.trainer import Trainer

if __name__ == "__main__":
    launch(
        Path(__file__).with_name("quality48.toml"),
        dataset_class=Dataset,
        model_class=Model,
        trainer_class=Trainer,
    )
