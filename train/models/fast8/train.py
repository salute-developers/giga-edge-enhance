"""Train Fast8 from clean speech, noise and room impulse responses."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.trainer.launcher import launch
from models.fast8.dataset import Dataset
from models.fast8.model import Model
from models.fast8.trainer import Trainer

if __name__ == "__main__":
    launch(
        Path(__file__).with_name("train_8_fast.toml"),
        dataset_class=Dataset,
        model_class=Model,
        trainer_class=Trainer,
    )
