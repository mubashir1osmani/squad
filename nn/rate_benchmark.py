"""Held-out body-rate benchmark: ridge baseline plus a small residual network.

Training reads the train and validation flights only. The test flights stay
unread until `evaluate` is called. The network starts at the ridge prediction,
so epoch 0 is the linear baseline and is eligible for selection.
"""
from __future__ import annotations

import os

os.environ.setdefault("KERAS_BACKEND", "torch")

from dataclasses import asdict
import json
import platform
from pathlib import Path
import time
from typing import Any

import numpy as np
import pandas as pd

from .data import WindowConfig, load_dataset, sha256
from .model import fit_ridge, fit_scaling
from .synthetic_rates import MANOEUVRES

CLEAR_IMPROVEMENT = 0.02


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")


def read_config(path: Path) -> tuple[dict[str, Any], WindowConfig]:
    config = json.loads(Path(path).read_text())
    window = WindowConfig(**config["window"])
    training = config["training"]
    hidden = training.get("hidden_units")
    if (
        not isinstance(hidden, list)
        or len(hidden) != 2
        or any(type(value) is not int or value < 1 for value in hidden)
    ):
        raise ValueError("hidden_units must be two positive integers")
    for key in ("seed", "epochs", "patience", "batch_size"):
        if type(training[key]) is not int or training[key] < (0 if key == "seed" else 1):
            raise ValueError(f"Invalid training setting: {key}")
    for key in ("learning_rate", "ridge_penalty"):
        value = training[key]
        if not isinstance(value, (int, float)) or not np.isfinite(value) or value <= 0:
            raise ValueError(f"Invalid training setting: {key}")
    if config.get("target_scaling") != "shared_zero_center":
        raise ValueError("This benchmark uses one shared residual scale")
    threshold = config.get("clear_improvement", CLEAR_IMPROVEMENT)
    if not isinstance(threshold, (int, float)) or not 0 < threshold < 1:
        raise ValueError("clear_improvement must be a fraction between 0 and 1")
    return config, window


def manoeuvre_labels(manifest_path: Path, flight_ids: np.ndarray) -> np.ndarray:
    manifest = json.loads(Path(manifest_path).read_text())
    lookup = {}
    for flight in manifest.get("flights", []):
        kind = flight.get("manoeuvre")
        if kind not in MANOEUVRES:
            raise ValueError(f"Flight {flight.get('id')} has no known manoeuvre")
        lookup[flight["id"]] = kind
    missing = sorted({str(flight) for flight in flight_ids} - set(lookup))
    if missing:
        raise ValueError(f"Missing manoeuvre labels: {missing}")
    return np.array([lookup[str(flight)] for flight in flight_ids])


def _block(error: np.ndarray) -> dict[str, object]:
    return {
        "windows": int(len(error)),
        "mae": float(np.mean(np.abs(error))),
        "rmse": float(np.sqrt(np.mean(error * error))),
        "mae_by_axis": np.mean(np.abs(error), axis=0).tolist(),
        "rmse_by_axis": np.sqrt(np.mean(error * error, axis=0)).tolist(),
    }


def score_split(
    truth: np.ndarray,
    predictions: dict[str, np.ndarray],
    manoeuvres: np.ndarray,
    clear_improvement: float,
) -> dict[str, object]:
    """MAE/RMSE for persistence, ridge and the network, pooled and by manoeuvre."""
    if set(predictions) != {"persistence", "ridge", "network"}:
        raise ValueError("Predictions must include persistence, ridge and network")
    errors = {name: prediction - truth for name, prediction in predictions.items()}
    pooled = {name: _block(error) for name, error in errors.items()}
    by_manoeuvre: dict[str, dict[str, object]] = {}
    for kind in MANOEUVRES:
        mask = manoeuvres == kind
        if not mask.any():
            raise ValueError(f"No windows for manoeuvre: {kind}")
        by_manoeuvre[kind] = {name: _block(error[mask]) for name, error in errors.items()}
    equal = {
        name: {
            "mae": float(np.mean([by_manoeuvre[kind][name]["mae"] for kind in MANOEUVRES])),
            "rmse": float(np.mean([by_manoeuvre[kind][name]["rmse"] for kind in MANOEUVRES])),
        }
        for name in predictions
    }

    def improvement(method: str, baseline: str, scope: dict[str, Any]) -> float:
        base = float(scope[baseline]["mae"])
        return (base - float(scope[method]["mae"])) / base

    def judgement(delta: float) -> str:
        if delta > clear_improvement:
            return "clear_win"
        if delta < -clear_improvement:
            return "clear_loss"
        return "tie"

    comparison: dict[str, object] = {
        "clear_improvement": clear_improvement,
        "pooled_vs_persistence": judgement(improvement("network", "persistence", pooled)),
        "pooled_vs_ridge": judgement(improvement("network", "ridge", pooled)),
        "pooled_mae_improvement_vs_persistence": improvement("network", "persistence", pooled),
        "pooled_mae_improvement_vs_ridge": improvement("network", "ridge", pooled),
        "equal_manoeuvre_mae_improvement_vs_ridge": improvement("network", "ridge", equal),
        "by_manoeuvre": {
            kind: {
                "vs_persistence": judgement(improvement("network", "persistence", by_manoeuvre[kind])),
                "vs_ridge": judgement(improvement("network", "ridge", by_manoeuvre[kind])),
                "mae_improvement_vs_persistence": improvement(
                    "network", "persistence", by_manoeuvre[kind]
                ),
                "mae_improvement_vs_ridge": improvement("network", "ridge", by_manoeuvre[kind]),
            }
            for kind in MANOEUVRES
        },
    }
    return {
        "units": "rad/s",
        "pooled": pooled,
        "equal_manoeuvre_mean": equal,
        "by_manoeuvre": by_manoeuvre,
        "comparison": comparison,
    }


