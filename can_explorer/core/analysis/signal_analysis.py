"""Analysis of plotted signals: state segments of value-table signals, limit violations, X–Y pairs and overlaying a
recorded log on live data, aligned on a trigger.

Signals hold their value between samples, so every computation here treats a series as a step function.
"""

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple

import can
import numpy as np

from can_explorer.core.trace.conditions import ConditionError, parse_condition
from can_explorer.core.logs.canxl_logs import open_log_reader

Span = Tuple[float, float]


def state_segments(times: np.ndarray, values: np.ndarray, end: float) -> List[Tuple[float, float, float]]:
    """(start, end, value) of the runs of equal value, the last one lasting until `end`. NaN values end a run and
    start none."""
    times, values = np.asarray(times, float), np.asarray(values, float)
    if not times.size:
        return []
    change = np.ones(values.size, bool)
    change[1:] = ~((values[1:] == values[:-1]) | (np.isnan(values[1:]) & np.isnan(values[:-1])))
    starts = np.flatnonzero(change)
    stops = np.append(starts[1:], values.size)
    segments = []
    for first, stop in zip(starts.tolist(), stops.tolist(), strict=True):
        value = float(values[first])
        segment_end = float(times[stop]) if stop < times.size else max(end, float(times[first]))
        if not math.isnan(value):
            segments.append((float(times[first]), segment_end, value))
    return segments


def limit_violations(
    times: np.ndarray, values: np.ndarray, low: Optional[float], high: Optional[float], end: float
) -> List[Span]:
    """Spans where the signal is below `low` or above `high` (either may be None), merging consecutive samples;
    the last span lasts until `end`."""
    times, values = np.asarray(times, float), np.asarray(values, float)
    if not times.size or (low is None and high is None):
        return []
    outside = np.zeros(values.size, bool)
    with np.errstate(invalid='ignore'):
        if low is not None:
            outside |= values < low
        if high is not None:
            outside |= values > high
    spans = []
    for start, stop, value in state_segments(times, outside.astype(float), end):
        if value:
            spans.append((start, stop))
    return spans


def outside_now(value: Optional[float], low: Optional[float], high: Optional[float]) -> bool:
    if value is None or not math.isfinite(value):
        return False
    return (low is not None and value < low) or (high is not None and value > high)


def _hold(times: np.ndarray, values: np.ndarray, at: np.ndarray) -> np.ndarray:
    if not times.size:
        return np.full(at.size, np.nan)
    index = np.searchsorted(times, at, 'right') - 1
    result = values[np.clip(index, 0, None)].astype(float)
    result[index < 0] = np.nan
    return result


def xy_pairs(
    x_times: np.ndarray,
    x_values: np.ndarray,
    y_times: np.ndarray,
    y_values: np.ndarray,
    start: float = -math.inf,
    end: float = math.inf,
) -> Tuple[np.ndarray, np.ndarray]:
    """(x, y) of two signals at every time either has a point within [start, end], each holding its last value;
    pairs where either is unknown are left out."""
    x_times, y_times = np.asarray(x_times, float), np.asarray(y_times, float)
    times = np.union1d(x_times[(x_times >= start) & (x_times <= end)], y_times[(y_times >= start) & (y_times <= end)])
    xs = _hold(x_times, np.asarray(x_values, float), times)
    ys = _hold(y_times, np.asarray(y_values, float), times)
    valid = np.isfinite(xs) & np.isfinite(ys)
    return xs[valid], ys[valid]


# Overlay of a recorded log


@dataclass
class LogOverlay:
    """Signal values read from a log file, in the log's own time."""

    path: Path
    series: Dict[str, Tuple[np.ndarray, np.ndarray]] = field(default_factory=dict)
    start: Optional[float] = None  # Timestamp of the first frame
    trigger: Optional[float] = None  # Timestamp of the first frame matching the trigger, if one was given
    frames: int = 0

    def shifted(self, offset: float) -> Dict[str, Tuple[np.ndarray, np.ndarray]]:
        """The series with `offset` seconds added to their times."""
        return {key: (times + offset, values) for key, (times, values) in self.series.items()}


