"""Deterministic multi-manoeuvre rotational fixture.

This is an analytic software plant used to compare forecasters. It is not PX4,
not the IDSIA recordings, and not a flight of this aircraft.

The plant is fixed below. Flight indices 0–3 train, 4–5 validate, and 6–7 are
the held-out test, applied separately to every manoeuvre. That assignment was
chosen before any model was scored.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from .data import GYRO, MOTOR_ORDER, MOTORS, sha256

DT = 0.01
TAU_S = 0.05
HOVER = 0.45
MIXER = np.array(
    [[1.0, -1.0, -1.0, 1.0], [1.0, 1.0, -1.0, -1.0], [-1.0, 1.0, -1.0, 1.0]],
    dtype=float,
)
TORQUE_GAIN = np.array([18.0, 16.0, 7.0])
LINEAR_DRAG = np.array([1.3, 1.2, 0.8])
CUBIC_DRAG = np.array([0.25, 0.22, 0.10])
GYRO_COUPLING = np.array([0.55, -0.48, 0.25])
MEASUREMENT_NOISE = 0.01
SAMPLES = 400
FLIGHTS_PER_MANOEUVRE = 8
SEED = 20261129
MANOEUVRES = ("square", "chirp", "random", "gentle")
SPLIT_FOR_INDEX = {
    0: "train",
    1: "train",
    2: "train",
    3: "train",
    4: "validation",
    5: "validation",
    6: "test",
    7: "test",
}


def step(applied: np.ndarray, rates: np.ndarray, command: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """One 10 ms step. Torque uses squared motor effort and rigid-body coupling."""
    applied = applied + DT / TAU_S * (command - applied)
    torque = TORQUE_GAIN * (MIXER @ (applied ** 2))
    wx, wy, wz = rates
    coupling = GYRO_COUPLING * np.array([wy * wz, wz * wx, wx * wy])
    drag = LINEAR_DRAG * rates + CUBIC_DRAG * rates ** 3
    return applied, rates + DT * (torque - drag - coupling)


def _commands(kind: str, rng: np.random.Generator, samples: int) -> np.ndarray:
    command = np.full((samples, 4), HOVER)
    if kind == "square":
        cursor = 0
        while cursor < samples:
            span = int(rng.integers(60, 100))
            axis = int(rng.integers(0, 3))
            sign = float(rng.choice(np.array([-1.0, 1.0])))
            amplitude = float(rng.uniform(0.12, 0.20))
            level = np.clip(HOVER + sign * amplitude * MIXER[axis], 0.05, 0.95)
            command[cursor : cursor + span] = level
            cursor += span
        return command
    if kind == "chirp":
        amplitudes = np.array([0.10, 0.09, 0.06])
        phases = rng.uniform(0, 2 * np.pi, 3)
        start = np.array([0.4, 0.6, 0.5])
        stop = np.array([3.5, 4.0, 2.5])
        time = np.arange(samples) * DT
        for axis in range(3):
            frequency = start[axis] + (stop[axis] - start[axis]) * time / (samples * DT)
            phase = phases[axis] + 2 * np.pi * np.cumsum(frequency) * DT
            command += amplitudes[axis] * np.sin(phase)[:, None] * MIXER[axis]
        return np.clip(command, 0.05, 0.95)
    if kind == "random":
        scale = np.array([0.12, 0.11, 0.07])
        white = rng.normal(0, 1, (samples, 3)) * scale
        smooth = np.zeros((samples, 3))
        for index in range(1, samples):
            smooth[index] = smooth[index - 1] + 0.12 * (white[index] - smooth[index - 1])
        return np.clip(HOVER + smooth @ MIXER, 0.05, 0.95)
    if kind == "gentle":
        amplitudes = np.array([0.035, 0.030, 0.020])
        frequencies = rng.uniform(0.15, 0.40, 3)
        phases = rng.uniform(0, 2 * np.pi, 3)
        time = np.arange(samples) * DT
        for axis in range(3):
            wave = np.sin(2 * np.pi * frequencies[axis] * time + phases[axis])
            command += amplitudes[axis] * wave[:, None] * MIXER[axis]
        return np.clip(command, 0.05, 0.95)
    raise ValueError(f"Unknown manoeuvre: {kind}")


def simulate(kind: str, seed: int, samples: int = SAMPLES) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    command = _commands(kind, rng, samples)
    applied = command[0].copy()
    rates = np.zeros(3)
    measured = np.zeros((samples, 3))
    for index in range(samples):
        if index:
            applied, rates = step(applied, rates, command[index - 1])
        measured[index] = rates + rng.normal(0, MEASUREMENT_NOISE, 3)
    if not np.isfinite(measured).all() or not np.isfinite(command).all():
        raise ValueError(f"Non-finite {kind} flight at seed {seed}")
    return command, measured


def _write_flight(path: Path, command: np.ndarray, measured: np.ndarray) -> None:
    header = (
        "timestamp_us,motor_timestamp_us,"
        + ",".join([*GYRO, *MOTORS])
        + ",gyro_valid,motor_valid\n"
    )
    lines = [header]
    for index in range(len(command)):
        stamp = str(index * 10_000)
        values = ",".join(f"{value:.9g}" for value in (*measured[index], *command[index]))
        lines.append(f"{stamp},{stamp},{values},1,1\n")
    path.write_text("".join(lines))


def generate(output: Path, samples: int = SAMPLES) -> dict[str, object]:
    """Write the whole-flight manifest. Refuses to overwrite an existing directory."""
    output = Path(output)
    if output.exists():
        raise ValueError(f"Refusing to overwrite dataset directory: {output}")
    if samples < 100:
        raise ValueError("Need at least 100 samples per flight")
    if len(SPLIT_FOR_INDEX) != FLIGHTS_PER_MANOEUVRE:
        raise ValueError("Every flight index needs a predeclared split")
    if set(SPLIT_FOR_INDEX.values()) != {"train", "validation", "test"}:
        raise ValueError("The predeclared split is missing a role")
    output.mkdir(parents=True)
    manifest: dict[str, object] = {
        "schema_version": 1,
        "name": "rate-benchmark-v1",
        "warning": (
            "Analytic multi-manoeuvre fixture. NOT PX4, NOT IDSIA, and NOT a flight "
            "of this aircraft."
        ),
        "generator": {
            "module": "nn.synthetic_rates",
            "seed": SEED,
            "samples_per_flight": samples,
            "flights_per_manoeuvre": FLIGHTS_PER_MANOEUVRE,
            "manoeuvres": list(MANOEUVRES),
            "split_rule": (
                "Indices 0-3 train, 4-5 validation, 6-7 test, applied independently "
                "to each manoeuvre. Assigned before model scoring."
            ),
        },
        "contract": {
            "body_frame": "FRD",
            "gyro_units": "rad/s",
            "motor_order": MOTOR_ORDER,
            "actuator_kind": "normalized_output",
        },
        "flights": [],
    }
    flights: list[dict[str, object]] = []
    for manoeuvre_index, kind in enumerate(MANOEUVRES):
        for index in range(FLIGHTS_PER_MANOEUVRE):
            command, measured = simulate(kind, SEED + manoeuvre_index * 1000 + index, samples)
            flight_id = f"{kind}_{index:02d}"
            filename = f"{flight_id}.csv"
            _write_flight(output / filename, command, measured)
            flights.append(
                {
                    "id": flight_id,
                    "path": filename,
                    "group_id": flight_id,
                    "split": SPLIT_FOR_INDEX[index],
                    "manoeuvre": kind,
                    "source_kind": "software_fixture",
                    "sha256": sha256(output / filename),
                }
            )
    manifest["flights"] = flights
    (output / "dataset.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest
