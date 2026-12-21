import math
import time
from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

import numpy as np
from PyQt6.QtCore import (
    QAbstractListModel,
    QAbstractTableModel,
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    QObject,
    Qt,
    QTimer,
    pyqtProperty,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import QGuiApplication

from can_explorer.core.analysis.busstats import bits_duration
from can_explorer.core.trace.color_rules import ColorRules
from can_explorer.core.analysis.cycle_check import LATE, MISSING, OK, Expectation, classify, is_silent
from can_explorer.core.trace.expansion import PARENT, ExpansionMap
from can_explorer.core.trace.filters import MessageFilter
from can_explorer.core.bus.frame_batch import EXTENDED, RX
from can_explorer.core.bus.canxl import XlMessage
from can_explorer.core.bus.frames import (
    SHOWN_BYTES,
    Frame,
    format_data,
    format_hex,
    format_identifier,
    format_key,
    frame_type,
    parse_key,
)
from can_explorer.core.trace.store import OTHER_KEY, IdKey, IdStatistics
from can_explorer.core.trace.timestamps import (
    DEFAULT_TIME_FORMAT,
    DELTA,
    DELTA_BOOKMARK,
    DELTA_ID,
    format_time,
    normalize_time_format,
    time_header,
)
from can_explorer.core.trace.trace_store import TraceStore
from can_explorer.core.trace.trace_view import previous_of_id, row_at_time

ALIGN_LEFT = Qt.AlignmentFlag.AlignLeft
ALIGN_RIGHT = Qt.AlignmentFlag.AlignRight
ALIGN_CENTER = Qt.AlignmentFlag.AlignHCenter


def _parse_hex_color(color: str) -> Tuple[int, int, int]:
    """'#rrggbb' (or '#rgb') to an (r, g, b) tuple; mid-grey on anything unparseable."""
    text = color.lstrip('#')
    try:
        if len(text) == 3:
            return int(text[0] * 2, 16), int(text[1] * 2, 16), int(text[2] * 2, 16)
        if len(text) >= 6:
            return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    except ValueError:
        pass
    return (128, 128, 128)


def _lerp_color(start: Tuple[int, int, int], end: Tuple[int, int, int], fraction: float) -> str:
    fraction = max(0.0, min(1.0, fraction))
    r, g, b = (round(s + (e - s) * fraction) for s, e in zip(start, end, strict=True))
    return f'#{r:02x}{g:02x}{b:02x}'


def _fade_byte_markup(byte: int, fraction: float, highlight: Tuple[int, int, int], text: Tuple[int, int, int]) -> str:
    """HTML for one data byte at fade `fraction` (0 = just changed, 1 = fully cooled): the colour is interpolated
    from the highlight colour to the text colour, and the byte is bold while still fresh."""
    if fraction >= 1.0:
        return f'{byte:02X}'  # Fully cooled: inherit the plain text colour of the cell
    color = _lerp_color(highlight, text, fraction)
    hexbyte = f'{byte:02X}'
    return (
        f'<font color="{color}"><b>{hexbyte}</b></font>'
        if fraction < 0.5
        else f'<font color="{color}">{hexbyte}</font>'
    )


TEXT_ALIGNMENT_ROLE = Qt.ItemDataRole.TextAlignmentRole
RICH_TEXT_ROLE = Qt.ItemDataRole.UserRole + 1
BOOKMARK_ROLE = Qt.ItemDataRole.UserRole + 2
ROW_COLOR_ROLE = Qt.ItemDataRole.UserRole + 3  # '#rrggbb' tint of the row (colour rules), '' for none
MUTED_ROLE = Qt.ItemDataRole.UserRole + 4  # The row is greyed out (a silent identifier, a missing message)
BADGE_ROLE = Qt.ItemDataRole.UserRole + 5  # A short badge in the first cell, e.g. 'NEW'
EXPAND_ROLE = Qt.ItemDataRole.UserRole + 6  # One of the EXPAND_* values
CELL_COLOR_ROLE = Qt.ItemDataRole.UserRole + 7  # Text colour of the cell: '' or 'success', 'warning', 'danger'

EXPAND_NONE, EXPAND_COLLAPSED, EXPAND_EXPANDED, EXPAND_CHILD = 0, 1, 2, 3
CACHE_ROWS = 4096  # Per-row values (colours, Δ to the previous frame of the identifier) kept for the rows on screen

Describe = Callable[[Frame], str]
SignalNames = Callable[[Frame], List[str]]  # The signals of a frame's message (child rows), [] when not expandable
SignalValues = Callable[[Frame], Dict[str, str]]


def format_id(frame: Frame) -> str:
    return format_identifier(frame.message)


def _plain_info(frame: Frame) -> str:
    return frame.info


def _no_signals(frame: Frame) -> List[str]:
    return []


def _no_values(frame: Frame) -> Dict[str, str]:
    return {}


class _Cache(OrderedDict):
    """A small LRU dictionary for per-row values."""

    def __init__(self, size: int = CACHE_ROWS):
        super().__init__()
        self._size = size

    def put(self, key, value) -> None:
        self[key] = value
        self.move_to_end(key)
        if len(self) > self._size:
            self.popitem(last=False)


class RowsModel(QAbstractListModel):
    """A list of dict rows for a QML ListView or ComboBox, filtered in Python.

    A Python list property used as a model (or filtered with JavaScript) is re-read from Python on every element
    access in Qt 6, so a list of n rows cost O(n²) conversions: seconds for a few thousand signals. Here QML only asks
    for the rows it shows. Each row is the role `modelData` (so delegates with `required property var modelData`
    need no change) and each of `fields` is a role of its own (e.g. a ComboBox's `textRole`).

    `key` identifies a row: when the shown rows keep their keys, changed rows update in place (dataChanged) and
    delegates stay; otherwise the model is reset. Without `key`, rows are their own keys.
    """

    count_changed = pyqtSignal()

    def __init__(
        self,
        fields: Iterable[str] = (),
        key: Optional[Callable[[Dict[str, Any]], Any]] = None,
        parent: Optional[QObject] = None,
    ):
        super().__init__(parent)
        self._roles = {Qt.ItemDataRole.UserRole: b'modelData'}
        for index, field in enumerate(fields, start=1):
            self._roles[Qt.ItemDataRole.UserRole + index] = field.encode()
        self._fields = {role: name.decode() for role, name in self._roles.items()}
        self._key = key
        self._all: List[Dict[str, Any]] = []
        self._rows: List[Dict[str, Any]] = []
        self._filter: Optional[Callable[[Dict[str, Any]], bool]] = None

    def roleNames(self):
        return dict(self._roles)

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self._rows):
            return None
        row = self._rows[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return row
        field = self._fields.get(role)
        return row.get(field) if field is not None else None

    @pyqtProperty(int, notify=count_changed)
    def count(self) -> int:
        return len(self._rows)

    def rows(self) -> List[Dict[str, Any]]:
        """The rows shown, after the filter."""
        return list(self._rows)

    def set_rows(self, rows: Iterable[Dict[str, Any]]) -> None:
        self._all = list(rows)
        self._apply()

    def set_filter(self, predicate: Optional[Callable[[Dict[str, Any]], bool]]) -> None:
        """Show only the rows `predicate` accepts (None: all)."""
        self._filter = predicate
        self._apply()

    def _apply(self) -> None:
        rows = self._all if self._filter is None else [row for row in self._all if self._filter(row)]
        if rows == self._rows:
            return
        key = self._key
        if (
            key is not None
            and len(rows) == len(self._rows)
            and all(key(new) == key(old) for new, old in zip(rows, self._rows, strict=True))
        ):
            changed = [position for position, (new, old) in enumerate(zip(rows, self._rows, strict=True)) if new != old]
            self._rows = rows
            for position in changed:
                self.dataChanged.emit(self.index(position), self.index(position))
            return
        self.beginResetModel()
        self._rows = rows
        self.endResetModel()
        self.count_changed.emit()


class LogLinesModel(QAbstractListModel):
    """Lines of a log for a QML ListView (role `modelData`, a dict per line), kept to the newest `max_lines`.

    Lines added with `append` reach the view together, at most every `interval_ms`: one insertion for many lines.
    As a list property the ListView re-created every shown line for each new one, which stalled the window while a
    script logged often.
    """

    count_changed = pyqtSignal()

    def __init__(self, max_lines: int, interval_ms: int = 100, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._max_lines = max_lines
        self._lines: List[Dict[str, Any]] = []
        self._pending: List[Dict[str, Any]] = []
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self.flush)

    def roleNames(self):
        return {Qt.ItemDataRole.UserRole: b'modelData'}

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._lines)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.UserRole and 0 <= index.row() < len(self._lines):
            return self._lines[index.row()]
        return None

    @pyqtProperty(int, notify=count_changed)
    def count(self) -> int:
        return len(self._lines)

    def append(self, line: Dict[str, Any]) -> None:
        self._pending.append(line)
        if not self._timer.isActive():
            self._timer.start()

    def flush(self) -> None:
        self._timer.stop()
        lines, self._pending = self._pending[-self._max_lines :], []
        if not lines:
            return
        drop = max(0, len(self._lines) + len(lines) - self._max_lines)
        if drop:
            self.beginRemoveRows(QModelIndex(), 0, drop - 1)
            del self._lines[:drop]
            self.endRemoveRows()
        self.beginInsertRows(QModelIndex(), len(self._lines), len(self._lines) + len(lines) - 1)
        self._lines.extend(lines)
        self.endInsertRows()
        self.count_changed.emit()

    def clear(self) -> None:
        self._timer.stop()
        self._pending.clear()
        self.beginResetModel()
        self._lines.clear()
        self.endResetModel()
        self.count_changed.emit()


