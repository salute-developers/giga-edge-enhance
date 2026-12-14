"""Time-domain, spectral and spatial features for speech enhancement."""

import os
from functools import partial

import librosa
import numpy as np
import torch
import torch.nn as nn


def stft(y, n_fft, hop_length, win_length):
    """Return magnitude, phase, real and imaginary STFT components for [B, T] or [B, C, T] audio."""
    num_dims = y.dim()
    assert num_dims == 2 or num_dims == 3, "Only support 2D or 3D Input"

    batch_size = y.shape[0]
    num_samples = y.shape[-1]

    if num_dims == 3:
        y = y.reshape(-1, num_samples)

    complex_stft = torch.stft(
        y,
        n_fft,
        hop_length,
        win_length,
        window=torch.hann_window(win_length, device=y.device),
        return_complex=True,
    )
    _, num_freqs, num_frames = complex_stft.shape
    if num_dims == 3:
        complex_stft = complex_stft.reshape(batch_size, -1, num_freqs, num_frames)

    mag, phase = torch.abs(complex_stft), torch.angle(complex_stft)
    real, imag = complex_stft.real, complex_stft.imag
    return mag, phase, real, imag


def istft(features, n_fft, hop_length, win_length, length=None, input_type="complex"):
    """Synthesize a waveform from complex, real/imaginary or magnitude/phase STFT coefficients."""
    if input_type == "real_imag":
        assert isinstance(features, tuple) or isinstance(features, list)
        real, imag = features
        features = torch.complex(real, imag)
    elif input_type == "complex":
        assert isinstance(features, torch.ComplexType)
    elif input_type == "mag_phase":
        assert isinstance(features, tuple) or isinstance(features, list)
        mag, phase = features
        features = torch.complex(mag * torch.cos(phase), mag * torch.sin(phase))
    else:
        raise NotImplementedError("Only 'real_imag', 'complex', and 'mag_phase' are supported")

    return torch.istft(
        features,
        n_fft,
        hop_length,
        win_length,
        window=torch.hann_window(n_fft, device=features.device),
        length=length,
    )


def mag_phase(complex_tensor):
    mag, phase = torch.abs(complex_tensor), torch.angle(complex_tensor)
    return mag, phase


def db2mag(db):
    """Convert amplitude gain from decibels to a linear factor."""
    return 10.0 ** (db / 20.0)


def add_dither(signal, dither_db=-65):
    """Add zero-mean Gaussian noise at the given amplitude in dBFS."""
    n = len(signal)
    dither_mag = 10.0 ** (dither_db / 20.0)
    return signal + dither_mag * np.random.normal(0.0, 1.0, size=n)


def norm_amplitude(y, scalar=None, eps=1e-6):
    """Return the peak-normalized waveform and the scale used to normalize it."""
    if scalar is None:
        scalar = max(np.max(np.abs(y)), eps)
    return y / scalar, scalar


def tailor_dB_FS(y, target_dB_FS=-25, eps=1e-6):
    """Return the scaled waveform, its original RMS and the gain for the requested dBFS."""
    rms = float(np.sqrt(np.mean(y**2)))
    target_rms = 10.0 ** (target_dB_FS / 20.0)
    scalar = target_rms / max(rms, eps)
    y_scaled = y * scalar
    return y_scaled, rms, scalar


def is_clipped(y, clipping_threshold=0.999):
    """Return True if any sample exceeds 'clipping_threshold' in magnitude."""
    return np.any(np.abs(y) > clipping_threshold)


def load_wav(file, sr=16000):
    if isinstance(file, (list, tuple)) and len(file) == 2:
        return file[-1]
    return librosa.load(os.path.abspath(os.path.expanduser(file)), mono=False, sr=sr)[0]


def load_wav_aug_resample(file, res_type, sr=16000):
    if isinstance(file, (list, tuple)) and len(file) == 2:
        return file[-1]
    y, orig_sr = librosa.load(os.path.abspath(os.path.expanduser(file)), mono=False, sr=None)
    if orig_sr != sr:
        y = librosa.resample(y, orig_sr=orig_sr, target_sr=sr, res_type=res_type)
    return y


