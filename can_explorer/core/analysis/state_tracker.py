"""State tracker: a timing diagram of states and events, one row per item, on the time axis of the signal plots.

Row kinds:

- **Digital rows** hold a value between changes and are drawn as levels or labelled bands:
  ``signal`` (a database signal, e.g. a bit or a value-table signal: ``Off``/``Run``/``Crank``), ``variable`` (a
  simulation variable), ``condition`` (a trigger condition of core/trace/conditions.py, true or false) and ``nm``
  (whether the network is awake: AUTOSAR NM PDUs seen within the NM timeout of each other).
- **Event rows** are tick marks: ``message`` (each frame of a message), ``error_frames``, ``bus_off`` (error frames
  reporting bus-off) and ``diagnostics`` (requests, responses and negative responses on two identifiers).

Frames come in as FrameBatch columns (live batches, or the trace read back in chunks) and every row is computed from
them with numpy: signals are cut out of the payload column bit by bit, conditions compare whole columns. Nothing
is done per frame in Python, so a long recording of a full bus can be scrolled smoothly. The only exception is a
condition on a container PDU, which is not supported.

An *edge* is a change of a digital row's value, or an event of an event row. Measurements count the edges between
the two cursors C1 and C2 of the signal plots; "jump to the next edge" moves a cursor to the next edge of a row.

The NM row shows the network state as seen on the bus: a node's own CanNm state (Repeat Message, Normal Operation,
Ready Sleep) is internal to it and is not on the bus; a network is awake from its first NM PDU until no NM PDU has
been seen for the NM timeout.

Qt-free; the GUI (gui/state_tracker.py) feeds it the session's batches and draws it.
"""

import math
import operator
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import numpy as np

from can_explorer.core.analysis.bushealth import ERR_BUSOFF
from can_explorer.core.bus.frame_batch import ERROR, REMOTE, FrameBatch, identifier_key
from can_explorer.core.bus.frames import parse_can_id
from can_explorer.core.databases.signals import SignalSeries
from can_explorer.core.reverse.fields import BitField
from can_explorer.core.trace.conditions import ConditionError, FrameCondition, SignalCondition, parse_condition
from can_explorer.core.trace.filters import MessageFilter
from can_explorer.core.trace.trace_columns import filter_mask

DIGITAL_KINDS = ('signal', 'variable', 'condition', 'nm')
EVENT_KINDS = ('message', 'error_frames', 'bus_off', 'diagnostics')
KINDS = DIGITAL_KINDS + EVENT_KINDS
KIND_TITLES = {
    'signal': 'Signal',
    'variable': 'Variable',
    'condition': 'Condition',
    'nm': 'NM network',
    'message': 'Message',
    'error_frames': 'Error frames',
    'bus_off': 'Bus off',
    'diagnostics': 'Diagnostics',
}
MAX_POINTS = 1_000_000  # Values or events kept per row (16 bytes each)
NM_RANGE = '500-5FF'  # AUTOSAR CanNm PDUs, by convention
NM_TIMEOUT = 2.0  # Seconds (CanNmTimeoutTime)
DIAGNOSTICS = '7E0,7E8'  # Request and response identifiers
EDGE_EPSILON = 1e-9  # Seconds: an edge at the cursor is not "the next" one
CHUNK_FRAMES = 200_000  # Frames read back from the trace at once

# Values of the diagnostics row
REQUEST, RESPONSE, NEGATIVE = 1.0, 2.0, 3.0
DIAGNOSTIC_LABELS = {REQUEST: 'Request', RESPONSE: 'Response', NEGATIVE: 'Negative response'}
BOOLEAN_LABELS = {0.0: 'false', 1.0: 'true'}
NM_LABELS = {0.0: 'Bus sleep', 1.0: 'Awake'}

_OPERATORS: Dict[str, Callable] = {
    '==': operator.eq,
    '=': operator.eq,
    '!=': operator.ne,
    '>=': operator.ge,
    '<=': operator.le,
    '>': operator.gt,
    '<': operator.lt,
}


class TrackerError(ValueError):
    pass


