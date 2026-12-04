from array import array
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from PyQt6.QtCore import QObject, QTimer, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.trace.filters import MessageFilter
from can_explorer.core.bus.frame_batch import message_flags
from can_explorer.core.bus.frames import Frame
from can_explorer.core.trace.trace_columns import filter_mask
from can_explorer.core.trace.trace_store import CACHED_PAGES, PAGE_FRAMES
from can_explorer.gui.models import TraceModel

REFRESH_MS = 100
DEFAULT_ROWS = 200_000


@dataclass(slots=True)
class BusFrame(Frame):
    """A frame of one of the merged connections."""

    bus: str = ''


def _store_columns(store, start: int, end: int) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(timestamp, identifier, flags) of a connection's frames [start, end)."""
    columns = getattr(store, 'columns', None)
    if columns is not None:
        return columns(start, end)
    messages = [frame.message for frame in store.iter_from(start, end) if frame is not None][: max(0, end - start)]
    return (
        np.array([msg.timestamp for msg in messages], np.float64),
        np.array([msg.arbitration_id for msg in messages], np.uint32),
        np.array([message_flags(msg) for msg in messages], np.uint8),
    )


class MergedStore:
    """The merged trace: an index of (connection, frame number) pairs ordered by time, with the identifier and
    flags for filtering (15 bytes a row). Frames are read from the connections' own traces when shown, so the view
    keeps no copy of them. Frames a connection no longer retains read as None (their rows show empty)."""

    def __init__(self, maxlen: int):
        self.maxlen = max(1, maxlen)
        self._buses: List[Tuple[str, object]] = []  # Code -> (name, the connection's trace)
        self._bus = np.zeros(self.maxlen, np.uint16)
        self._sequence = np.zeros(self.maxlen, np.int64)
        self._id = np.zeros(self.maxlen, np.uint32)
        self._flags = np.zeros(self.maxlen, np.uint8)
        self._pages: OrderedDict = OrderedDict()
        self.total = 0
        self.first = 0

    def __len__(self) -> int:
        return self.total - self.first

    def clear(self) -> None:
        self._buses = []
        self._pages.clear()
        self.total = self.first = 0

    def bus_code(self, name: str, store) -> int:
        for code, (known, known_store) in enumerate(self._buses):
            if known == name and known_store is store:
                return code
        self._buses.append((name, store))
        return len(self._buses) - 1

    def add(self, bus: np.ndarray, sequence: np.ndarray, ids: np.ndarray, flags: np.ndarray) -> None:
        """Append merged rows, in order."""
        count = len(sequence)
        if count > self.maxlen:
            bus, sequence, ids, flags = (
                bus[-self.maxlen :],
                sequence[-self.maxlen :],
                ids[-self.maxlen :],
                flags[-self.maxlen :],
            )
            self.total += count - self.maxlen
            count = self.maxlen
        slots = np.arange(self.total, self.total + count) % self.maxlen
        self._bus[slots], self._sequence[slots], self._id[slots], self._flags[slots] = bus, sequence, ids, flags
        self.total += count
        self.first = max(self.first, self.total - self.maxlen)

    def get(self, index: int) -> Optional[BusFrame]:
        if not self.first <= index < self.total:
            return None
        page, offset = divmod(index, PAGE_FRAMES)
        frames = self._pages.get(page)
        if frames is None:
            frames = self._pages[page] = {}
            if len(self._pages) > CACHED_PAGES:
                self._pages.popitem(last=False)
        else:
            self._pages.move_to_end(page)
        frame = frames.get(offset)
        if frame is None:
            slot = index % self.maxlen
            name, store = self._buses[int(self._bus[slot])]
            source = store.get(int(self._sequence[slot]))
            if source is None:
                return None
            frame = frames[offset] = BusFrame(source.message, source.info, source.details, name)
        return frame

    def iter_from(self, index: int, end: Optional[int] = None):
        for position in range(max(index, self.first), self.total if end is None else min(end, self.total)):
            frame = self.get(position)
            if frame is not None:
                yield frame

    def __iter__(self):
        return self.iter_from(self.first)

    def matching_indices(self, message_filter: MessageFilter, start: int) -> array:
        start = max(start, self.first)
        slots = np.arange(start, self.total) % self.maxlen
        mask = filter_mask(message_filter, self._id[slots], self._flags[slots])
        return array('Q', (np.flatnonzero(mask) + start).tolist())


class MergedTraceModel(TraceModel):
    """Trace of several connections on one timeline, with the connection in the 'Bus' column."""

    COLUMNS = ('Time [s]', 'Bus', 'Dir', 'Type', 'ID [hex]', 'DLC', 'Data [hex]', 'Info')
    ALIGNMENTS = (TraceModel.ALIGNMENTS[0], TraceModel.ALIGNMENTS[6], *TraceModel.ALIGNMENTS[1:])
    INFO_COLUMN = 7

    def display(self, row: int, column: int) -> str:
        if column == 1:
            frame = self.frame(row)
            return frame.bus if isinstance(frame, BusFrame) else ''
        return super().display(row, column if column == 0 else column - 1)