def local_hard_clipping(
    x,
    sr=24000,
    num_events_range=(2, 3),
    event_dur_ms_range=(20, 60),
    threshold_range=(0.75, 0.95),
    gain_range=(1.1, 1.6),
):
    x = x.astype(np.float32)
    y = x.copy()
    n_samples = len(x)

    num_events = np.random.randint(*num_events_range)

    for _ in range(num_events):
        event_dur_ms = np.random.uniform(*event_dur_ms_range)
        event_len = int(event_dur_ms * sr / 1000)

        start = np.random.randint(0, max(1, n_samples - event_len))
        end = start + event_len

        gain = np.random.uniform(*gain_range)
        thr = np.random.uniform(*threshold_range)

        seg = y[start:end] * gain
        seg = np.clip(seg, -thr, thr)
        y[start:end] = seg

    return y


def spec_augment_mag(
    spec: torch.Tensor,
    sr=24000,
    hop_length=384,
    num_time_masks=2,
    time_ms_range=(48, 128),
    max_freq_mask_frac=0.0,
):
    if spec.dim() == 4:
        spec = spec.squeeze(1)
    B, F, T = spec.shape
    hop_ms = 1000.0 * hop_length / sr
    t_min, t_max = time_ms_range
    t_min_fr = max(1, int(round(t_min / hop_ms)))
    t_max_fr = max(t_min_fr, int(round(t_max / hop_ms)))

    spec_aug = spec.clone()

    for b in range(B):
        for _ in range(num_time_masks):
            t = torch.randint(t_min_fr, min(t_max_fr, T), (1,)).item()
            t0 = torch.randint(0, max(1, T - t), (1,)).item()
            spec_aug[b, :, t0 : t0 + t] = 1e-2
            spec_aug = spec_aug.clamp_min(1e-4)

    return spec_aug


def spec_augment_mag_tf(
    spec: torch.Tensor,
    sr=24000,
    hop_length=384,
    num_time_masks=2,
    time_ms_range=(48, 128),
    num_freq_masks=2,
    max_freq_mask_frac=0.15,
    min_mag=1e-2,
):
    """Mask time and frequency regions with min_mag and return a [B, F, T] magnitude spectrogram."""
    if spec.dim() == 4:
        spec = spec.squeeze(1)

    B, F, T = spec.shape
    spec_aug = spec.clone()

    hop_ms = 1000.0 * hop_length / sr
    t_min, t_max = time_ms_range
    t_min_fr = min(T, max(1, round(t_min / hop_ms)))
    t_max_fr = max(t_min_fr + 1, min(T, round(t_max / hop_ms)))

    for b in range(B):
        for _ in range(num_time_masks):
            t = torch.randint(t_min_fr, t_max_fr, (1,)).item()
            t0 = torch.randint(0, max(1, T - t), (1,)).item()

            spec_aug[b, :, t0 : t0 + t] = min_mag

        for _ in range(num_freq_masks):
            f = torch.randint(1, max(2, int(F * max_freq_mask_frac)), (1,)).item()
            f0 = torch.randint(0, max(1, F - f), (1,)).item()

            spec_aug[b, f0 : f0 + f, :] = min_mag

    return spec_aug


def rms(y, eps=1e-8):
    """Measure waveform RMS with zero energy for exact silence."""
    del eps
    y = np.asarray(y)
    if y.size == 0:
        return 0.0
    mean_square = np.mean(np.square(y, dtype=np.float64), dtype=np.float64)
    return float(np.sqrt(max(float(mean_square), 0.0)))


def active_rms(
    y,
    frame_len=1024,
    hop=512,
    top_db=40,
    eps=1e-8,
    *,
    rms_fn=rms,
):
    """Compute RMS over frames within top_db of the peak frame RMS."""
    y = np.asarray(y)

    if len(y) < frame_len:
        return rms_fn(y, eps)

    frame_rms = []

    for start in range(0, len(y) - frame_len + 1, hop):
        frame = y[start : start + frame_len]
        frame_rms.append(rms_fn(frame, eps))

    frame_rms = np.asarray(frame_rms)

    max_r = np.max(frame_rms)

    if max_r < eps:
        return 0.0

    active_threshold = max_r * (10 ** (-top_db / 20))
    active = frame_rms[frame_rms >= active_threshold]

    if len(active) == 0:
        return 0.0

    return rms_fn(active, eps)