@dataclass(frozen=True)
class RowSpec:
    """What a row shows; the saved form of a row (a workspace)."""

    kind: str
    target: str = ''  # Signal key, variable name, condition, message name or identifier, NM or diagnostic identifiers
    label: str = ''
    timeout: float = NM_TIMEOUT  # Of an NM row

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise TrackerError(f'Unknown row kind {self.kind!r}; one of {", ".join(KINDS)}')
        if self.kind in ('signal', 'variable', 'condition', 'message') and not self.target.strip():
            raise TrackerError(f'A {KIND_TITLES[self.kind].lower()} row needs a target')
        if self.kind == 'nm' and not self.timeout > 0:
            raise TrackerError('The NM timeout must be greater than 0')

    @property
    def digital(self) -> bool:
        return self.kind in DIGITAL_KINDS

    @property
    def title(self) -> str:
        if self.label:
            return self.label
        if self.kind in ('error_frames', 'bus_off'):
            return KIND_TITLES[self.kind]
        if self.kind == 'nm':
            return f'NM {self.target or NM_RANGE}'
        if self.kind == 'diagnostics':
            return f'Diagnostics {self.target or DIAGNOSTICS}'
        return self.target

    def to_dict(self) -> Dict[str, Any]:
        entry: Dict[str, Any] = {'kind': self.kind}
        if self.target:
            entry['target'] = self.target
        if self.label:
            entry['label'] = self.label
        if self.kind == 'nm' and self.timeout != NM_TIMEOUT:
            entry['timeout'] = self.timeout
        return entry

    @classmethod
    def from_dict(cls, entry: Any) -> 'RowSpec':
        if not isinstance(entry, dict):
            raise TrackerError(f'not a row: {entry!r}')
        try:
            return cls(
                str(entry.get('kind', '')),
                str(entry.get('target', '')),
                str(entry.get('label', '')),
                float(entry.get('timeout', NM_TIMEOUT)),
            )
        except (TypeError, ValueError) as e:
            raise TrackerError(f'row {entry!r}: {e}') from None


@dataclass(frozen=True)
class Band:
    """A run of one value of a digital row, clipped to the window asked for."""

    start: float
    end: float
    value: float
    label: str


@dataclass(frozen=True)
class Measurement:
    """Between two times: their difference and the edges of a row within [low, high]."""

    delta: float
    edges: int
    first: Optional[float]  # The first and last of those edges
    last: Optional[float]


# Pure functions over series