class MultiBusController(QObject):
    """Several connections in one trace, ordered by time, e.g. both sides of a gateway."""

    changed = pyqtSignal()
    filter_changed = pyqtSignal()

    def __init__(self, manager, rows: int = DEFAULT_ROWS, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._manager = manager
        self._selected: List[str] = []
        self._cursors: Dict[str, int] = {}  # Connection name -> absolute index of its next frame to merge
        self._store = MergedStore(rows)
        self._trace = MergedTraceModel(self._store, self._start_time, self._describe, parent=self)
        self._paused = False
        self._filter_text = ''
        self._filter_error = ''
        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self.poll)
        manager.connections_changed.connect(self._connections_changed)

    def _connections(self) -> Dict[str, Any]:
        result = {}
        for connection in self._manager.connections:
            result.setdefault(connection.name, connection)
        return result

    def _start_time(self) -> Optional[float]:
        connections = self._connections()
        starts = [
            connections[name].session.start_time
            for name in self._selected
            if name in connections and connections[name].session.start_time is not None
        ]
        return min(starts) if starts else None

    def _describe(self, frame: Frame) -> str:
        connection = self._connections().get(getattr(frame, 'bus', ''))
        return connection.session.decoder.full_description(frame) if connection is not None else frame.info

    # Properties

    @pyqtProperty(QObject, constant=True)
    def trace(self) -> MergedTraceModel:
        return self._trace

    @pyqtProperty('QVariantList', notify=changed)
    def connections(self) -> List[Dict[str, Any]]:
        return [
            {'name': name, 'selected': name in self._selected, 'description': connection.description}
            for name, connection in self._connections().items()
        ]

    @pyqtProperty('QStringList', notify=changed)
    def selected(self) -> List[str]:
        return list(self._selected)

    @pyqtProperty(int, notify=changed)
    def frame_count(self) -> int:
        return len(self._store)

    @pyqtProperty(bool, notify=changed)
    def paused(self) -> bool:
        return self._paused

    @pyqtProperty(str, notify=filter_changed)
    def filter_text(self) -> str:
        return self._filter_text

    @pyqtProperty(str, notify=filter_changed)
    def filter_error(self) -> str:
        return self._filter_error

    # Selection

    @pyqtSlot(str, bool)
    def set_selected(self, name: str, selected: bool):
        if selected and name not in self._selected and name in self._connections():
            self._selected.append(name)
        elif not selected and name in self._selected:
            self._selected.remove(name)
        else:
            return
        self.rebuild()

    def _connections_changed(self):
        names = self._connections()
        removed = [name for name in self._selected if name not in names]
        for name in removed:
            self._selected.remove(name)
        if removed:
            self.rebuild()
        else:
            self.changed.emit()

    def _merge(self, ranges: List[Tuple[str, object, int, int]]) -> int:
        """Add the frames [start, end) of each (name, trace, start, end) to the merged index, ordered by time."""
        buses, sequences, times, ids, flags = [], [], [], [], []
        for name, store, start, end in ranges:
            if end <= start:
                continue
            timestamp, identifier, flag = _store_columns(store, start, end)
            code = self._store.bus_code(name, store)
            buses.append(np.full(len(timestamp), code, np.uint16))
            sequences.append(np.arange(end - len(timestamp), end, dtype=np.int64))
            times.append(timestamp)
            ids.append(identifier)
            flags.append(flag)
        if not times:
            return 0
        order = np.argsort(np.concatenate(times), kind='stable')
        self._store.add(
            np.concatenate(buses)[order],
            np.concatenate(sequences)[order],
            np.concatenate(ids)[order],
            np.concatenate(flags)[order],
        )
        return len(order)

    def rebuild(self):
        """Merge the retained frames of the selected connections again (after the selection changed)."""
        self._store.clear()
        connections = self._connections()
        ranges = []
        for name in self._selected:
            store = connections[name].session.trace
            start = max(store.first, store.total - self._store.maxlen)  # Only what the merged view can hold
            ranges.append((name, store, start, store.total))
            self._cursors[name] = store.total
        self._merge(ranges)
        self._trace.rebuild()
        if self._selected:
            self._timer.start()
        else:
            self._timer.stop()
        self.changed.emit()

    @pyqtSlot()
    def poll(self):
        """Merge the frames that arrived since the last poll, ordered by time."""
        if self._paused:
            return
        connections = self._connections()
        ranges = []
        for name in self._selected:
            store = connections[name].session.trace
            cursor = self._cursors.get(name, store.total)
            if store.total < cursor:  # The connection's trace was cleared
                cursor = store.first
            ranges.append((name, store, max(cursor, store.first), store.total))
            self._cursors[name] = store.total
        if not self._merge(ranges):
            return
        self._trace.refresh()
        self.changed.emit()

    # Toolbar

    @pyqtSlot(bool)
    def set_paused(self, paused: bool):
        self._paused = paused
        if not paused:
            self.poll()
        self.changed.emit()

    @pyqtSlot()
    def clear(self):
        """Empty the view; it continues with new frames."""
        self._store.clear()
        connections = self._connections()
        for name in self._selected:
            self._cursors[name] = connections[name].session.trace.total
        self._trace.rebuild()
        self.changed.emit()

    @pyqtSlot(str)
    def set_filter(self, text: str):
        try:
            message_filter = MessageFilter.parse(text)
        except ValueError as e:
            self._filter_error = str(e)
        else:
            self._filter_text, self._filter_error = text, ''
            self._trace.set_filter(message_filter)
        self.filter_changed.emit()
