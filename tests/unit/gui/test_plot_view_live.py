"""The live window of the signal plots follows the frames' clock, so it scrolls between samples."""

from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QObject, pyqtSignal

from can_explorer.core.databases.signals import SignalSeries
from can_explorer.gui.plot_view import PlotView


class _Connection(QObject):
    signals_updated = pyqtSignal()
    tracked_signals_changed = pyqtSignal()
    clock_ticked = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.series = SignalSeries(100)
        self.session = SimpleNamespace(signals=SimpleNamespace(series={'speed': self.series}), start_time=0.0)
        self.now = None
        self.paused = False

    def session_now(self):
        return self.now


@pytest.fixture
def connection(qapp):
    return _Connection()


def test_live_window_ends_at_the_frames_clock(connection):
    view = PlotView(connection)
    view.set_window(5)
    connection.series.append(10.0, 1.0)
    connection.now = 10.0
    assert view.time_range() == (pytest.approx(5.0), pytest.approx(10.0))

    connection.now = 10.4  # No new sample, but time went on
    assert view.time_range() == (pytest.approx(5.4), pytest.approx(10.4))

    connection.now = None  # No frame clock (e.g. a replay page source): the newest sample
    assert view.time_range()[1] == pytest.approx(10.0)
    connection.now = 9.97  # A clock a little behind the newest sample: the axis follows the clock, not each sample
    assert view.time_range()[1] == pytest.approx(9.97)
    connection.now = 8.0  # Samples far ahead are on another clock (e.g. simulation variables): those are followed
    assert view.time_range()[1] == pytest.approx(10.0)


def test_no_plotted_sample_keeps_the_axis_at_zero(connection):
    connection.series.clear()
    connection.now = 42.0
    assert PlotView(connection).time_range()[1] == 0.0


def test_paused_view_stays_put(connection):
    view = PlotView(connection)
    connection.series.append(10.0, 1.0)
    connection.now = 10.2
    end = view.time_range()[1]
    connection.paused = True
    connection.now = 12.0
    connection.series.append(11.5, 2.0)
    assert view.time_range()[1] == pytest.approx(end)
    connection.paused = False
    assert view.time_range()[1] == pytest.approx(12.0)


def test_each_tick_moves_a_following_view_once(connection):
    view = PlotView(connection)
    changes = []
    view.changed.connect(lambda: changes.append(1))

    connection.clock_ticked.emit()  # A quiet bus: the axis still moves
    assert len(changes) == 1

    connection.signals_updated.emit()  # New samples in the same tick: one change, not two
    connection.clock_ticked.emit()
    assert len(changes) == 2

    view.pan(-1.0)  # Not following: the view stays where the user put it
    changes.clear()
    connection.clock_ticked.emit()
    assert changes == []