def _normalized(values: np.ndarray, scaling: dict[str, np.ndarray]) -> np.ndarray:
    return (values - scaling["x_mean"]) / scaling["x_scale"]


def _ridge_output(normalized_inputs: np.ndarray, ridge: np.ndarray) -> np.ndarray:
    return np.column_stack([normalized_inputs, np.ones(len(normalized_inputs))]) @ ridge


def physical_delta(
    features: np.ndarray,
    correction: np.ndarray,
    scaling: dict[str, np.ndarray],
    ridge: np.ndarray,
    residual_scale: float,
) -> np.ndarray:
    normalized_inputs = _normalized(features, scaling)
    normalized_delta = _ridge_output(normalized_inputs, ridge) + correction * residual_scale
    return normalized_delta * scaling["y_scale"] + scaling["y_mean"]


def _rates(data: dict[str, np.ndarray], delta: np.ndarray) -> np.ndarray:
    return data["current"] + delta


def train(dataset: Path, output: Path, config_path: Path) -> dict[str, object]:
    """Fit on train, select on validation, and do not score the test flights."""
    import keras
    import torch

    if keras.backend.backend() != "torch":
        raise ValueError("Set KERAS_BACKEND=torch before importing Keras")
    output = Path(output)
    if output.exists():
        raise ValueError(f"Refusing to overwrite experiment: {output}")
    config, window = read_config(config_path)
    data, audit = load_dataset(dataset, window, include_splits=("train", "validation"))
    if audit["source_kinds"] != ["software_fixture"]:
        raise ValueError("This benchmark is for the committed software fixture, not flight logs")
    unloaded = [flight for flight in audit["flights"] if flight["split"] == "test"]
    if not unloaded or any(flight["loaded"] for flight in unloaded):
        raise ValueError("Test flights must be present and unread during training")
    training = config["training"]
    keras.utils.set_random_seed(training["seed"])
    torch.manual_seed(training["seed"])
    torch.set_num_threads(1)
    scaling = fit_scaling(data["train"]["x"], data["train"]["y"], "shared_zero_center")
    x = _normalized(data["train"]["x"], scaling)
    xv = _normalized(data["validation"]["x"], scaling)
    y = (data["train"]["y"] - scaling["y_mean"]) / scaling["y_scale"]
    yv = (data["validation"]["y"] - scaling["y_mean"]) / scaling["y_scale"]
    ridge = fit_ridge(x, y, training["ridge_penalty"])
    residual = y - _ridge_output(x, ridge)
    residual_scale = max(float(np.sqrt(np.mean(residual ** 2))), 1e-6)
    target = residual / residual_scale
    validation_target = (yv - _ridge_output(xv, ridge)) / residual_scale
    hidden_1, hidden_2 = training["hidden_units"]
    inputs = keras.Input(shape=(x.shape[1],), name="history")
    hidden = keras.layers.Dense(hidden_1, activation="relu", name="hidden_1")(inputs)
    hidden = keras.layers.Dense(hidden_2, activation="relu", name="hidden_2")(hidden)
    correction = keras.layers.Dense(
        3, kernel_initializer="zeros", bias_initializer="zeros", name="nonlinear_residual"
    )(hidden)
    model = keras.Model(inputs, correction, name="rate_residual_forecaster")
    model.compile(optimizer=keras.optimizers.Adam(learning_rate=training["learning_rate"]), loss="mse")
    labels = manoeuvre_labels(dataset, data["validation"]["flight_id"])
    clear = float(config.get("clear_improvement", CLEAR_IMPROVEMENT))

    def validation_mae() -> float:
        predicted = physical_delta(
            data["validation"]["x"],
            np.asarray(model.predict(xv, batch_size=1024, verbose=0), dtype=np.float64),
            scaling,
            ridge,
            residual_scale,
        )
        return float(np.mean(np.abs(predicted - data["validation"]["y"])))

    class KeepBest(keras.callbacks.Callback):
        def __init__(self) -> None:
            self.history: list[dict[str, float | int]] = []
            self.best_mae = float("inf")
            self.best_epoch = 0
            self.best_weights: list[np.ndarray] | None = None

        def on_train_begin(self, logs: dict[str, float] | None = None) -> None:
            self._consider(0, None)

        def on_epoch_end(self, epoch: int, logs: dict[str, float] | None = None) -> None:
            self._consider(epoch + 1, None if logs is None else logs.get("loss"))
            if epoch + 1 - self.best_epoch >= training["patience"]:
                self.model.stop_training = True

        def on_train_end(self, logs: dict[str, float] | None = None) -> None:
            if self.best_weights is None:
                raise ValueError("Training produced no candidate")
            self.model.set_weights(self.best_weights)

        def _consider(self, epoch: int, train_loss: float | None) -> None:
            mae = validation_mae()
            if not np.isfinite(mae):
                raise ValueError("Non-finite validation error")
            row: dict[str, float | int] = {"epoch": epoch, "validation_mae_rad_s": mae}
            if train_loss is not None:
                row["train_normalized_mse"] = float(train_loss)
            self.history.append(row)
            if mae < self.best_mae - 1e-8:
                self.best_mae = mae
                self.best_epoch = epoch
                self.best_weights = self.model.get_weights()

    started = time.perf_counter()
    keeper = KeepBest()
    model.fit(
        x,
        target,
        epochs=training["epochs"],
        batch_size=training["batch_size"],
        verbose=0,
        callbacks=[keras.callbacks.TerminateOnNaN(), keeper],
    )
    arrays = {
        **{key: np.asarray(value, dtype=np.float32) for key, value in scaling.items()},
        "ridge": np.asarray(ridge, dtype=np.float32),
        "residual_scale": np.asarray(residual_scale, dtype=np.float32),
        "x_min": data["train"]["x"].min(axis=0).astype(np.float32),
        "x_max": data["train"]["x"].max(axis=0).astype(np.float32),
    }
    validation_prediction = _rates(
        data["validation"],
        physical_delta(
            data["validation"]["x"],
            np.asarray(model.predict(xv, batch_size=1024, verbose=0), dtype=np.float64),
            arrays,
            arrays["ridge"].astype(np.float64),
            float(arrays["residual_scale"]),
        ),
    )
    truth = _rates(data["validation"], data["validation"]["y"])
    ridge_delta = physical_delta(
        data["validation"]["x"],
        np.zeros((len(xv), 3)),
        arrays,
        arrays["ridge"].astype(np.float64),
        float(arrays["residual_scale"]),
    )
    validation = score_split(
        truth,
        {
            "persistence": data["validation"]["current"],
            "ridge": _rates(data["validation"], ridge_delta),
            "network": validation_prediction,
        },
        labels,
        clear,
    )
    if validation["comparison"]["pooled_vs_ridge"] == "clear_loss":
        # Selection already had the option to keep pure ridge. A clear loss means a bug.
        raise ValueError("Selected model is clearly worse than ridge on validation")
    output.mkdir(parents=True)
    model.save(output / "model.keras")
    np.savez(output / "linear.npz", **arrays)
    code_hashes = {
        name: sha256(Path(__file__).parent / name)
        for name in ("rate_benchmark.py", "synthetic_rates.py", "data.py", "model.py")
    }
    metadata: dict[str, object] = {
        "schema_version": 1,
        "kind": "keras_ridge_residual",
        "architecture": {
            "input": int(x.shape[1]),
            "hidden": training["hidden_units"],
            "activation": "relu",
            "output": 3,
            "linear_map": "ridge residual baseline, frozen while the ReLU head trains",
            "nonlinear_head_parameters": int(model.count_params()),
            "linear_parameters": int(arrays["ridge"].size),
        },
        "parameter_count": int(model.count_params()) + int(arrays["ridge"].size),
        "window": asdict(window),
        "feature_names": window.feature_names,
        "prediction": "future_body_rate = current_body_rate + ridge_delta + network_correction",
        "horizon_us": window.horizon_us,
        "training_config": training,
        "target_scaling": "shared_zero_center",
        "clear_improvement": clear,
        "best_epoch": keeper.best_epoch,
        "epochs_run": int(keeper.history[-1]["epoch"]),
        "dataset_audit": audit,
        "model_sha256": sha256(output / "model.keras"),
        "linear_sha256": sha256(output / "linear.npz"),
        "code_sha256": code_hashes,
        "software": {
            "python": platform.python_version(),
            "keras": keras.__version__,
            "torch": torch.__version__,
            "numpy": np.__version__,
            "backend": keras.backend.backend(),
        },
        "training_seconds": time.perf_counter() - started,
        "status": "software_fixture_only",
        "test_evaluated_during_training": False,
        "fpga_deployed": False,
    }
    write_json(output / "model.json", metadata)
    write_json(output / "validation.json", validation)
    pd.DataFrame(keeper.history).to_csv(output / "training_history.csv", index=False)
    return {
        "output": str(output),
        "parameters": metadata["parameter_count"],
        "best_epoch": keeper.best_epoch,
        "validation_mae_rad_s": {
            name: validation["pooled"][name]["mae"] for name in ("persistence", "ridge", "network")
        },
        "test_evaluated": False,
    }


