"""Compare predictions and recurrent states during export."""

import numpy as np


def check_difference(actual, expected, label, *, tolerance):
    """Check corresponding FP32 values and measure the error in their native units."""
    actual, expected = np.asarray(actual), np.asarray(expected)
    if actual.shape != expected.shape:
        raise ValueError(f"{label}: shapes differ ({actual.shape} and {expected.shape})")
    if not (np.isfinite(actual).all() and np.isfinite(expected).all()):
        raise ValueError(f"{label} contains non-finite values")
    np.testing.assert_allclose(actual, expected, rtol=tolerance, atol=tolerance, err_msg=label)
    delta = actual.astype(np.float64) - expected
    return np.abs(delta).max(), np.sqrt(np.mean(delta**2))


def report_streaming(
    backend,
    run,
    sample,
    initial_state,
    reference_outputs,
    training_prediction,
    output_names,
    *,
    time_axis,
    chunk_sizes,
    tolerance,
):
    """Process the same input with different block sizes and carry state between calls."""
    sample = np.asarray(sample)
    *state_names, prediction_name = output_names
    *reference_states, streaming_prediction = reference_outputs
    frames = sample.shape[time_axis]
    print(f"{backend} vs PyTorch | {frames} frames | {prediction_name}")
    print("Prediction vs training model; final states vs streaming PyTorch.")
    print("frames/call   prediction max|Δ|   prediction RMSE   worst state max|Δ|   state")
    for size in chunk_sizes:
        state = [np.asarray(value).copy() for value in initial_state]
        predictions = []
        for start in range(0, frames, size):
            selection = [slice(None)] * sample.ndim
            selection[time_axis] = slice(start, start + size)
            chunk = np.ascontiguousarray(sample[tuple(selection)])
            *state, prediction = run(chunk, state)
            predictions.append(prediction)
        prediction = np.concatenate(predictions, axis=2)
        label = f"{backend} ({size} frames/call)"
        check_difference(
            prediction, streaming_prediction, f"{label} vs streaming PyTorch", tolerance=tolerance
        )
        maximum, rmse = check_difference(
            prediction, training_prediction, f"{label} vs training PyTorch", tolerance=tolerance
        )
        errors = {
            name: check_difference(value, expected, f"{label}: {name}", tolerance=tolerance)[0]
            for name, value, expected in zip(state_names, state, reference_states, strict=True)
        }
        worst = max(errors, key=errors.get)
        print(f"{size:>11}   {maximum:>17.6e}   {rmse:>15.6e}   {errors[worst]:>18.6e}   {worst}")
        if size == frames:
            print(f"Final states for one {frames}-frame call (max|Δ|):")
            for name, error in errors.items():
                print(f"  {name:<26} {error:.6e}")
