"""Balance waveform-loss gradients without changing the model's forward pass."""

import math
from collections.abc import Mapping

import torch


class WaveformLossBalancer:
    """Balance loss gradients by their EMA norms at the enhanced waveform.

    Call commit after a successful optimizer step and discard after a skipped step.
    Only losses with positive target weights participate.
    """

    def __init__(
        self,
        weights: dict[str, float],
        ema_decay: float = 0.999,
        total_norm: float = 1.0,
        epsilon: float = 1e-12,
        dist=None,
    ):
        if not isinstance(weights, Mapping) or not weights:
            raise ValueError("Balancer weights must be a nonempty mapping")
        if any(not isinstance(name, str) or not name for name in weights):
            raise ValueError("Balancer loss names must be nonempty strings")
        self._weights = {}
        for name, value in sorted(weights.items()):
            value = float(value)
            if not math.isfinite(value) or value < 0:
                raise ValueError("weight " + name + " must be finite and nonnegative")
            if value > 0:
                self._weights[name] = value
        if not self._weights:
            raise ValueError("At least one balancer weight must be positive")
        try:
            self._weight_sum = math.fsum(self._weights.values())
        except OverflowError as error:
            raise ValueError("The sum of balancer weights must be finite") from error
        if not math.isfinite(self._weight_sum):
            raise ValueError("The sum of balancer weights must be finite")
        self.ema_decay = float(ema_decay)
        if not math.isfinite(self.ema_decay) or not 0.0 <= self.ema_decay < 1.0:
            raise ValueError("ema_decay must satisfy 0 <= ema_decay < 1")
        self.total_norm = self._positive_finite(total_norm, "total_norm")
        self.epsilon = self._positive_finite(epsilon, "epsilon")
        for name, value in (("total_norm", self.total_norm), ("epsilon", self.epsilon)):
            represented = torch.tensor(value, dtype=torch.float32)
            if not torch.isfinite(represented) or represented <= 0:
                raise ValueError(name + " must be representable as positive float32")
        self.dist = dist
        self._ema_norms = {}
        self._num_updates = 0
        self._pending: dict | None = None

    @staticmethod
    def _positive_finite(value, name):
        value = float(value)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(name + " must be finite and positive")
        return value

    @property
    def weights(self):
        return dict(self._weights)

    @property
    def num_updates(self):
        return self._num_updates

    def config_metadata(self):
        return {
            "version": 1,
            "domain": "enhanced_waveform",
            "norm": "mean_per_example_l2",
            "weights": self.weights,
            "ema_decay": self.ema_decay,
            "total_norm": self.total_norm,
            "epsilon": self.epsilon,
        }

    def _distributed(self):
        return self.dist is not None and self.dist.is_available() and self.dist.is_initialized()

    def balance(self, losses, output, grad_scale: float = 1.0, *, active_names=None):
        if self._pending is not None:
            raise RuntimeError("Commit or discard the previous balancer update first")
        requested = tuple(self._weights) if active_names is None else tuple(active_names)
        if (
            not requested
            or len(set(requested)) != len(requested)
            or not set(requested).issubset(self._weights)
        ):
            raise ValueError("active_names must be a nonempty subset of enabled losses")
        if set(losses) != set(requested):
            raise ValueError("Loss names must exactly match the active balancer weights")
        # A stable order keeps the packed collective identical on every rank.
        names = tuple(sorted(requested))
        weight_sum = math.fsum(self._weights[name] for name in names)
        if (
            not isinstance(output, torch.Tensor)
            or not output.is_floating_point()
            or output.ndim < 2
            or output.shape[0] == 0
            or not output.requires_grad
        ):
            raise ValueError("output must be a real, differentiable [batch, ...] tensor")
        grad_scale = self._positive_finite(grad_scale, "grad_scale")
        local_valid = torch.isfinite(output.detach()).all()
        norm_sums = []
        for name in names:
            loss = losses[name]
            if (
                not isinstance(loss, torch.Tensor)
                or not loss.is_floating_point()
                or loss.numel() != 1
                or not loss.requires_grad
                or loss.device != output.device
            ):
                raise ValueError(
                    name + " must be a differentiable real scalar on the output device"
                )
            gradient = torch.autograd.grad(
                loss.float() * grad_scale, output, retain_graph=True, allow_unused=True
            )[0]
            if gradient is None:
                raise ValueError(name + " is not connected to enhanced_waveform")
            gradient = gradient.detach().float() / grad_scale
            norms = torch.linalg.vector_norm(gradient.flatten(start_dim=1), dim=1)
            norm_sum = norms.sum()
            local_valid = (
                local_valid
                & torch.isfinite(loss.detach()).all()
                & torch.isfinite(gradient).all()
                & torch.isfinite(norm_sum)
            )
            # Do not let an invalid rank poison the collective or EMA history.
            norm_sums.append(torch.where(torch.isfinite(norm_sum), norm_sum, 0.0))

        batch_size = output.shape[0]
        packed = torch.stack(
            [local_valid.float(), output.new_tensor(float(batch_size), dtype=torch.float32)]
            + norm_sums
        )
        world_size = 1
        if self._distributed():
            world_size = self.dist.get_world_size()
            self.dist.all_reduce(packed, op=self.dist.ReduceOp.SUM)
        raw_norms = packed[2:] / packed[1]
        globally_valid = (packed[0] == world_size) & torch.isfinite(raw_norms).all()
        raw_norms = torch.where(torch.isfinite(raw_norms), raw_norms, 0.0)

        ema_norms = {}
        scales = {}
        balanced_norms = {}
        for index, name in enumerate(names):
            current = raw_norms[index]
            if name in self._ema_norms:
                previous = self._ema_norms[name].to(device=output.device, dtype=torch.float32)
                average = previous * self.ema_decay + current * (1.0 - self.ema_decay)
            else:
                average = current
            share = self._weights[name] / weight_sum
            scale = torch.where(
                average > self.epsilon,
                (self.total_norm * share) / (average + self.epsilon),
                torch.zeros_like(average),
            ).detach()
            globally_valid = globally_valid & torch.isfinite(average) & torch.isfinite(scale)
            ema_norms[name] = average.detach()
            scales[name] = scale
            balanced_norms[name] = current * scale
            globally_valid = globally_valid & torch.isfinite(balanced_norms[name])

        globally_valid = globally_valid & torch.isfinite(sum(balanced_norms.values()))
        valid = bool(globally_valid.item())
        self._pending = {"valid": valid, "ema_norms": ema_norms}
        if not valid:
            scales = {name: torch.zeros_like(scale) for name, scale in scales.items()}
            balanced_norms = {
                name: torch.zeros_like(value) for name, value in balanced_norms.items()
            }
        balanced_loss = sum(losses[name].float() * scales[name] for name in names)
        if not valid:
            # Every rank must fail the trainer's existing finite-step gate.
            balanced_loss = balanced_loss * balanced_loss.new_tensor(float("nan"))

        norm_sum = sum(balanced_norms.values())
        share_denominator = torch.where(norm_sum > 0, norm_sum, torch.ones_like(norm_sum))
        metrics = {"valid": globally_valid.float()}
        for index, name in enumerate(names):
            metrics["raw_norm/" + name] = raw_norms[index]
            metrics["ema_norm/" + name] = ema_norms[name]
            metrics["scale/" + name] = scales[name]
            metrics["balanced_norm/" + name] = balanced_norms[name]
            metrics["share/" + name] = balanced_norms[name] / share_denominator
            metrics["target_share/" + name] = output.new_tensor(
                self._weights[name] / weight_sum, dtype=torch.float32
            )
        return balanced_loss, metrics

    def commit(self):
        pending, self._pending = self._pending, None
        if pending is None or not pending["valid"]:
            return False
        self._ema_norms.update(
            {name: value.detach().clone() for name, value in pending["ema_norms"].items()}
        )
        self._num_updates += 1
        return True

    def discard(self):
        self._pending = None

    def state_dict(self):
        """Return committed state only; pending or skipped batches are excluded."""
        return {
            "state_format_version": 2,
            "metadata": self.config_metadata(),
            "num_updates": self._num_updates,
            "ema_norms": {
                name: value.detach().cpu().clone() for name, value in self._ema_norms.items()
            },
        }

    def load_state_dict(self, state):
        if self._pending is not None:
            raise RuntimeError("Cannot load balancer state with an update pending")
        if not isinstance(state, Mapping) or state.get("metadata") != self.config_metadata():
            raise ValueError("Balancer checkpoint configuration does not match")
        count = state.get("num_updates")
        if type(count) is not int or count < 0:
            raise ValueError("Balancer num_updates must be a nonnegative integer")
        stored_norms = state.get("ema_norms")
        if state.get("state_format_version") != 2:
            raise ValueError("Unsupported balancer state format")
        if not isinstance(stored_norms, Mapping):
            raise ValueError("Balancer EMA norms must be a mapping")
        names = set(stored_norms)
        # A warm-up checkpoint can contain only the multires norm.
        if (not count and names) or (count and not names) or not names.issubset(self._weights):
            raise ValueError("Balancer EMA norm names do not match its update count")
        restored = {}
        for name, value in stored_norms.items():
            if isinstance(value, torch.Tensor) and (value.is_complex() or value.numel() != 1):
                raise ValueError("Balancer EMA norms must be real scalars")
            value = torch.as_tensor(value, dtype=torch.float32, device="cpu").detach()
            if value.numel() != 1 or not torch.isfinite(value).all() or (value < 0).any():
                raise ValueError("Balancer EMA norms must be finite nonnegative scalars")
            restored[name] = value.reshape(()).clone()
        self._ema_norms = restored
        self._num_updates = count


__all__ = ["WaveformLossBalancer"]
