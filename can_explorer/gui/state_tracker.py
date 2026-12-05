"""The State tracker view of a connection: a timing diagram of digital signals, variables, conditions and events on
the time axis (and cursors C1/C2) of the signal plots. The rows and their data live in
core/analysis/state_tracker.py; this module feeds them the session's batches, measures between the cursors, and draws
them (StateTrackerPlot)."""

import math
import time
from typing import Any, Dict, List, Optional

import numpy as np
from PyQt6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor, QFont, QPainter, QPen
from PyQt6.QtQml import qmlRegisterType
from PyQt6.QtQuick import QQuickPaintedItem

from can_explorer.gui.signal_plot import TIME_TICKS, nice_step
from can_explorer.core.analysis.state_tracker import (
    DIGITAL_KINDS,
    EVENT_KINDS,
    KIND_TITLES,
    NEGATIVE,
    REQUEST,
    RESPONSE,
    RowSpec,
    StateTracker,
    TrackerError,
    bands,
    event_columns,
    level_columns,
    trace_batches,
    window,
)

REFRESH_MS = 200  # New data is drawn at most this often
LABEL_WIDTH = 170
ROW_HEIGHT = 34
ROW_GAP = 4
AXIS_HEIGHT = 20
MIN_BAND_PIXELS = 3  # A row with more changes than one per this many pixels is drawn per pixel column


