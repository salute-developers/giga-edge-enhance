"""Train the residual generator with the pretrained discriminative enhancer."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.trainer.launcher import launch
from models.hybrid.dataset import Dataset
from models.hybrid.model import Model
from models.hybrid.trainer import Trainer

if __name__ == "__main__":
    launch(
        Path(__file__).with_name("train_48_hybrid.toml"),
        dataset_class=Dataset,
        model_class=Model,
        trainer_class=Trainer,
    )
