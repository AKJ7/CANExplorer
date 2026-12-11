from collections import OrderedDict
from collections.abc import Mapping
from typing import Dict, Iterator, List, Optional, Set, Tuple

import numpy as np

from can_explorer.core.bus.canxl import XL_ID
from can_explorer.core.bus.frame_batch import EXTENDED, RX, SMALL, XL, FrameBatch, build_message
from can_explorer.core.bus.frames import Frame
from can_explorer.core.trace.trace_store import TraceStore

TraceBuffer = TraceStore  # The former memory-only trace buffer; TraceStore without a history limit behaves the same

IdKey = Tuple[int, bool, bool]  # (arbitration_id, is_extended_id, is_rx)

SMALL_BATCH = SMALL  # Batches up to this size are cheaper frame by frame than with numpy


OTHER_KEY: IdKey = (-1, False, False)  # Frames of identifiers beyond the table's limit (see IdStatistics)
MAX_IDENTIFIERS = 65_536  # Identifiers the overview keeps; random or hostile traffic must not grow it without bound
PENDING_FRAMES = 1024  # Single frames queued before they are applied with numpy
FRAME_CACHE = 2048  # `IdEntry.last` frames kept, so rows on screen keep their identity and decoded-signal cache
_RX_CODE = 1 << 30
_EXTENDED_CODE = 1 << 29
# The identifier bits of a code: 29 for CAN, and bit 31 with priority and VCID for CAN XL (core/bus/canxl.py)
_ID_BITS = 0x1FFFFFFF | XL_ID


def _code(can_id: int, extended: bool, rx: bool) -> int:
    """One number per IdKey: the identifier, the extended flag in bit 29 and the direction in bit 30."""
    return can_id | (_EXTENDED_CODE if extended else 0) | (_RX_CODE if rx else 0)


def _key(code: int) -> IdKey:
    return code & _ID_BITS, bool(code & _EXTENDED_CODE), bool(code & _RX_CODE)


class IdEntry:
    """One identifier of IdStatistics, read from its arrays: count, cycle time, the last frame and the data of the
    frame before. `last` is built when asked for (and cached for a while), so the table holds no frame objects."""

    __slots__ = ('_table', '_slot')

    def __init__(self, table: 'IdStatistics', slot: int):
        self._table, self._slot = table, slot

    @property
    def count(self) -> int:
        self._table._flush()
        return int(self._table._count[self._slot])

    @property
    def cycle_time(self) -> Optional[float]:
        self._table._flush()
        cycle = float(self._table._cycle[self._slot])
        return None if cycle != cycle else cycle  # NaN: only one frame so far

    @property
    def cycle_min(self) -> Optional[float]:
        """The shortest interval between two frames so far, in seconds (None with fewer than two frames)."""
        return self._table._interval_stat(self._slot)[0]

    @property
    def cycle_max(self) -> Optional[float]:
        return self._table._interval_stat(self._slot)[1]

    @property
    def cycle_mean(self) -> Optional[float]:
        return self._table._interval_stat(self._slot)[2]

    @property
    def jitter(self) -> Optional[float]:
        """Standard deviation of the intervals between frames, in seconds (None with fewer than two intervals)."""
        return self._table._interval_stat(self._slot)[3]

    @property
    def first_seen(self) -> float:
        """Timestamp of the identifier's first frame."""
        self._table._flush()
        return float(self._table._first_seen[self._slot])

    @property
    def bits(self) -> Tuple[float, float]:
        """Bits the identifier's frames took on the bus so far: (at the nominal rate, at the data rate); see
        busstats.frame_bits."""
        self._table._flush()
        return float(self._table._bits_nominal[self._slot]), float(self._table._bits_data[self._slot])

    @property
    def previous_data(self) -> Optional[bytearray]:
        self._table._flush()
        return self._table._previous_data(self._slot)

    @property
    def last(self) -> Frame:
        self._table._flush()
        return self._table._last_frame(self._slot)

    @property
    def changed(self) -> Tuple[bool, ...]:
        """Which bytes differ from the previous frame. Computed on demand, only for displayed rows."""
        data, previous = self.last.message.data, self.previous_data
        if previous is None:
            return (True,) * len(data)
        return tuple(i >= len(previous) or previous[i] != byte for i, byte in enumerate(data))


