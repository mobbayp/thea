#!/usr/bin/env python3
"""Plain scalar CPython comparison for light_path.th; numeric CSV only.

The same full ray ODE, RK4 steps, profile checks, and momentum diagnostic are
used for timing. The oracle additionally checks an independent closed form.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import sys


C = 299_792_458.0


@dataclass(frozen=True)
class Config:
    steps: int = 20000
    distance: float = 0.2
    initial_y: float = 0.002
    initial_slope: float = 0.1
    gradient: float = 100.0
    axis_index: float = 1.5

    def arguments(self) -> list[str]:
        return [str(self.steps), repr(self.distance), repr(self.initial_y),
                repr(self.initial_slope), repr(self.gradient), repr(self.axis_index)]


def profile_denominator(y: float, gradient_squared: float) -> float:
    value = 1.0 - gradient_squared * y * y
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError("light ray left the positive-index profile; reduce the step size or initial displacement")
    return value


def ray_acceleration(y: float, slope: float, gradient_squared: float) -> float:
    denominator = profile_denominator(y, gradient_squared)
    return -gradient_squared * y * (1.0 + slope * slope) / denominator


def validate_config(config: Config) -> Config:
    if not 1 <= config.steps <= 2_000_000:
        raise ValueError("light-path steps must be between 1 and 2000000")
    if not math.isfinite(config.distance) or config.distance < 0.0:
        raise ValueError("light-path distance must be finite and nonnegative")
    if not all(math.isfinite(value) for value in (config.initial_y, config.initial_slope, config.initial_slope * config.initial_slope)):
        raise ValueError("light-path initial state must be finite with a representable squared slope")
    if not math.isfinite(config.gradient) or config.gradient < 0.0 or not math.isfinite(config.gradient * config.gradient):
        raise ValueError("light-path gradient must be finite and nonnegative with a representable square")
    if not math.isfinite(config.axis_index) or config.axis_index <= 0.0:
        raise ValueError("light-path axis index must be finite and positive")
    denominator = profile_denominator(config.initial_y, config.gradient * config.gradient)
    initial_q = config.axis_index * math.sqrt(denominator / (1.0 + config.initial_slope * config.initial_slope))
    if not math.isfinite(initial_q) or initial_q <= 0.0:
        raise ValueError("light-path conserved ray momentum must be finite and positive")
    return config


def trace_light(config: Config):
    gradient_squared = config.gradient * config.gradient
    step_size = config.distance / float(config.steps)
    half_step = step_size * 0.5
    stride = max(1, config.steps // 10)
    initial_denominator = profile_denominator(config.initial_y, gradient_squared)
    initial_q = config.axis_index * math.sqrt(initial_denominator / (1.0 + config.initial_slope * config.initial_slope))
    step = 0
    y = config.initial_y
    slope = config.initial_slope
    geometric = optical = max_drift = 0.0
    yield (step, 0.0, y, slope, geometric, optical, optical / C, max_drift)
    while step < config.steps:
        k1_y = slope
        k1_slope = ray_acceleration(y, slope, gradient_squared)
        k1_length = math.sqrt(1.0 + slope * slope)
        k1_optical = config.axis_index * math.sqrt(profile_denominator(y, gradient_squared)) * k1_length

        y2 = y + half_step * k1_y
        slope2 = slope + half_step * k1_slope
        k2_y = slope2
        k2_slope = ray_acceleration(y2, slope2, gradient_squared)
        k2_length = math.sqrt(1.0 + slope2 * slope2)
        k2_optical = config.axis_index * math.sqrt(profile_denominator(y2, gradient_squared)) * k2_length

        y3 = y + half_step * k2_y
        slope3 = slope + half_step * k2_slope
        k3_y = slope3
        k3_slope = ray_acceleration(y3, slope3, gradient_squared)
        k3_length = math.sqrt(1.0 + slope3 * slope3)
        k3_optical = config.axis_index * math.sqrt(profile_denominator(y3, gradient_squared)) * k3_length

        y4 = y + step_size * k3_y
        slope4 = slope + step_size * k3_slope
        k4_y = slope4
        k4_slope = ray_acceleration(y4, slope4, gradient_squared)
        k4_length = math.sqrt(1.0 + slope4 * slope4)
        k4_optical = config.axis_index * math.sqrt(profile_denominator(y4, gradient_squared)) * k4_length

        next_y = y + step_size * (k1_y + 2.0 * k2_y + 2.0 * k3_y + k4_y) / 6.0
        next_slope = slope + step_size * (k1_slope + 2.0 * k2_slope + 2.0 * k3_slope + k4_slope) / 6.0
        next_geometric = geometric + step_size * (k1_length + 2.0 * k2_length + 2.0 * k3_length + k4_length) / 6.0
        next_optical = optical + step_size * (k1_optical + 2.0 * k2_optical + 2.0 * k3_optical + k4_optical) / 6.0
        if not all(math.isfinite(value) for value in (next_y, next_slope, next_geometric, next_optical)):
            raise ValueError("light-path integration produced a non-finite state")
        next_denominator = profile_denominator(next_y, gradient_squared)
        next_q = config.axis_index * math.sqrt(next_denominator / (1.0 + next_slope * next_slope))
        drift = abs(next_q / initial_q - 1.0)
        max_drift = max(max_drift, drift)
        y, slope, geometric, optical = next_y, next_slope, next_geometric, next_optical
        step += 1
        if step % stride == 0 or step == config.steps:
            yield (step, float(step) * step_size, y, slope, geometric, optical, optical / C, max_drift)


def main() -> int:
    try:
        if len(sys.argv) == 1:
            config = Config()
        elif len(sys.argv) == 7:
            config = Config(int(sys.argv[1]), *(float(value) for value in sys.argv[2:]))
        else:
            raise ValueError("usage: light-path [steps distance_m initial_y_m initial_slope gradient_per_m axis_index]")
        for row in trace_light(validate_config(config)):
            print(",".join([str(row[0]), *(format(value, ".17g") for value in row[1:])]))
        return 0
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