class SecurityEventRows(RowsModel):
    """The rows of a security event collector (core/security/security_events.py), most recent first, for the
    SecurityEventsView. Keyed by rank, so the shown rows update in place; rebuilt only when the collector changed."""

    def __init__(self, collector, parent: Optional[QObject] = None):
        super().__init__(key=lambda row: row['rank'], parent=parent)
        self._collector = collector
        self._version = None

    def refresh(self) -> None:
        if self._collector.version != self._version:
            self._version = self._collector.version
            self.set_rows({**row, 'rank': rank} for rank, row in enumerate(self._collector.rows()))


class FrameTableModel(QAbstractTableModel):
    """Base for read-only tables exposing 'display', 'textAlignment' and 'richText' roles to QML, and the row roles
    (colour, muted, badge, expansion, cell colour) the frame table delegate draws."""

    COLUMNS: tuple = ()
    ALIGNMENTS: tuple = ()

    def roleNames(self):
        roles = super().roleNames()
        roles[TEXT_ALIGNMENT_ROLE] = b'textAlignment'
        roles[RICH_TEXT_ROLE] = b'richText'
        roles[BOOKMARK_ROLE] = b'bookmarked'
        roles[ROW_COLOR_ROLE] = b'rowColor'
        roles[MUTED_ROLE] = b'muted'
        roles[BADGE_ROLE] = b'badge'
        roles[EXPAND_ROLE] = b'expandState'
        roles[CELL_COLOR_ROLE] = b'cellColor'
        return roles

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.COLUMNS[section]
        return super().headerData(section, orientation, role)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.COLUMNS)

    @pyqtProperty('QStringList', constant=True)
    def column_names(self) -> List[str]:
        """The columns' base names (without sort marks or the time format), for the column chooser."""
        return list(self.COLUMNS)

    def flags(self, index: QModelIndex):
        return Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return self.display(index.row(), index.column())
        if role == TEXT_ALIGNMENT_ROLE:
            return (self.ALIGNMENTS[index.column()] | Qt.AlignmentFlag.AlignVCenter).value
        if role == RICH_TEXT_ROLE:
            return self.is_rich(index.column()) and self.expand_state(index.row()) != EXPAND_CHILD
        if role == BOOKMARK_ROLE:
            return False
        if role == ROW_COLOR_ROLE:
            return self.row_color(index.row())
        if role == MUTED_ROLE:
            return self.muted(index.row())
        if role == BADGE_ROLE:
            return self.badge(index.row()) if index.column() == 0 else ''
        if role == EXPAND_ROLE:
            return self.expand_state(index.row())
        if role == CELL_COLOR_ROLE:
            return self.cell_color(index.row(), index.column())
        return None

    def display(self, row: int, column: int) -> str:
        raise NotImplementedError

    def plain(self, row: int, column: int) -> str:
        """Cell text without markup, used when copying."""
        return self.display(row, column)

    def is_rich(self, column: int) -> bool:
        return False

    def row_color(self, row: int) -> str:
        return ''

    def muted(self, row: int) -> bool:
        return False

    def badge(self, row: int) -> str:
        return ''

    def expand_state(self, row: int) -> int:
        return EXPAND_NONE

    def cell_color(self, row: int, column: int) -> str:
        return ''

    @pyqtSlot(int)
    def toggle_expanded(self, row: int) -> None:
        """Show or hide the child rows (decoded signals) below a row."""

    # Selection and clipboard

    @pyqtSlot(QItemSelectionModel)
    def select_all(self, selection_model: QItemSelectionModel):
        if self.rowCount() == 0:
            return
        selection = QItemSelection(self.index(0, 0), self.index(self.rowCount() - 1, self.columnCount() - 1))
        selection_model.select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)

    @pyqtSlot(QItemSelectionModel, int, int, bool)
    def select_rows(self, selection_model: QItemSelectionModel, first: int, last: int, extend: bool = False):
        """Select the rows from `first` to `last` (in either order), replacing the selection unless `extend`."""
        first, last = sorted((first, last))
        first, last = max(first, 0), min(last, self.rowCount() - 1)
        if first > last:
            return
        selection = QItemSelection(self.index(first, 0), self.index(last, self.columnCount() - 1))
        flag = QItemSelectionModel.SelectionFlag
        selection_model.select(selection, flag.Select if extend else flag.ClearAndSelect)

    @staticmethod
    def selected_rows(selection_model: QItemSelectionModel) -> List[int]:
        return sorted({index.row() for index in selection_model.selectedIndexes()})

    def rows_as_text(self, rows: Iterable[int]) -> str:
        lines = ['\t'.join(self.COLUMNS)]
        lines += ['\t'.join(self.plain(row, column) for column in range(len(self.COLUMNS))) for row in rows]
        return '\n'.join(lines)

    @pyqtSlot(QItemSelectionModel, result=int)
    def copy_selection(self, selection_model: QItemSelectionModel) -> int:
        """Copy the selected rows as tab separated text. Returns the number of rows copied."""
        rows = self.selected_rows(selection_model)
        if rows:
            QGuiApplication.clipboard().setText(self.rows_as_text(rows))
        return len(rows)