def load_model(directory: Path) -> tuple[dict[str, Any], Any, dict[str, np.ndarray], WindowConfig]:
    import keras

    directory = Path(directory)
    metadata = json.loads((directory / "model.json").read_text())
    if metadata.get("schema_version") != 1 or metadata.get("kind") != "keras_ridge_residual":
        raise ValueError("Unsupported rate-benchmark model")
    for name, key in (("model.keras", "model_sha256"), ("linear.npz", "linear_sha256")):
        if sha256(directory / name) != metadata[key]:
            raise ValueError(f"Checksum mismatch: {name}")
    if keras.backend.backend() != "torch":
        raise ValueError("Set KERAS_BACKEND=torch before importing Keras")
    model = keras.models.load_model(directory / "model.keras", compile=False, safe_mode=True)
    with np.load(directory / "linear.npz", allow_pickle=False) as saved:
        arrays = {name: saved[name] for name in saved.files}
    window = WindowConfig(**metadata["window"])
    expected = metadata["architecture"]["input"]
    if model.input_shape[-1] != expected or model.output_shape[-1] != 3:
        raise ValueError("Reloaded network shape does not match its metadata")
    if arrays["ridge"].shape != (expected + 1, 3):
        raise ValueError("Ridge map shape does not match the network input")
    if float(arrays["residual_scale"]) <= 0 or np.any(arrays["x_scale"] <= 0):
        raise ValueError("Saved scales must be positive")
    return metadata, model, arrays, window


