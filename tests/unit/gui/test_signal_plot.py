import math
import random

import numpy as np
from PyQt6.QtCore import QObject, QRectF, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter

from can_explorer.core.databases.signals import SignalSeries
from can_explorer.gui.signal_plot import SignalPlot, _min_max_columns, _polygon, hover_rows


def _reference(times, values, start, x_scale):
    """The former pure-Python min/max-per-column reduction, for comparison."""
    column, column_min, column_max = None, 0.0, 0.0
    out = []
    for timestamp, value in zip(times, values, strict=True):
        if not math.isfinite(value):
            continue
        pixel = int((timestamp - start) * x_scale)
        if pixel != column:
            if column is not None:
                out.append((column, column_min, column_max))
            column, column_min, column_max = pixel, value, value
        else:
            column_min, column_max = min(column_min, value), max(column_max, value)
    if column is not None:
        out.append((column, column_min, column_max))
    return out


def test_min_max_columns_matches_reference():
    rng = random.Random(5)
    for _ in range(500):
        count = rng.randint(0, 400)
        start = rng.uniform(-5, 5)
        # Sorted times, some before `start`; a few non-finite values
        times = sorted(rng.uniform(-10, 10) for _ in range(count))
        values = []
        for _ in range(count):
            r = rng.random()
            values.append(math.nan if r < 0.05 else math.inf if r < 0.07 else rng.uniform(-1000, 1000))
        x_scale = rng.choice([0.5, 5.0, 50.0, 300.0])

        columns, mins, maxs = _min_max_columns(np.asarray(times), np.asarray(values), start, x_scale)
        expected = _reference(times, values, start, x_scale)
        assert [int(c) for c in columns] == [c for c, _, _ in expected]
        assert mins.tolist() == [lo for _, lo, _ in expected]
        assert maxs.tolist() == [hi for _, _, hi in expected]


def test_min_max_columns_of_dense_data_match_reference():
    # Many points per pixel column: the columns are found by a binary search instead of per point
    rng = np.random.default_rng(7)
    for _ in range(50):
        count = int(rng.integers(50, 5000))
        times = np.sort(rng.uniform(-0.5, 10, count))
        times[rng.integers(0, count, count // 10)] = times[0]  # Repeated timestamps
        times.sort()
        values = rng.uniform(-100, 100, count)
        if rng.random() < 0.3:
            values[rng.integers(0, count, 5)] = math.nan
        start = float(rng.uniform(-0.2, 0.2))
        x_scale = float(rng.choice([1.0, 7.3, 40.0]))

        columns, mins, maxs = _min_max_columns(times, values, start, x_scale)
        expected = _reference(times.tolist(), values.tolist(), start, x_scale)
        assert columns.tolist() == [c for c, _, _ in expected]
        assert mins.tolist() == [lo for _, lo, _ in expected]
        assert maxs.tolist() == [hi for _, _, hi in expected]


def test_polygon_is_filled_from_arrays(qapp):
    polygon = _polygon(np.array([1.0, 2.5, 4.0]), np.array([10.0, -3.0, 0.5]))
    assert [(point.x(), point.y()) for point in polygon] == [(1.0, 10.0), (2.5, -3.0), (4.0, 0.5)]
    assert len(_polygon(np.empty(0), np.empty(0))) == 0


def test_step_lines_hold_each_value_and_break_at_non_finite_values(qapp):
    plot = QRectF(0, 0, 100, 10)
    times = np.array([0.0, 2.0, 4.0, 6.0, 8.0])
    values = np.array([1.0, 2.0, math.nan, 3.0, 4.0])
    lines = SignalPlot._step_path(plot, times, values, 0.0, 10.0, 0.0, 10.0)
    points = [[(point.x(), point.y()) for point in line] for line in lines]
    # Up to the NaN: 1 until t=2, then 2 (not held over the gap); after it: 3 until t=8, then 4 to the right edge
    assert points == [
        [(0.0, 9.0), (20.0, 9.0), (20.0, 8.0)],
        [(60.0, 7.0), (80.0, 7.0), (80.0, 6.0), (100.0, 6.0)],
    ]


def test_min_max_columns_empty_and_all_nan():
    empty = np.empty(0)
    columns, mins, maxs = _min_max_columns(empty, empty, 0.0, 1.0)
    assert columns.size == 0 and mins.size == 0 and maxs.size == 0

    columns, mins, maxs = _min_max_columns(np.array([1.0, 2.0]), np.array([math.nan, math.inf]), 0.0, 1.0)
    assert columns.size == 0


def _series(points, unit=''):
    series = SignalSeries(100, unit)
    for time, value in points:
        series.append(time, value)
    return series


def test_hover_rows_hold_the_last_value_and_name_it():
    speed = _series([(1.0, 10.0), (2.0, 20.0)], 'km/h')
    gear = _series([(0.5, 1.0), (1.8, 2.0)])
    late = _series([(5.0, 3.0)])
    broken = _series([(1.0, math.nan)])
    labels = {'gear': {1.0: 'First', 2.0: 'Second'}}
    series = [('speed', speed), ('gear', gear), ('late', late), ('broken', broken)]

    rows = hover_rows(series, 1.9, lambda key: labels.get(key, {}))
    assert rows == [('speed', 10.0, '10 km/h'), ('gear', 2.0, 'Second (2)')]  # No value yet / NaN: left out
    assert hover_rows(series, 2.0, lambda key: {})[0] == ('speed', 20.0, '20 km/h')  # A point exactly at the time


class _Connection(QObject):
    signals_updated = pyqtSignal()


class _Tracker:
    def __init__(self, series):
        self.series = series


class _View(QObject):
    changed = pyqtSignal()

    def __init__(self, series):
        super().__init__()
        self.connection = _Connection()
        self.tracker = _Tracker(series)
        self.time_offset = 0.0

    def time_range(self):
        return 0.0, 10.0

    def color_index(self, key):
        return 0

    def cursor(self, index):
        return None


def test_hover_draws_the_readout(qapp):
    plot = SignalPlot()
    plot.setWidth(400)
    plot.setHeight(200)
    plot.view = _View({'speed': _series([(float(t), float(t)) for t in range(11)], 'km/h')})
    plot.keys = ['speed']
    plot.box_color = QColor('#102030')

    def render():
        image = QImage(400, 200, QImage.Format.Format_ARGB32)
        image.fill(QColor('black'))
        painter = QPainter(image)
        plot.paint(painter)
        painter.end()
        return image

    without = render()
    plot.hover_x = 200.0
    with_hover = render()
    assert with_hover != without
    # The readout box sits right of the hover line, at the top of the plot, in the box colour
    box_pixel = QColor(with_hover.pixel(215, 20))
    assert box_pixel.blue() > box_pixel.red()

    plot.hover_x = -1.0  # The mouse left: the plain chart again
    assert render() == without
