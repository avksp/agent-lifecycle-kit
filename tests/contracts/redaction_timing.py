"""Shared timing helpers for redaction contract tests."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable


def measure_series(
    actions: dict[int, Callable[[], object]],
    *,
    rounds: int,
    batch: int,
) -> tuple[dict[int, float], dict[int, float]]:
    """Measure wall-clock and scaling timings for each size series."""
    wall_samples: dict[int, list[float]] = {size: [] for size in actions}
    cpu_samples: dict[int, list[float]] = {size: [] for size in actions}
    use_thread_time = sys.platform == "darwin"

    for size, action in actions.items():
        for _ in range(rounds):
            cpu_start = time.thread_time() if use_thread_time else 0.0
            wall_start = time.perf_counter()
            for _ in range(batch):
                action()
            wall_elapsed = time.perf_counter() - wall_start
            cpu_elapsed = (
                time.thread_time() - cpu_start if use_thread_time else 0.0
            )
            wall_samples[size].append(wall_elapsed / batch)
            if use_thread_time:
                cpu_samples[size].append(cpu_elapsed / batch)

    wall = {size: min(samples) for size, samples in wall_samples.items()}
    if not use_thread_time:
        return wall, dict(wall)

    cpu = {size: min(samples) for size, samples in cpu_samples.items()}
    if any(value == 0.0 for value in cpu.values()):
        return wall, dict(wall)
    return wall, cpu