def signal_reader(key: str, database, fields: Mapping[str, object], multiplexers: Mapping[str, Tuple]):
    """A function giving a frame's value of a tracked key (a bit field or a database signal 'Message.Signal'),
    or None for frames without it; None when the key cannot be read from frames."""
    field_definition = fields.get(key)
    if field_definition is not None:
        multiplexer, mux_value = multiplexers.get(key, (None, None))

        def read_field(msg: can.Message) -> Optional[float]:
            if msg.arbitration_id != field_definition.frame_id or msg.is_extended_id != field_definition.extended:
                return None
            if multiplexer is not None and multiplexer.raw(msg.data) != mux_value:
                return None
            return field_definition.value(msg.data)

        return read_field
    message, _, signal = key.partition('.')
    if not signal or database is None:
        return None

    def read_signal(msg: can.Message) -> Optional[float]:
        definition = database.message_definition(msg)
        if definition is None:
            return None
        names = {definition.name} | {part.name for part in (getattr(definition, 'contained_messages', None) or [])}
        if message not in names:
            return None
        try:
            values = database.decode(msg, decode_choices=False) or {}
        except Exception:  # noqa: BLE001 - a frame that does not decode
            return None
        value = values.get(signal)
        return float(value) if isinstance(value, (int, float)) else None

    return read_signal


def read_overlay(
    path: str | Path,
    readers: Mapping[str, Callable[[can.Message], Optional[float]]],
    trigger: str = '',
    database=None,
    messages: Optional[Iterable[can.Message]] = None,
    max_points: int = 500_000,
) -> LogOverlay:
    """Read the values of the given keys from a log file (or `messages`), and the time of the first frame matching
    the `trigger` condition (core/trace/conditions.py syntax; '' for none). Raises ValueError for an unusable trigger and
    OSError/ValueError for an unreadable file."""
    condition = None
    if trigger.strip():
        try:
            condition = parse_condition(trigger)
        except ConditionError as e:
            raise ValueError(f'Trigger: {e}') from None
    overlay = LogOverlay(Path(path))
    points: Dict[str, Tuple[List[float], List[float]]] = {key: ([], []) for key in readers}

    def read_all(frames: Iterable[can.Message]) -> None:
        for msg in frames:
            if overlay.start is None:
                overlay.start = msg.timestamp
            overlay.frames += 1
            if msg.is_error_frame:
                continue
            if condition is not None and overlay.trigger is None and condition.matches(msg, database):
                overlay.trigger = msg.timestamp
            if msg.is_remote_frame:
                continue
            for key, read in readers.items():
                times, values = points[key]
                if len(times) < max_points:
                    value = read(msg)
                    if value is not None:
                        times.append(msg.timestamp)
                        values.append(value)

    if messages is None:
        with open_log_reader(str(path)) as reader:
            read_all(reader)
    else:
        read_all(messages)
    overlay.series = {
        key: (np.asarray(times, float), np.asarray(values, float)) for key, (times, values) in points.items()
    }
    return overlay


def alignment_offset(overlay: LogOverlay, live_trigger: Optional[float], live_start: Optional[float]) -> float:
    """Seconds to add to the log's times: its trigger onto the live trigger when both are known, else its start
    onto the start of the live session."""
    if overlay.trigger is not None and live_trigger is not None:
        return live_trigger - overlay.trigger
    if overlay.start is not None and live_start is not None:
        return live_start - overlay.start
    return 0.0


def latest_match(frames: Iterable[can.Message], condition_text: str, database=None) -> Optional[float]:
    """The timestamp of the last frame matching a condition, in frames given oldest first."""
    condition = parse_condition(condition_text)
    found = None
    for msg in frames:
        if not msg.is_error_frame and condition.matches(msg, database):
            found = msg.timestamp
    return found