class TraceModel(FrameTableModel):
    """View of the trace store: all retained frames, or those matching the display filter.

    Rows refer to frames by their absolute index in the store, so the view can page through frames on disk.
    `refresh()` follows the store (new frames at the end, dropped ones at the front); without it, e.g. while the
    view is paused, the rows stay as they are. Frames dropped from the store meanwhile show empty rows.
    Bookmarks mark frames by absolute index.

    A frame of a database message can be expanded to show its decoded signals as child rows below it (`signal_names`
    gives a frame's signals; None disables it). Colour rules tint the rows they match.
    """

    COLUMNS = ('Time [s]', 'Dir', 'Type', 'ID [hex]', 'DLC', 'Data [hex]', 'Info')
    ALIGNMENTS = (ALIGN_RIGHT, ALIGN_CENTER, ALIGN_CENTER, ALIGN_RIGHT, ALIGN_RIGHT, ALIGN_LEFT, ALIGN_LEFT)
    INFO_COLUMN = 6

    bookmarks_changed = pyqtSignal()
    time_format_changed = pyqtSignal()

    def __init__(
        self,
        store: TraceStore,
        start_time: Callable[[], Optional[float]],
        describe: Describe = _plain_info,
        parent: Optional[QObject] = None,
        signal_names: Optional[SignalNames] = None,
        signal_values: SignalValues = _no_values,
        database: Callable[[], Any] = lambda: None,
    ):
        super().__init__(parent)
        self._store = store
        self._start_time = start_time
        self._describe = describe
        self._signal_names = signal_names
        self._signal_values = signal_values
        self._database = database
        self._filter = MessageFilter()
        self._indices: Optional[array] = None  # Absolute indices of the matching frames; None: all frames
        self._first = 0  # Without a filter: the absolute index of row 0 ...
        self._count = 0  # ... and the number of rows
        self._scanned = 0  # With a filter: frames before this absolute index were checked
        self._bookmarks: Dict[int, str] = {}  # Absolute index -> note
        self._sorted_bookmarks: List[int] = []
        self._time_format = DEFAULT_TIME_FORMAT
        self._expanded: Dict[int, int] = {}  # Absolute index of an expanded frame -> its child rows
        self._map: Optional[ExpansionMap] = None  # Rebuilt when needed
        self._color_rules: Optional[ColorRules] = None
        self._colors = _Cache()  # Absolute index -> colour ('' none)
        self._previous_ids = _Cache()  # Absolute index -> timestamp of the identifier's previous frame (or None)
        self._values = _Cache(256)  # Absolute index -> decoded signal values of an expanded frame

    @property
    def store(self) -> TraceStore:
        return self._store

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if section == 0 and orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return time_header(self._time_format)
        return super().headerData(section, orientation, role)

    # Time format of the first column (see core.timestamps)

    def _get_time_format(self) -> str:
        return self._time_format

    @pyqtSlot(str)
    def set_time_format(self, time_format: str) -> None:
        time_format = normalize_time_format(time_format)
        if time_format == self._time_format:
            return
        self._time_format = time_format
        self.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, 0)
        self._time_column_changed()
        self.time_format_changed.emit()

    def _time_column_changed(self) -> None:
        rows = self.rowCount()
        if rows:
            self.dataChanged.emit(self.index(0, 0), self.index(rows - 1, 0))

    time_format = pyqtProperty(str, fget=_get_time_format, fset=set_time_format, notify=time_format_changed)

    # Colour rules

    def set_color_rules(self, rules: Optional[ColorRules]) -> None:
        self._color_rules = rules if rules is not None and rules.active else None
        self._colors.clear()
        rows = self.rowCount()
        if rows:
            self.dataChanged.emit(self.index(0, 0), self.index(rows - 1, len(self.COLUMNS) - 1), [ROW_COLOR_ROLE])

    def row_color(self, row: int) -> str:
        if self._color_rules is None:
            return ''
        absolute = self.absolute_index(row)
        if absolute < 0:
            return ''
        color = self._colors.get(absolute)
        if color is None:
            frame = self._store.get(absolute)
            color = (self._color_rules.color_of(frame.message, self._database()) or '') if frame is not None else ''
            self._colors.put(absolute, color)
        return color

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if role == BOOKMARK_ROLE:
            return (
                index.isValid()
                and not self._is_child(index.row())
                and self.absolute_index(index.row()) in self._bookmarks
            )
        return super().data(index, role)

    # Parents: the frames shown, by position (0 .. parent count - 1)

    def _parent_count(self) -> int:
        return len(self._indices) if self._indices is not None else self._count

    def _parent_absolute(self, position: int) -> int:
        if self._indices is not None:
            return self._indices[position] if 0 <= position < len(self._indices) else -1
        return self._first + position if 0 <= position < self._count else -1

    def _parent_position(self, absolute: int) -> int:
        if self._indices is not None:
            position = bisect_left(self._indices, absolute)
            return position if position < len(self._indices) and self._indices[position] == absolute else -1
        position = absolute - self._first
        return position if 0 <= position < self._count else -1

    @property
    def _rows(self) -> ExpansionMap:
        if self._map is None:
            expanded = {}
            for absolute, children in self._expanded.items():
                position = self._parent_position(absolute)
                if position >= 0:
                    expanded[position] = children
            self._map = ExpansionMap(self._parent_count(), expanded)
        return self._map

    def _invalidate_rows(self) -> None:
        self._map = None

    # Rows

    def rowCount(self, parent=QModelIndex()) -> int:
        if parent.isValid():
            return 0
        if not self._expanded:
            return self._parent_count()
        return self._rows.rows

    def _locate(self, row: int) -> Tuple[int, int]:
        """(parent position, child index or PARENT) of a row."""
        if not self._expanded:
            return (row, PARENT) if 0 <= row < self._parent_count() else (-1, PARENT)
        return self._rows.locate(row)

    def _is_child(self, row: int) -> bool:
        return bool(self._expanded) and self._locate(row)[1] != PARENT

    def absolute_index(self, row: int) -> int:
        """The absolute index of a row's frame (for a child row: of its frame); -1 outside the rows."""
        position, _ = self._locate(row)
        return self._parent_absolute(position) if position >= 0 else -1

    def is_child(self, row: int) -> bool:
        return self._is_child(row)

    def row_of(self, absolute: int) -> int:
        """The row showing a frame, or -1."""
        position = self._parent_position(absolute)
        if position < 0:
            return -1
        return self._rows.row_of(position) if self._expanded else position

    def frame(self, row: int) -> Optional[Frame]:
        index = self.absolute_index(row)
        return self._store.get(index) if index >= 0 else None

    def time(self, frame: Frame) -> float:
        """Seconds since the start of the session."""
        msg = frame.message
        start = self._start_time()
        return msg.timestamp - (msg.timestamp if start is None else start)

    @pyqtSlot(float, result=int)
    def row_at_time(self, timestamp: float) -> int:
        """The row of the last frame at or before a timestamp (the first row when all are later; -1 without rows)."""
        positions = self._parent_count()

        def time_of(position: int) -> Optional[float]:
            frame = self._store.get(self._parent_absolute(position))
            return frame.message.timestamp if frame is not None else None

        position = row_at_time(positions, time_of, timestamp)
        if position < 0:
            return -1
        return self._rows.row_of(position) if self._expanded else position

    @pyqtSlot(int, result=str)
    def identifier_of(self, row: int) -> str:
        """The identifier of a row's frame as hex ('' without one); extended identifiers have 8 digits, CAN XL ones
        read 'XL 123 VCID 7' (frames.format_key)."""
        frame = self.frame(row)
        if frame is None or frame.message.is_error_frame:
            return ''
        return format_key(frame.message.arbitration_id, frame.message.is_extended_id)

    @pyqtSlot(int, result=float)
    def timestamp_of_row(self, row: int) -> float:
        """The timestamp of a row's frame, NaN without one."""
        frame = self.frame(row)
        return frame.message.timestamp if frame is not None else math.nan

    def _reference_time(self, row: int, absolute: int, frame: Frame) -> Optional[float]:
        """The timestamp the first column counts from in the delta formats, or None."""
        if self._time_format == DELTA:
            position, _ = self._locate(row)
            if position > 0:
                before = self._store.get(self._parent_absolute(position - 1))
                return before.message.timestamp if before is not None else None
            return None
        if self._time_format == DELTA_ID:
            if absolute in self._previous_ids:
                return self._previous_ids[absolute]
            msg = frame.message
            previous = previous_of_id(self._store, absolute, msg.arbitration_id, msg.is_extended_id)
            before = self._store.get(previous) if previous is not None else None
            value = before.message.timestamp if before is not None else None
            self._previous_ids.put(absolute, value)
            return value
        if self._time_format == DELTA_BOOKMARK:
            index = bisect_right(self._sorted_bookmarks, absolute) - 1
            if index < 0:
                return None
            marked = self._store.get(self._sorted_bookmarks[index])
            return marked.message.timestamp if marked is not None else None
        return None

    def time_text(self, row: int, frame: Frame) -> str:
        """The first column: the frame's time in the chosen format."""
        reference = None
        if self._time_format in (DELTA, DELTA_ID, DELTA_BOOKMARK):
            reference = self._reference_time(row, self.absolute_index(row), frame)
        return format_time(self._time_format, frame.message.timestamp, self._start_time(), reference)

    def display(self, row: int, column: int) -> str:
        frame = self.frame(row)
        if frame is None:
            return ''
        if self._is_child(row):
            return self._display_child(row, column, frame)
        msg = frame.message
        match column:
            case 0:
                return self.time_text(row, frame)
            case 1:
                return 'Rx' if msg.is_rx else 'Tx'
            case 2:
                return frame_type(msg)
            case 3:
                return format_id(frame)
            case 4:
                return str(msg.dlc)
            case 5:
                return format_data(msg)
            case 6:
                return self._describe(frame)
        return ''

    def plain(self, row: int, column: int) -> str:
        """Copied text: the whole payload of a CAN XL frame, not only what the cell shows."""
        if column == 5 and not self._is_child(row):
            frame = self.frame(row)
            if frame is not None:
                return format_hex(frame.message.data)
        return self.display(row, column)

    def _display_child(self, row: int, column: int, frame: Frame) -> str:
        """A decoded signal below its frame: the signal's name in the data column, its value in the info column. Below
        a long CAN XL frame: the rest of its payload, SHOWN_BYTES per row, and their offsets."""
        if column not in (5, 6):
            return ''
        position, child = self._locate(row)
        if isinstance(frame.message, XlMessage):
            start = (child + 1) * SHOWN_BYTES
            part = bytes(frame.message.data[start : start + SHOWN_BYTES])
            if not part:
                return ''
            return f'  ↳ {format_hex(part)}' if column == 5 else f'bytes {start}–{start + len(part) - 1}'
        absolute = self._parent_absolute(position)
        names = self._signal_names(frame) if self._signal_names is not None else []
        if not 0 <= child < len(names):
            return ''
        if column == 5:
            return f'  ↳ {names[child]}'
        values = self._values.get(absolute)
        if values is None:
            values = self._signal_values(frame)
            self._values.put(absolute, values)
        return values.get(names[child], values.get('', ''))

    def expand_state(self, row: int) -> int:
        position, child = self._locate(row)
        if position < 0:
            return EXPAND_NONE
        if child != PARENT:
            return EXPAND_CHILD
        absolute = self._parent_absolute(position)
        if absolute in self._expanded:
            return EXPAND_EXPANDED
        frame = self._store.get(absolute)
        return EXPAND_COLLAPSED if frame is not None and self._expandable(frame) else EXPAND_NONE

    def _expandable(self, frame: Frame) -> bool:
        msg = frame.message
        if isinstance(msg, XlMessage):
            return len(msg.data) > SHOWN_BYTES
        if self._signal_names is None or msg.is_error_frame or msg.is_remote_frame or self._database() is None:
            return False
        database = self._database()
        return database.message_definition(msg) is not None

    def _child_count(self, frame: Frame) -> int:
        """Rows below an expanded frame: its signals, or the rest of a CAN XL payload in rows of SHOWN_BYTES."""
        if isinstance(frame.message, XlMessage):
            return max(0, -(-len(frame.message.data) // SHOWN_BYTES) - 1)
        return len(self._signal_names(frame)) if self._signal_names is not None else 0

    @pyqtSlot(int)
    def toggle_expanded(self, row: int) -> None:
        position, child = self._locate(row)
        if position < 0 or child != PARENT:
            return
        absolute = self._parent_absolute(position)
        parent_row = self._rows.row_of(position) if self._expanded else position
        if absolute in self._expanded:
            children = self._expanded[absolute]
            self.beginRemoveRows(QModelIndex(), parent_row + 1, parent_row + children)
            del self._expanded[absolute]
            self._invalidate_rows()
            self.endRemoveRows()
        else:
            frame = self._store.get(absolute)
            children = self._child_count(frame) if frame is not None else 0
            if not children:
                return
            self.beginInsertRows(QModelIndex(), parent_row + 1, parent_row + children)
            self._expanded[absolute] = children
            self._invalidate_rows()
            self.endInsertRows()
        self.dataChanged.emit(self.index(parent_row, 0), self.index(parent_row, 0), [EXPAND_ROLE])

    @pyqtSlot()
    def collapse_all(self) -> None:
        if self._expanded:
            self.beginResetModel()
            self._expanded.clear()
            self._invalidate_rows()
            self.endResetModel()

    # Following the store

    def set_filter(self, message_filter: MessageFilter) -> None:
        self._filter = message_filter
        self.rebuild()

    def rebuild(self) -> None:
        """Show the store's current frames again (after a filter change or clearing)."""
        self.beginResetModel()
        store = self._store
        if self._filter.is_empty:
            self._indices = None
            self._first, self._count = store.first, len(store)
        else:
            self._indices = store.matching_indices(self._filter, store.first)
        self._scanned = store.total
        self._expanded = {
            absolute: children for absolute, children in self._expanded.items() if absolute >= store.first
        }
        self._invalidate_rows()
        self._colors.clear()
        self._previous_ids.clear()
        self._values.clear()
        if store.total == 0:
            self._expanded.clear()
            self._bookmarks.clear()
            self._sorted_bookmarks = []
            self.bookmarks_changed.emit()
        self.endResetModel()

    def refresh(self) -> None:
        """Remove the rows of frames dropped from the store and add rows for new frames."""
        store = self._store
        first, total = store.first, store.total
        if total < self._scanned or (self._indices is None and total < self._first + self._count):
            self.rebuild()  # The store was cleared
            return
        if self._indices is None:
            dropped = min(max(0, first - self._first), self._count)
            if dropped:
                self._remove_parents(dropped, lambda: self._drop_unfiltered(dropped))
            if self._count == 0:
                self._first = max(self._first, first)
            new = total - (self._first + self._count)
            if new > 0:
                rows = self.rowCount()
                self.beginInsertRows(QModelIndex(), rows, rows + new - 1)
                self._count += new
                self._invalidate_rows()
                self.endInsertRows()
        else:
            dropped = bisect_left(self._indices, first)
            if dropped:
                self._remove_parents(dropped, lambda: self._drop_filtered(dropped))
            new = store.matching_indices(self._filter, max(self._scanned, first))
            if new:
                rows = self.rowCount()
                self.beginInsertRows(QModelIndex(), rows, rows + len(new) - 1)
                self._indices.extend(new)
                self._invalidate_rows()
                self.endInsertRows()
        self._scanned = total
        if dropped and self._time_format in (DELTA, DELTA_ID, DELTA_BOOKMARK) and self.rowCount():
            self.dataChanged.emit(self.index(0, 0), self.index(0, 0))  # The new first row has no previous frame

    def _remove_parents(self, dropped: int, drop: Callable[[], None]) -> None:
        """Remove the rows of the first `dropped` parents (and their child rows); `drop` updates the parents."""
        if self._expanded:
            rows = self._rows.row_of(dropped) if dropped < self._parent_count() else self._rows.rows
        else:
            rows = dropped
        self.beginRemoveRows(QModelIndex(), 0, rows - 1)
        drop()
        first = self._parent_absolute(0) if self._parent_count() else self._store.total
        self._expanded = {absolute: children for absolute, children in self._expanded.items() if absolute >= first}
        self._invalidate_rows()
        self.endRemoveRows()

    def _drop_unfiltered(self, dropped: int) -> None:
        self._first += dropped
        self._count -= dropped

    def _drop_filtered(self, dropped: int) -> None:
        del self._indices[:dropped]

    def refresh_descriptions(self) -> None:
        """The description column changed (e.g. a database was loaded)."""
        self._values.clear()
        self._colors.clear()
        if self._expanded:
            self.collapse_all()  # The child rows came from the previous database
        rows = self.rowCount()
        if rows:
            self.dataChanged.emit(self.index(0, 0), self.index(rows - 1, len(self.COLUMNS) - 1))

    # Selection and export

    def selected_frames(self, selection_model: Optional[QItemSelectionModel]) -> Iterator[Frame]:
        """The selected frames, or all rows without a selection (frames dropped from the store are skipped). A
        selected child row stands for its frame; each frame comes once."""
        if selection_model is None or not selection_model.hasSelection():
            indices: Iterable[int] = (self._parent_absolute(position) for position in range(self._parent_count()))
        else:
            indices = sorted({self.absolute_index(row) for row in self.selected_rows(selection_model)} - {-1})
        for index in indices:
            frame = self._store.get(index)
            if frame is not None:
                yield frame

    # Bookmarks

    @pyqtSlot(QItemSelectionModel, result=int)
    def toggle_bookmarks(self, selection_model: QItemSelectionModel) -> int:
        """Bookmark the selected rows, or remove their bookmarks when all of them have one. Returns the count."""
        indices = sorted({self.absolute_index(row) for row in self.selected_rows(selection_model)} - {-1})
        if not indices:
            return 0
        if all(index in self._bookmarks for index in indices):
            for index in indices:
                del self._bookmarks[index]
        else:
            for index in indices:
                self._bookmarks.setdefault(index, '')
        self._bookmarks_changed(indices)
        return len(indices)

    def set_bookmark_note(self, absolute: int, note: str) -> None:
        if absolute in self._bookmarks:
            self._bookmarks[absolute] = note
            self.bookmarks_changed.emit()

    def remove_bookmark(self, absolute: int) -> None:
        if self._bookmarks.pop(absolute, None) is not None:
            self._bookmarks_changed([absolute])

    def clear_bookmarks(self) -> None:
        indices = list(self._bookmarks)
        self._bookmarks.clear()
        self._bookmarks_changed(indices)

    def _bookmarks_changed(self, indices: Iterable[int]) -> None:
        self._sorted_bookmarks = sorted(self._bookmarks)
        last = len(self.COLUMNS) - 1
        for index in indices:
            row = self.row_of(index)
            if row >= 0:
                self.dataChanged.emit(self.index(row, 0), self.index(row, last), [BOOKMARK_ROLE])
        if self._time_format == DELTA_BOOKMARK:
            self._time_column_changed()
        self.bookmarks_changed.emit()

    @property
    def bookmarks(self) -> List[Tuple[int, str, Optional[Frame]]]:
        """(absolute index, note, frame or None when no longer in the store), oldest first."""
        return [(index, self._bookmarks[index], self._store.get(index)) for index in sorted(self._bookmarks)]


class OverviewModel(FrameTableModel):
    """One row per (identifier, direction) with the latest data; bytes that differ from the previous frame of the
    identifier are highlighted. Sorted by identifier, or by the column chosen with `sort_by`.

    Besides the latest cycle time, the shortest and longest interval and the jitter (standard deviation of the
    intervals), the cycle time of the database with the status of cyclic messages (late, missing; see
    core/analysis/cycle_check.py), the time since the identifier's last frame (silent ones are greyed out), and its share of
    the bus time. Cyclic messages of the database never seen get a row of their own, marked missing. Identifiers
    first seen after `set_baseline()` get a 'NEW' badge. Rows of database messages expand into their signals.
    """

    COLUMNS = (
        'ID [hex]',
        'Dir',
        'Type',
        'Count',
        'Cycle [ms]',
        'Min [ms]',
        'Max [ms]',
        'Jitter [ms]',
        'DB [ms]',
        'Status',
        'Age [s]',
        'Bus %',
        'DLC',
        'Data [hex]',
        'Info',
    )
    ALIGNMENTS = (
        ALIGN_RIGHT,
        ALIGN_CENTER,
        ALIGN_CENTER,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_CENTER,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_RIGHT,
        ALIGN_LEFT,
        ALIGN_LEFT,
    )
    (ID, DIR, TYPE, COUNT, CYCLE, MIN, MAX, JITTER, EXPECTED, STATUS, AGE, SHARE, DLC, DATA_COLUMN, INFO_COLUMN) = (
        range(15)
    )
    # Columns whose values change with new frames of a row; sorting by them reorders the rows on updates
    VOLATILE_COLUMNS = frozenset((COUNT, CYCLE, MIN, MAX, JITTER, STATUS, AGE, SHARE, DLC, DATA_COLUMN, INFO_COLUMN))
    TICK_MS = 500  # The age, status and silence of the rows are updated this often
    # New frames change the text of a shown row; whether it is muted and its status colour change rarely, and are
    # sent only when they did (see refresh). A dataChanged without roles made every cell ask for all its roles
    # again: each is a call into Python, the most part of refreshing the view.
    FRAME_ROLES = [Qt.ItemDataRole.DisplayRole]
    STATUS_TEXT = {OK: 'OK', LATE: 'LATE', MISSING: 'MISSING'}
    STATUS_COLOR = {OK: 'success', LATE: 'warning', MISSING: 'danger'}

    highlight_color_changed = pyqtSignal()
    options_changed = pyqtSignal()

    def __init__(
        self,
        statistics: IdStatistics,
        describe: Describe = _plain_info,
        parent: Optional[QObject] = None,
        clock: Callable[[], Optional[float]] = lambda: None,
        bitrates: Callable[[], Optional[Tuple[int, Optional[int]]]] = lambda: None,
        signal_names: SignalNames = _no_signals,
        signal_values: SignalValues = _no_values,
        min_refresh_interval: float = 0.0,
    ):
        super().__init__(parent)
        self._statistics = statistics
        self._describe = describe
        # Changed rows are sent to the view at most this often (seconds; new rows at once). Each shown cell of a
        # changed row costs a call into Python; a table changing 30 times a second cannot be read anyway.
        self._min_refresh_interval = min_refresh_interval
        self._pending_changes: Set[IdKey] = set()
        self._last_flush = -math.inf
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.timeout.connect(self._flush_pending)  # A method, not a lambda: dropped with the model
        self._clock = clock  # The current time on the frames' clock (None while unknown)
        self._bitrates = bitrates
        self._signal_names = signal_names
        self._signal_values = signal_values
        self._keys: List[IdKey] = []
        self._positions: Dict[IdKey, int] = {}  # Key -> position among the parents
        self._expanded: Dict[IdKey, int] = {}  # Key -> child rows
        self._map = ExpansionMap()
        self._values: Dict[IdKey, Tuple[int, Dict[str, str]]] = {}  # Decoded signals of expanded rows, by count
        self._filter = MessageFilter()
        self._sort_column = -1  # -1: by identifier
        self._sort_descending = False
        self._expected: Dict[Tuple[int, bool], Expectation] = {}
        self._ghosts: Set[IdKey] = set()  # Cyclic database messages never seen
        # Whether rows are muted, and their status, as the view last read them (data()): refresh() sends these roles
        # only when they changed
        self._shown_muted: Dict[IdKey, bool] = {}
        self._shown_status: Dict[IdKey, str] = {}
        self._show_missing = True
        self._baseline: Optional[float] = None
        self._bus_total: Optional[float] = None  # Bus time of all identifiers, per refresh
        self._highlight_color = ''
        self._text_color = ''  # The cell's normal text colour, for interpolating the fade
        self._fade = False
        self._fade_window = 1.5  # Seconds for a changed byte to cool from the highlight back to the text colour
        self._glow: Dict[IdKey, List[float]] = {}  # Per-byte monotonic time of last change, while fade is on
        self._newest_glow = 0.0
        self._fade_clock = time.monotonic  # Indirection so tests can supply a deterministic clock
        self._fade_timer = QTimer(self)
        self._fade_timer.setInterval(66)  # ~15 Hz repaint while bytes are cooling
        self._fade_timer.timeout.connect(self._tick_fade)
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(self.TICK_MS)
        self._tick_timer.timeout.connect(self.tick)

    # Highlighting

    def get_highlight_color(self) -> str:
        return self._highlight_color

    def set_highlight_color(self, color: str) -> None:
        if color != self._highlight_color:
            self._highlight_color = color
            self.highlight_color_changed.emit()
            self._repaint_data()

    highlight_color = pyqtProperty(
        str, get_highlight_color, set_highlight_color, notify=highlight_color_changed
    )  # Colour of changed bytes, e.g. '#f39c12'; bold only when empty

    def _format_data(self, data: bytes, changed: Iterable[bool], key: Optional[IdKey] = None) -> str:
        glow = self._glow.get(key) if self._fade and key is not None else None
        if glow is not None and self._highlight_color and self._text_color:
            now = self._fade_clock()
            highlight = _parse_hex_color(self._highlight_color)
            text = _parse_hex_color(self._text_color)
            parts = []
            for index, byte in enumerate(data):
                stamped = glow[index] if index < len(glow) else 0.0
                fraction = 1.0 if stamped <= 0.0 else min(1.0, (now - stamped) / self._fade_window)
                parts.append(_fade_byte_markup(byte, fraction, highlight, text))
            return ' '.join(parts)
        # Instant highlight (fade off, or colours/glow not yet available): changed bytes in the highlight colour
        if self._highlight_color:
            marked = f'<font color="{self._highlight_color}"><b>{{:02X}}</b></font>'
        else:
            marked = '<b>{:02X}</b>'
        return ' '.join(
            marked.format(byte) if is_changed else f'{byte:02X}'
            for byte, is_changed in zip(data, changed, strict=False)
        )

    # Fade mode: changed bytes glow and cool over a window, rather than a binary highlight

    def get_text_color(self) -> str:
        return self._text_color

    def set_text_color(self, color: str) -> None:
        self._text_color = color

    text_color = pyqtProperty(str, get_text_color, set_text_color)

    fade_changed = pyqtSignal()

    def get_fade(self) -> bool:
        return self._fade

    fade = pyqtProperty(bool, get_fade, notify=fade_changed)

    @pyqtSlot(bool)
    def set_fade(self, on: bool) -> None:
        """Turn the fading change-highlight on or off."""
        on = bool(on)
        if on == self._fade:
            return
        self._fade = on
        self._glow.clear()  # Start fresh: bytes light up as they change from now on
        if on:
            self._fade_timer.start()
        else:
            self._fade_timer.stop()
        self._repaint_data()
        self.fade_changed.emit()

    def _repaint_data(self) -> None:
        rows = self._map.rows
        if rows:
            column = self.DATA_COLUMN
            self.dataChanged.emit(self.index(0, column), self.index(rows - 1, column), [Qt.ItemDataRole.DisplayRole])

    def _stamp_glow(self, key: IdKey, changed: Tuple[bool, ...], now: float) -> None:
        glow = self._glow.get(key)
        if glow is None or len(glow) != len(changed):
            glow = self._glow[key] = [0.0] * len(changed)
        for index, is_changed in enumerate(changed):
            if is_changed:
                glow[index] = now
        self._newest_glow = now

    def _tick_fade(self) -> None:
        if not self._fade:
            self._fade_timer.stop()
            return
        self._repaint_data()
        if self._fade_clock() - self._newest_glow > self._fade_window:
            self._fade_timer.stop()  # Everything has cooled; stop repainting until the next change

    # Database expectations, missing messages and the baseline

    def set_expectations(self, expected: Dict[Tuple[int, bool], Expectation]) -> None:
        """The cyclic messages of the loaded database (core/cycle_check.expectations)."""
        self._expected = dict(expected)
        self._values.clear()
        self.rebuild()

    def get_show_missing(self) -> bool:
        return self._show_missing

    @pyqtSlot(bool)
    def set_show_missing(self, show: bool) -> None:
        if bool(show) != self._show_missing:
            self._show_missing = bool(show)
            self.rebuild()
            self.options_changed.emit()

    show_missing = pyqtProperty(bool, get_show_missing, notify=options_changed)

    def get_has_baseline(self) -> bool:
        return self._baseline is not None

    has_baseline = pyqtProperty(bool, get_has_baseline, notify=options_changed)

    @pyqtSlot()
    def set_baseline(self) -> None:
        """Identifiers first seen from now on get a 'NEW' badge ("press the button, see what's new")."""
        newest = self._statistics.newest_time
        now = self._clock()
        self._baseline = max(value for value in (newest, now, -math.inf) if value is not None)
        self._all_rows_changed([BADGE_ROLE])
        self.options_changed.emit()

    @pyqtSlot()
    def clear_baseline(self) -> None:
        self._baseline = None
        self._all_rows_changed([BADGE_ROLE])
        self.options_changed.emit()

    def new_keys(self) -> List[IdKey]:
        """The identifiers first seen after the baseline."""
        if self._baseline is None:
            return []
        entries = self._statistics.entries
        return [key for key in self._keys if key in entries and entries[key].first_seen > self._baseline]

    def is_new(self, key: IdKey) -> bool:
        if self._baseline is None or key in self._ghosts:
            return False
        entry = self._statistics.entries.get(key)
        return entry is not None and entry.first_seen > self._baseline

    def _age(self, key: IdKey) -> Optional[float]:
        entry = self._statistics.entries.get(key)
        now = self._clock()
        if entry is None or now is None:
            return None
        return max(0.0, now - entry.last.message.timestamp)

    def status(self, key: IdKey) -> str:
        """'ok', 'late', 'missing' for cyclic messages of the database, '' for the others."""
        expectation = self._expected.get((key[0], key[1]))
        if expectation is None:
            return ''
        if key in self._ghosts:
            return MISSING
        entry = self._statistics.entries.get(key)
        if entry is None:
            return MISSING
        age = self._age(key)
        if age is None:  # No clock: judge by the intervals only
            age = 0.0
        return classify(expectation.cycle, age, entry.cycle_time)

    def _bus_time(self, bits: Tuple[float, float]) -> float:
        bitrates = self._bitrates() or (500_000, None)  # The share does not depend on the nominal rate
        return float(bits_duration(bits[0], bits[1], *bitrates))

    def bus_share(self, key: IdKey) -> Optional[float]:
        """The identifier's share of the bus time all frames took (0..1), None while nothing was sent."""
        entry = self._statistics.entries.get(key)
        if entry is None:
            return None
        if self._bus_total is None:
            nominal, data = self._statistics.bus_bits()
            self._bus_total = self._bus_time((float(nominal.sum()), float(data.sum())))
        if not self._bus_total:
            return None
        return self._bus_time(entry.bits) / self._bus_total

    # Sorting

    @property
    def sort_column(self) -> int:
        return self._sort_column

    @property
    def sort_descending(self) -> bool:
        return self._sort_descending

    @pyqtSlot(int)
    def sort_by(self, column: int) -> None:
        """Header click: sort ascending by the column, then descending, then back to the identifier order."""
        if column != self._sort_column:
            self._sort_column, self._sort_descending = column, False
        elif not self._sort_descending:
            self._sort_descending = True
        else:
            self._sort_column, self._sort_descending = -1, False
        self.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, len(self.COLUMNS) - 1)
        self._reorder()

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if (
            orientation == Qt.Orientation.Horizontal
            and role == Qt.ItemDataRole.DisplayRole
            and section == self._sort_column
        ):
            return f'{self.COLUMNS[section]} {"▼" if self._sort_descending else "▲"}'
        return super().headerData(section, orientation, role)

    def _optional(self, value: Optional[float]) -> Tuple[bool, float]:
        """Sort key of an optional number: unknown values last in either direction."""
        return (value is None) != self._sort_descending, value or 0.0

    def _sort_value(self, key: IdKey) -> Any:
        entry = self._statistics.entries.get(key)
        if entry is None:  # A missing database message
            expectation = self._expected.get((key[0], key[1]))
            match self._sort_column:
                case 0:
                    return key[1], key[0]
                case self.STATUS:
                    return 2
                case self.EXPECTED:
                    return self._optional(expectation.cycle if expectation else None)
                case self.INFO_COLUMN:
                    return expectation.name if expectation else ''
                case self.TYPE | self.DATA_COLUMN:
                    return ''
                case self.DIR:
                    return True
            return self._optional(None)
        msg = entry.last.message
        match self._sort_column:
            case 0:
                return msg.is_extended_id, msg.arbitration_id
            case self.DIR:
                return msg.is_rx
            case self.TYPE:
                return frame_type(msg)
            case self.COUNT:
                return entry.count
            case self.CYCLE:
                return self._optional(entry.cycle_time)
            case self.MIN:
                return self._optional(entry.cycle_min)
            case self.MAX:
                return self._optional(entry.cycle_max)
            case self.JITTER:
                return self._optional(entry.jitter)
            case self.EXPECTED:
                expectation = self._expected.get((key[0], key[1]))
                return self._optional(expectation.cycle if expectation else None)
            case self.STATUS:
                return {'': -1, OK: 0, LATE: 1, MISSING: 2}[self.status(key)]
            case self.AGE:
                return self._optional(self._age(key))
            case self.SHARE:
                return self._optional(self.bus_share(key))
            case self.DLC:
                return msg.dlc
            case self.DATA_COLUMN:
                return bytes(msg.data)
            case self.INFO_COLUMN:
                return self._describe(entry.last)
        return 0

    def _ordered(self, keys: Iterable[IdKey]) -> List[IdKey]:
        keys = sorted(keys, key=lambda key: (key[1], key[0], key[2]))  # Identifier order, the tie breaker
        if self._sort_column >= 0:
            keys.sort(key=self._sort_value, reverse=self._sort_descending)
        return keys

    def _set_keys(self, keys: List[IdKey]) -> None:
        self._keys = keys
        self._positions = {key: position for position, key in enumerate(keys)}
        self._expanded = {key: children for key, children in self._expanded.items() if key in self._positions}
        self._map = ExpansionMap(
            len(keys), {self._positions[key]: children for key, children in self._expanded.items()}
        )

    def _reorder(self) -> None:
        """Apply the sort order, keeping selections (persistent indexes) on their rows."""
        keys = self._ordered(self._keys)
        if keys == self._keys:
            return
        self.layoutAboutToBeChanged.emit()
        old_map, old_keys, old_rows = self._map, self._keys, self._map.rows
        self._set_keys(keys)
        persistent = [index for index in self.persistentIndexList() if index.row() < old_rows]
        moved = []
        for index in persistent:
            position, child = old_map.locate(index.row())
            row = self._map.row_of(self._positions[old_keys[position]])
            moved.append(self.index(row if child == PARENT else row + 1 + child, index.column()))
        self.changePersistentIndexList(persistent, moved)
        self.layoutChanged.emit()

    @property
    def _other_row(self) -> bool:
        """A last row counting the frames of identifiers beyond the statistics' limit, once there are any."""
        return self._statistics.other_frames > 0

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else self._map.rows + self._other_row

    def key_of(self, row: int) -> Optional[IdKey]:
        """The identifier of a row (for a child row: of its parent); None for the 'Other' row."""
        position, _ = self._map.locate(row)
        return self._keys[position] if position >= 0 else None

    @pyqtSlot(int, result=str)
    def identifier_of(self, row: int) -> str:
        """The identifier of a row as hex text ('' for the 'Other' row)."""
        key = self.key_of(row)
        if key is None:
            return ''
        return format_key(key[0], key[1])

    @pyqtSlot(int, bool, result=int)
    def row_of_identifier(self, can_id: int, extended: bool) -> int:
        """The row of an identifier (received direction first), -1 when it has none."""
        for rx in (True, False):
            position = self._positions.get((can_id, extended, rx))
            if position is not None:
                return self._map.row_of(position)
        return -1

    @pyqtSlot(str, result=int)
    def row_of_identifier_text(self, identifier: str) -> int:
        """The row of an identifier given as hex (8 digits: extended) or as a CAN XL identifier ('XL 123 VCID 7'),
        -1 when it has none."""
        try:
            can_id, extended = parse_key(identifier)
        except ValueError:
            return -1
        return self.row_of_identifier(can_id, extended)

    def is_rich(self, column: int) -> bool:
        return column == self.DATA_COLUMN

    def muted(self, row: int) -> bool:
        key = self.key_of(row)
        if key is None:
            return False
        muted = self._shown_muted[key] = self._key_muted(key)
        return muted

    def _key_muted(self, key: IdKey) -> bool:
        if key in self._ghosts:
            return True
        entry = self._statistics.entries.get(key)
        return entry is not None and is_silent(self._age(key), entry.cycle_time)

    def badge(self, row: int) -> str:
        position, child = self._map.locate(row)
        if position < 0 or child != PARENT:
            return ''
        return 'NEW' if self.is_new(self._keys[position]) else ''

    def cell_color(self, row: int, column: int) -> str:
        if column != self.STATUS:
            return ''
        position, child = self._map.locate(row)
        if position < 0 or child != PARENT:
            return ''
        key = self._keys[position]
        status = self._shown_status[key] = self.status(key)
        return self.STATUS_COLOR.get(status, '')

    def expand_state(self, row: int) -> int:
        position, child = self._map.locate(row)
        if position < 0:
            return EXPAND_NONE
        if child != PARENT:
            return EXPAND_CHILD
        key = self._keys[position]
        if key in self._expanded:
            return EXPAND_EXPANDED
        entry = self._statistics.entries.get(key)
        return EXPAND_COLLAPSED if entry is not None and self._signal_names(entry.last) else EXPAND_NONE

    @pyqtSlot(int)
    def toggle_expanded(self, row: int) -> None:
        position, child = self._map.locate(row)
        if position < 0 or child != PARENT:
            return
        key = self._keys[position]
        parent_row = self._map.row_of(position)
        if key in self._expanded:
            children = self._expanded.pop(key)
            self.beginRemoveRows(QModelIndex(), parent_row + 1, parent_row + children)
            self._set_keys(self._keys)
            self.endRemoveRows()
        else:
            entry = self._statistics.entries.get(key)
            children = len(self._signal_names(entry.last)) if entry is not None else 0
            if not children:
                return
            self.beginInsertRows(QModelIndex(), parent_row + 1, parent_row + children)
            self._expanded[key] = children
            self._set_keys(self._keys)
            self.endInsertRows()
        self.dataChanged.emit(self.index(parent_row, 0), self.index(parent_row, 0), [EXPAND_ROLE])

    def _display_other(self, column: int) -> str:
        match column:
            case 0:
                return 'Other'
            case self.COUNT:
                return str(self._statistics.other_frames)
            case self.INFO_COLUMN:
                return f'Identifiers beyond the first {self._statistics.max_identifiers:,} are only counted'
        return ''

    def _display_ghost(self, key: IdKey, column: int) -> str:
        expectation = self._expected.get((key[0], key[1]))
        match column:
            case 0:
                return f'{key[0]:08X}' if key[1] else f'{key[0]:03X}'
            case self.TYPE:
                return 'Ext' if key[1] else 'Std'
            case self.COUNT:
                return '0'
            case self.EXPECTED:
                return f'{expectation.cycle * 1000:g}' if expectation else ''
            case self.STATUS:
                return self.STATUS_TEXT[MISSING]
            case self.INFO_COLUMN:
                return f'{expectation.name}: never seen' if expectation else ''
        return ''

    def _display_child(self, key: IdKey, child: int, column: int) -> str:
        if column not in (self.DATA_COLUMN, self.INFO_COLUMN):
            return ''
        entry = self._statistics.entries.get(key)
        if entry is None:
            return ''
        frame = entry.last
        names = self._signal_names(frame)
        if not 0 <= child < len(names):
            return ''
        if column == self.DATA_COLUMN:
            return f'  ↳ {names[child]}'
        cached = self._values.get(key)
        if cached is None or cached[0] != entry.count:
            cached = self._values[key] = (entry.count, self._signal_values(frame))
        values = cached[1]
        return values.get(names[child], values.get('', ''))

    @staticmethod
    def _ms(value: Optional[float]) -> str:
        return '' if value is None else f'{value * 1000:.1f}'

    def display(self, row: int, column: int) -> str:
        if row >= self._map.rows:
            return self._display_other(column)
        position, child = self._map.locate(row)
        if position < 0:
            return ''
        key = self._keys[position]
        if child != PARENT:
            return self._display_child(key, child, column)
        if key in self._ghosts:
            return self._display_ghost(key, column)
        entry = self._statistics.entries.get(key)
        if entry is None:
            return ''
        frame = entry.last
        msg = frame.message
        match column:
            case 0:
                return format_id(frame)
            case self.DIR:
                return 'Rx' if msg.is_rx else 'Tx'
            case self.TYPE:
                return frame_type(msg)
            case self.COUNT:
                return str(entry.count)
            case self.CYCLE:
                return self._ms(entry.cycle_time)
            case self.MIN:
                return self._ms(entry.cycle_min)
            case self.MAX:
                return self._ms(entry.cycle_max)
            case self.JITTER:
                return self._ms(entry.jitter)
            case self.EXPECTED:
                expectation = self._expected.get((key[0], key[1]))
                return f'{expectation.cycle * 1000:g}' if expectation else ''
            case self.STATUS:
                return self.STATUS_TEXT.get(self.status(key), '')
            case self.AGE:
                age = self._age(key)
                return '' if age is None else f'{age:.1f}'
            case self.SHARE:
                share = self.bus_share(key)
                return '' if share is None else f'{share * 100:.1f}'
            case self.DLC:
                return str(msg.dlc)
            case self.DATA_COLUMN:
                shown = msg.data[:SHOWN_BYTES]  # A CAN XL payload is cut, as in the trace
                more = ' …' if len(msg.data) > SHOWN_BYTES else ''
                return self._format_data(shown, entry.changed, key) + more
            case self.INFO_COLUMN:
                return self._describe(frame)
        return ''

    def plain(self, row: int, column: int) -> str:
        if column == self.DATA_COLUMN and row < self._map.rows:
            position, child = self._map.locate(row)
            key = self._keys[position] if position >= 0 else None
            if key is not None and child == PARENT:
                entry = self._statistics.entries.get(key)
                return format_hex(entry.last.message.data) if entry else ''  # All of a CAN XL payload
        return self.display(row, column)

    def set_filter(self, message_filter: MessageFilter) -> None:
        self._filter = message_filter
        self.rebuild()

    def _missing_keys(self) -> Set[IdKey]:
        if not self._show_missing or not self._expected:
            return set()
        from can_explorer.core.trace.trace_columns import filter_mask

        seen = {(key[0], key[1]) for key in self._statistics.entries}
        keys = [key for key in self._expected if key not in seen]
        if not keys or self._filter.is_empty:
            return {(can_id, extended, True) for can_id, extended in keys}
        ids = np.array([can_id for can_id, _ in keys], np.uint32)
        flags = np.array([(EXTENDED if extended else 0) | RX for _, extended in keys], np.uint8)
        mask = filter_mask(self._filter, ids, flags)
        return {(can_id, extended, True) for (can_id, extended), keep in zip(keys, mask.tolist(), strict=True) if keep}

    def rebuild(self) -> None:
        self._pending_changes.clear()  # The reset shows them
        self._flush_timer.stop()
        self.beginResetModel()
        self._shown_muted.clear()
        self._shown_status.clear()
        self._bus_total = None
        self._ghosts = self._missing_keys()
        self._set_keys(self._ordered([*self._statistics.matching_keys(self._filter), *self._ghosts]))
        self.endResetModel()
        self._update_tick_timer()

    def _update_tick_timer(self) -> None:
        if self._keys and self._clock() is not None:
            if not self._tick_timer.isActive():
                self._tick_timer.start()
        else:
            self._tick_timer.stop()

    def _all_rows_changed(self, roles: Optional[List[int]] = None) -> None:
        rows = self.rowCount()
        if rows:
            last = len(self.COLUMNS) - 1
            if roles is None:
                self.dataChanged.emit(self.index(0, 0), self.index(rows - 1, last))
            else:
                self.dataChanged.emit(self.index(0, 0), self.index(rows - 1, last), roles)

    def tick(self) -> None:
        """The clock moved: ages, statuses and silence change without frames."""
        self._update_tick_timer()
        if not self._keys:
            return
        if self._sort_column in (self.AGE, self.STATUS):
            self._reorder()
        rows = self._map.rows
        self.dataChanged.emit(
            self.index(0, self.STATUS), self.index(rows - 1, self.AGE), [Qt.ItemDataRole.DisplayRole, CELL_COLOR_ROLE]
        )
        self.dataChanged.emit(self.index(0, 0), self.index(rows - 1, len(self.COLUMNS) - 1), [MUTED_ROLE])

    def refresh(self, added: bool, changed: Set[IdKey]) -> None:
        """New frames: `added` new identifiers, `changed` the keys of those that got frames. The view gets them at
        most every `min_refresh_interval` (the last ones after it), new rows at once."""
        if self._fade and changed and not added:  # Each change lights up, even between refreshes of the view
            now = self._fade_clock()
            for key in changed:
                if key == OTHER_KEY:
                    continue
                entry = self._statistics.entries.get(key)
                if entry is not None:
                    self._stamp_glow(key, entry.changed, now)
            if not self._fade_timer.isActive():
                self._fade_timer.start()
        self._pending_changes |= changed
        if not added and self._min_refresh_interval > 0:
            wait = self._last_flush + self._min_refresh_interval - time.monotonic()
            if wait > 0:
                if not self._flush_timer.isActive():
                    self._flush_timer.start(math.ceil(wait * 1000))
                return
        self._flush(added)

    @pyqtSlot()
    def _flush_pending(self) -> None:
        self._flush(False)

    def _flush(self, added: bool) -> None:
        """Send the pending changes to the view."""
        self._flush_timer.stop()
        changed, self._pending_changes = self._pending_changes, set()
        self._last_flush = time.monotonic()
        self._bus_total = None
        if added or (OTHER_KEY in changed and self.rowCount() == self._map.rows):  # New rows, or the first "other"
            self.rebuild()
            return
        if changed and self._sort_column in self.VOLATILE_COLUMNS:
            self._reorder()
        spans = []
        last_column = len(self.COLUMNS) - 1
        for key in changed:
            position = self._positions.get(key)
            if position is not None:
                row = self._map.row_of(position)
                spans.append((row, row + self._expanded.get(key, 0)))
                shown = self._shown_muted.get(key)
                if shown is not None and shown != self._key_muted(key):
                    self._shown_muted[key] = not shown
                    self.dataChanged.emit(self.index(row, 0), self.index(spans[-1][1], last_column), [MUTED_ROLE])
                shown = self._shown_status.get(key)
                if shown is not None and shown != self.status(key):
                    del self._shown_status[key]
                    self.dataChanged.emit(self.index(row, self.STATUS), self.index(row, self.STATUS), [CELL_COLOR_ROLE])
            elif key == OTHER_KEY and self._other_row:
                spans.append((self._map.rows, self._map.rows))
        if not spans:
            return
        spans.sort()
        # Emit one dataChanged per run of consecutive rows
        start, end = spans[0]
        for first, last in spans[1:] + [(None, None)]:
            if first is not None and first == end + 1:
                end = last
                continue
            self.dataChanged.emit(self.index(start, 0), self.index(end, last_column), self.FRAME_ROLES)
            if first is not None:
                start, end = first, last

    def refresh_descriptions(self) -> None:
        self._values.clear()
        if self._expanded:
            self._expanded.clear()
            self.rebuild()  # The child rows came from the previous database
        if self._sort_column == self.INFO_COLUMN:
            self._reorder()
        rows = self._map.rows
        if rows:
            self.dataChanged.emit(self.index(0, self.INFO_COLUMN), self.index(rows - 1, self.INFO_COLUMN))
