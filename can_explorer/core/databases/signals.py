from typing import Dict, List, Optional, Set, Tuple

import can
import numpy as np

from can_explorer.core.databases.decoding import DbcDecoder
from can_explorer.core.bus.frame_batch import FrameBatch, identifier_key
from can_explorer.core.reverse.fields import BitField


class SignalSeries:
    """Time series of one signal, in two numpy arrays (16 bytes per point; Python lists of floats cost 64).

    Holds at least the newest `max_points` points. The arrays have room for a quarter more; when they are full the
    oldest points are dropped at once, so appending stays cheap. `times` and `values` are views of the points held;
    take a copy to keep them across appends.
    """

    __slots__ = ('max_points', 'unit', '_times', '_values', '_count')

    INITIAL = 1024  # Points of room at first; the arrays double up to max_points * 1.25

    def __init__(self, max_points: int, unit: str = ''):
        self.max_points = max(1, max_points)
        self.unit = unit
        self._times = np.empty(min(self.INITIAL, self._room), np.float64)
        self._values = np.empty(len(self._times), np.float64)
        self._count = 0

    @property
    def _room(self) -> int:
        return self.max_points + max(1, self.max_points // 4)

    @property
    def times(self) -> np.ndarray:
        return self._times[: self._count]

    @property
    def values(self) -> np.ndarray:
        return self._values[: self._count]

    def __len__(self) -> int:
        return self._count

    def _make_room(self, points: int) -> None:
        """Room for `points` more points: grow the arrays, or drop the oldest points once at full size."""
        needed = self._count + points
        if needed <= len(self._times):
            return
        if needed <= self._room:
            size = max(needed, min(2 * len(self._times), self._room))
            self._times = np.resize(self._times, size)
            self._values = np.resize(self._values, size)
            return
        keep = max(0, min(self._count, self.max_points - points))
        if len(self._times) < self._room:
            self._times = np.resize(self._times, self._room)
            self._values = np.resize(self._values, self._room)
        self._times[:keep] = self._times[self._count - keep : self._count]
        self._values[:keep] = self._values[self._count - keep : self._count]
        self._count = keep

    def append(self, timestamp: float, value: float) -> None:
        if self._count >= len(self._times):
            self._make_room(1)
        self._times[self._count] = timestamp
        self._values[self._count] = value
        self._count += 1

    def extend(self, times, values) -> None:
        """Append many points at once (arrays or sequences of equal length, in time order)."""
        times = np.asarray(times, np.float64)
        values = np.asarray(values, np.float64)
        if len(times) > self.max_points:
            times, values = times[-self.max_points :], values[-self.max_points :]
        count = len(times)
        if not count:
            return
        self._make_room(count)
        self._times[self._count : self._count + count] = times
        self._values[self._count : self._count + count] = values
        self._count += count

    def window(self, start: float, end: float) -> Tuple[np.ndarray, np.ndarray]:
        """Points with start <= time <= end, plus the point just before the window so lines enter it."""
        times = self.times
        first = max(0, int(np.searchsorted(times, start, 'left')) - 1)
        last = int(np.searchsorted(times, end, 'left'))
        last = min(self._count, max(last, first) + 1)
        return times[first:last], self.values[first:last]

    @property
    def last(self) -> Optional[Tuple[float, float]]:
        if not self._count:
            return None
        return float(self._times[self._count - 1]), float(self._values[self._count - 1])

    @property
    def first(self) -> Optional[Tuple[float, float]]:
        return (float(self._times[0]), float(self._values[0])) if self._count else None

    def value_at(self, time: float) -> Optional[float]:
        """The value at `time`: of the last point at or before it (signals hold their value between frames)."""
        index = int(np.searchsorted(self.times, time, 'right')) - 1
        return float(self._values[index]) if index >= 0 else None

    def statistics(self, start: float, end: float) -> Optional[Tuple[float, float, float, int]]:
        """(minimum, maximum, mean, count) of the finite values with start <= time <= end."""
        times = self.times
        first = int(np.searchsorted(times, start, 'left'))
        last = int(np.searchsorted(times, end, 'right'))
        values = self._values[first:last]
        values = values[np.isfinite(values)]
        if not values.size:
            return None
        return float(values.min()), float(values.max()), float(values.mean()), int(values.size)

    def clear(self) -> None:
        self._count = 0


class SignalTracker:
    """Records the values of selected database signals, and of bit fields without a database, for plotting.

    Only frames carrying a tracked signal are decoded, so tracking does not slow down the other traffic.
    """

    def __init__(self, max_points: int = 200_000):
        self.max_points = max_points
        self.series: Dict[str, SignalSeries] = {}
        self.fields: Dict[str, BitField] = {}  # By key, e.g. '1A0[16|8@1+]'
        self.multiplexers: Dict[str, Tuple[BitField, Optional[int]]] = {}  # Of multiplexed fields, by key
        self.intervals: Dict[str, Tuple[int, bool]] = {}  # Δt series, by key: (frame_id, extended)
        self._by_message: Dict[str, Set[str]] = {}
        self._fields_by_id: Dict[Tuple[int, bool], List[Tuple[str, BitField, Optional[BitField], Optional[int]]]] = {}
        self._intervals_by_id: Dict[Tuple[int, bool], List[str]] = {}
        self._interval_last: Dict[str, float] = {}  # Last frame timestamp seen, per interval key
        self.external: Set[str] = set()  # Series fed from outside the frames, e.g. XCP measurements
        self._changed = False
        # Batches: whether frames of an identifier key (FrameBatch.keys) carry a tracked database signal
        self._database_relevant: Dict[int, bool] = {}
        self._relevant_database = None
        self._relevant_keys: Optional[np.ndarray] = None  # Keys of tracked bit fields and intervals

    @staticmethod
    def key(message: str, signal: str) -> str:
        return f'{message}.{signal}'

    @property
    def tracked(self) -> List[str]:
        return list(self.series)

    def track(self, message: str, signal: str, unit: str = '') -> str:
        self._tracking_changed()
        key = self.key(message, signal)
        if key not in self.series:
            self.series[key] = SignalSeries(self.max_points, unit)
            self._by_message.setdefault(message, set()).add(signal)
        return key

    def untrack(self, message: str, signal: str) -> None:
        self._tracking_changed()
        key = self.key(message, signal)
        if self.series.pop(key, None) is not None:
            signals = self._by_message[message]
            signals.discard(signal)
            if not signals:
                del self._by_message[message]

    @staticmethod
    def field_key(field: BitField, multiplexer: Optional[BitField] = None, mux_value: Optional[int] = None) -> str:
        """E.g. '1A0[16|8@1+]', or '600[8|16@1+] if 600[0|2@1+]=1' for a multiplexed field."""
        return field.key if multiplexer is None else f'{field.key} if {multiplexer.key}={mux_value}'

    def track_field(
        self,
        field: BitField,
        unit: str = '',
        multiplexer: Optional[BitField] = None,
        mux_value: Optional[int] = None,
    ) -> str:
        """Track a bit field, of the frames with multiplexer == mux_value when given; one tracked already at the same
        bits is replaced (e.g. with another factor)."""
        self._tracking_changed()
        key = self.field_key(field, multiplexer, mux_value)
        self.untrack_key(key)
        self.series[key] = SignalSeries(self.max_points, unit)
        self.fields[key] = field
        if multiplexer is not None:
            self.multiplexers[key] = (multiplexer, mux_value)
        self._fields_by_id.setdefault((field.frame_id, field.extended), []).append((key, field, multiplexer, mux_value))
        return key

    def backfill(self, key: str, messages) -> None:
        """Add the values of a tracked field in earlier frames, e.g. of the trace, in time order."""
        field, series = self.fields.get(key), self.series.get(key)
        if field is None or series is None:
            return
        multiplexer, mux_value = self.multiplexers.get(key, (None, None))
        for msg in messages:
            if msg.arbitration_id == field.frame_id and msg.is_extended_id == field.extended:
                if multiplexer is not None and multiplexer.raw(msg.data) != mux_value:
                    continue
                value = field.value(msg.data)
                if value is not None:
                    series.append(msg.timestamp, value)
        self._changed = True

    @staticmethod
    def interval_key(frame_id: int, extended: bool) -> str:
        """E.g. 'Δt 1A0' or 'Δt 18FEF1FE': the inter-frame interval series of one identifier."""
        return f'Δt {frame_id:08X}' if extended else f'Δt {frame_id:03X}'

    def track_interval(self, frame_id: int, extended: bool, unit: str = 'ms') -> str:
        """Track the inter-frame interval (Δt between consecutive frames) of one identifier, as a time series."""
        self._tracking_changed()
        key = self.interval_key(frame_id, extended)
        self.untrack_key(key)
        self.series[key] = SignalSeries(self.max_points, unit)
        self.intervals[key] = (frame_id, extended)
        self._intervals_by_id.setdefault((frame_id, extended), []).append(key)
        return key

    def backfill_interval(self, key: str, messages) -> None:
        """Add the intervals of a tracked identifier in earlier frames, e.g. of the trace, in time order."""
        info, series = self.intervals.get(key), self.series.get(key)
        if info is None or series is None:
            return
        frame_id, extended = info
        last: Optional[float] = None
        for msg in messages:
            if msg.arbitration_id == frame_id and msg.is_extended_id == extended:
                if msg.is_remote_frame or msg.is_error_frame:
                    continue
                if last is not None:
                    series.append(msg.timestamp, (msg.timestamp - last) * 1000.0)
                last = msg.timestamp
        if last is not None:
            self._interval_last[key] = last
        self._changed = True

    def track_external(self, key: str, unit: str = '') -> str:
        """Track values that do not come from frames (e.g. 'XCP.EngineSpeed'); `append_external` adds them."""
        if key not in self.series:
            self.series[key] = SignalSeries(self.max_points, unit)
        self.external.add(key)
        return key

    def append_external(self, key: str, timestamp: float, value: float) -> None:
        series = self.series.get(key)
        if series is not None and key in self.external:
            series.append(timestamp, value)
            self._changed = True

    def untrack_key(self, key: str) -> None:
        """Stop tracking a field, signal or interval by its key."""
        self._tracking_changed()
        if key in self.external:
            self.external.discard(key)
            self.series.pop(key, None)
            return
        if key in self.intervals:
            self.series.pop(key, None)
            self._interval_last.pop(key, None)
            frame_id, extended = self.intervals.pop(key)
            id_key = (frame_id, extended)
            remaining = [existing for existing in self._intervals_by_id.get(id_key, []) if existing != key]
            if remaining:
                self._intervals_by_id[id_key] = remaining
            else:
                self._intervals_by_id.pop(id_key, None)
            return
        field = self.fields.pop(key, None)
        if field is not None:
            self.series.pop(key, None)
            self.multiplexers.pop(key, None)
            id_key = (field.frame_id, field.extended)
            remaining = [entry for entry in self._fields_by_id[id_key] if entry[0] != key]
            if remaining:
                self._fields_by_id[id_key] = remaining
            else:
                del self._fields_by_id[id_key]
            return
        message, _, signal = key.partition('.')
        if signal:
            self.untrack(message, signal)

    def untrack_all(self, fields: bool = True) -> None:
        """Stop tracking the database signals, and the bit fields and intervals unless `fields` is false."""
        self._tracking_changed()
        if fields:
            self.series.clear()
            self.external.clear()
            self.fields.clear()
            self.multiplexers.clear()
            self._fields_by_id.clear()
            self.intervals.clear()
            self._intervals_by_id.clear()
            self._interval_last.clear()
        else:
            kept = set(self.fields) | set(self.intervals) | self.external
            for key in [key for key in self.series if key not in kept]:
                del self.series[key]
        self._by_message.clear()

    def update(self, msg: can.Message, database: Optional[DbcDecoder]) -> None:
        if self._intervals_by_id and not msg.is_remote_frame and not msg.is_error_frame:
            keys = self._intervals_by_id.get((msg.arbitration_id, msg.is_extended_id))
            if keys:
                for key in keys:
                    last = self._interval_last.get(key)
                    if last is not None:
                        self.series[key].append(msg.timestamp, (msg.timestamp - last) * 1000.0)
                        self._changed = True
                    self._interval_last[key] = msg.timestamp
        if self._fields_by_id:
            fields = self._fields_by_id.get((msg.arbitration_id, msg.is_extended_id))
            if fields and not msg.is_remote_frame and not msg.is_error_frame:
                for key, field, multiplexer, mux_value in fields:
                    if multiplexer is not None and multiplexer.raw(msg.data) != mux_value:
                        continue
                    value = field.value(msg.data)
                    if value is not None:
                        self.series[key].append(msg.timestamp, value)
                        self._changed = True
        if not self._by_message or database is None:
            return
        definition = database.message_definition(msg)
        if definition is None:
            return
        # Container frames carry several PDUs, each tracked under its own name
        names = [part.name for part in getattr(definition, 'contained_messages', None) or [definition]]
        if not any(name in self._by_message for name in names):
            return
        try:
            if len(names) > 1 or getattr(definition, 'is_container', False):
                parts = database.decode_message(definition, msg.data, decode_choices=False)
            else:
                parts = [
                    (definition.name, definition.decode(bytes(msg.data), decode_choices=False, allow_truncated=True))
                ]
        except Exception:
            return
        for name, values in parts:
            for signal in self._by_message.get(name, ()):
                value = values.get(signal)
                if isinstance(value, (int, float)):
                    self.series[self.key(name, signal)].append(msg.timestamp, float(value))
                    self._changed = True

    def _tracking_changed(self) -> None:
        self._database_relevant.clear()
        self._relevant_keys = None

    def update_batch(self, batch: FrameBatch, database: Optional[DbcDecoder]) -> None:
        """`update` with the frames of a batch that carry something tracked, in order; the others are skipped
        without looking at them one by one."""
        track_database = bool(self._by_message) and database is not None
        if not (self._intervals_by_id or self._fields_by_id or track_database):
            return
        if len(batch) <= 32:
            for msg in batch.messages:
                self.update(msg, database)
            return
        keys = batch.keys()
        if self._relevant_keys is None:
            self._relevant_keys = np.array(
                sorted({identifier_key(*key) for key in (*self._fields_by_id, *self._intervals_by_id)}), np.uint32
            )
        mask = np.isin(keys, self._relevant_keys)
        if track_database:
            if database is not self._relevant_database:
                self._database_relevant.clear()
                self._relevant_database = database
            relevant = self._database_relevant
            unique, first = np.unique(keys, return_index=True)
            tracked = []
            for key, row in zip(unique.tolist(), first.tolist(), strict=True):
                known = relevant.get(key)
                if known is None:
                    known = relevant[key] = self._carries_tracked_signal(batch.message(row), database)
                if known:
                    tracked.append(key)
            if tracked:
                mask |= np.isin(keys, np.array(tracked, np.uint32))
        rows = np.flatnonzero(mask)
        if not rows.size:
            return
        if rows.size * 4 > len(batch):  # Many: build all messages at once
            every = batch.messages
            messages = [every[row] for row in rows.tolist()]
        else:
            messages = [batch.message(row) for row in rows.tolist()]
        for msg in messages:
            self.update(msg, database)

    def _carries_tracked_signal(self, msg: can.Message, database: DbcDecoder) -> bool:
        definition = database.message_definition(msg)
        if definition is None:
            return False
        names = [part.name for part in getattr(definition, 'contained_messages', None) or [definition]]
        return any(name in self._by_message for name in names)

    def drain_changed(self) -> bool:
        changed, self._changed = self._changed, False
        return changed

    def clear(self) -> None:
        for series in self.series.values():
            series.clear()
        self._changed = True
