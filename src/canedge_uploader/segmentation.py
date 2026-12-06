"""Review-time segmentation and lossless time selection for MDF recordings."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
from typing import Any, Iterable


SPEED_CHANNEL = "VCU_Speed_MPH"


@dataclass(frozen=True)
class TimeRange:
    start: float
    end: float
    method: str = "manual"


@dataclass(frozen=True)
class Selection:
    """One final recording, with optional bounds in source-header seconds."""

    metadata: dict[str, Any] | None
    bounds: TimeRange | None = None


def assign_metadata(values: dict, count: int) -> list[dict]:
    """Give every selected row an independent copy, including nested fields."""
    return [deepcopy(values) for _ in range(count)]


@dataclass(frozen=True)
class RecordingInfo:
    start: datetime | None = None
    duration: float | None = None
    device: str = ""
    signature: tuple[int, int, int] | None = None
    error: str = ""


def file_signature(path: Path) -> tuple[int, int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


@dataclass(frozen=True)
class SpeedSettings:
    threshold_mph: float = 2.0
    stationary_seconds: float = 30.0
    movement_seconds: float = 5.0
    pre_seconds: float = 5.0
    post_seconds: float = 5.0
    max_gap_seconds: float = 2.0

    def __post_init__(self):
        values = (
            self.threshold_mph, self.stationary_seconds, self.movement_seconds,
            self.pre_seconds, self.post_seconds, self.max_gap_seconds,
        )
        if any(not isfinite(value) or value < 0 for value in values):
            raise ValueError("Speed settings must be finite and nonnegative")
        if not self.stationary_seconds or not self.movement_seconds or not self.max_gap_seconds:
            raise ValueError("Stationary, movement and maximum gap durations must be positive")


def validate_ranges(ranges: Iterable[TimeRange], duration: float) -> list[TimeRange]:
    if not isfinite(duration) or duration < 0:
        raise ValueError("Recording duration must be finite and nonnegative")
    ordered = sorted(ranges, key=lambda bounds: (bounds.start, bounds.end))
    for bounds in ordered:
        if not all(map(isfinite, (bounds.start, bounds.end))) or not 0 <= bounds.start < bounds.end <= duration:
            raise ValueError(f"Segment {bounds.start:g}–{bounds.end:g} requires 0 ≤ start < end ≤ {duration:g} s")
        if bounds.method not in {"manual", "speed_threshold", "rule"}:
            raise ValueError(f"Unknown segmentation method: {bounds.method}")
    for previous, current in zip(ordered, ordered[1:]):
        if current.start < previous.end:
            raise ValueError(f"Segments overlap at {current.start:g} s")
    return ordered


def shifted_start(start: datetime, offset: float) -> datetime:
    """Shift elapsed seconds correctly across timezone offset changes."""
    if start.tzinfo is None:
        return start + timedelta(seconds=offset)
    return (start.astimezone(timezone.utc) + timedelta(seconds=offset)).astimezone(start.tzinfo)


def cut_mdf(mdf, bounds: TimeRange):
    """Keep actual samples and rebase timestamps to the requested start."""
    return mdf.cut(
        start=bounds.start, stop=bounds.end, whence=0,
        include_ends=False, time_from_zero=True,
    )


def save_cut(mdf, bounds: TimeRange, target: Path, start_time: datetime) -> None:
    if target.exists():
        raise FileExistsError(target)
    with cut_mdf(mdf, bounds) as segment:
        if not any(group.channel_group.cycles_nr for group in segment.groups):
            raise ValueError(f"No samples in range {bounds.start:g}–{bounds.end:g} s")
        segment.header.start_time = start_time
        segment.save(str(target), overwrite=True, compression=2)


def speed_samples(mdf):
    """Return a single physical speed channel or explain why it cannot be used."""
    occurrences = mdf.whereis(SPEED_CHANNEL)
    if not occurrences:
        return None
    if len(occurrences) != 1:
        raise ValueError(f"{SPEED_CHANNEL} is ambiguous. Select the CAN bus in DECODE_CAN_BUS or enter bounds manually.")
    group, index = occurrences[0]
    signal = mdf.get(SPEED_CHANNEL, group=group, index=index)
    return signal.timestamps, signal.samples


def suggest_ranges(timestamps, speeds, duration: float, settings: SpeedSettings | None = None) -> list[TimeRange]:
    """Use elapsed sample time and split at sustained stops or unknown gaps.

    Invalid samples end a continuous block. Missing time is never counted as
    moving or stationary, and buffers never extend through unknown intervals.
    """
    settings = settings or SpeedSettings()
    validate_ranges([], duration)
    blocks: list[tuple[list[tuple[float, float]], bool]] = []
    runs: list[tuple[float, float]] = []
    moving_start = last_moving = stopped_at = previous = None

    def finish_run():
        nonlocal moving_start, last_moving, stopped_at
        if moving_start is not None and last_moving - moving_start >= settings.movement_seconds:
            runs.append((moving_start, last_moving))
        moving_start = last_moving = stopped_at = None

    def finish_block(trailing_unknown: bool):
        nonlocal runs, previous
        finish_run()
        if runs:
            blocks.append((runs, trailing_unknown))
        runs = []
        previous = None

    output: list[TimeRange] = []
    block_start = 0.0
    leading_unknown = False

    def publish(block_stop: float):
        for block, trailing_unknown in blocks:
            buffered = []
            for start, end in block:
                buffered.append([
                    max(block_start if leading_unknown else 0.0, start - settings.pre_seconds),
                    min(block_stop if trailing_unknown else duration, end + settings.post_seconds),
                ])
            for index in range(1, len(buffered)):
                if buffered[index][0] < buffered[index - 1][1]:
                    boundary = (block[index - 1][1] + block[index][0]) / 2
                    buffered[index - 1][1] = min(buffered[index - 1][1], boundary)
                    buffered[index][0] = max(buffered[index][0], boundary)
            output.extend(TimeRange(start, end, "speed_threshold") for start, end in buffered)
        blocks.clear()

    for timestamp, speed in zip(timestamps, speeds):
        try:
            timestamp, speed = float(timestamp), float(speed)
            valid = isfinite(timestamp) and isfinite(speed) and 0 <= timestamp <= duration
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            if previous is not None:
                end = previous
                finish_block(True)
                publish(end)
            leading_unknown = True
            continue
        if previous is not None:
            if timestamp <= previous:
                continue
            if timestamp - previous > settings.max_gap_seconds:
                end = previous
                finish_block(True)
                publish(end)
                leading_unknown = True
        if previous is None:
            block_start = timestamp
        previous = timestamp
        if abs(speed) >= settings.threshold_mph:
            if stopped_at is not None and timestamp - stopped_at >= settings.stationary_seconds:
                finish_run()
            if moving_start is None:
                moving_start = timestamp
            last_moving = timestamp
            stopped_at = None
        elif moving_start is not None and stopped_at is None:
            stopped_at = timestamp

    finish_block(False)
    publish(duration)
    return validate_ranges(output, duration)