"""Compare exported and PyTorch models on a recording."""

from pathlib import Path

import librosa
import numpy as np
import soundfile as sf
import torch

from core.acoustics.mask import decompress_cIRM

from .validation import check_difference


@torch.no_grad()
def check_recording(
    model_path,
    audio_path,
    acoustics,
    initial_state,
    *,
    reference_model,
    dump_frames=True,
    input_time_axis=None,
):
    """Compare waveforms using a seeded signal or a supplied recording and its SDK fixtures."""
    model_path = Path(model_path)
    if model_path.suffix == ".tflite":
        from .tensorflow_models.runtime import tflite_runner

        signature, inputs, outputs = tflite_runner(model_path.read_bytes())

        def run(feed):
            result = signature(**feed)
            return [result[name] for name in outputs]

    else:
        import onnxruntime as ort

        session = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"])
        inputs = [v.name for v in session.get_inputs()]
        outputs = [v.name for v in session.get_outputs()]

        def run(feed):
            return session.run(outputs, feed)

    discriminative = inputs[0] == "noisy_mag_in"
    sample_rate = acoustics["sr"]
    directory = None
    if audio_path is None:
        waveform = 0.1 * torch.randn(
            1, sample_rate // 2, generator=torch.Generator().manual_seed(0)
        )
        source = "seeded test signal"
    else:
        audio_path = Path(audio_path)
        audio, _ = librosa.load(audio_path, sr=sample_rate, mono=True)
        waveform = torch.from_numpy(audio).unsqueeze(0)
        source = audio_path.name
        model_dir = model_path.stem + ("_tflite" if model_path.suffix == ".tflite" else "")
        directory = model_path.parent / model_dir / audio_path.stem
        directory.mkdir(parents=True, exist_ok=True)
    n_fft = acoustics["n_fft"]
    stft_args = dict(
        n_fft=n_fft,
        hop_length=acoustics["hop_length"],
        win_length=acoustics["win_length"],
        window=torch.hann_window(acoustics["win_length"]),
    )
    spectrum = torch.stft(
        waveform,
        **stft_args,
        return_complex=True,
        pad_mode="reflect" if waveform.size(-1) > n_fft // 2 else "constant",
    )
    magnitude = spectrum.abs().unsqueeze(1)
    features = magnitude if discriminative else torch.view_as_real(spectrum)
    axis = 3 if discriminative else 2
    if discriminative and model_path.suffix == ".tflite":
        features, axis = magnitude.squeeze(1), 2
    if input_time_axis is not None and input_time_axis != axis:
        raise ValueError(f"{inputs[0]} expects time on axis {axis}")

    def dump(name, data):
        np.asarray(data, dtype="<f4").tofile(directory / f"{name}.dump")

    state = [v.detach().numpy() for v in initial_state]
    predictions = []
    start = 0
    while start < spectrum.size(2):
        size = 1 if dump_frames and start < 2 else 10
        size = min(size, spectrum.size(2) - start)
        chunk = features.narrow(axis, start, size).contiguous().numpy()
        feed = dict(zip(inputs, (chunk, *state), strict=True))
        values = run(feed)
        if directory is not None and dump_frames and start < 2:
            frame = spectrum[0, :, start]
            dump(f"1_noisy_real_frame{start}_{sample_rate // 1000}khz", frame.real)
            dump(f"1_noisy_imag_frame{start}_{sample_rate // 1000}khz", frame.imag)
            for name, value in feed.items():
                if discriminative and name == inputs[0]:
                    continue
                prefix = f"step{start + 1}" if discriminative else str(start + 1)
                dump(f"{prefix}_{name}_{sample_rate // 1000}khz", value)
            for name, value in zip(outputs, values, strict=True):
                dump(f"{start + 1}_{name}_{sample_rate // 1000}khz", value)
        state = values[:-1]
        predictions.append(values[-1])
        start += size

    predicted = torch.from_numpy(np.concatenate(predictions, axis=2))
    if discriminative:

        def apply_mask(mask):
            return spectrum * torch.view_as_complex(decompress_cIRM(mask).contiguous())

        predicted_spectrum = apply_mask(predicted)
        reference_spectrum = apply_mask(reference_model(magnitude).permute(0, 2, 3, 1))
        reference = torch.istft(reference_spectrum, **stft_args, length=waveform.size(-1))
    else:
        predicted_spectrum = torch.view_as_complex(predicted.contiguous())
        reference = reference_model(waveform, stage1_amp_enabled=False)["enhanced_waveform"]

    enhanced = torch.istft(predicted_spectrum, **stft_args, length=waveform.size(-1))
    backend = "TFLite" if model_path.suffix == ".tflite" else "ONNX"
    label = f"{backend} vs PyTorch waveform ({source}, {waveform.numel()} samples)"
    maximum, rmse = check_difference(enhanced, reference, label, tolerance=1e-4)
    print(f"{label}: max|Δ| = {maximum:.6e}, RMSE = {rmse:.6e}")
    if directory is not None:
        output = directory / "enhanced.wav"
        sf.write(output, enhanced[0].numpy(), sample_rate, subtype="FLOAT")
        return output
