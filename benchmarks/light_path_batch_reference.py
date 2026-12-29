#!/usr/bin/env python3
"""Matched scalar/NumPy ray batches; all rays contribute to the final summary."""
from __future__ import annotations

from dataclasses import dataclass
import sys

from light_path_reference import C, Config, trace_light, validate_config


@dataclass(frozen=True)
class BatchConfig:
    rays: int = 8192
    steps: int = 1000
    distance: float = 0.2
    gradient: float = 100.0
    axis_index: float = 1.5

    def arguments(self):
        return [str(self.rays), str(self.steps), repr(self.distance),
                repr(self.gradient), repr(self.axis_index)]


def initial_state(index, rays):
    fraction = 0.5 if rays == 1 else float(index) / float(rays - 1)
    return 0.001 + 0.002 * fraction, 0.05 + 0.15 * fraction


def ray_config(config, index):
    y, slope = initial_state(index, config.rays)
    return Config(config.steps, config.distance, y, slope, config.gradient, config.axis_index)


def validate_batch(config):
    if not 1 <= config.rays <= 131072:
        raise ValueError("light-path batch rays must be between 1 and 131072")
    if not 1 <= config.steps <= 200000:
        raise ValueError("light-path batch steps must be between 1 and 200000")
    validate_config(ray_config(config, 0))
    validate_config(ray_config(config, config.rays - 1))
    return config


def sample_indices(rays):
    return sorted(set(range(0, rays, max(1, rays // 10))) | {rays - 1})


def scalar_rows(config):
    samples = set(sample_indices(config.rays))
    totals = [0.0] * 4
    drift = 0.0
    rows = []
    for index in range(config.rays):
        final = None
        for final in trace_light(ray_config(config, index)):
            pass
        values = final[2:6]
        if index in samples:
            rows.append((index, *values, values[3] / C, final[7]))
        for i, value in enumerate(values):
            totals[i] += value
        drift = max(drift, final[7])
    rows.append((-1, *totals, totals[3] / C, drift))
    return rows


def numpy_rows(config):
    import numpy as np

    # NumPy performs the same RK4 work across independent rays. There is no
    # closed-form shortcut, reduced precision, or omitted validation/output.
    fractions = (np.full(1, 0.5, dtype=np.float64) if config.rays == 1 else
                 np.arange(config.rays, dtype=np.float64) / float(config.rays - 1))
    y = 0.001 + 0.002 * fractions
    slope = 0.05 + 0.15 * fractions
    geometric = np.zeros(config.rays, dtype=np.float64)
    optical = np.zeros(config.rays, dtype=np.float64)
    drift = np.zeros(config.rays, dtype=np.float64)
    squared = config.gradient * config.gradient
    step_size = config.distance / float(config.steps)
    half = step_size * 0.5

    def denominator(position):
        value = 1.0 - squared * position * position
        if np.any(~np.isfinite(value)) or np.any(value <= 0.0):
            raise ValueError("light-path batch left the positive-index profile")
        return value

    def acceleration(position, direction):
        return -squared * position * (1.0 + direction * direction) / denominator(position)

    initial_q = config.axis_index * np.sqrt(denominator(y) / (1.0 + slope * slope))
    if np.any(~np.isfinite(initial_q)) or np.any(initial_q <= 0.0):
        raise ValueError("light-path batch conserved momentum must be finite and positive")
    for _ in range(config.steps):
        k1_y = slope
        k1_slope = acceleration(y, slope)
        k1_length = np.sqrt(1.0 + slope * slope)
        k1_optical = config.axis_index * np.sqrt(denominator(y)) * k1_length

        y2, slope2 = y + half * k1_y, slope + half * k1_slope
        k2_y = slope2
        k2_slope = acceleration(y2, slope2)
        k2_length = np.sqrt(1.0 + slope2 * slope2)
        k2_optical = config.axis_index * np.sqrt(denominator(y2)) * k2_length

        y3, slope3 = y + half * k2_y, slope + half * k2_slope
        k3_y = slope3
        k3_slope = acceleration(y3, slope3)
        k3_length = np.sqrt(1.0 + slope3 * slope3)
        k3_optical = config.axis_index * np.sqrt(denominator(y3)) * k3_length

        y4, slope4 = y + step_size * k3_y, slope + step_size * k3_slope
        k4_y = slope4
        k4_slope = acceleration(y4, slope4)
        k4_length = np.sqrt(1.0 + slope4 * slope4)
        k4_optical = config.axis_index * np.sqrt(denominator(y4)) * k4_length

        y = y + step_size * (k1_y + 2.0 * k2_y + 2.0 * k3_y + k4_y) / 6.0
        slope = slope + step_size * (k1_slope + 2.0 * k2_slope + 2.0 * k3_slope + k4_slope) / 6.0
        geometric = geometric + step_size * (k1_length + 2.0 * k2_length + 2.0 * k3_length + k4_length) / 6.0
        optical = optical + step_size * (k1_optical + 2.0 * k2_optical + 2.0 * k3_optical + k4_optical) / 6.0
        if any(np.any(~np.isfinite(values)) for values in (y, slope, geometric, optical)):
            raise ValueError("light-path batch integration produced a non-finite state")
        next_q = config.axis_index * np.sqrt(denominator(y) / (1.0 + slope * slope))
        drift = np.maximum(drift, np.abs(next_q / initial_q - 1.0))
    rows = [(index, float(y[index]), float(slope[index]), float(geometric[index]),
             float(optical[index]), float(optical[index]) / C, float(drift[index]))
            for index in sample_indices(config.rays)]
    totals = [float(np.sum(values)) for values in (y, slope, geometric, optical)]
    rows.append((-1, *totals, totals[3] / C, float(np.max(drift))))
    return rows


def main():
    args = sys.argv[1:]
    mode = args.pop(0) if args and args[0] in ("--numpy", "--scalar") else "--scalar"
    if args and len(args) != 5:
        raise ValueError("usage: light-path-batch [--numpy|--scalar] [rays steps distance_m gradient_per_m axis_index]")
    config = validate_batch(BatchConfig(int(args[0]), int(args[1]), *map(float, args[2:])) if args else BatchConfig())
    for row in numpy_rows(config) if mode == "--numpy" else scalar_rows(config):
        print(",".join(map(str, row)))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OverflowError, FloatingPointError) as error:
        print(error, file=sys.stderr)
        raise SystemExit(1)