class _Entries(Mapping):
    """`IdStatistics.entries`: IdKey -> IdEntry, a view of the arrays."""

    def __init__(self, table: 'IdStatistics'):
        self._table = table

    def __getitem__(self, key: IdKey) -> IdEntry:
        self._table._flush()
        slot = self._table._slots.get(_code(*key)) if key[0] >= 0 else None
        if slot is None:
            raise KeyError(key)
        return IdEntry(self._table, slot)

    def __iter__(self) -> Iterator[IdKey]:
        self._table._flush()
        return (_key(code) for code in self._table._codes[: self._table._used].tolist())

    def __len__(self) -> int:
        self._table._flush()
        return self._table._used

    def __contains__(self, key) -> bool:
        self._table._flush()
        return isinstance(key, tuple) and key[0] >= 0 and _code(*key) in self._table._slots


class IdStatistics:
    """Per-identifier overview: last frame, count, cycle time and which bytes changed.

    Kept in arrays, one slot per (identifier, extended, direction): about 150 bytes an identifier instead of a
    frame object, a message and their data each (~1.5 KB). At most `max_identifiers` are kept; frames of further
    identifiers are only counted (`other_frames`, shown as one row under OTHER_KEY), so traffic with random
    identifiers cannot grow the memory without bound. Payloads over 8 bytes (CAN FD) are kept aside per slot.
    """

    INITIAL = 256  # Slots at first; the arrays double up to max_identifiers
    # Per-slot arrays, all grown together (`_cycle`, `_previous_length` and `_interval_min` have their own fill)
    _ARRAYS = (
        '_codes',
        '_count',
        '_time',
        '_flags',
        '_dlc',
        '_length',
        '_channel',
        '_data',
        '_previous',
        '_first_seen',
        '_intervals',
        '_interval_sum',
        '_interval_squares',
        '_interval_max',
        '_bits_nominal',
        '_bits_data',
    )

    def __init__(self, max_identifiers: int = MAX_IDENTIFIERS):
        self.max_identifiers = max(1, max_identifiers)
        self._frames: OrderedDict = OrderedDict()  # slot -> (count when built, Frame)
        self.clear()
        self._added = False

    def clear(self) -> None:
        size = min(self.INITIAL, self.max_identifiers)
        self._slots: Dict[int, int] = {}  # Code -> slot
        self._used = 0
        self._codes = np.zeros(size, np.uint32)
        self._count = np.zeros(size, np.int64)
        self._time = np.zeros(size, np.float64)  # Of the last frame
        self._cycle = np.full(size, np.nan)
        self._flags = np.zeros(size, np.uint8)
        self._dlc = np.zeros(size, np.uint8)
        self._length = np.zeros(size, np.uint16)  # Up to 2048 bytes (CAN XL)
        self._channel = np.zeros(size, np.uint16)  # Index into _channels
        self._data = np.zeros((size, 8), np.uint8)
        self._previous = np.zeros((size, 8), np.uint8)
        self._previous_length = np.full(size, -1, np.int16)  # -1: no previous frame
        self._info: List[str] = [''] * size
        # Interval statistics: count, sum and sum of squares (mean and jitter), shortest and longest
        self._first_seen = np.zeros(size, np.float64)
        self._intervals = np.zeros(size, np.uint32)
        self._interval_sum = np.zeros(size, np.float64)
        self._interval_squares = np.zeros(size, np.float64)
        self._interval_min = np.full(size, np.inf, np.float32)  # Extremes need no more precision than this
        self._interval_max = np.zeros(size, np.float32)
        # Bus bits of the frames (busstats.frame_bits), for each identifier's share of the bus time
        self._bits_nominal = np.zeros(size, np.float64)
        self._bits_data = np.zeros(size, np.float64)
        self._long: Dict[int, bytes] = {}  # Slot -> payload of the last frame, when over 8 bytes
        self._xl: Dict[int, tuple] = {}  # Slot -> (SDU type, CAN XL flags, acceptance field) of its last CAN XL frame
        self._long_previous: Dict[int, bytes] = {}
        self._channels: List = [None]
        self._channel_codes: Dict = {None: 0}
        self._frames.clear()
        self._pending: List[Frame] = []
        self._other_frames = 0
        self._changed: Set[int] = set()
        self._added = True

    @property
    def entries(self) -> _Entries:
        """IdKey -> IdEntry, a view of the arrays. Made on access: a view kept in an attribute would be a reference
        cycle, and the table (up to megabytes) would then only be freed by a garbage collection pass."""
        return _Entries(self)

    # Slots

    def _grow(self) -> None:
        size = min(2 * len(self._codes), self.max_identifiers)
        old = len(self._cycle)
        for name in self._ARRAYS:
            array = getattr(self, name)
            grown = np.zeros((size, *array.shape[1:]), array.dtype)
            grown[:old] = array
            setattr(self, name, grown)
        self._cycle = np.concatenate([self._cycle, np.full(size - old, np.nan)])
        self._interval_min = np.concatenate([self._interval_min, np.full(size - old, np.inf, np.float32)])
        self._previous_length = np.concatenate([self._previous_length, np.full(size - old, -1, np.int16)])
        self._info.extend([''] * (size - old))

    def _slot(self, code: int) -> Optional[int]:
        """The slot of a code, a new one if there is room; None when the table is full."""
        slot = self._slots.get(code)
        if slot is not None:
            return slot
        if self._used >= self.max_identifiers:
            return None
        if self._used == len(self._codes):
            self._grow()
        slot = self._slots[code] = self._used
        self._used += 1
        self._codes[slot] = code
        self._count[slot] = 0
        self._intervals[slot] = 0
        self._interval_sum[slot] = self._interval_squares[slot] = self._interval_max[slot] = 0.0
        self._interval_min[slot] = np.inf
        self._bits_nominal[slot] = self._bits_data[slot] = 0.0
        self._added = True
        return slot

    def _channel_code(self, channel) -> int:
        code = self._channel_codes.get(channel)
        if code is None:
            code = self._channel_codes[channel] = len(self._channels)
            self._channels.append(channel)
        return code

    # Reading

    def _interval_stat(self, slot: int) -> Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
        """(shortest, longest, mean, standard deviation) of a slot's intervals, None where unknown."""
        self._flush()
        count = int(self._intervals[slot])
        if not count:
            return None, None, None, None
        mean = float(self._interval_sum[slot]) / count
        deviation = None
        if count > 1:
            variance = float(self._interval_squares[slot]) / count - mean * mean
            deviation = max(0.0, variance) ** 0.5
        return float(self._interval_min[slot]), float(self._interval_max[slot]), mean, deviation

    def bus_bits(self) -> Tuple[np.ndarray, np.ndarray]:
        """(nominal-rate bits, data-rate bits) of each identifier kept, in the order of `columns()`."""
        self._flush()
        return self._bits_nominal[: self._used], self._bits_data[: self._used]

    def first_seen_times(self) -> np.ndarray:
        """The first frame's timestamp of each identifier kept, in the order of `columns()`."""
        self._flush()
        return self._first_seen[: self._used]

    def last_times(self) -> np.ndarray:
        """The last frame's timestamp of each identifier kept, in the order of `columns()`."""
        self._flush()
        return self._time[: self._used]

    @property
    def newest_time(self) -> Optional[float]:
        """The timestamp of the newest frame of any identifier kept (None without frames)."""
        self._flush()
        return float(self._time[: self._used].max()) if self._used else None

    def _previous_data(self, slot: int) -> Optional[bytearray]:
        length = int(self._previous_length[slot])
        if length < 0:
            return None
        if length > 8:
            return bytearray(self._long_previous.get(slot, b''))
        return bytearray(self._previous[slot, :length].tobytes())

    def _last_frame(self, slot: int) -> Frame:
        count = int(self._count[slot])
        cached = self._frames.get(slot)
        if cached is not None and cached[0] == count:
            self._frames.move_to_end(slot)
            return cached[1]
        length = int(self._length[slot])
        data = self._long.get(slot, b'') if length > 8 else self._data[slot, :length].tobytes()
        can_id, _, _ = _key(int(self._codes[slot]))
        msg = build_message(
            float(self._time[slot]),
            can_id,
            int(self._flags[slot]),
            int(self._dlc[slot]),
            data,
            self._channels[int(self._channel[slot])],
            self._xl.get(slot),
        )
        frame = Frame(msg, self._info[slot])
        self._remember(slot, count, frame)
        return frame

    def _remember(self, slot: int, count: int, frame: Frame) -> None:
        self._frames[slot] = (count, frame)
        self._frames.move_to_end(slot)
        if len(self._frames) > FRAME_CACHE:
            self._frames.popitem(last=False)

    @property
    def other_frames(self) -> int:
        """Frames of identifiers beyond `max_identifiers`, which are not kept."""
        self._flush()
        return self._other_frames

    def columns(self) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """(identifier, flags, count, cycle time in s, NaN if unknown) of the identifiers kept, as array views."""
        self._flush()
        used = self._used
        return (
            self._codes[:used] & np.uint32(_ID_BITS),
            self._flags[:used],
            self._count[:used],
            self._cycle[:used],
        )

    def top(self, count: int) -> List[IdEntry]:
        """The `count` identifiers with the most frames, most first."""
        self._flush()
        slots = np.argsort(-self._count[: self._used], kind='stable')[:count]
        return [IdEntry(self, slot) for slot in slots.tolist()]

    def matching_keys(self, message_filter) -> List[IdKey]:
        """The keys whose identifier and frame type match a MessageFilter (vectorised)."""
        from can_explorer.core.trace.trace_columns import filter_mask

        ids, flags, _, _ = self.columns()  # Flushes
        mask = filter_mask(message_filter, ids, flags)
        return [_key(code) for code in self._codes[: self._used][mask].tolist()]

    @staticmethod
    def key(frame: Frame) -> IdKey:
        msg = frame.message
        return msg.arbitration_id, msg.is_extended_id, msg.is_rx

    # Updating

    def update(self, frame: Frame) -> None:
        """Count one frame. Frames are queued and applied with numpy in blocks (or before the table is read): writing
        single array elements costs more than the frame itself."""
        self._pending.append(frame)
        if len(self._pending) >= PENDING_FRAMES:
            self._flush()

    def _flush(self) -> None:
        if not self._pending:
            return
        frames, self._pending = self._pending, []
        batch = FrameBatch.from_messages([frame.message for frame in frames])
        batch.info = [frame.info for frame in frames]
        self._apply(batch, frames)

    def update_batch(self, batch: FrameBatch, frames=None) -> None:
        """`update` with each frame of a batch, in order. `frames` are the batch's frames as `Frame` objects when the
        caller has them."""
        count = len(batch)
        if count <= SMALL_BATCH:
            if frames is None:
                frames = [Frame(msg, batch.info_at(row)) for row, msg in enumerate(batch.messages)]
            for frame in frames:
                self.update(frame)
            return
        self._flush()
        self._apply(batch, frames)

    def _apply(self, batch: FrameBatch, frames=None) -> None:
        """The vectorised update with a batch (`frames`: its frames as `Frame` objects, if the caller has them)."""
        count = len(batch)
        flags = batch.flags
        codes = batch.id | ((flags & EXTENDED).astype(np.uint32) << np.uint32(29))
        codes = codes | ((flags & RX).astype(np.uint32) << np.uint32(29))  # RX is bit 1: shifted to bit 30
        # The last frame of each code, and the one before it (in this batch)
        unique, first_reversed, inverse, counts = np.unique(
            codes[::-1], return_index=True, return_inverse=True, return_counts=True
        )
        inverse = inverse[::-1]  # Row -> position in `unique`
        last_rows = count - 1 - first_reversed
        rest = np.ones(count, bool)
        rest[last_rows] = False
        rest_rows = np.flatnonzero(rest)
        previous_rows = np.full(len(unique), -1, np.int64)
        if rest_rows.size:
            rest_unique, rest_first = np.unique(codes[rest_rows][::-1], return_index=True)
            previous_rows[np.searchsorted(unique, rest_unique)] = rest_rows[::-1][rest_first]
        # Slots (new ones where there is room); codes without one only count
        slot_of = self._slot
        slots = np.fromiter((-1 if (s := slot_of(code)) is None else s for code in unique.tolist()), np.int64)
        self._add_intervals_and_bits(batch, slots, inverse)
        kept = slots >= 0
        if not kept.all():
            self._other_frames += int(counts[~kept].sum())
            self._changed.add(-1)
            slots, last_rows, previous_rows, counts, unique = (
                slots[kept],
                last_rows[kept],
                previous_rows[kept],
                counts[kept],
                unique[kept],
            )
        if not slots.size:
            return
        timestamps, lengths, data = batch.timestamp, batch.length, batch.data
        width = min(8, batch.width)
        # The previous frame: from this batch where it has two or more, else the slot's last frame so far
        in_batch = previous_rows >= 0
        carried = slots[~in_batch & (self._count[slots] > 0)]
        carried_rows = last_rows[~in_batch & (self._count[slots] > 0)]
        self._previous[carried] = self._data[carried]
        self._previous_length[carried] = self._length[carried]
        long_carried = self._length[carried] > 8
        for slot in carried[long_carried].tolist():
            self._long_previous[slot] = self._long.get(slot, b'')
        if self._long_previous:
            for slot in carried[~long_carried].tolist():
                self._long_previous.pop(slot, None)
        self._cycle[carried] = timestamps[carried_rows] - self._time[carried]
        here, rows = slots[in_batch], previous_rows[in_batch]
        self._previous[here] = 0
        self._previous[here, :width] = data[rows, :width]
        self._previous_length[here] = lengths[rows]
        self._cycle[here] = timestamps[last_rows[in_batch]] - timestamps[rows]
        for slot, row in zip(here.tolist(), rows.tolist(), strict=True):
            if lengths[row] > 8:
                self._long_previous[slot] = data[row, : lengths[row]].tobytes()
            else:
                self._long_previous.pop(slot, None)
        # The last frame
        self._time[slots] = timestamps[last_rows]
        self._flags[slots] = flags[last_rows]
        self._dlc[slots] = batch.dlc[last_rows]
        self._length[slots] = lengths[last_rows]
        self._data[slots] = 0
        self._data[slots, :width] = data[last_rows, :width]
        if batch.channels is None:
            self._channel[slots] = self._channel_code(batch.channel)
        else:
            self._channel[slots] = [self._channel_code(batch.channels[row]) for row in last_rows.tolist()]
        long_rows = lengths[last_rows] > 8
        for slot in slots[~long_rows].tolist():
            self._long.pop(slot, None)
        for slot, row in zip(slots[long_rows].tolist(), last_rows[long_rows].tolist(), strict=True):
            self._long[slot] = data[row, : lengths[row]].tobytes()
        xl_rows = (flags[last_rows] & XL) != 0
        if xl_rows.any():  # The CAN XL fields of the last frame (the slot of a CAN XL identifier has only those)
            xl = batch.xl
            for slot, row in zip(slots[xl_rows].tolist(), last_rows[xl_rows].tolist(), strict=True):
                self._xl[slot] = tuple(xl[row].tolist()) if xl is not None else (0, 0, 0)
        info = batch.info
        if info is not None:
            for slot, row in zip(slots.tolist(), last_rows.tolist(), strict=True):
                self._info[slot] = info[row]
        else:
            for slot in slots.tolist():
                self._info[slot] = ''
        self._count[slots] += counts
        self._changed.update(unique.tolist())
        if frames is not None and self._frames:  # Rows on screen keep the caller's frame (identity, signal cache)
            cached = self._frames
            for slot, row in zip(slots.tolist(), last_rows.tolist(), strict=True):
                if slot in cached:
                    self._remember(slot, int(self._count[slot]), frames[row])

    def _add_intervals_and_bits(self, batch: FrameBatch, slots: np.ndarray, inverse: np.ndarray) -> None:
        """Interval statistics and bus bits of a batch's frames, before the slots' last frames are replaced.
        `slots`: the slot of each unique code (-1: not kept); `inverse`: each row's position in the unique codes."""
        from can_explorer.core.analysis.busstats import frame_bits

        kept = slots >= 0
        if not kept.any():
            return
        groups = len(slots)
        kept_slots = slots[kept]
        nominal, data = frame_bits(batch)
        self._bits_nominal[kept_slots] += np.bincount(inverse, weights=nominal, minlength=groups)[kept]
        self._bits_data[kept_slots] += np.bincount(inverse, weights=data, minlength=groups)[kept]
        # The rows of each code in time order (a stable sort of 16-bit positions is a radix sort: linear time)
        order = np.argsort(inverse.astype(np.uint16) if groups <= 0xFFFF else inverse, kind='stable')
        ordered = inverse[order]
        times = batch.timestamp[order]
        starts = np.ones(order.size, bool)
        starts[1:] = ordered[1:] != ordered[:-1]
        first_times = times[starts]  # Of every unique code, in order
        new = kept & (self._count[np.where(kept, slots, 0)] == 0)
        self._first_seen[slots[new]] = first_times[new]
        # Intervals within the batch, and from a code's last frame so far to its first in the batch
        within = ~starts[1:]
        interval_groups = ordered[1:][within]
        intervals = np.diff(times)[within]
        seen = kept & ~new
        interval_groups = np.concatenate([interval_groups, np.flatnonzero(seen)])
        intervals = np.concatenate([intervals, first_times[seen] - self._time[slots[seen]]])
        valid = (intervals >= 0) & kept[interval_groups]  # Timestamps going back (merged channels) give none
        interval_groups, intervals = interval_groups[valid], intervals[valid]
        if not intervals.size:
            return
        counts = np.bincount(interval_groups, minlength=groups)
        has = kept & (counts > 0)
        target = slots[has]
        self._intervals[target] += counts[has].astype(np.uint32)
        self._interval_sum[target] += np.bincount(interval_groups, weights=intervals, minlength=groups)[has]
        self._interval_squares[target] += np.bincount(interval_groups, weights=intervals * intervals, minlength=groups)[
            has
        ]
        shortest = np.full(groups, np.inf, np.float32)
        longest = np.zeros(groups, np.float32)
        np.minimum.at(shortest, interval_groups, intervals.astype(np.float32))
        np.maximum.at(longest, interval_groups, intervals.astype(np.float32))
        self._interval_min[target] = np.minimum(self._interval_min[target], shortest[has])
        self._interval_max[target] = np.maximum(self._interval_max[target], longest[has])

    def drain_changes(self) -> Tuple[bool, Set[IdKey]]:
        """Return (whether new identifiers appeared, identifiers updated) since the last call. OTHER_KEY stands for
        the frames of identifiers beyond the limit."""
        self._flush()
        changed = {OTHER_KEY if code < 0 else _key(code) for code in self._changed}
        result = self._added, changed
        self._added, self._changed = False, set()
        return result
