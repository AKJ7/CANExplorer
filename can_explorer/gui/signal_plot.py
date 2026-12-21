import math
from typing import List, Optional, Tuple

import numpy as np
from PyQt6.QtCore import QObject, QPointF, QRectF, Qt, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF
from PyQt6.QtQml import qmlRegisterType
from PyQt6.QtQuick import QQuickPaintedItem

from can_explorer.core.analysis.signal_analysis import limit_violations, state_segments, xy_pairs

MARGIN_LEFT = 70
MARGIN_RIGHT = 12
MARGIN_TOP = 8
MARGIN_BOTTOM = 20
AXIS_WIDTH = 60  # Each further value axis of a chart with separate scales
TIME_TICKS = 6
MAX_STEPS = 4  # Value-table signals are drawn as exact steps up to this many points per pixel column
MAX_LABEL_TICKS = 12  # Value-table names on the value axis, at most
MAX_XY_POINTS = 20_000  # Points drawn of an X–Y chart; more are thinned out evenly
# Signal lines are drawn with a 1 px cosmetic pen, which the raster engine strokes 30–90 times faster than a wider
# one (wider pens build and fill an outline polygon, very slow for the min/max zigzag of dense data). A second
# line this many pixels lower gives them about the weight of a 1.6 px line.
LINE_WEIGHT_OFFSET = 0.6


def _format(value: float) -> str:
    return f'{value:.6g}'


