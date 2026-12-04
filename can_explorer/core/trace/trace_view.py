"""Helpers of the trace view that do not need Qt: the previous frame of an identifier, a frame's decoded signals as
rows, and finding the row at a time."""

from typing import Callable, Dict, List, Optional, Tuple

import can
import numpy as np

from can_explorer.core.bus.frame_batch import ERROR, EXTENDED

LOOKBACK = 65_536  # Frames searched back for the previous frame of an identifier
_WINDOWS = (256, 4096, LOOKBACK)  # Growing windows: the previous frame is usually close


def previous_of_id(store, index: int, can_id: int, extended: bool, lookback: int = LOOKBACK) -> Optional[int]:
    """The absolute index of the frame before `index` with the same identifier (error frames skipped), searching at
    most `lookback` frames back; None when there is none in that range or it is no longer retained."""
    first = store.first
    searched = index
    if hasattr(store, 'columns'):  # The columnar store reads identifiers without building frames
        for window in _WINDOWS:
            start = max(first, index - min(window, lookback))
            if start >= searched:
                break
            _, ids, flags = store.columns(start, searched)
            match = (ids == can_id) & (((flags & EXTENDED) != 0) == extended) & ((flags & ERROR) == 0)
            found = np.flatnonzero(match)
            if found.size:
                return start + int(found[-1])
            searched = start
            if window >= lookback:
                break
        return None
    for candidate in range(index - 1, max(first, index - min(lookback, 4096)) - 1, -1):
        frame = store.get(candidate)
        if frame is None:
            return None
        msg = frame.message
        if msg.arbitration_id == can_id and msg.is_extended_id == extended and not msg.is_error_frame:
            return candidate
    return None


def _format(value) -> str:
    if isinstance(value, float):
        return f'{value:g}'
    return str(value)


def _container(definition) -> bool:
    return bool(getattr(definition, 'is_container', False) or getattr(definition, 'contained_messages', None))


def signal_names(database, msg: can.Message) -> List[str]:
    """The signals of a frame's message in the database, in definition order (all multiplexed variants), with the
    contained PDU's name in front for container frames. Empty for unknown frames. Fixed per message, so it gives a
    stable number of child rows."""
    if database is None or msg.is_error_frame or msg.is_remote_frame:
        return []
    definition = database.message_definition(msg)
    if definition is None:
        return []
    if hasattr(definition, 'signal_names'):  # LDF frame
        return list(definition.signal_names)
    if _container(definition):
        return [f'{part.name}.{signal.name}' for part in definition.contained_messages or [] for signal in part.signals]
    return [signal.name for signal in definition.signals]


def signal_values(database, msg: can.Message) -> Dict[str, str]:
    """The decoded signals of a frame: name (as in `signal_names`) -> value text with unit (value table texts for
    signals with one). Empty without a database and for unknown frames; {'': '<cannot decode: …>'} when the frame
    does not decode."""
    return dict(signal_rows(database, msg))


def signal_rows(database, msg: can.Message) -> List[Tuple[str, str]]:
    """The decoded signals of a frame as (name, value text with unit); contained PDUs of a container frame are
    prefixed with the PDU's name. Empty without a database, for unknown frames and for frames that do not decode."""
    if database is None or msg.is_error_frame or msg.is_remote_frame:
        return []
    definition = database.message_definition(msg)
    if definition is None:
        return []
    try:
        if hasattr(database, 'decode_message'):  # DbcDecoder: containers and units from the definitions
            parts = database.decode_message(definition, msg.data)
            units = {}
            for part in getattr(definition, 'contained_messages', None) or [definition]:
                units.update({signal.name: signal.unit for signal in part.signals if signal.unit})
            container = _container(definition)
        else:  # LDF
            parts = [(definition.name, database.decode(msg) or {})]
            units = {name: database.unit(name) for name in parts[0][1]} if hasattr(database, 'unit') else {}
            container = False
    except Exception as e:  # noqa: BLE001 - a frame that does not decode
        return [('', f'<cannot decode: {e}>')]
    rows = []
    for part, values in parts:
        for name, value in values.items():
            unit = units.get(name)
            label = f'{part}.{name}' if container else name
            rows.append((label, f'{_format(value)} {unit}' if unit else _format(value)))
    return rows


def row_at_time(rows: int, time_of_row: Callable[[int], Optional[float]], time: float) -> int:
    """The last row at or before `time` of rows sorted by time; rows without a time (`time_of_row` returns None,
    e.g. frames already dropped) count as early. 0 when all rows are later, -1 without rows."""
    if rows <= 0:
        return -1
    low, high = 0, rows
    while low < high:
        middle = (low + high) // 2
        value = time_of_row(middle)
        if value is None or value <= time:
            low = middle + 1
        else:
            high = middle
    return max(0, low - 1)