def predict_rates(model: Any, features: np.ndarray, current: np.ndarray, arrays: dict[str, np.ndarray]) -> np.ndarray:
    normalized_inputs = _normalized(features, arrays)
    correction = np.asarray(model.predict(normalized_inputs, batch_size=1024, verbose=0), dtype=np.float64)
    if correction.shape != (len(features), 3):
        raise ValueError("Network output shape is not one 3-axis residual per window")
    delta = physical_delta(
        features, correction, arrays, arrays["ridge"].astype(np.float64), float(arrays["residual_scale"])
    )
    return current + delta


def evaluate(dataset: Path, model_dir: Path, output: Path, acknowledge_test: bool = False) -> dict[str, object]:
    """Score the held-out test flights. This does not refit or retune anything."""
    if not acknowledge_test:
        raise ValueError("Pass acknowledge_test only after the model and config are frozen")
    output = Path(output)
    if output.exists():
        raise ValueError(f"Refusing to overwrite evaluation: {output}")
    metadata, model, arrays, window = load_model(model_dir)
    data, audit = load_dataset(dataset, window, include_splits=("test",))
    if audit["manifest_sha256"] != metadata["dataset_audit"]["manifest_sha256"]:
        raise ValueError("Evaluate the same fixture manifest the model was trained on")
    labels = manoeuvre_labels(dataset, data["test"]["flight_id"])
    network = predict_rates(model, data["test"]["x"], data["test"]["current"], arrays)
    ridge_only = data["test"]["current"] + physical_delta(
        data["test"]["x"],
        np.zeros((len(data["test"]["x"]), 3)),
        arrays,
        arrays["ridge"].astype(np.float64),
        float(arrays["residual_scale"]),
    )
    report = {
        "split": "test",
        "status": "software_fixture_only",
        "horizon_us": window.horizon_us,
        "parameter_count": metadata["parameter_count"],
        "best_epoch": metadata["best_epoch"],
        "weights_sha256": metadata["model_sha256"],
        "dataset_manifest_sha256": audit["manifest_sha256"],
        "windows": int(len(data["test"]["x"])),
        "metrics": score_split(
            data["test"]["current"] + data["test"]["y"],
            {"persistence": data["test"]["current"], "ridge": ridge_only, "network": network},
            labels,
            float(metadata["clear_improvement"]),
        ),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    write_json(output, report)
    return report