def scale_to_dbfs(y, target_dbfs, eps=1e-8, *, rms_fn=rms):
    """Return the waveform and gain at the requested RMS level in dBFS."""
    current_rms = rms_fn(y, eps)
    scalar = 10 ** (target_dbfs / 20) / (current_rms + eps)
    return y * scalar, scalar


LEVEL_BANDS = ((0.65, -12, -6), (0.15, -20, -12), (0.12, -6, -3), (0.08, -40, -20))
SNR_BANDS = ((0.25, -15, -5), (0.50, -5, 10), (0.25, 10, 25))


def _sample_band(bands):
    if not bands:
        raise ValueError("Sampling requires at least one probability band")
    p = np.random.rand()
    cumulative = 0.0
    for probability, low, high in bands:
        cumulative += probability
        if p < cumulative:
            break
    return np.random.uniform(low, high)


def sample_target_dbfs(bands=LEVEL_BANDS):
    """Sample the target RMS level in dBFS for a training mixture."""
    return _sample_band(bands)


def sample_snr(bands=SNR_BANDS):
    """Sample the signal-to-noise ratio in dB for a training mixture."""
    return _sample_band(bands)


def prevent_clipping_pair(noisy_y, clean_y, peak=0.99, eps=1e-8, *, threshold=None):
    """Apply the same gain to the mixture and target when the mixture exceeds the peak limit."""
    max_abs = np.max(np.abs(noisy_y))

    if max_abs > (peak if threshold is None else threshold):
        scalar = max_abs / (peak - eps)
        noisy_y = noisy_y / scalar
        clean_y = clean_y / scalar

    return noisy_y, clean_y


def linear_to_dbfs(x, eps=1e-8):
    """Amplitude to dBFS (full scale = 1.0)."""
    return 20.0 * np.log10(np.maximum(x, eps))


def frame_rms_values(y, frame_len=1024, hop=512, eps=1e-8):
    """Per-frame RMS values for dynamic-range analysis."""
    y = np.asarray(y, dtype=np.float64)
    if len(y) < frame_len:
        return np.array([rms(y, eps)], dtype=np.float64)

    values = []
    for start in range(0, len(y) - frame_len + 1, hop):
        values.append(rms(y[start : start + frame_len], eps))
    return np.asarray(values, dtype=np.float64)


def waveform_compliance_metrics(y, sr=24000, eps=1e-8, clip_peak=0.99):
    """Measure waveform level, peaks, crest factor and frame dynamic range."""
    y = np.asarray(y, dtype=np.float64)
    abs_y = np.abs(y)

    r = rms(y, eps)
    peak = float(np.max(abs_y)) if len(y) else 0.0
    frame_rms = frame_rms_values(y, eps=eps)
    active_frames = frame_rms[frame_rms > eps]

    if len(active_frames) >= 2:
        frame_db = linear_to_dbfs(active_frames, eps)
        dynamic_range_db = float(np.percentile(frame_db, 95) - np.percentile(frame_db, 5))
    elif len(active_frames) == 1:
        dynamic_range_db = 0.0
    else:
        dynamic_range_db = 0.0

    return {
        "rms_dbfs": float(linear_to_dbfs(r, eps)),
        "active_rms_dbfs": float(linear_to_dbfs(active_rms(y, eps=eps), eps)),
        "peak_dbfs": float(linear_to_dbfs(peak, eps)),
        "crest_db": float(linear_to_dbfs(peak, eps) - linear_to_dbfs(r, eps)),
        "dynamic_range_db": dynamic_range_db,
        "clip_fraction_099": float(np.mean(abs_y >= 0.99)),
        "clip_fraction_095": float(np.mean(abs_y >= 0.95)),
        "near_peak_fraction_090": float(np.mean(abs_y >= 0.90)),
        "peak_linear": peak,
        "needs_declip": bool(peak > clip_peak),
        "duration_s": float(len(y) / sr),
    }


