"""Recurrent sequence layers for streaming PyTorch inference."""

import torch
import torch.nn as nn


class StreamingSequenceModel(nn.Module):
    """Two single-layer GRUs with an explicit stacked hidden state."""

    def __init__(
        self,
        input_size: int,
        hidden_size: int,
        output_size: int,
        num_layers: int = 2,
        output_activate_function: str | None = "Tanh",
    ):
        super().__init__()
        if num_layers != 2:
            raise ValueError("The streaming sequence model requires two GRU layers")
        self.hidden_size = hidden_size
        self.num_layers = num_layers
        self.layer_norm1 = nn.LayerNorm(input_size)
        self.layer_norm2 = nn.LayerNorm(output_size)
        self.gru_0 = nn.GRU(input_size, hidden_size)
        self.gru_1 = nn.GRU(hidden_size, hidden_size)
        self.fc_output_layer = nn.Linear(hidden_size, output_size)
        if output_activate_function == "Tanh":
            self.activate_function = nn.Tanh()
        elif output_activate_function == "ReLU":
            self.activate_function = nn.ReLU(inplace=True)
        elif output_activate_function == "PReLU":
            self.activate_function = nn.PReLU()
        elif output_activate_function is None:
            self.activate_function = nn.Identity()
        else:
            raise ValueError(f"Unknown activation: {output_activate_function}")

    def init_state(self, batch_size: int, device: torch.device):
        return torch.zeros(
            self.num_layers, batch_size, self.hidden_size, device=device, dtype=torch.float32
        )

    def forward(self, x: torch.Tensor, state: torch.Tensor | None = None):
        if state is None:
            state = self.init_state(x.size(0), x.device)
        x_btf = self.layer_norm1(x.permute(0, 2, 1).contiguous())
        x_tbf = x_btf.permute(1, 0, 2).contiguous()
        out0, h0 = self.gru_0(x_tbf, state[0].unsqueeze(0))
        out1, h1 = self.gru_1(out0, state[1].unsqueeze(0))
        y_tbf = self.activate_function(self.fc_output_layer(out1))
        y_tbf = self.layer_norm2(y_tbf)
        y = y_tbf.permute(1, 2, 0).contiguous()
        new_state = torch.stack([h0.squeeze(0), h1.squeeze(0)], dim=0)
        return y, new_state
