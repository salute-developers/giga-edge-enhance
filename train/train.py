"""Launch one of the two training recipes."""

import argparse
import os
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Train a 48 kHz speech enhancer.",
        epilog="Use 'python train.py MODEL --help' to see the training options.",
    )
    parser.add_argument("model", choices=("discriminative", "hybrid"))
    parser.add_argument("options", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    args = parser.parse_args()
    recipe = Path(__file__).resolve().parent / "models" / args.model / "train.py"
    os.execv(sys.executable, [sys.executable, str(recipe), *args.options])


if __name__ == "__main__":
    main()