def _min_max_columns(
    times: np.ndarray, values: np.ndarray, start: float, x_scale: float
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Reduce a series to the min and max value of each pixel column. Returns (column, minimum, maximum) arrays,
    the columns ascending. `times` must be sorted; non-finite values are dropped. Columns are
    `int((time - start) * x_scale)`, so a point just left of the window keeps its negative column."""
    finite = np.isfinite(values)
    if not finite.all():
        times, values = times[finite], values[finite]
    if times.size == 0:
        empty = np.empty(0)
        return empty.astype(np.int64), empty, empty

    def column(index):
        return ((times[index] - start) * x_scale).astype(np.int64)  # Non-decreasing, since times are sorted

    first, last = int(column(0)), int(column(times.size - 1))
    if last - first < times.size // 8:
        # Many points per column (a live plot): find where each column starts by a binary search over the points,
        # with the same formula, instead of computing the column of every point
        targets = np.arange(first + 1, last + 1, dtype=np.int64)
        low = np.zeros(targets.size, dtype=np.int64)
        high = np.full(targets.size, times.size, dtype=np.int64)
        while True:
            active = low < high
            if not active.any():
                break
            middle = (low + high) // 2
            below = active & (column(np.minimum(middle, times.size - 1)) < targets)
            low = np.where(below, middle + 1, low)
            high = np.where(active & ~below, middle, high)
        segments = np.unique(np.concatenate(([0], low[low < times.size])))
        columns = column(segments)
    else:
        columns = column(slice(None))
        change = np.empty(columns.size, dtype=bool)
        change[0] = True
        np.not_equal(columns[1:], columns[:-1], out=change[1:])
        segments = np.nonzero(change)[0]
        columns = columns[segments]
    return columns, np.minimum.reduceat(values, segments), np.maximum.reduceat(values, segments)


def _polygon(xs: np.ndarray, ys: np.ndarray) -> QPolygonF:
    """A QPolygonF of the points (xs[i], ys[i]), written straight into its buffer (no QPointF per point)."""
    polygon = QPolygonF()
    polygon.resize(len(xs))
    if len(xs):
        buffer = polygon.data()
        buffer.setsize(len(xs) * 16)  # QPointF: two doubles
        points = np.frombuffer(buffer, np.float64).reshape(-1, 2)
        points[:, 0] = xs
        points[:, 1] = ys
    return polygon


def _line_pen(color: QColor, style: Qt.PenStyle = Qt.PenStyle.SolidLine) -> QPen:
    pen = QPen(color, 1, style)
    pen.setCosmetic(True)
    return pen


def _draw_lines(painter: QPainter, polygons: List[QPolygonF], weighted: bool = True) -> None:
    """Polylines with the current (1 px cosmetic) pen, doubled for weight (see LINE_WEIGHT_OFFSET)."""
    for polygon in polygons:
        painter.drawPolyline(polygon)
        if weighted:
            painter.drawPolyline(polygon.translated(0, LINE_WEIGHT_OFFSET))


def hover_rows(series, time: float, labels) -> List[Tuple[str, float, str]]:
    """(key, value, text) of each signal at `time`, for the hover readout: the value of the last point at or before
    it, named from the signal's value table (`labels(key)`) or with its unit. Signals without a value then are left
    out. `series` holds (key, SignalSeries) pairs."""
    rows = []
    for key, data in series:
        value = data.value_at(time)
        if value is None or not math.isfinite(value):
            continue
        name = labels(key).get(value)
        if name is not None:
            text = f'{name} ({_format(value)})'
        else:
            text = f'{_format(value)} {data.unit}'.rstrip()
        rows.append((key, value, text))
    return rows


def nice_step(span: float, ticks: int) -> float:
    """A round step (1, 2 or 5 times a power of ten) giving about `ticks` ticks over `span`."""
    raw = span / max(1, ticks)
    magnitude = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1.0
    for multiple in (1, 2, 5, 10):
        if raw <= multiple * magnitude:
            return multiple * magnitude
    return 10 * magnitude


class SignalPlot(QQuickPaintedItem):
    """Line chart of one or several tracked signals over the time range of a PlotView.

    Signals share one value scale, or with `separate_scales` each is scaled to its own range and gets a value axis
    of its own in its colour: the first at the left, the others alternately right and left of the plot. Series are reduced to at most two points (min and max) per pixel column, so drawing cost
    does not grow with the number of samples. Cursors of the view are drawn as vertical lines.

    Signals with a value table are drawn as steps with the names of their values; limit lines are dashed, with the
    spans outside them shaded; the overlay of a recorded log is drawn dashed in the signal's colour. With `xy` the
    chart shows its other signals against its first one instead of over time.

    While the mouse is over the plot (`hover_x`, the item's x position, negative when it is not), a vertical line
    marks that time, a dot each signal's value there and a box lists the values.
    """

    view_changed = pyqtSignal()
    keys_changed = pyqtSignal()
    style_changed = pyqtSignal()

    def __init__(self, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._view = None
        self._keys: List[str] = []
        self._separate_scales = False
        self._palette: List[QColor] = [QColor('#4e9af1')]
        self._text_color = QColor('#dddddd')
        self._grid_color = QColor('#555555')
        self._cursor_color = QColor('#f39c12')
        self._alarm_color = QColor('#e74c3c')
        self._xy = False
        self._hover_x = -1.0
        self._box_color = QColor('#2b2b2b')
        self.setAntialiasing(True)

    def _set(self, attribute: str, value, signal) -> None:
        if getattr(self, attribute) != value:
            setattr(self, attribute, value)
            signal.emit()
            self.update()

    # Properties

    @pyqtProperty(QObject, notify=view_changed)
    def view(self):
        return self._view

    @view.setter
    def view(self, view):
        if self._view is not None:
            self._view.changed.disconnect(self.update)
            self._view.connection.signals_updated.disconnect(self.update)
        self._set('_view', view, self.view_changed)
        if view is not None:
            view.changed.connect(self.update)
            view.connection.signals_updated.connect(self.update)

    @pyqtProperty('QStringList', notify=keys_changed)
    def keys(self) -> List[str]:
        return self._keys

    @keys.setter
    def keys(self, keys: List[str]):
        self._set('_keys', list(keys), self.keys_changed)

    @pyqtProperty(bool, notify=style_changed)
    def separate_scales(self) -> bool:
        return self._separate_scales

    @separate_scales.setter
    def separate_scales(self, separate: bool):
        self._set('_separate_scales', bool(separate), self.style_changed)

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
    def text_color(self, color: QColor):
        self._set('_text_color', QColor(color), self.style_changed)

    @pyqtProperty(QColor, notify=style_changed)
    def grid_color(self) -> QColor:
        return self._grid_color

    @grid_color.setter
    def grid_color(self, color: QColor):
        self._set('_grid_color', QColor(color), self.style_changed)

    @pyqtProperty(QColor, notify=style_changed)
    def cursor_color(self) -> QColor:
        return self._cursor_color

    @cursor_color.setter
    def cursor_color(self, color: QColor):
        self._set('_cursor_color', QColor(color), self.style_changed)

    @pyqtProperty(QColor, notify=style_changed)
    def alarm_color(self) -> QColor:
        return self._alarm_color

    @alarm_color.setter
    def alarm_color(self, color: QColor):
        self._set('_alarm_color', QColor(color), self.style_changed)

    @pyqtProperty(bool, notify=style_changed)
    def xy(self) -> bool:
        return self._xy

    @xy.setter
    def xy(self, xy: bool):
        self._set('_xy', bool(xy), self.style_changed)

    @pyqtProperty(QColor, notify=style_changed)
    def box_color(self) -> QColor:
        """Background of the hover readout box."""
        return self._box_color

    @box_color.setter
    def box_color(self, color: QColor):
        self._set('_box_color', QColor(color), self.style_changed)

    @pyqtProperty(float, notify=style_changed)
    def hover_x(self) -> float:
        return self._hover_x

    @hover_x.setter
    def hover_x(self, x: float):
        self._set('_hover_x', float(x), self.style_changed)

    # Geometry for mouse interaction in QML

    def _axis_keys(self) -> List[str]:
        """The signals with a value axis of their own: those of a chart with separate scales (not X–Y)."""
        if not self._separate_scales or self._xy or self._view is None:
            return []
        series = self._view.tracker.series
        return [key for key in self._keys if key in series]

    @staticmethod
    def _axis_side(index: int) -> Tuple[str, int]:
        """('left' or 'right', position counted from the plot) of the value axis `index` (0: the main axis)."""
        if index == 0:
            return 'left', 0
        return ('right', (index + 1) // 2) if index % 2 else ('left', index // 2)

    def _plot_rect(self) -> QRectF:
        extra = max(0, len(self._axis_keys()) - 1)
        left = MARGIN_LEFT + (extra // 2) * AXIS_WIDTH
        right = MARGIN_RIGHT + ((extra + 1) // 2) * AXIS_WIDTH
        return QRectF(left, MARGIN_TOP, self.width() - left - right, self.height() - MARGIN_TOP - MARGIN_BOTTOM)

    @pyqtSlot(float, result=float)
    def time_at(self, x: float) -> float:
        """The absolute time at the horizontal position `x` of the item."""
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

    # Drawing

    def _color(self, key: str) -> QColor:
        index = self._view.color_index(key) if self._view is not None else 0
        return self._palette[index % len(self._palette)]

    def paint(self, painter: QPainter) -> None:
        plot = self._plot_rect()
        if plot.width() < 10 or plot.height() < 10:
            return
        font = QFont(painter.font())
        font.setPixelSize(11)
        painter.setFont(font)
        painter.setPen(QPen(self._grid_color, 1))
        painter.drawRect(plot)
        if self._view is None:
            return

        tracker = self._view.tracker
        series = [(key, tracker.series[key]) for key in self._keys if key in tracker.series]
        start, end = self._view.time_range()
        if end <= start:
            end = start + 1
        if self._xy and len(series) >= 2:
            self._paint_xy(painter, plot, series, start, end)
            return
        windows = []
        overlays = {}
        for key, data in series:
            times, values = data.window(start, end)
            windows.append((key, data, np.asarray(times, dtype=float), np.asarray(values, dtype=float)))
            overlay = self._view.overlay(key) if hasattr(self._view, 'overlay') else None
            if overlay is not None:
                first = max(0, int(np.searchsorted(overlay[0], start, 'left')) - 1)
                last = int(np.searchsorted(overlay[0], end, 'right')) + 1
                overlays[key] = (overlay[0][first:last], overlay[1][first:last])
        # Min/max per pixel column of each line, once: for the value range (their extremes are those of the finite
        # values) and for drawing
        x_scale = plot.width() / (end - start)
        reduced = {key: _min_max_columns(times, values, start, x_scale) for key, _, times, values in windows}
        reduced_overlays = {key: _min_max_columns(*overlay, start, x_scale) for key, overlay in overlays.items()}
        ranges = {}
        for key, _, _, _ in windows:
            extremes = [limit for limit in self._limits(key) if limit is not None]
            lines = [reduced[key]] + ([reduced_overlays[key]] if key in reduced_overlays else [])
            for _, column_min, column_max in lines:
                if column_min.size:
                    extremes += [float(column_min.min()), float(column_max.max())]
            if extremes:
                ranges[key] = (min(extremes), max(extremes))
        if not ranges:
            painter.setPen(self._text_color)
            painter.drawText(plot, Qt.AlignmentFlag.AlignCenter, 'No data in this time range')
            self._draw_time_axis(painter, plot, start, end)
            self._draw_cursors(painter, plot, start, end)
            return

        def padded(low: float, high: float):
            if low == high:
                low, high = low - 1, high + 1
            margin = 0.05 * (high - low)
            return low - margin, high + margin

        if self._separate_scales:
            scales = {key: padded(*bounds) for key, bounds in ranges.items()}
        else:
            common = padded(min(low for low, _ in ranges.values()), max(high for _, high in ranges.values()))
            scales = {key: common for key in ranges}

        # Value axes: the common scale, or one per signal (the first with the grid lines); names of the values for
        # a value-table signal
        if self._separate_scales:
            axis_keys = [key for key in self._axis_keys() if key in scales]
        else:
            axis_keys = [next(key for key, _ in series if key in scales)]
        for index, key in enumerate(axis_keys):
            self._draw_value_axis(
                painter, plot, index, key, *scales[key], labelled=self._separate_scales or len(scales) == 1
            )
        self._draw_time_axis(painter, plot, start, end)

        painter.save()
        painter.setClipRect(plot)
        for key, _, times, values in windows:  # Spans outside the limits, under the lines
            if key in scales:
                self._draw_limits(painter, plot, key, times, values, start, end, *scales[key])
        for key, _, times, values in windows:
            if key not in scales:
                continue
            color = self._color(key)
            if key in overlays:
                faded = QColor(color)
                faded.setAlphaF(0.7)
                painter.setPen(_line_pen(faded, Qt.PenStyle.DashLine))
                _draw_lines(painter, [self._path(plot, reduced_overlays[key], *scales[key])], weighted=False)
            names = self._value_labels(key)
            painter.setPen(_line_pen(color))
            if names and times.size <= MAX_STEPS * max(1.0, plot.width()):
                _draw_lines(painter, self._step_path(plot, times, values, start, end, *scales[key]))
                painter.setPen(QPen(color, 1))
                self._draw_state_names(painter, plot, times, values, names, start, end, *scales[key])
            else:
                _draw_lines(painter, [self._path(plot, reduced[key], *scales[key])])
        painter.restore()
        self._draw_cursors(painter, plot, start, end)
        self._draw_hover(painter, plot, series, scales, start, end)

    def _limits(self, key: str):
        return self._view.limits_of(key) if hasattr(self._view, 'limits_of') else (None, None)

    def _draw_value_axis(
        self, painter: QPainter, plot: QRectF, index: int, key: str, low: float, high: float, labelled: bool
    ) -> None:
        """Value axis `index` (0: at the left of the plot, with grid lines; others outside it, see _axis_side)."""
        labels = self._value_labels(key) if labelled else {}
        ticks = [(value, name) for value, name in sorted(labels.items()) if low <= value <= high]
        if not ticks or len(ticks) > MAX_LABEL_TICKS:
            ticks = [(low + fraction * (high - low), None) for fraction in (0.0, 0.25, 0.5, 0.75, 1.0)]
        color = self._color(key) if self._separate_scales else self._text_color
        side, position = self._axis_side(index)
        if index == 0:
            line_x, text = None, QRectF(plot.left() - MARGIN_LEFT, 0, MARGIN_LEFT - 6, 16)
        elif side == 'right':
            line_x = plot.right() + (position - 1) * AXIS_WIDTH
            text = QRectF(line_x + 6, 0, AXIS_WIDTH - 8, 16)
        else:
            line_x = plot.left() - MARGIN_LEFT - (position - 1) * AXIS_WIDTH
            text = QRectF(line_x - AXIS_WIDTH + 2, 0, AXIS_WIDTH - 8, 16)
        if line_x is not None:
            painter.setPen(QPen(color, 1))
            painter.drawLine(QPointF(line_x, plot.top()), QPointF(line_x, plot.bottom()))
        align = Qt.AlignmentFlag.AlignLeft if side == 'right' and index else Qt.AlignmentFlag.AlignRight
        for value, name in ticks:
            y = plot.bottom() - (value - low) / (high - low) * plot.height()
            if index == 0:
                painter.setPen(QPen(self._grid_color, 1, Qt.PenStyle.DotLine))
                painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            else:
                painter.setPen(QPen(color, 1))
                tick = 4 if side == 'right' else -4
                painter.drawLine(QPointF(line_x, y), QPointF(line_x + tick, y))
            painter.setPen(color)
            painter.drawText(
                text.translated(0, y - 8),
                align | Qt.AlignmentFlag.AlignVCenter,
                name if name is not None else _format(value),
            )

    def _value_labels(self, key: str):
        return self._view.labels(key) if hasattr(self._view, 'labels') else {}

    def _draw_limits(self, painter, plot, key, times, values, start, end, low, high) -> None:
        limit_low, limit_high = self._limits(key)
        if limit_low is None and limit_high is None:
            return
        shade = QColor(self._alarm_color)
        shade.setAlphaF(0.14)
        x_scale = plot.width() / (end - start)
        for span_start, span_end in limit_violations(times, values, limit_low, limit_high, end):
            left = plot.left() + (max(span_start, start) - start) * x_scale
            right = plot.left() + (min(span_end, end) - start) * x_scale
            if right > left:
                painter.fillRect(QRectF(left, plot.top(), max(1.0, right - left), plot.height()), shade)
        painter.setPen(QPen(self._alarm_color, 1.2, Qt.PenStyle.DashLine))
        for limit in (limit_low, limit_high):
            if limit is not None:
                y = plot.bottom() - (limit - low) / (high - low) * plot.height()
                painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))

    @staticmethod
    def _step_path(plot, times, values, start, end, low, high) -> List[QPolygonF]:
        """A step function: each value holds until the next point (and the last one until the end). A non-finite
        value breaks the line, so there is one polyline per run of finite values."""
        x_scale = plot.width() / (end - start)
        y_scale = plot.height() / (high - low)
        xs = plot.left() + (times - start) * x_scale
        ys = plot.bottom() - (values - low) * y_scale
        finite = np.concatenate(([0], np.isfinite(values).view(np.int8), [0]))
        edges = np.flatnonzero(np.diff(finite))
        polylines = []
        for first, stop in zip(edges[0::2].tolist(), edges[1::2].tolist(), strict=True):
            run_x, run_y = xs[first:stop], ys[first:stop]
            # (x0, y0), (x1, y0), (x1, y1), (x2, y1), (x2, y2), ...
            step_x = np.repeat(run_x, 2)[1:]
            step_y = np.repeat(run_y, 2)[:-1]
            if stop == values.size:  # The last value holds until the right edge
                step_x = np.append(step_x, plot.right())
                step_y = np.append(step_y, run_y[-1])
            polylines.append(_polygon(step_x, step_y))
        return polylines

    def _draw_state_names(self, painter, plot, times, values, names, start, end, low, high) -> None:
        """The value's name above each state where it fits."""
        x_scale = plot.width() / (end - start)
        y_scale = plot.height() / (high - low)
        metrics = painter.fontMetrics()
        for segment_start, segment_end, value in state_segments(times, values, end):
            name = names.get(value)
            if name is None:
                continue
            left = plot.left() + (max(segment_start, start) - start) * x_scale
            right = plot.left() + (min(segment_end, end) - start) * x_scale
            if right - left < metrics.horizontalAdvance(name) + 8:
                continue
            y = plot.bottom() - (value - low) * y_scale
            painter.drawText(QRectF(left + 4, y - 16, right - left - 4, 14), Qt.AlignmentFlag.AlignLeft, name)

    def _paint_xy(self, painter: QPainter, plot: QRectF, series, start: float, end: float) -> None:
        """The other signals against the first one over the visible time range, as points."""
        x_key, x_data = series[0]
        pairs = []
        for key, data in series[1:]:
            xs, ys = xy_pairs(x_data.times, x_data.values, data.times, data.values, start, end)
            if xs.size > MAX_XY_POINTS:
                keep = np.linspace(0, xs.size - 1, MAX_XY_POINTS).astype(np.int64)
                xs, ys = xs[keep], ys[keep]
            pairs.append((key, xs, ys))
        all_x = np.concatenate([xs for _, xs, _ in pairs]) if pairs else np.empty(0)
        all_y = np.concatenate([ys for _, _, ys in pairs]) if pairs else np.empty(0)
        if not all_x.size:
            painter.setPen(self._text_color)
            painter.drawText(plot, Qt.AlignmentFlag.AlignCenter, f'No values of {x_key} with the other signals here')
            return

        def padded(values):
            low, high = float(values.min()), float(values.max())
            if low == high:
                low, high = low - 1, high + 1
            margin = 0.05 * (high - low)
            return low - margin, high + margin

        (x_low, x_high), (y_low, y_high) = padded(all_x), padded(all_y)
        for fraction in (0.0, 0.25, 0.5, 0.75, 1.0):
            y = plot.bottom() - fraction * plot.height()
            x = plot.left() + fraction * plot.width()
            painter.setPen(QPen(self._grid_color, 1, Qt.PenStyle.DotLine))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            painter.setPen(self._text_color)
            painter.drawText(
                QRectF(0, y - 8, MARGIN_LEFT - 6, 16),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                _format(y_low + fraction * (y_high - y_low)),
            )
            painter.drawText(
                QRectF(x - 40, plot.bottom() + 2, 80, MARGIN_BOTTOM - 2),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                _format(x_low + fraction * (x_high - x_low)),
            )
        painter.save()
        painter.setClipRect(plot)
        x_scale = plot.width() / (x_high - x_low)
        y_scale = plot.height() / (y_high - y_low)
        for key, xs, ys in pairs:
            pen = QPen(self._color(key), 3)  # 3 px squares, drawn in one call
            pen.setCapStyle(Qt.PenCapStyle.SquareCap)
            painter.setPen(pen)
            painter.drawPoints(_polygon(plot.left() + (xs - x_low) * x_scale, plot.bottom() - (ys - y_low) * y_scale))
        painter.restore()
        painter.setPen(self._text_color)
        painter.drawText(
            QRectF(plot.left(), plot.top() + 2, plot.width() - 4, 14), Qt.AlignmentFlag.AlignRight, f'X: {x_key}'
        )

    @staticmethod
    def _path(plot: QRectF, reduced, low: float, high: float) -> QPolygonF:
        """The (column, minimum, maximum) reduction of _min_max_columns as a line: min then max of each pixel column
        (only once where they are equal)."""
        y_scale = plot.height() / (high - low)
        columns, column_min, column_max = reduced
        xs = np.repeat(plot.left() + columns, 2)
        ys = np.empty(xs.size)
        ys[0::2] = plot.bottom() - (column_min - low) * y_scale
        ys[1::2] = plot.bottom() - (column_max - low) * y_scale
        keep = np.ones(xs.size, dtype=bool)
        keep[1::2] = column_min != column_max
        return _polygon(xs[keep], ys[keep])

    def _draw_time_axis(self, painter: QPainter, plot: QRectF, start: float, end: float) -> None:
        offset = self._view.time_offset if self._view is not None else 0.0
        step = nice_step(end - start, TIME_TICKS)
        tick = math.ceil((start - offset) / step) * step
        while tick + offset <= end:
            x = plot.left() + (tick + offset - start) / (end - start) * plot.width()
            painter.setPen(QPen(self._grid_color, 1, Qt.PenStyle.DotLine))
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            painter.setPen(self._text_color)
            painter.drawText(
                QRectF(x - 40, plot.bottom() + 2, 80, MARGIN_BOTTOM - 2),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                f'{tick:.{max(0, -math.floor(math.log10(step)))}f} s',
            )
            tick += step

    def _draw_hover(self, painter: QPainter, plot: QRectF, series, scales, start: float, end: float) -> None:
        """The time under the mouse: a line, a dot on each signal and a box with the values there."""
        x = self._hover_x
        if x < plot.left() or x > plot.right():
            return
        time = start + (x - plot.left()) / plot.width() * (end - start)
        rows = hover_rows([(key, data) for key, data in series if key in scales], time, self._value_labels)
        line = QColor(self._text_color)
        line.setAlphaF(0.6)
        painter.setPen(QPen(line, 1))
        painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
        painter.save()
        painter.setClipRect(plot)
        for key, value, _ in rows:
            low, high = scales[key]
            y = plot.bottom() - (value - low) / (high - low) * plot.height()
            painter.setPen(QPen(self._grid_color, 1))
            painter.setBrush(self._color(key))
            painter.drawEllipse(QPointF(x, y), 3.5, 3.5)
        painter.restore()

        offset = self._view.time_offset if self._view is not None else 0.0
        lines = [(None, f'{time - offset:.6g} s')] + [(key, f'{key}: {text}') for key, _, text in rows]
        metrics = painter.fontMetrics()
        row_height = metrics.height() + 2
        swatch = 12
        width = max(metrics.horizontalAdvance(text) + (swatch if key else 0) for key, text in lines) + 12
        height = row_height * len(lines) + 6
        left = x + 10 if x + 10 + width <= plot.right() else x - 10 - width
        box = QRectF(max(plot.left(), left), plot.top() + 4, width, height)
        background = QColor(self._box_color)
        background.setAlphaF(0.92)
        painter.setPen(QPen(self._grid_color, 1))
        painter.setBrush(background)
        painter.drawRoundedRect(box, 4, 4)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for index, (key, text) in enumerate(lines):
            top = box.top() + 3 + index * row_height
            text_left = box.left() + 6
            if key is not None:
                painter.fillRect(QRectF(text_left, top + (row_height - 8) / 2, 8, 8), self._color(key))
                text_left += swatch
            painter.setPen(self._text_color)
            painter.drawText(
                QRectF(text_left, top, box.right() - text_left - 4, row_height),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                text,
            )

    def _draw_cursors(self, painter: QPainter, plot: QRectF, start: float, end: float) -> None:
        for index, label in ((0, 'C1'), (1, 'C2')):
            time = self._view.cursor(index)
            if time is None or not start <= time <= end:
                continue
            x = plot.left() + (time - start) / (end - start) * plot.width()
            pen = QPen(self._cursor_color, 1.4, Qt.PenStyle.SolidLine if index == 0 else Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            painter.drawText(QRectF(x + 3, plot.top() + 1, 30, 14), Qt.AlignmentFlag.AlignLeft, label)


_registered = False


def register_qml_types() -> None:
    global _registered
    if not _registered:
        qmlRegisterType(SignalPlot, 'CanExplorer.Plots', 1, 0, 'SignalPlot')
        _registered = True
