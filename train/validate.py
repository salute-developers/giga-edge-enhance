"""Score a directory of enhanced WAV files and write one CSV row per recording."""

import argparse
from pathlib import Path

from core.metrics import METRIC_KEYS, REFERENCE_METRICS, EvaluationConfig, evaluate_folder


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--enhanced-dir",
        "--input-dir",
        type=Path,
        required=True,
        help="Directory of WAV files to score, searched recursively.",
    )
    parser.add_argument(
        "--clean-dir", type=Path, help="Aligned clean WAVs with matching relative paths."
    )
    parser.add_argument(
        "--metrics",
        nargs="+",
        choices=METRIC_KEYS,
        help="Default with clean references: estoi pesq sisdr. Without: dnsmos sigmos nisqa.",
    )
    parser.add_argument("--results-csv", type=Path, help="Defaults to ENHANCED_DIR/metrics.csv.")
    parser.add_argument(
        "--sample-rate",
        type=int,
        default=EvaluationConfig.expected_audio_sr,
        help="Expected WAV sample rate in Hz (default: %(default)s).",
    )
    parser.add_argument(
        "--delay-samples",
        type=int,
        default=EvaluationConfig.delay_samples,
        help="Compensate this many samples of enhanced delay for reference metrics.",
    )
    parser.add_argument(
        "--nisqa-segment-seconds",
        type=float,
        default=EvaluationConfig.nisqa_segment_seconds,
        help="Segment length for recordings exceeding NISQA's input limit (default: %(default)s).",
    )
    parser.add_argument(
        "--sigmos-model-dir",
        type=Path,
        default=EvaluationConfig.sigmos_model_dir,
        help="Directory for the SigMOS model weights.",
    )
    args = parser.parse_args()

    defaults = REFERENCE_METRICS if args.clean_dir else EvaluationConfig.metrics
    try:
        config = EvaluationConfig(
            enhanced_dir=args.enhanced_dir,
            clean_dir=args.clean_dir,
            metrics=tuple(args.metrics or defaults),
            results_csv=args.results_csv or args.enhanced_dir / "metrics.csv",
            expected_audio_sr=args.sample_rate,
            delay_samples=args.delay_samples,
            nisqa_segment_seconds=args.nisqa_segment_seconds,
            sigmos_model_dir=args.sigmos_model_dir,
        )
    except ValueError as error:
        parser.error(str(error))
    evaluate_folder(config)
    print(f"Scores saved to {config.results_csv}")


if __name__ == "__main__":
    main()