def aligned_subsample(data_a, data_b, sub_sample_length):
    """Extract the same time interval from two arrays and pad short recordings to the requested length."""
    assert data_a.shape[-1] == data_b.shape[-1], "Inconsistent dataset size."

    if data_a.shape[-1] > sub_sample_length:
        length = data_a.shape[-1]
        start = np.random.randint(length - sub_sample_length + 1)
        end = start + sub_sample_length
        return data_a[..., start:end], data_b[..., start:end]
    elif data_a.shape[-1] < sub_sample_length:
        length = data_a.shape[-1]
        pad_size = sub_sample_length - length
        pad_width = [(0, 0)] * (data_a.ndim - 1) + [(0, pad_size)]
        data_a = np.pad(data_a, pad_width=pad_width, mode="constant", constant_values=0)
        data_b = np.pad(data_b, pad_width=pad_width, mode="constant", constant_values=0)
        return data_a, data_b
    else:
        return data_a, data_b


def subsample(data, sub_sample_length, start_position: int = -1, return_start_position=False):
    """Crop or pad a mono recording, optionally returning the starting sample."""
    assert np.ndim(data) == 1, f"Only support 1D data. The dim is {np.ndim(data)}"
    length = len(data)

    if length > sub_sample_length:
        if start_position < 0:
            start_position = np.random.randint(length - sub_sample_length)
        end = start_position + sub_sample_length
        data = data[start_position:end]
    elif length < sub_sample_length:
        data = np.append(data, np.zeros(sub_sample_length - length, dtype=np.float32))
    else:
        pass

    assert len(data) == sub_sample_length

    if return_start_position:
        return data, start_position
    else:
        return data