def field_values(bit_field: BitField, data: np.ndarray, lengths: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """(physical values, valid) of a bit field in each row of a payload column (`data`: uint8, one row per frame;
    `lengths`: the data length of each). A row is invalid when its payload is too short for the field."""
    count = data.shape[0]
    width = data.shape[1] if data.ndim == 2 else 0
    raw = np.zeros(count, np.uint64)
    one = np.uint64(1)
    for bit in bit_field.bits:  # Most significant first
        raw <<= one
        byte = bit // 8
        if byte < width:
            raw |= ((data[:, byte] >> np.uint8(bit % 8)) & np.uint8(1)).astype(np.uint64)
    valid = np.asarray(lengths, np.int64) >= bit_field.min_length
    if bit_field.signed:
        length = bit_field.length
        if length == 64:
            signed = raw.view(np.int64).astype(np.float64)
        else:
            negative = (raw >> np.uint64(length - 1)) & one
            signed = raw.astype(np.float64) - negative.astype(np.float64) * float(1 << length)
        values = signed
    else:
        values = raw.astype(np.float64)
    return values * bit_field.scale + bit_field.offset, valid


def edge_times(times: np.ndarray, values: np.ndarray) -> np.ndarray:
    """Times at which a held value changes (the first value is no edge). NaN follows NaN without an edge."""
    times, values = np.asarray(times, float), np.asarray(values, float)
    if values.size < 2:
        return np.zeros(0)
    same = (values[1:] == values[:-1]) | (np.isnan(values[1:]) & np.isnan(values[:-1]))
    return times[1:][~same]


def changes(times: np.ndarray, values: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """The points of a held series where its value changes (and its first point): the same step function."""
    times, values = np.asarray(times, float), np.asarray(values, float)
    if values.size < 2:
        return times, values
    keep = np.ones(values.size, bool)
    keep[1:] = ~((values[1:] == values[:-1]) | (np.isnan(values[1:]) & np.isnan(values[:-1])))
    return times[keep], values[keep]


def window(times: np.ndarray, values: np.ndarray, start: float, end: float) -> Tuple[np.ndarray, np.ndarray]:
    """The points within [start, end] and the one before (the value held at `start`)."""
    first = max(0, int(np.searchsorted(times, start, 'right')) - 1)
    last = int(np.searchsorted(times, end, 'right'))
    return times[first:last], values[first:last]


def bands(
    times: np.ndarray, values: np.ndarray, start: float, end: float, labels: Optional[Dict[float, str]] = None
) -> List[Band]:
    """The runs of equal value of a held series within [start, end], clipped to it, with their labels (the value
    table's name, else the number). NaN (unknown) is no band."""
    times, values = window(np.asarray(times, float), np.asarray(values, float), start, end)
    times, values = changes(times, values)
    labels = labels or {}
    result = []
    for index in range(times.size):
        value = float(values[index])
        band_start = max(float(times[index]), start)
        band_end = min(float(times[index + 1]) if index + 1 < times.size else end, end)
        if math.isnan(value) or band_end <= band_start:
            continue
        result.append(Band(band_start, band_end, value, labels.get(value, format_value(value))))
    return result


def format_value(value: float) -> str:
    return f'{value:.6g}'


def measure(edges: np.ndarray, first: float, second: float) -> Measurement:
    """Time difference of two cursors and the edges within [low, high] (both ends included)."""
    low, high = sorted((first, second))
    begin = int(np.searchsorted(edges, low - EDGE_EPSILON, 'left'))
    stop = int(np.searchsorted(edges, high + EDGE_EPSILON, 'right'))
    count = max(0, stop - begin)
    return Measurement(
        high - low, count, float(edges[begin]) if count else None, float(edges[stop - 1]) if count else None
    )


def next_edge(edges: np.ndarray, time: float, forward: bool = True) -> Optional[float]:
    """The first edge after `time` (or the last one before it), None when there is none."""
    if forward:
        index = int(np.searchsorted(edges, time + EDGE_EPSILON, 'right'))
        return float(edges[index]) if index < edges.size else None
    index = int(np.searchsorted(edges, time - EDGE_EPSILON, 'left')) - 1
    return float(edges[index]) if index >= 0 else None


def nm_states(times: np.ndarray, timeout: float, end: float) -> Tuple[np.ndarray, np.ndarray]:
    """The awake (1) / bus sleep (0) changes of a network from the times of its NM PDUs: awake at a PDU after a
    silence longer than `timeout` (or the first one), asleep `timeout` after the last PDU of a run, once that time
    is reached (`end`: the newest time known)."""
    times = np.asarray(times, float)
    if not times.size:
        return np.zeros(0), np.zeros(0)
    gaps = np.diff(times)
    breaks = np.flatnonzero(gaps > timeout)
    wakes = np.concatenate(([times[0]], times[breaks + 1]))
    sleeps = times[breaks] + timeout
    if end - times[-1] > timeout:
        sleeps = np.append(sleeps, times[-1] + timeout)
    points = np.concatenate((wakes, sleeps))
    levels = np.concatenate((np.ones(wakes.size), np.zeros(sleeps.size)))
    order = np.argsort(points, kind='stable')
    return points[order], levels[order]


def event_columns(times: np.ndarray, start: float, end: float, width: int) -> np.ndarray:
    """The distinct pixel columns (0 … width-1) of the events within [start, end]: at most `width` tick marks to
    draw however many events there are."""
    if end <= start or width <= 0:
        return np.zeros(0, np.int64)
    first = int(np.searchsorted(times, start, 'left'))
    last = int(np.searchsorted(times, end, 'right'))
    if last <= first:
        return np.zeros(0, np.int64)
    columns = ((times[first:last] - start) * (width / (end - start))).astype(np.int64)
    return np.unique(np.clip(columns, 0, width - 1))


def level_columns(
    times: np.ndarray, values: np.ndarray, start: float, end: float, width: int
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(column, lowest, highest) value of a held series per pixel column of the window, for rows changing more
    often than they can be drawn as bands; columns ascending, NaN dropped."""
    times, values = window(np.asarray(times, float), np.asarray(values, float), start, end)
    finite = np.isfinite(values)
    times, values = times[finite], values[finite]
    if not times.size or end <= start:
        empty = np.zeros(0)
        return empty.astype(np.int64), empty, empty
    columns = np.clip(((times - start) * (width / (end - start))).astype(np.int64), 0, max(0, width - 1))
    change = np.ones(columns.size, bool)
    change[1:] = columns[1:] != columns[:-1]
    starts = np.flatnonzero(change)
    return columns[starts], np.minimum.reduceat(values, starts), np.maximum.reduceat(values, starts)


# Sources: what a row takes from the frames


@dataclass
class _SignalSource:
    key: int  # FrameBatch.keys() of the message
    bit_field: BitField
    multiplexer: Optional[BitField] = None
    mux_values: Tuple[int, ...] = ()
    labels: Dict[float, str] = field(default_factory=dict)
    choices: Dict[str, float] = field(default_factory=dict)  # Value table text -> physical value

    def values(self, batch: FrameBatch) -> Tuple[np.ndarray, np.ndarray]:
        """(rows, values) of the batch's frames carrying the signal."""
        mask = (batch.keys() == self.key) & ((batch.flags & (ERROR | REMOTE)) == 0)
        rows = np.flatnonzero(mask)
        if not rows.size:
            return rows, np.zeros(0)
        data, lengths = batch.data[rows], batch.length[rows]
        values, valid = field_values(self.bit_field, data, lengths)
        if self.multiplexer is not None:
            mux, mux_valid = field_values(self.multiplexer, data, lengths)
            valid &= mux_valid & np.isin(mux, np.asarray(self.mux_values, float))
        return rows[valid], values[valid]


def _message_by_name(database, name: str):
    messages = database.messages() if database is not None and hasattr(database, 'messages') else []
    return next((message for message in messages if message.name == name), None)


def signal_source(database, message_name: str, signal_name: str) -> _SignalSource:
    """How to cut a database signal out of the payload column; TrackerError when it cannot be."""
    if database is None or not hasattr(database, 'messages'):
        raise TrackerError('Load a signal database to show database signals')
    message = _message_by_name(database, message_name)
    if message is None:
        raise TrackerError(f'No message {message_name} in the database')
    if getattr(message, 'is_container', False):
        raise TrackerError(f'{message_name} is a container message; its contained PDUs cannot be tracked here')
    try:
        signal = message.get_signal_by_name(signal_name)
    except KeyError:
        raise TrackerError(f'{message_name} has no signal {signal_name}') from None
    frame_id, extended = message.frame_id, message.is_extended_frame
    bit_field = BitField.from_signal(frame_id, extended, signal)
    multiplexer, mux_values = None, ()
    if signal.multiplexer_signal:
        multiplexer = BitField.from_signal(frame_id, extended, message.get_signal_by_name(signal.multiplexer_signal))
        mux_values = tuple(int(value) for value in signal.multiplexer_ids or ())
    labels, choices = {}, {}
    for raw, name in (signal.choices or {}).items():
        physical = float(raw) * bit_field.scale + bit_field.offset
        labels[physical] = str(name)
        choices[str(name)] = physical
    return _SignalSource(identifier_key(frame_id, extended), bit_field, multiplexer, mux_values, labels, choices)


def _identifier(database, text: str) -> Tuple[int, bool]:
    """A message name of the database, or a hex identifier (extended when longer than 3 digits or above 7FF)."""
    message = _message_by_name(database, text.strip())
    if message is not None:
        return message.frame_id, message.is_extended_frame
    digits = text.strip().removeprefix('0x').removeprefix('0X')
    try:
        value = int(digits, 16)
    except ValueError:
        raise TrackerError(f'{text!r} is neither a message of the database nor a hex identifier') from None
    extended = len(digits) > 3 or value > 0x7FF
    return parse_can_id(digits, extended), extended


class _Matcher:
    """Turns a batch into (times, values) of one row."""

    def __call__(self, batch: FrameBatch) -> Tuple[np.ndarray, np.ndarray]:
        raise NotImplementedError


class _SignalMatcher(_Matcher):
    def __init__(self, source: _SignalSource):
        self.source = source

    def __call__(self, batch):
        rows, values = self.source.values(batch)
        return batch.timestamp[rows], values


class _ConditionMatcher(_Matcher):
    """True/false on the frames a condition is about, held between them."""

    def __init__(self, database, text: str):
        try:
            condition = parse_condition(text)
        except ConditionError as e:
            raise TrackerError(str(e)) from None
        self.condition = condition
        self.source: Optional[_SignalSource] = None
        if isinstance(condition, SignalCondition):
            self.source = signal_source(database, condition.message, condition.signal)
            value = condition.value
            if isinstance(value, str):
                if value not in self.source.choices:
                    raise TrackerError(
                        f'{condition.message}.{condition.signal} has no value {value!r} in its value table'
                    )
                value = self.source.choices[value]
            self.value = float(value)

    def __call__(self, batch):
        condition = self.condition
        if self.source is not None:
            rows, values = self.source.values(batch)
            result = _OPERATORS[condition.operator](values, self.value)
            return batch.timestamp[rows], result.astype(float)
        assert isinstance(condition, FrameCondition)
        mask = (batch.flags & ERROR) == 0
        if not condition.filter.is_empty:
            mask &= filter_mask(condition.filter, batch.id, batch.flags)
        rows = np.flatnonzero(mask)
        if not rows.size:
            return rows.astype(float), np.zeros(0)
        data, lengths = batch.data[rows], batch.length[rows].astype(np.int64)
        width = data.shape[1]
        result = np.ones(rows.size, bool)
        for test in condition.bytes:
            if test.index >= width:
                result[:] = False
                continue
            column = data[:, test.index] & np.uint8(test.mask)
            result &= (lengths > test.index) & _OPERATORS[test.operator](column.astype(np.int64), test.value)
        if condition.pattern:
            result &= lengths >= len(condition.pattern)
            for index, expected in enumerate(condition.pattern):
                if expected is None:
                    continue
                if index >= width:
                    result[:] = False
                    break
                result &= data[:, index] == expected
        return batch.timestamp[rows], result.astype(float)


class _MessageMatcher(_Matcher):
    def __init__(self, database, text: str):
        self.key = identifier_key(*_identifier(database, text))

    def __call__(self, batch):
        rows = np.flatnonzero((batch.keys() == self.key) & ((batch.flags & ERROR) == 0))
        return batch.timestamp[rows], np.ones(rows.size)


class _ErrorMatcher(_Matcher):
    def __init__(self, bus_off: bool):
        self.bus_off = bus_off

    def __call__(self, batch):
        mask = (batch.flags & ERROR) != 0
        if self.bus_off:
            mask &= (batch.id & np.uint32(ERR_BUSOFF)) != 0
        rows = np.flatnonzero(mask)
        return batch.timestamp[rows], np.ones(rows.size)


class _FilterMatcher(_Matcher):
    """Frames within a display filter (the NM PDUs)."""

    def __init__(self, text: str):
        try:
            self.filter = MessageFilter.parse(text)
        except ValueError as e:
            raise TrackerError(str(e)) from None

    def __call__(self, batch):
        mask = ((batch.flags & (ERROR | REMOTE)) == 0) & filter_mask(self.filter, batch.id, batch.flags)
        rows = np.flatnonzero(mask)
        return batch.timestamp[rows], np.ones(rows.size)


class _DiagnosticsMatcher(_Matcher):
    """Requests on one identifier, responses on another; a response whose (ISO-TP single frame) service byte is
    0x7F is a negative response."""

    def __init__(self, database, text: str):
        parts = [part for part in text.replace(';', ',').replace(' ', ',').split(',') if part]
        if len(parts) != 2:
            raise TrackerError('Give the request and the response identifier, e.g. 7E0,7E8')
        self.request = identifier_key(*_identifier(database, parts[0]))
        self.response = identifier_key(*_identifier(database, parts[1]))

    def __call__(self, batch):
        keys = batch.keys()
        usable = (batch.flags & (ERROR | REMOTE)) == 0
        requests = (keys == self.request) & usable
        responses = (keys == self.response) & usable
        rows = np.flatnonzero(requests | responses)
        if not rows.size:
            return rows.astype(float), np.zeros(0)
        values = np.where(requests[rows], REQUEST, RESPONSE)
        data, lengths = batch.data[rows], batch.length[rows]
        if data.shape[1] >= 2:
            single = (data[:, 0] & 0xF0) == 0  # An ISO-TP single frame: PCI, then the service byte
            negative = (values == RESPONSE) & single & (lengths >= 2) & (data[:, 1] == 0x7F)
            values = np.where(negative, NEGATIVE, values)
        return batch.timestamp[rows], values


# Rows and the tracker


class _Row:
    def __init__(self, spec: RowSpec):
        self.spec = spec
        self.series = SignalSeries(MAX_POINTS)
        self.matcher: Optional[_Matcher] = None
        self.labels: Dict[float, str] = {}
        self.problem = ''
        self._variable_codes: Dict[str, float] = {}  # Text values of a variable

    def variable_value(self, value: Any) -> float:
        if value is None:
            return math.nan
        if isinstance(value, bool):
            self.labels.setdefault(0.0, 'false')
            self.labels.setdefault(1.0, 'true')
            return float(value)
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value)
        if text not in self._variable_codes:
            code = float(len(self._variable_codes))
            self._variable_codes[text] = code
            self.labels[code] = text
        return self._variable_codes[text]


class StateTracker:
    """The rows of a state tracker and their data, fed with frame batches (and variable changes)."""

    def __init__(self, database: Callable[[], Any] = lambda: None):
        self._database = database
        self._rows: List[_Row] = []
        self.newest: Optional[float] = None  # The newest time seen (frames or variables)

    # Rows

    @property
    def rows(self) -> List[RowSpec]:
        return [row.spec for row in self._rows]

    def __len__(self) -> int:
        return len(self._rows)

    def problem(self, index: int) -> str:
        return self._rows[index].problem

    def labels(self, index: int) -> Dict[float, str]:
        return self._rows[index].labels

    def add(self, spec: RowSpec) -> int:
        """Add a row; returns its index. A row whose target cannot be resolved (e.g. without a database) is kept,
        with a problem, and resolved again when the database changes."""
        row = _Row(spec)
        self._resolve(row)
        self._rows.append(row)
        return len(self._rows) - 1

    def remove(self, index: int) -> None:
        if 0 <= index < len(self._rows):
            del self._rows[index]

    def move(self, index: int, to: int) -> None:
        if 0 <= index < len(self._rows) and 0 <= to < len(self._rows):
            self._rows.insert(to, self._rows.pop(index))

    def clear_rows(self) -> None:
        self._rows = []

    def _resolve(self, row: _Row) -> None:
        spec, database = row.spec, self._database()
        row.matcher, row.problem = None, ''
        try:
            if spec.kind == 'signal':
                message, _, signal = spec.target.partition('.')
                source = signal_source(database, message, signal)
                row.matcher, row.labels = _SignalMatcher(source), dict(source.labels)
            elif spec.kind == 'condition':
                row.matcher, row.labels = _ConditionMatcher(database, spec.target), dict(BOOLEAN_LABELS)
            elif spec.kind == 'message':
                row.matcher = _MessageMatcher(database, spec.target)
            elif spec.kind in ('error_frames', 'bus_off'):
                row.matcher = _ErrorMatcher(spec.kind == 'bus_off')
            elif spec.kind == 'nm':
                row.matcher, row.labels = _FilterMatcher(spec.target or NM_RANGE), dict(NM_LABELS)
            elif spec.kind == 'diagnostics':
                row.matcher = _DiagnosticsMatcher(database, spec.target or DIAGNOSTICS)
                row.labels = dict(DIAGNOSTIC_LABELS)
        except TrackerError as e:
            row.problem = str(e)

    def resolve(self) -> List[int]:
        """Resolve the rows again (after the database changed) and forget their frame data; returns the rows that
        take data from frames, to be filled again from the trace."""
        refill = []
        for index, row in enumerate(self._rows):
            if row.spec.kind == 'variable':
                continue
            self._resolve(row)
            row.series.clear()
            if row.matcher is not None:
                refill.append(index)
        return refill

    # Data

    def on_batch(self, batch: FrameBatch, rows: Optional[Sequence[int]] = None) -> None:
        """Take the frames of a batch (in time order) into every row, or into `rows` only (filling from the trace)."""
        if not len(batch):
            return
        newest = float(batch.timestamp.max())
        if self.newest is None or newest > self.newest:
            self.newest = newest
        indices = range(len(self._rows)) if rows is None else rows
        for index in indices:
            row = self._rows[index]
            if row.matcher is None:
                continue
            times, values = row.matcher(batch)
            if len(times):
                row.series.extend(times, values)

    def set_variable(self, name: str, value: Any, time: float) -> None:
        """A simulation variable changed at `time` (on the frames' clock)."""
        for row in self._rows:
            if row.spec.kind == 'variable' and row.spec.target == name:
                row.series.append(time, row.variable_value(value))
        if self.newest is None or time > self.newest:
            self.newest = time

    def clear(self) -> None:
        """Forget the data (the trace was cleared); the rows stay."""
        for row in self._rows:
            row.series.clear()
        self.newest = None

    def series(self, index: int, end: Optional[float] = None) -> Tuple[np.ndarray, np.ndarray]:
        """(times, values) of a row: the points of a digital row (an NM row's awake/sleep changes up to `end`,
        default the newest time), the events of an event row."""
        row = self._rows[index]
        times, values = row.series.times, row.series.values
        if row.spec.kind == 'nm':
            newest = end if end is not None else (self.newest if self.newest is not None else -math.inf)
            return nm_states(times, row.spec.timeout, newest)
        return times, values

    def edges(self, index: int, end: Optional[float] = None) -> np.ndarray:
        """The edges of a row: its value changes, or its events."""
        times, values = self.series(index, end)
        if self._rows[index].spec.digital:
            return edge_times(times, values)
        return np.asarray(times, float)

    def measure(self, index: int, first: float, second: float) -> Measurement:
        return measure(self.edges(index), first, second)

    def next_edge(self, index: int, time: float, forward: bool = True) -> Optional[float]:
        return next_edge(self.edges(index), time, forward)

    def value_at(self, index: int, time: float) -> Optional[str]:
        """The value of a digital row at a time, as its label; None before its first point or for event rows."""
        if not self._rows[index].spec.digital:
            return None
        times, values = self.series(index)
        position = int(np.searchsorted(times, time, 'right')) - 1
        if position < 0:
            return None
        value = float(values[position])
        if math.isnan(value):
            return None
        return self._rows[index].labels.get(value, format_value(value))

    def data_range(self) -> Optional[Tuple[float, float]]:
        firsts, lasts = [], []
        for row in self._rows:
            if len(row.series):
                firsts.append(float(row.series.times[0]))
                lasts.append(float(row.series.times[-1]))
        if not firsts:
            return None
        return min(firsts), max(max(lasts), self.newest or -math.inf)

    # Saved form

    def to_list(self) -> List[Dict[str, Any]]:
        return [row.spec.to_dict() for row in self._rows]

    def restore(self, entries: Any) -> List[str]:
        """Rows from their saved form, replacing the current ones. Returns problems with entries."""
        self.clear_rows()
        problems = []
        for entry in entries if isinstance(entries, list) else []:
            try:
                self.add(RowSpec.from_dict(entry))
            except TrackerError as e:
                problems.append(f'state tracker: {e}')
        return problems


def trace_batches(store, chunk: int = CHUNK_FRAMES) -> Iterator[FrameBatch]:
    """The frames retained by a trace store, as batches of at most `chunk` frames, oldest first: column reads from
    the columnar store, batches built from frames for the object store."""
    start, total = store.first, store.total
    if hasattr(store, 'batch'):
        for index in range(start, total, chunk):
            batch = store.batch(index, min(total, index + chunk))
            if len(batch):
                yield batch
        return
    messages = []
    for frame in store.iter_from(start):
        messages.append(frame.message)
        if len(messages) >= chunk:
            yield FrameBatch.from_messages(messages)
            messages = []
    if messages:
        yield FrameBatch.from_messages(messages)
