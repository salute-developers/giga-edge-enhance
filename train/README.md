<h1>
  <a href="https://github.com/salute-developers/giga-edge-enhance#gh-light-mode-only"><img src="../enhance_logo.svg" alt="GigaEdge Enhance" width="180"></a>
  <a href="https://github.com/salute-developers/giga-edge-enhance#gh-dark-mode-only"><img src="../web/apps/site/static/img/enhance-logo-dark.svg" alt="GigaEdge Enhance" width="180"></a>
</h1>

Run commands from `train/` with Python 3.12. Inference and conversion work on CPU. Training requires Linux and NVIDIA GPUs with CUDA and NCCL.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

## Training

Both recipes use the [RNNoise training data](https://github.com/xiph/rnnoise#training). Run `prepare_data.py` once to download clean speech, background noise, foreground noise and measured room impulse responses. It writes 48 kHz mono WAVs and generates the lists used by both training configs in `data/lists/`. Allow disk space for both the original downloads and the prepared audio.

```sh
python prepare_data.py
python train.py discriminative --gpus 1 --version v001
```

The script splits each PCM stream into 10-second clips. For validation it reserves up to 24 speech clips and 12 clips from each noise stream, spread across the source files. It mixes the reserved clips at 0, 5, 10 and 15 dB SNR and writes paired PCM16 WAVs to `data/validation/`. This split is by time segment. The concatenated sources do not identify individual speakers or recording sessions.

If you already have the four files listed in [sources.toml](data/sources.toml), use `python prepare_data.py --source-dir /path/to/rnnoise`. For your own dataset, set `clean_dataset`, `noise_dataset` and `rir_dataset` to text files with one path per line. Use a tab-separated `pairs_file` with columns `noisy_path`, `clean_path` and `group` for validation.

To fine-tune, pass a saved checkpoint and the [tuning config](models/discriminative/tuning_48_discriminative.toml). Codec augmentation requires FFmpeg.

```sh
python train.py discriminative --gpus 1 --version tune_v001 \
    -C models/discriminative/tuning_48_discriminative.toml -P path/to/model.pth
```

Set `model.args.stage1_checkpoint` in the [hybrid config](models/hybrid/train_48_hybrid.toml) to your discriminative `.pth` checkpoint.

```sh
python train.py hybrid --gpus 1 --version v001
```

To resume, repeat the training command with the same version and `--resume`, omitting `-P`. Add `--only_validation` to evaluate the saved run without training.

## Inference

Pass the path to your trained PyTorch weights with `--checkpoint`. Replace `data/validation/noisy` with your audio folder, or run `python prepare_data.py` to download the example dataset.

```sh
python inference.py discriminative --checkpoint path/to/discriminative.pth --input-dir data/validation/noisy --output-dir outputs/discriminative
python inference.py hybrid --checkpoint path/to/hybrid.pth --input-dir data/validation/noisy --output-dir outputs/hybrid
```

For ONNX inference, build the SDK CLI with ONNX support. The CLI loads `hybrid48` or `quality48` from the SDK's `models/` directory.

```sh
python infer_onnx.py --model hybrid48 --input data/validation/noisy --output outputs/sdk
```

## Validation

Score 48 kHz WAVs. Clean references must match the enhanced files in relative path, sample rate and length.

```sh
# With references (ESTOI, WB-PESQ, SI-SDR)
python validate.py --enhanced-dir outputs/hybrid --clean-dir data/validation/clean

# Without references (DNSMOS, SigMOS, NISQA)
python validate.py --enhanced-dir outputs/hybrid --results-csv outputs/hybrid/mos.csv
```

For 48 kHz SDK CLI output, compensate for the 768-sample (16 ms) delay when computing ESTOI, PESQ-WB and SI-SDR. The MOS metrics use the full output. Use the original clean files as references.

```sh
python validate.py --enhanced-dir outputs/sdk --clean-dir data/validation/clean \
    --delay-samples 768 --metrics estoi pesq sisdr dnsmos sigmos nisqa \
    --results-csv outputs/sdk/metrics.csv
```

The default report is `metrics.csv` in the enhanced folder. MOS weights download on first use. [NISQA weights](https://github.com/gabrielmittag/NISQA#paper-and-license) are licensed under CC BY-NC-SA 4.0.

## Conversion

Start JupyterLab with `python -m jupyterlab`. Open a notebook, set `checkpoint_path` and `config_path` in the first code cell, then run all cells. Hybrid checkpoints must contain both stages.

| Model | ONNX | TFLite FP32 |
|---|---|---|
| Discriminative | [Notebook](conversion/discriminative_48khz_onnx.ipynb) | [Notebook](conversion/discriminative_48khz_tflite.ipynb) |
| Hybrid | [Notebook](conversion/hybrid_48khz_onnx.ipynb) | [Notebook](conversion/hybrid_48khz_tflite.ipynb) |

Each notebook compares the export against PyTorch and saves the model in `conversion/exports/`.