def overlap_cat(chunk_list, dim=-1):
    """Join chunks with 50% overlap, averaging the overlapping halves."""
    overlap_output = []
    for i, chunk in enumerate(chunk_list):
        first_half, last_half = torch.split(chunk, chunk.size(-1) // 2, dim=dim)
        if i == 0:
            overlap_output += [first_half, last_half]
        else:
            overlap_output[-1] = (overlap_output[-1] + first_half) / 2
            overlap_output.append(last_half)

    overlap_output = torch.cat(overlap_output, dim=dim)
    return overlap_output


def activity_detector(audio, fs=16000, activity_threshold=0.13, target_level=-25, eps=1e-6):
    """Return the fraction of frames whose smoothed activity exceeds the threshold."""
    audio, _, _ = tailor_dB_FS(audio, target_level)
    window_size = 50
    window_samples = int(fs * window_size / 1000)
    sample_start = 0
    cnt = 0
    prev_energy_prob = 0
    active_frames = 0

    a = -1
    b = 0.2
    alpha_rel = 0.05
    alpha_att = 0.8

    while sample_start < len(audio):
        sample_end = min(sample_start + window_samples, len(audio))
        audio_win = audio[sample_start:sample_end]
        frame_rms = 20 * np.log10(sum(audio_win**2) + eps)
        frame_energy_prob = 1.0 / (1 + np.exp(-(a + b * frame_rms)))

        if frame_energy_prob > prev_energy_prob:
            smoothed_energy_prob = frame_energy_prob * alpha_att + prev_energy_prob * (
                1 - alpha_att
            )
        else:
            smoothed_energy_prob = frame_energy_prob * alpha_rel + prev_energy_prob * (
                1 - alpha_rel
            )

        if smoothed_energy_prob > activity_threshold:
            active_frames += 1
        prev_energy_prob = frame_energy_prob
        sample_start += window_samples
        cnt += 1

    perc_active = active_frames / cnt
    return perc_active


def batch_shuffle_frequency(tensor, indices=None):
    """Permute frequency bins per recording and return the shuffled tensor and its indices."""
    assert tensor.ndim == 4
    batch_size, num_channels, num_freqs, num_frames = tensor.shape

    if not torch.is_tensor(indices):
        indices = torch.stack(
            [torch.randperm(num_freqs, device=tensor.device) for _ in range(batch_size)], dim=0
        )
        indices = indices[:, None, :, None].repeat(1, num_channels, 1, num_frames)

    out = torch.gather(tensor, dim=2, index=indices)
    return out, indices


def drop_band(input, num_groups=2):
    """Divide frequency bins between sample groups, returning [B, C, F // num_groups, T]."""
    batch_size, _, num_freqs, _ = input.shape
    assert (
        batch_size > num_groups
    ), f"Batch size = {batch_size}, num_groups = {num_groups}. The batch size should larger than the num_groups."

    if num_groups <= 1:
        return input

    if num_freqs % num_groups != 0:
        input = input[..., : (num_freqs - (num_freqs % num_groups)), :]
        num_freqs = input.shape[2]

    output = []
    for group_idx in range(num_groups):
        samples_indices = torch.arange(group_idx, batch_size, num_groups, device=input.device)
        freqs_indices = torch.arange(group_idx, num_freqs, num_groups, device=input.device)

        selected_samples = torch.index_select(input, dim=0, index=samples_indices)
        selected = torch.index_select(selected_samples, dim=2, index=freqs_indices)

        output.append(selected)

    return torch.cat(output, dim=0)


class ChannelWiseLayerNorm(nn.LayerNorm):
    """Channel wise layer normalization"""

    def __init__(self, *args, **kwargs):
        super(ChannelWiseLayerNorm, self).__init__(*args, **kwargs)

    def forward(self, x):
        """Normalize the feature axis of [batch, features, time] input."""
        if x.dim() != 3:
            raise RuntimeError("{} accept 3D tensor as input".format(self.__name__))
        x = torch.transpose(x, 1, 2)
        x = super(ChannelWiseLayerNorm, self).forward(x)
        x = torch.transpose(x, 1, 2)
        return x


class DirectionalFeatureComputer(nn.Module):
    def __init__(
        self,
        n_fft,
        win_length,
        hop_length,
        input_features,
        mic_pairs,
        lps_channel,
        use_cos_IPD=True,
        use_sin_IPD=False,
        eps=1e-8,
    ):
        super().__init__()
        self.eps = eps
        self.input_features = input_features

        self.n_fft = n_fft
        self.win_length = win_length
        self.hop_length = hop_length
        self.num_freqs = n_fft // 2 + 1
        self.stft = partial(torch.stft, n_fft=n_fft, win_length=win_length, hop_length=hop_length)
        self.istft = partial(torch.istft, n_fft=n_fft, win_length=win_length, hop_length=hop_length)

        self.mic_pairs = np.array(mic_pairs)
        self.num_mic_pairs = self.mic_pairs.shape[0]
        self.ipd_left = [t[0] for t in mic_pairs]
        self.ipd_right = [t[1] for t in mic_pairs]
        self.use_cos_IPD = use_cos_IPD
        self.use_sin_IPD = use_sin_IPD

        self.lps_channel = lps_channel

        self.directional_feature_dim = 0
        if "LPS" in self.input_features:
            self.directional_feature_dim += self.num_freqs
            self.lps_layer_norm = ChannelWiseLayerNorm(self.num_freqs)

        if "IPD" in self.input_features:
            self.directional_feature_dim += self.num_freqs * self.num_mic_pairs
            if self.use_sin_IPD:
                self.directional_feature_dim += self.num_freqs * self.num_mic_pairs

    def compute_ipd(self, phase):
        """Compute cosine and sine of the phase differences between configured microphone pairs."""
        cos_ipd = torch.cos(phase[:, self.ipd_left] - phase[:, self.ipd_right])
        sin_ipd = torch.sin(phase[:, self.ipd_left] - phase[:, self.ipd_right])
        return cos_ipd, sin_ipd

    def forward(self, magnitude, phase, real, imag):
        """Combine the configured spatial features from channel magnitudes and phases."""
        batch_size, num_channels, num_freqs, num_frames = magnitude.shape

        directional_feature = []
        if "LPS" in self.input_features:
            lps = torch.log(magnitude[:, self.lps_channel, ...] ** 2 + self.eps)
            lps = self.lps_layer_norm(lps)
            directional_feature.append(lps)

        if "IPD" in self.input_features:
            cos_ipd, sin_ipd = self.compute_ipd(phase)
            cos_ipd = cos_ipd.view(batch_size, -1, num_frames)
            sin_ipd = sin_ipd.view(batch_size, -1, num_frames)
            directional_feature.append(cos_ipd)
            if self.use_sin_IPD:
                directional_feature.append(sin_ipd)

        directional_feature = torch.cat(directional_feature, dim=1)

        return directional_feature


class ChannelDirectionalFeatureComputer(nn.Module):
    def __init__(
        self,
        n_fft,
        win_length,
        hop_length,
        input_features,
        mic_pairs,
        lps_channel,
        use_cos_IPD=True,
        use_sin_IPD=False,
        eps=1e-8,
    ):
        super().__init__()
        self.eps = eps
        self.input_features = input_features

        self.stft = partial(stft, n_fft=n_fft, hop_length=hop_length, win_length=win_length)
        self.num_freqs = n_fft // 2 + 1

        self.mic_pairs = np.array(mic_pairs)
        self.num_mic_pairs = self.mic_pairs.shape[0]
        self.ipd_left = [t[0] for t in mic_pairs]
        self.ipd_right = [t[1] for t in mic_pairs]
        self.use_cos_IPD = use_cos_IPD
        self.use_sin_IPD = use_sin_IPD

        self.lps_channel = lps_channel

        self.directional_feature_dim = 0
        if "LPS" in self.input_features:
            self.directional_feature_dim += 1

        if "IPD" in self.input_features:
            self.directional_feature_dim += self.num_mic_pairs
            if self.use_sin_IPD:
                self.directional_feature_dim += self.num_mic_pairs

    def compute_ipd(self, phase):
        """Compute cosine and sine of the phase differences between configured microphone pairs."""
        cos_ipd = torch.cos(phase[:, self.ipd_left] - phase[:, self.ipd_right])
        sin_ipd = torch.sin(phase[:, self.ipd_left] - phase[:, self.ipd_right])
        return cos_ipd, sin_ipd

    def forward(self, y):
        """Extract spatial features and STFT components from multichannel waveforms."""
        batch_size, num_channels, num_samples = y.shape
        y = y.view(-1, num_samples)
        magnitude, phase, real, imag = self.stft(y)
        _, num_freqs, num_frames = phase.shape

        magnitude = magnitude.view(batch_size, num_channels, num_freqs, num_frames)
        phase = phase.view(batch_size, num_channels, num_freqs, num_frames)
        real = real.view(batch_size, num_channels, num_freqs, num_frames)
        imag = imag.view(batch_size, num_channels, num_freqs, num_frames)

        directional_feature = []
        if "LPS" in self.input_features:
            lps = torch.log(magnitude[:, self.lps_channel, ...] ** 2 + self.eps)
            lps = lps[:, None, ...]
            directional_feature.append(lps)

        if "IPD" in self.input_features:
            cos_ipd, sin_ipd = self.compute_ipd(phase)
            directional_feature.append(cos_ipd)

            if self.use_sin_IPD:
                directional_feature.append(sin_ipd)

        directional_feature = torch.cat(directional_feature, dim=1)

        return directional_feature, magnitude, phase, real, imag


def hz_to_bark(hz):
    return 26.81 / (1 + 1960.0 / hz) - 0.53


def bark_to_hz(bark):
    return 1960.0 / (26.81 / (0.53 + bark) - 1)


def bark_filter_bank(num_filters, n_fft, sr, low_freq, high_freq):
    high_freq = high_freq or sr / 2
    assert high_freq <= sr / 2, "highfreq is greater than samplerate/2"

    low_bark = hz_to_bark(low_freq)
    high_bark = hz_to_bark(high_freq)
    barkpoints = np.linspace(low_bark, high_bark, num_filters + 2)
    bin = np.floor((n_fft + 1) * bark_to_hz(barkpoints) / sr)

    print(bin.shape)

    fbank = np.zeros([num_filters, n_fft // 2 + 1])
    for j in range(0, num_filters):
        print(j)
        for i in range(int(bin[j]), int(bin[j + 1])):
            fbank[j, i] = (i - bin[j]) / (bin[j + 1] - bin[j])
        for i in range(int(bin[j + 1]), int(bin[j + 2])):
            fbank[j, i] = (bin[j + 2] - i) / (bin[j + 2] - bin[j + 1])
    return fbank


if __name__ == "__main__":
    fband = bark_filter_bank(56, 512, 16000, 100, 8000)
    print(fband.shape)
