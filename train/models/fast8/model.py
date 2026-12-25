"""Predict a complex mask for 8 kHz speech with a full-band LSTM and residual convolutions."""

import torch
from torch import nn
from torch.nn import functional


class SignalNorm(nn.Module):
    """Apply a learned scale and offset to each channel."""

    def __init__(self, *shape):
        super().__init__()
        self.beta = nn.Parameter(torch.zeros(*shape))
        self.gamma = nn.Parameter(torch.ones(*shape))

    def forward(self, x):
        return x * self.gamma + self.beta


class BasicResBlock(nn.Module):
    def __init__(self, channels, kernel_size):
        super().__init__()
        self.conv1 = nn.Conv1d(channels, channels, kernel_size, groups=8)
        self.norm1 = SignalNorm(1, channels, 1)
        self.act1 = nn.ReLU(inplace=True)
        self.conv2 = nn.Conv1d(channels, channels, 1, groups=8)
        self.norm2 = SignalNorm(1, channels, 1)
        self.act2 = nn.ReLU(inplace=True)

    def forward(self, x):
        # Align the skip connection with the centers of the valid convolution windows.
        trim = self.conv1.kernel_size[0] // 2
        residual = x[..., trim:-trim] if trim else x
        x = self.act1(self.norm1(self.conv1(x)) + residual)
        return self.act2(self.norm2(self.conv2(x)) + x)


class Blender(nn.Module):
    def __init__(self, channels, num_freqs):
        super().__init__()
        self.sb_processor = nn.Sequential(BasicResBlock(channels, 1))
        self.blocks = nn.Sequential(
            *(BasicResBlock(2 * channels, size) for size in (1, 3, 1, 3, 1))
        )
        self.final = nn.Conv1d(2 * channels, 2 * num_freqs, 1, groups=2)

    def forward(self, noisy_mag, fb_output):
        # The two three-frame convolutions consume four frames of left context.
        sb_output = self.sb_processor(functional.pad(noisy_mag, (4, 0)))
        features = torch.cat((functional.pad(fb_output, (4, 0)), sb_output), dim=1)
        return self.final(self.blocks(features))


class FullBandLSTM(nn.Module):
    """Process the full-band features along the frame axis."""

    def __init__(self, channels, hidden_size):
        super().__init__()
        self.layer_norm1 = nn.LayerNorm(channels)
        self.layer_norm2 = nn.LayerNorm(channels)
        self.sequence_model = nn.LSTM(channels, hidden_size, num_layers=2, batch_first=True)
        self.fc_output_layer = nn.Linear(hidden_size, channels)
        self.activate_function = nn.ReLU(inplace=True)

    def forward(self, x):
        self.sequence_model.flatten_parameters()
        x = self.layer_norm1(x.transpose(1, 2))
        x, _ = self.sequence_model(x)
        x = self.activate_function(self.fc_output_layer(x))
        return self.layer_norm2(x).transpose(1, 2)


class Model(nn.Module):
    def __init__(
        self, num_freqs, fb_model_hidden_size, sequence_model, fb_output_activate_function
    ):
        super().__init__()
        if sequence_model != "LSTM" or fb_output_activate_function != "ReLU":
            raise ValueError("Fast8 requires an LSTM with ReLU output activation.")
        channels = num_freqs - 1
        self.aligner = nn.Conv1d(num_freqs, channels, 1)
        self.fb_model = FullBandLSTM(channels, fb_model_hidden_size)
        self.sigmoid = nn.Sigmoid()
        self.fb_norm = SignalNorm(1, 1, num_freqs, 1)
        self.blender = Blender(channels, num_freqs)

    def forward(self, noisy_mag):
        """Map [batch, 1, bins, frames] magnitudes to [batch, 2, bins, frames] masks."""
        batch, _, bins, frames = noisy_mag.shape
        features = self.sigmoid(self.aligner(self.fb_norm(noisy_mag).squeeze(1)))
        mask = self.blender(features, self.fb_model(features))
        return mask.reshape(batch, bins, 2, frames).permute(0, 2, 1, 3).contiguous()