class StateTrackerController(QObject):
    """The rows of a connection's state tracker, the readout at the cursors, and jumping between edges."""

    rows_changed = pyqtSignal()
    data_changed = pyqtSignal()
    readout_changed = pyqtSignal()

    def __init__(self, connection, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._connection = connection
        session = connection.session
        self.tracker = StateTracker(lambda: session.decoder.database)
        self._dirty = False
        session.add_batch_listener(self._on_batch)
        simulation = getattr(connection, 'simulation', None)
        runtime = getattr(simulation, 'runtime', None)
        if runtime is not None:
            runtime.add_variable_listener(self._on_variable)
        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        view = connection.plot_view
        view.add_range_source(self.tracker.data_range)
        view.changed.connect(self.readout_changed)
        connection.database_changed.connect(self._database_changed)

    # Feeding

    def _on_batch(self, batch) -> None:
        if len(self.tracker):
            self.tracker.on_batch(batch)
            self._dirty = True

    def _on_variable(self, name: str, value: Any) -> None:
        now = self._connection.session_now()
        self.tracker.set_variable(name, value, now if now is not None else time.time())
        self._dirty = True

    def _tick(self) -> None:
        if self._dirty:
            self._dirty = False
            self.data_changed.emit()
            self.readout_changed.emit()

    def _fill(self, rows: List[int]) -> None:
        """Rows that take their data from frames, filled with the frames of the trace so far."""
        if not rows:
            return
        for batch in trace_batches(self._connection.session.trace):
            self.tracker.on_batch(batch, rows)

    def _database_changed(self) -> None:
        self._fill(self.tracker.resolve())
        self._changed()

    def clear(self) -> None:
        """The trace was cleared."""
        self.tracker.clear()
        self.data_changed.emit()
        self.readout_changed.emit()

    def _changed(self) -> None:
        self.rows_changed.emit()
        self.data_changed.emit()
        self.readout_changed.emit()

    # Choices for adding rows

    @pyqtProperty('QVariantList', constant=True)
    def kinds(self) -> List[Dict[str, Any]]:
        return [{'key': kind, 'title': KIND_TITLES[kind]} for kind in (*DIGITAL_KINDS, *EVENT_KINDS)]

    def _database(self):
        return self._connection.session.decoder.database

    @pyqtProperty('QStringList', notify=rows_changed)
    def signal_targets(self) -> List[str]:
        """Database signals, those with a value table or of one bit first (the usual digital rows)."""
        database = self._database()
        if database is None or not hasattr(database, 'messages'):
            return []
        digital, others = [], []
        for message in database.messages():
            for signal in message.signals:
                key = f'{message.name}.{signal.name}'
                (digital if signal.choices or signal.length == 1 else others).append(key)
        return digital + others

    @pyqtProperty('QStringList', notify=rows_changed)
    def message_targets(self) -> List[str]:
        database = self._database()
        if database is None or not hasattr(database, 'messages'):
            return []
        return [message.name for message in database.messages()]

    @pyqtProperty('QStringList', notify=rows_changed)
    def variable_targets(self) -> List[str]:
        simulation = getattr(self._connection, 'simulation', None)
        runtime = getattr(simulation, 'runtime', None)
        if runtime is None:
            return []
        return sorted(name for name, _ in runtime.variables.items())

    # Rows

    @pyqtProperty(int, notify=rows_changed)
    def count(self) -> int:
        return len(self.tracker)

    @pyqtSlot(str, str, str, result=str)
    def add_row(self, kind: str, target: str, label: str) -> str:
        """Add a row; returns an error, or ''. Its data so far is read from the trace."""
        try:
            spec = RowSpec(kind, target.strip(), label.strip())
        except TrackerError as e:
            return str(e)
        index = self.tracker.add(spec)
        if spec.kind != 'variable' and not self.tracker.problem(index):
            self._fill([index])
        elif spec.kind == 'variable':
            runtime = getattr(getattr(self._connection, 'simulation', None), 'runtime', None)
            if runtime is not None and spec.target in runtime.variables:
                now = self._connection.session_now()
                self.tracker.set_variable(spec.target, runtime.variables.get(spec.target), now or time.time())
        self._changed()
        return self.tracker.problem(index)

    @pyqtSlot(int)
    def remove_row(self, index: int):
        self.tracker.remove(index)
        self._changed()

    @pyqtSlot(int, int)
    def move_row(self, index: int, to: int):
        self.tracker.move(index, to)
        self._changed()

    def to_list(self) -> List[Dict[str, Any]]:
        return self.tracker.to_list()

    def restore(self, entries: Any) -> List[str]:
        problems = self.tracker.restore(entries)
        self._fill([index for index, spec in enumerate(self.tracker.rows) if spec.kind != 'variable'])
        self._changed()
        return problems

    # Readout and jumping

    @pyqtProperty('QVariantList', notify=readout_changed)
    def rows(self) -> List[Dict[str, Any]]:
        """Per row: its title, kind, problem, the value at each cursor, and the edges between the cursors (in the
        visible range without both cursors) with the first and last of them."""
        view = self._connection.plot_view
        first, second = view.cursor(0), view.cursor(1)
        low, high = (first, second) if first is not None and second is not None else view.time_range()
        offset = view.time_offset
        result = []
        for index, spec in enumerate(self.tracker.rows):
            problem = self.tracker.problem(index)
            entry: Dict[str, Any] = {
                'index': index,
                'kind': spec.kind,
                'kind_title': KIND_TITLES[spec.kind],
                'title': spec.title,
                'target': spec.target,
                'digital': spec.digital,
                'problem': problem,
                'c1': '',
                'c2': '',
                'edges': '',
                'span': '',
            }
            if not problem:
                if first is not None:
                    entry['c1'] = self.tracker.value_at(index, first) or ''
                if second is not None:
                    entry['c2'] = self.tracker.value_at(index, second) or ''
                result_measure = self.tracker.measure(index, low, high)
                entry['edges'] = result_measure.edges
                if result_measure.first is not None and result_measure.last is not None:
                    entry['span'] = (
                        f'{result_measure.first - offset:.6f} s … {result_measure.last - offset:.6f} s '
                        f'({(result_measure.last - result_measure.first) * 1000:.3f} ms)'
                    )
            result.append(entry)
        return result

    @pyqtSlot(int, int, bool, result=str)
    def jump(self, index: int, cursor: int, forward: bool) -> str:
        """Move cursor C1 (0) or C2 (1) to the next (or previous) edge of a row, from where it is (from the start
        or end of the visible range when it is not set). Returns a message when there is no such edge."""
        if not 0 <= index < len(self.tracker) or cursor not in (0, 1):
            return ''
        view = self._connection.plot_view
        current = view.cursor(cursor)
        if current is None:
            start, end = view.time_range()
            current = start if forward else end
        edge = self.tracker.next_edge(index, current, forward)
        if edge is None:
            return f'No {"further" if forward else "earlier"} edge of {self.tracker.rows[index].title}'
        view.set_cursor(cursor, edge)
        view.show_time(edge)
        return ''


def _band_color(palette: List[QColor], index: int) -> QColor:
    color = QColor(palette[index % len(palette)])
    color.setAlphaF(0.35)
    return color


class StateTrackerPlot(QQuickPaintedItem):
    """Draws the rows of a StateTrackerController over the time range and cursors of a PlotView: digital rows as
    labelled bands (or a level per pixel column when they change more often than that), event rows as tick marks."""

    view_changed = pyqtSignal()
    controller_changed = pyqtSignal()
    style_changed = pyqtSignal()

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._view = None
        self._controller = None
        self._palette: List[QColor] = [QColor('#4e9af1')]
        self._text_color = QColor('#dddddd')
        self._grid_color = QColor('#555555')
        self._cursor_color = QColor('#f39c12')
        self._alarm_color = QColor('#e74c3c')
        self.setAntialiasing(False)

    def _set(self, attribute: str, value, signal) -> None:
        if getattr(self, attribute) != value:
            setattr(self, attribute, value)
            signal.emit()
            self.update()

    @pyqtProperty(QObject, notify=view_changed)
    def view(self):
        return self._view

    @view.setter
    def view(self, view):
        if self._view is not None:
            try:
                self._view.changed.disconnect(self.update)
            except (RuntimeError, TypeError):  # The view was deleted first, when the window closes
                pass
        self._set('_view', view, self.view_changed)
        if view is not None:
            view.changed.connect(self.update)

    @pyqtProperty(QObject, notify=controller_changed)
    def controller(self):
        return self._controller

    @controller.setter
    def controller(self, controller):
        if self._controller is not None:
            try:
                self._controller.data_changed.disconnect(self.update)
                self._controller.rows_changed.disconnect(self.update)
            except (RuntimeError, TypeError):  # The controller was deleted first, when the window closes
                pass
        self._set('_controller', controller, self.controller_changed)
        if controller is not None:
            controller.data_changed.connect(self.update)
            controller.rows_changed.connect(self.update)

    @pyqtProperty('QVariantList', notify=style_changed)
    def palette(self) -> List[QColor]:
        return self._palette

    @palette.setter
    def palette(self, colors):
        self._set('_palette', [QColor(color) for color in colors] or [QColor('#4e9af1')], self.style_changed)

    @pyqtProperty(QColor, notify=style_changed)
    def text_color(self) -> QColor:
        return self._text_color

    @text_color.setter
    def text_color(self, color):
        self._set('_text_color', QColor(color), self.style_changed)

    @pyqtProperty(QColor, notify=style_changed)
    def grid_color(self) -> QColor:
        return self._grid_color

    @grid_color.setter
    def grid_color(self, color):
        self._set('_grid_color', QColor(color), self.style_changed)

    @pyqtProperty(QColor, notify=style_changed)
    def cursor_color(self) -> QColor:
        return self._cursor_color

    @cursor_color.setter
    def cursor_color(self, color):
        self._set('_cursor_color', QColor(color), self.style_changed)

    @pyqtProperty(QColor, notify=style_changed)
    def alarm_color(self) -> QColor:
        return self._alarm_color

    @alarm_color.setter
    def alarm_color(self, color):
        self._set('_alarm_color', QColor(color), self.style_changed)

    # Geometry

    def _plot_rect(self) -> QRectF:
        return QRectF(LABEL_WIDTH, 0, max(0.0, self.width() - LABEL_WIDTH - 8), max(0.0, self.height() - AXIS_HEIGHT))

    @pyqtSlot(float, result=float)
    def time_at(self, x: float) -> float:
        if self._view is None:
            return math.nan
        plot = self._plot_rect()
        start, end = self._view.time_range()
        fraction = (x - plot.left()) / plot.width() if plot.width() > 0 else 0.5
        return start + min(max(fraction, 0.0), 1.0) * (end - start)

    @pyqtSlot(result=float)
    def seconds_per_pixel(self) -> float:
        if self._view is None:
            return 0.0
        start, end = self._view.time_range()
        width = self._plot_rect().width()
        return (end - start) / width if width > 0 else 0.0

    @pyqtSlot(float, result=int)
    def row_at(self, y: float) -> int:
        index = int(y // (ROW_HEIGHT + ROW_GAP))
        count = len(self._controller.tracker) if self._controller is not None else 0
        return index if 0 <= index < count and y < self._plot_rect().bottom() else -1

    @pyqtProperty(int, notify=controller_changed)
    def row_height(self) -> int:
        return ROW_HEIGHT + ROW_GAP

    # Drawing

    def paint(self, painter: QPainter) -> None:
        plot = self._plot_rect()
        if plot.width() < 10 or self._view is None or self._controller is None:
            return
        font = QFont(painter.font())
        font.setPixelSize(11)
        painter.setFont(font)
        start, end = self._view.time_range()
        if end <= start:
            end = start + 1.0
        tracker = self._controller.tracker
        width = int(plot.width())
        for index, spec in enumerate(tracker.rows):
            top = index * (ROW_HEIGHT + ROW_GAP)
            if top > plot.bottom():
                break
            row = QRectF(plot.left(), top, plot.width(), ROW_HEIGHT)
            painter.setPen(QPen(self._grid_color, 1))
            painter.drawLine(QPointF(0, top + ROW_HEIGHT + ROW_GAP / 2), QPointF(plot.right(), top + ROW_HEIGHT + 2))
            painter.setPen(self._text_color)
            metrics = painter.fontMetrics()
            title = metrics.elidedText(spec.title, Qt.TextElideMode.ElideMiddle, LABEL_WIDTH - 12)
            painter.drawText(QRectF(4, top, LABEL_WIDTH - 8, ROW_HEIGHT), Qt.AlignmentFlag.AlignVCenter, title)
            problem = tracker.problem(index)
            if problem:
                painter.setPen(self._alarm_color)
                painter.drawText(row.adjusted(6, 0, 0, 0), Qt.AlignmentFlag.AlignVCenter, problem)
                continue
            painter.save()
            painter.setClipRect(row)
            if spec.digital:
                self._paint_digital(painter, row, index, start, end, width)
            else:
                self._paint_events(painter, row, index, start, end, width)
            painter.restore()
        self._paint_axis(painter, plot, start, end)
        self._paint_cursors(painter, plot, start, end)

    def _x(self, plot: QRectF, time_value: float, start: float, end: float) -> float:
        return plot.left() + (time_value - start) / (end - start) * plot.width()

    def _paint_digital(self, painter, row: QRectF, index: int, start, end, width: int) -> None:
        tracker = self._controller.tracker
        labels = tracker.labels(index)
        times, values = tracker.series(index, end=max(end, tracker.newest or end))
        visible_times, _ = window(times, values, start, end)
        binary = set(labels) <= {0.0, 1.0} and len(labels) > 0
        if visible_times.size * MIN_BAND_PIXELS > width:  # Too many changes: a level per pixel column
            columns, lowest, highest = level_columns(times, values, start, end, width)
            if not columns.size:
                return
            top_value, bottom_value = float(np.nanmax(highest)), float(np.nanmin(lowest))
            span = (top_value - bottom_value) or 1.0
            painter.setPen(QPen(self._palette[index % len(self._palette)], 1))
            for column, low, high in zip(columns.tolist(), lowest.tolist(), highest.tolist(), strict=True):
                x = row.left() + column + 0.5
                y_low = row.bottom() - 3 - (low - bottom_value) / span * (row.height() - 6)
                y_high = row.bottom() - 3 - (high - bottom_value) / span * (row.height() - 6)
                painter.drawLine(QPointF(x, y_low), QPointF(x, y_high))
            return
        line = QPen(self._palette[index % len(self._palette)], 1.6)
        distinct = sorted(labels) if labels else []
        for band in bands(times, values, start, end, labels):
            left = self._x(row, band.start, start, end)
            right = self._x(row, band.end, start, end)
            if binary:
                high = band.value != 0
                y = row.top() + 4 if high else row.bottom() - 4
                if high:
                    fill = QColor(line.color())
                    fill.setAlphaF(0.25)
                    painter.fillRect(QRectF(left, y, right - left, row.bottom() - 4 - y), fill)
                painter.setPen(line)
                painter.drawLine(QPointF(left, y), QPointF(right, y))
                painter.drawLine(QPointF(left, row.top() + 4), QPointF(left, row.bottom() - 4))
                continue
            shade = distinct.index(band.value) if band.value in distinct else int(abs(band.value)) % 7
            painter.fillRect(
                QRectF(left, row.top() + 3, right - left, row.height() - 6), _band_color(self._palette, shade)
            )
            painter.setPen(line)
            painter.drawLine(QPointF(left, row.top() + 3), QPointF(left, row.bottom() - 3))
            metrics = painter.fontMetrics()
            if right - left > metrics.horizontalAdvance(band.label) + 8:
                painter.setPen(self._text_color)
                painter.drawText(
                    QRectF(left + 4, row.top(), right - left - 4, row.height()),
                    Qt.AlignmentFlag.AlignVCenter,
                    band.label,
                )

    def _paint_events(self, painter, row: QRectF, index: int, start, end, width: int) -> None:
        tracker = self._controller.tracker
        spec = tracker.rows[index]
        times, values = tracker.series(index)
        color = self._palette[index % len(self._palette)]
        if spec.kind == 'diagnostics':
            middle = row.center().y()
            parts = (
                (REQUEST, color, row.top() + 3, middle),
                (RESPONSE, QColor(self._text_color), middle, row.bottom() - 3),
                (NEGATIVE, self._alarm_color, middle, row.bottom() - 3),
            )
            for value, part_color, top, bottom in parts:
                selected = times[values == value]
                painter.setPen(QPen(part_color, 1))
                for column in event_columns(selected, start, end, width).tolist():
                    x = row.left() + column + 0.5
                    painter.drawLine(QPointF(x, top), QPointF(x, bottom))
            return
        if spec.kind in ('error_frames', 'bus_off'):
            color = self._alarm_color
        painter.setPen(QPen(color, 1))
        for column in event_columns(times, start, end, width).tolist():
            x = row.left() + column + 0.5
            painter.drawLine(QPointF(x, row.top() + 5), QPointF(x, row.bottom() - 5))

    def _paint_axis(self, painter, plot: QRectF, start: float, end: float) -> None:
        offset = self._view.time_offset
        step = nice_step(end - start, TIME_TICKS)
        tick = math.ceil((start - offset) / step) * step
        decimals = max(0, -math.floor(math.log10(step)))
        while tick + offset <= end:
            x = self._x(plot, tick + offset, start, end)
            painter.setPen(QPen(self._grid_color, 1, Qt.PenStyle.DotLine))
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            painter.setPen(self._text_color)
            painter.drawText(
                QRectF(x - 40, plot.bottom() + 2, 80, AXIS_HEIGHT - 2),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                f'{tick:.{decimals}f} s',
            )
            tick += step

    def _paint_cursors(self, painter, plot: QRectF, start: float, end: float) -> None:
        for index, label in ((0, 'C1'), (1, 'C2')):
            cursor = self._view.cursor(index)
            if cursor is None or not start <= cursor <= end:
                continue
            x = self._x(plot, cursor, start, end)
            style = Qt.PenStyle.SolidLine if index == 0 else Qt.PenStyle.DashLine
            painter.setPen(QPen(self._cursor_color, 1.4, style))
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            painter.drawText(QRectF(x + 3, plot.bottom() - 14, 30, 14), Qt.AlignmentFlag.AlignLeft, label)


_registered = False


def register_qml_types() -> None:
    global _registered
    if not _registered:
        qmlRegisterType(StateTrackerPlot, 'CanExplorer.Plots', 1, 0, 'StateTrackerPlot')
        _registered = True
