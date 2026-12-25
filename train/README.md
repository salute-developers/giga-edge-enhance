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

All recipes use the [RNNoise training data](https://github.com/xiph/rnnoise#training). Run `prepare_data.py` once to download clean speech, background noise, foreground noise and measured room impulse responses. It writes 48 kHz mono WAVs and shared lists in `data/lists/`. Allow disk space for both the original downloads and the prepared audio.

```sh
python prepare_data.py
```

The script splits each PCM stream into 10-second clips. For validation it reserves up to 24 speech clips and 12 clips from each noise stream, spread across the source files. It mixes the reserved clips at 0, 5, 10 and 15 dB SNR and writes paired PCM16 WAVs to `data/validation/`. This split is by time segment. The concatenated sources do not identify individual speakers or recording sessions.

If you already have the four files listed in [sources.toml](data/sources.toml), use `python prepare_data.py --source-dir /path/to/rnnoise`. For your own dataset, set `clean_dataset`, `noise_dataset` and `rir_dataset` to text files with one path per line. Use a tab-separated `pairs_file` with columns `noisy_path`, `clean_path` and `group` for validation.

### `fast8` (8 kHz)

`fast8` resamples the shared recordings to 8 kHz during loading. The [training config](models/fast8/fast8.toml) uses 600 examples per GPU. Reduce `train_dataset.dataloader.batch_size` if needed.

```sh
python train.py fast8 --gpus 1 --version v001
```

Every 10 epochs, `fast8` validates the exponential moving average (EMA) of the weights. It ranks checkpoints by the mean of STOI and normalized PESQ-WB, resampling to 16 kHz for PESQ-WB. The epoch `.pth` files contain the regular weights. The full `.tar` checkpoints also include the EMA weights and optimizer state.

### `quality48` and `hybrid48` (48 kHz)

```sh
python train.py quality48 --gpus 1 --version v001
```

To fine-tune, pass a saved checkpoint and the [tuning config](models/quality48/tuning_quality48.toml). Codec augmentation requires FFmpeg.

```sh
python train.py quality48 --gpus 1 --version tune_v001 \
    -C models/quality48/tuning_quality48.toml -P path/to/model.pth
```

Set `model.args.stage1_checkpoint` in the [`hybrid48` config](models/hybrid48/hybrid48.toml) to your `quality48` `.pth` checkpoint.

```sh
python train.py hybrid48 --gpus 1 --version v001
```

### Resume or validate a run

For any recipe, repeat the training command with the same version and `--resume`, omitting `-P`. For a run saved under a previous recipe name, pass `--resume path/to/run`. Add `--only_validation` to evaluate the saved run without training.

## Inference

Pass the path to your trained PyTorch weights with `--checkpoint`. Replace `data/validation/noisy` with your audio folder, or run `python prepare_data.py` to download the example dataset.

```sh
python inference.py fast8 --checkpoint path/to/fast8.pth --input-dir data/validation/noisy --output-dir outputs/fast8
python inference.py quality48 --checkpoint path/to/quality48.pth --input-dir data/validation/noisy --output-dir outputs/quality48
python inference.py hybrid48 --checkpoint path/to/hybrid48.pth --input-dir data/validation/noisy --output-dir outputs/hybrid48
```

For ONNX inference, build the SDK CLI with ONNX support. Use `hybrid48` or `quality48` for 48 kHz output and `fast8` for 8 kHz output.

```sh
python infer_onnx.py --model hybrid48 --input data/validation/noisy --output outputs/sdk
python infer_onnx.py --model fast8 --input data/validation/noisy --output outputs/sdk_fast8
```

## Validation

Clean references must match the enhanced files in relative path, sample rate and length. For `fast8`, use the 8 kHz references written by `prepare_data.py`. The standalone evaluator uses PESQ-NB at 8 kHz.

```sh
# fast8 (ESTOI, PESQ-NB, SI-SDR)
python validate.py --sample-rate 8000 --enhanced-dir outputs/fast8 --clean-dir data/validation/clean_8k

# 48 kHz with references (ESTOI, PESQ-WB, SI-SDR)
python validate.py --enhanced-dir outputs/hybrid48 --clean-dir data/validation/clean

# Without references (DNSMOS, SigMOS, NISQA)
python validate.py --enhanced-dir outputs/hybrid48 --results-csv outputs/hybrid48/mos.csv
```

For SDK CLI output, compensate for the 16 ms delay when computing ESTOI, PESQ and SI-SDR. Use 128 samples at 8 kHz and 768 samples at 48 kHz. PyTorch output needs no delay compensation. MOS metrics use the full output.

```sh
python validate.py --sample-rate 8000 --enhanced-dir outputs/sdk_fast8 --clean-dir data/validation/clean_8k \
    --delay-samples 128

python validate.py --enhanced-dir outputs/sdk --clean-dir data/validation/clean \
    --delay-samples 768 --metrics estoi pesq sisdr dnsmos sigmos nisqa \
    --results-csv outputs/sdk/metrics.csv
```

The default report is `metrics.csv` in the enhanced folder. MOS weights download on first use. [NISQA weights](https://github.com/gabrielmittag/NISQA#paper-and-license) are licensed under CC BY-NC-SA 4.0.

## Conversion

Start JupyterLab with `python -m jupyterlab`. Open a notebook, set `checkpoint_path` and `config_path` in the first code cell, then run all cells. `hybrid48` checkpoints must contain both stages.

| Model | ONNX | TFLite FP32 |
|---|---|---|
| `quality48` | [Notebook](conversion/quality48_onnx.ipynb) | [Notebook](conversion/quality48_tflite.ipynb) |
| `hybrid48` | [Notebook](conversion/hybrid48_onnx.ipynb) | [Notebook](conversion/hybrid48_tflite.ipynb) |

Each notebook compares the export against PyTorch and saves the model in `conversion/exports/`.
