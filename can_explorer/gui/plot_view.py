"""The time axis, cursors and chart layout shared by the signal plots of a connection; limits and alarms, value
tables, math channels, X–Y charts and the overlay of a recorded log."""

import asyncio
import csv
import math
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
from PyQt6.QtCore import QObject, QTimer, QUrl, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.trace.conditions import ConditionError
from can_explorer.core.analysis.math_channels import PREFIX as MATH_PREFIX
from can_explorer.core.analysis.math_channels import MathError
from can_explorer.core.analysis.signal_analysis import (
    LogOverlay,
    alignment_offset,
    latest_match,
    limit_violations,
    outside_now,
    read_overlay,
    signal_reader,
)

MIN_SPAN = 0.001  # Seconds; zooming in stops here
WINDOWS = (5, 10, 30, 60, 300)  # Seconds of the live window
FOLLOW_SAMPLES_AHEAD = 1.0  # s: the live axis follows plotted samples this far ahead of the frames' clock
READOUT_INTERVAL_MS = 250  # The cursor readout is recomputed at most this often while values arrive
TRIGGER_SEARCH_FRAMES = 200_000  # The live trigger of an overlay is searched in the newest frames of the trace


def _local_path(url: QUrl | str) -> Path:
    if isinstance(url, QUrl):
        return Path(url.toLocalFile() if url.isLocalFile() else url.toString())
    return Path(url)


def _number(value: Optional[float]) -> Any:
    """For QML: None and NaN become undefined-like empty strings."""
    return '' if value is None or (isinstance(value, float) and not math.isfinite(value)) else value


class PlotView(QObject):
    """Live (following the newest values over `window` seconds) or a fixed time range after zooming or panning.

    Times are absolute frame timestamps; `time_offset` (the start of the session) makes them readable.
    Charts are lists of signal keys: a newly tracked signal gets a chart of its own, signals can share a chart.
    """

    changed = pyqtSignal()  # Time range or cursors
    layout_changed = pyqtSignal()
    readout_changed = pyqtSignal()
    math_changed = pyqtSignal()
    overlay_changed = pyqtSignal()

    def __init__(self, connection, parent: Optional[QObject] = None):
        super().__init__(parent)
        self.connection = connection
        self._follow = True
        self._window = 10.0
        self._start = 0.0
        self._end = 0.0
        self._cursors: List[Optional[float]] = [None, None]
        self._charts: List[List[str]] = []
        self._separate_scales: Dict[int, bool] = {}
        self._xy: Dict[int, bool] = {}  # Charts showing their other signals against the first one
        self._limits: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
        self._labels: Dict[str, Dict[float, str]] = {}  # Value tables of database signals, cached
        self._overlay: Optional[LogOverlay] = None
        self._overlay_trigger = ''
        self._overlay_offset = 0.0
        self._overlay_series: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
        self._overlay_status = ''
        self._overlay_task: Optional[asyncio.Future] = None
        self._range_sources: List[Callable[[], Optional[Tuple[float, float]]]] = []  # E.g. the state tracker
        self._readout_timer = QTimer(self)
        self._readout_timer.setSingleShot(True)
        self._readout_timer.setInterval(READOUT_INTERVAL_MS)
        self._readout_timer.timeout.connect(self.readout_changed)
        self._live_end: Optional[float] = None  # End of the live window when last computed, kept while paused
        self._changed_this_tick = False
        connection.signals_updated.connect(self._signals_updated)
        if hasattr(connection, 'clock_ticked'):
            connection.clock_ticked.connect(self._clock_ticked)
        connection.tracked_signals_changed.connect(self._tracked_changed)
        # A connection's view; the FlexRay page's plot source has no database, cursor or math channels
        if hasattr(connection, 'database_changed'):
            connection.database_changed.connect(self._labels.clear)
        if hasattr(connection, 'cursor_changed'):
            connection.cursor_changed.connect(self._shared_cursor_changed)

    @property
    def tracker(self):
        return self.connection.session.signals

    @property
    def _database(self):
        decoder = getattr(self.connection.session, 'decoder', None)
        return decoder.database if decoder is not None else None

    # Time range

    def add_range_source(self, source: Callable[[], Optional[Tuple[float, float]]]) -> None:
        """Another view sharing this time axis (the state tracker): its data counts for following the newest values
        and for fitting everything."""
        self._range_sources.append(source)

    def _data_range(self) -> Optional[Tuple[float, float]]:
        firsts = [series.first[0] for series in self.tracker.series.values() if series.first]
        lasts = [series.last[0] for series in self.tracker.series.values() if series.last]
        for source in self._range_sources:
            extent = source()
            if extent is not None:
                firsts.append(extent[0])
                lasts.append(extent[1])
        return (min(firsts), max(lasts)) if firsts else None

    def time_range(self) -> Tuple[float, float]:
        """(start, end) of the displayed time, absolute."""
        if self._follow:
            end = self._following_end()
            return end - self._window, end
        return self._start, self._end

    def _following_end(self) -> float:
        """End of the live window: the frames' clock of the connection (the newest frame, moved on by the time since
        it arrived), so the axis scrolls smoothly instead of jumping with each sample of a plotted signal; at least
        the newest plotted sample. While the views are paused it stays where it was."""
        if getattr(self.connection, 'paused', False) and self._live_end is not None:
            return self._live_end
        data = self._data_range()
        end = data[1] if data else 0.0
        session_now = getattr(self.connection, 'session_now', None)
        now = session_now() if session_now is not None else None
        if now is not None and data is not None:
            # The smooth clock, not the newest sample: following samples by a few milliseconds more or less made
            # the axis judder. Samples far ahead are on another clock (e.g. simulation variables): follow those.
            end = now if end < now + FOLLOW_SAMPLES_AHEAD else end
        self._live_end = end
        return end

    @pyqtProperty(float, notify=changed)
    def time_offset(self) -> float:
        start = self.connection.session.start_time
        return start if start is not None else 0.0

    @pyqtProperty(bool, notify=changed)
    def follow(self) -> bool:
        return self._follow

    @pyqtProperty('QVariantList', constant=True)
    def windows(self) -> List[int]:
        return list(WINDOWS)

    @pyqtProperty(float, notify=changed)
    def window(self) -> float:
        return self._window

    @pyqtSlot(float)
    def set_window(self, seconds: float):
        self._window = max(MIN_SPAN, seconds)
        self.follow_live()

    @pyqtSlot()
    def follow_live(self):
        self._follow = True
        self._emit()

    def _set_range(self, start: float, end: float) -> None:
        if end - start < MIN_SPAN:
            middle = (start + end) / 2
            start, end = middle - MIN_SPAN / 2, middle + MIN_SPAN / 2
        self._start, self._end, self._follow = start, end, False
        self._emit()

    @pyqtSlot(float, float)
    def zoom(self, factor: float, center: float):
        """Scale the visible time span by `factor` (< 1 zooms in) around the absolute time `center`."""
        start, end = self.time_range()
        if not math.isfinite(center):
            center = (start + end) / 2
        self._set_range(center - (center - start) * factor, center + (end - center) * factor)

    @pyqtSlot(float)
    def pan(self, seconds: float):
        """Move the visible range by `seconds` (positive: later)."""
        start, end = self.time_range()
        self._set_range(start + seconds, end + seconds)

    @pyqtSlot(float)
    def show_time(self, time: float):
        """Bring a time into view (keeping the visible span) unless it is visible already."""
        start, end = self.time_range()
        if math.isfinite(time) and not start <= time <= end:
            half = (end - start) / 2
            self._set_range(time - half, time + half)

    @pyqtSlot()
    def fit_all(self):
        """Show everything the signals recorded."""
        data = self._data_range()
        if data is not None:
            start, end = data
            margin = max((end - start) * 0.02, MIN_SPAN)
            self._set_range(start - margin, end + margin)

    @pyqtProperty(str, notify=changed)
    def range_text(self) -> str:
        start, end = self.time_range()
        offset = self.time_offset
        return f'{start - offset:.3f} s – {end - offset:.3f} s ({end - start:.3g} s)'

    # Cursors

    @pyqtSlot(int, float)
    def set_cursor(self, index: int, time: float):
        """Set cursor C1 (index 0, also the cursor shared with the other views) or C2."""
        if index in (0, 1) and math.isfinite(time):
            self._cursors[index] = time
            self._emit()
            if index == 0 and hasattr(self.connection, 'set_cursor_time'):
                self.connection.set_cursor_time(time)

    @pyqtSlot()
    def clear_cursors(self):
        self._cursors = [None, None]
        self._emit()
        if hasattr(self.connection, 'clear_cursor'):
            self.connection.clear_cursor()

    def _shared_cursor_changed(self) -> None:
        """Another view moved the shared cursor (a trace row, an error event): C1 follows."""
        shared = self.connection.cursor_time
        value = shared if math.isfinite(shared) else None
        if value != self._cursors[0]:
            self._cursors[0] = value
            self._emit()

    def cursor(self, index: int) -> Optional[float]:
        return self._cursors[index]

    @pyqtProperty(bool, notify=changed)
    def has_cursors(self) -> bool:
        return any(cursor is not None for cursor in self._cursors)

    @pyqtProperty('QVariantMap', notify=changed)
    def cursor_times(self) -> Dict[str, Any]:
        offset = self.time_offset
        first, second = self._cursors
        return {
            'c1': '' if first is None else f'{first - offset:.6f}',
            'c2': '' if second is None else f'{second - offset:.6f}',
            'delta': '' if first is None or second is None else f'{abs(second - first) * 1000:.3f} ms',
        }

    @pyqtProperty('QVariantList', notify=readout_changed)
    def readout(self) -> List[Dict[str, Any]]:
        """Per plotted signal: value at each cursor, their difference, and statistics between the cursors (or of
        the visible range without two cursors)."""
        first, second = self._cursors
        if first is not None and second is not None:
            low, high = sorted((first, second))
        else:
            low, high = self.time_range()
        rows = []
        for key, series in self.tracker.series.items():
            value1 = series.value_at(first) if first is not None else None
            value2 = series.value_at(second) if second is not None else None
            stats = series.statistics(low, high)
            limit_low, limit_high = self.limits_of(key)
            violations = 0
            if limit_low is not None or limit_high is not None:
                times, values = series.window(low, high)
                violations = len(limit_violations(times, values, limit_low, limit_high, high))
            current = value1 if value1 is not None else (series.last[1] if series.last else None)
            rows.append(
                {
                    'alarm': outside_now(current, limit_low, limit_high),
                    'violations': violations,
                    'key': key,
                    'unit': series.unit,
                    'color': self.color_index(key),
                    'c1': _number(value1),
                    'c2': _number(value2),
                    'delta': _number(value2 - value1) if value1 is not None and value2 is not None else '',
                    'minimum': _number(stats[0]) if stats else '',
                    'maximum': _number(stats[1]) if stats else '',
                    'mean': _number(stats[2]) if stats else '',
                    'count': stats[3] if stats else 0,
                }
            )
        return rows

    # Charts

    @pyqtProperty('QVariantList', notify=layout_changed)
    def charts(self) -> List[List[str]]:
        return [list(chart) for chart in self._charts]

    @pyqtSlot(int, result=bool)
    def xy(self, chart: int) -> bool:
        """Whether a chart shows its other signals against its first one (X–Y), instead of over time."""
        return self._xy.get(chart, False)

    @pyqtSlot(int, bool)
    def set_xy(self, chart: int, xy: bool):
        self._xy[chart] = bool(xy)
        self.layout_changed.emit()

    # Limits and alarms

    def database_range(self, key: str) -> Tuple[Optional[float], Optional[float]]:
        """The minimum and maximum of a database signal (None where not given)."""
        message, _, signal = key.partition('.')
        database = self._database
        if not signal or not hasattr(database, 'signal_definition'):
            return None, None
        definition = database.signal_definition(message, signal)
        if definition is None:
            return None, None
        return definition.minimum, definition.maximum

    def limits_of(self, key: str) -> Tuple[Optional[float], Optional[float]]:
        """(low, high) limit lines of a signal, each None when not set."""
        return self._limits.get(key, (None, None))

    @pyqtSlot(str, result='QVariantMap')
    def limits(self, key: str) -> Dict[str, Any]:
        low, high = self.limits_of(key)
        database_low, database_high = self.database_range(key)
        return {
            'low': _number(low),
            'high': _number(high),
            'database_low': _number(database_low),
            'database_high': _number(database_high),
        }

    @pyqtSlot(str, str, str, result=str)
    def set_limits(self, key: str, low: str, high: str) -> str:
        """Limit lines of a signal from texts ('' for none); out-of-range spans are shaded and the readout shows an
        alarm. Returns an error or ''."""
        try:
            values = [float(text) if text.strip() else None for text in (low, high)]
        except ValueError:
            return 'Enter numbers for the limits'
        if values[0] is not None and values[1] is not None and values[0] > values[1]:
            return 'The low limit is above the high limit'
        if values == [None, None]:
            self._limits.pop(key, None)
        else:
            self._limits[key] = (values[0], values[1])
        self._emit()
        return ''

    def limits_to_list(self) -> List[Dict[str, Any]]:
        """The limit lines in their saved form (a workspace): key, low and high (None when not set)."""
        return [{'key': key, 'low': low, 'high': high} for key, (low, high) in self._limits.items()]

    def restore_limits(self, entries: Any) -> List[str]:
        """Limit lines from their saved form, replacing the current ones. Returns problems with entries."""
        self._limits = {}
        problems = []
        for entry in entries if isinstance(entries, list) else []:
            try:
                low, high = (None if entry.get(end) is None else float(entry[end]) for end in ('low', 'high'))
                key = str(entry['key'])
            except (KeyError, TypeError, ValueError, AttributeError):
                problems.append(f'limits {entry!r}: not a limit')
                continue
            if low is not None and high is not None and low > high:
                problems.append(f'limits of {key}: the low limit is above the high limit')
            elif low is not None or high is not None:
                self._limits[key] = (low, high)
        self._emit()
        return problems

    # Value tables: signals whose values have names are drawn as steps with the names

    def labels(self, key: str) -> Dict[float, str]:
        if key not in self._labels:
            message, _, signal = key.partition('.')
            database = self._database
            definition = (
                database.signal_definition(message, signal)
                if signal and hasattr(database, 'signal_definition')
                else None
            )
            choices = getattr(definition, 'choices', None) or {}
            self._labels[key] = {float(value): str(name) for value, name in choices.items()}
        return self._labels[key]

    # Math channels

    @pyqtProperty('QVariantList', notify=math_changed)
    def math_channels(self) -> List[Dict[str, str]]:
        channels = getattr(self.connection, 'math', None)
        if channels is None:
            return []
        return [{**entry, 'key': MATH_PREFIX + entry['name']} for entry in channels.to_list()]

    @pyqtSlot(str, str, str, result=str)
    def add_math_channel(self, name: str, expression: str, unit: str) -> str:
        """Add (or replace) a math channel and plot it; the database signals it uses are plotted as well. Returns an
        error or ''."""
        math_channels = getattr(self.connection, 'math', None)
        if math_channels is None:
            return 'Math channels need a connection'
        try:
            channel = math_channels.add(name, expression, unit)
        except MathError as e:
            return str(e)
        tracker = self.tracker
        known = {info['key']: info for info in self.connection.database_signals}
        for key in channel.inputs:
            if key in tracker.series or key.startswith(MATH_PREFIX):
                continue
            if key in known:
                self.connection.track_signal(known[key]['message'], known[key]['signal'], known[key]['unit'])
            else:
                math_channels.remove(channel.name)
                return f'{key} is not a plotted or database signal'
        tracker.untrack_key(channel.key)  # A replaced channel starts over
        channel.reset()
        math_channels.update(tracker)
        self.connection.tracked_signals_changed.emit()
        self.connection.signals_updated.emit()
        self.math_changed.emit()
        return ''

    @pyqtSlot(str)
    def remove_math_channel(self, name: str):
        channels = getattr(self.connection, 'math', None)
        channel = channels.remove(name) if channels is not None else None
        if channel is not None:
            self.tracker.untrack_key(channel.key)
            self.connection.tracked_signals_changed.emit()
            self.math_changed.emit()

    # Overlay of a recorded log, aligned on a trigger

    @pyqtProperty(str, notify=overlay_changed)
    def overlay_status(self) -> str:
        return self._overlay_status

    @pyqtProperty(bool, notify=overlay_changed)
    def has_overlay(self) -> bool:
        return self._overlay is not None

    @pyqtProperty(bool, notify=overlay_changed)
    def overlay_loading(self) -> bool:
        return self._overlay_task is not None and not self._overlay_task.done()

    def overlay(self, key: str) -> Optional[Tuple[np.ndarray, np.ndarray]]:
        """The overlay's points of a signal on the live time axis, or None."""
        return self._overlay_series.get(key)

    def _set_overlay_status(self, text: str) -> None:
        self._overlay_status = text
        self.overlay_changed.emit()

    @pyqtSlot(QUrl, str)
    def load_overlay(self, url: QUrl, trigger: str):
        """Read the plotted signals from a log file (in the background) and overlay them, aligned so the log's first
        frame matching `trigger` lies on the newest such frame of the live trace ('' or no match: start on start)."""
        path = _local_path(url)
        tracker = self.tracker
        database = self._database
        readers = {}
        for key in tracker.series:
            reader = signal_reader(key, database, tracker.fields, tracker.multiplexers)
            if reader is not None:
                readers[key] = reader
        if not readers:
            self._set_overlay_status('Plot database signals or bit fields first: the overlay shows those')
            return
        if self._overlay_task is not None:
            self._overlay_task.cancel()
        self._overlay_trigger = trigger.strip()
        self._set_overlay_status(f'Reading {path.name}…')
        self._overlay_task = asyncio.ensure_future(
            asyncio.to_thread(read_overlay, path, readers, self._overlay_trigger, database)
        )
        self._overlay_task.add_done_callback(lambda task: self._overlay_read(task, path))
        self.overlay_changed.emit()

    def _overlay_read(self, task: asyncio.Future, path: Path) -> None:
        if task.cancelled():
            return
        try:
            overlay = task.result()
        except (OSError, ValueError, ConditionError, Exception) as e:  # noqa: BLE001 - any reader error
            self._overlay = None
            self._overlay_series = {}
            self._set_overlay_status(f'Could not read {path.name}: {e}')
            self.changed.emit()
            return
        self._overlay = overlay
        self.realign_overlay()

    def _live_trigger(self) -> Optional[float]:
        store = getattr(self.connection.session, 'trace', None)
        if not self._overlay_trigger or store is None:
            return None
        start = max(store.first, store.total - TRIGGER_SEARCH_FRAMES)
        frames = (frame.message for frame in store.iter_from(start))
        try:
            return latest_match(frames, self._overlay_trigger, self._database)
        except ConditionError:
            return None

    @pyqtSlot()
    def realign_overlay(self):
        """Align the overlay again, e.g. after the trigger happened on the live bus."""
        overlay = self._overlay
        if overlay is None:
            return
        live = self._live_trigger()
        self._overlay_offset = alignment_offset(overlay, live, self.connection.session.start_time)
        self._overlay_series = overlay.shifted(self._overlay_offset)
        points = sum(len(times) for times, _ in overlay.series.values())
        if overlay.trigger is not None and live is not None:
            how = f'aligned on {self._overlay_trigger}'
        elif self._overlay_trigger and overlay.trigger is None:
            how = f'trigger {self._overlay_trigger} not found in the log: aligned on the start'
        elif self._overlay_trigger:
            how = f'trigger {self._overlay_trigger} not seen live yet: aligned on the start'
        else:
            how = 'aligned on the start'
        self._set_overlay_status(f'{overlay.path.name}: {overlay.frames:,} frames, {points:,} values, {how}')
        self.changed.emit()

    @pyqtSlot()
    def clear_overlay(self):
        if self._overlay_task is not None:
            self._overlay_task.cancel()
            self._overlay_task = None
        self._overlay = None
        self._overlay_series = {}
        self._set_overlay_status('')
        self.changed.emit()

    @pyqtSlot(str, result=int)
    def color_index(self, key: str) -> int:
        """A stable colour per signal: its position in the tracked signals."""
        tracked = self.tracker.tracked
        return tracked.index(key) if key in tracked else 0

    @pyqtSlot(int, result=bool)
    def separate_scales(self, chart: int) -> bool:
        """Whether each signal of a chart has its own value scale (default: when their units differ)."""
        if chart in self._separate_scales:
            return self._separate_scales[chart]
        if not 0 <= chart < len(self._charts):
            return False
        units = {self.tracker.series[key].unit for key in self._charts[chart] if key in self.tracker.series}
        return len(units) > 1

    @pyqtSlot(int, bool)
    def set_separate_scales(self, chart: int, separate: bool):
        self._separate_scales[chart] = separate
        self.layout_changed.emit()

    @pyqtSlot(str, int)
    def move_to_chart(self, key: str, chart: int):
        """Show a signal in another chart (-1: a new chart of its own)."""
        if key not in self.tracker.series:
            return
        charts: List[Tuple[Optional[int], List[str]]] = [
            (index, [other for other in existing if other != key]) for index, existing in enumerate(self._charts)
        ]
        if 0 <= chart < len(charts):
            charts[chart][1].append(key)  # The chart keeps its scales: separate scales give the signal an axis
        else:
            charts.append((None, [key]))
        self._set_charts(charts)
        self.layout_changed.emit()

    def _set_charts(self, charts: List[Tuple[Optional[int], List[str]]]) -> None:
        """New charts as (index of the chart they were, None for a new one; keys); empty ones are dropped. The
        separate scales and X–Y settings stay with their charts."""
        kept = [(old, keys) for old, keys in charts if keys]
        self._separate_scales = {
            new: self._separate_scales[old] for new, (old, _) in enumerate(kept) if old in self._separate_scales
        }
        self._xy = {new: self._xy[old] for new, (old, _) in enumerate(kept) if old in self._xy}
        self._charts = [keys for _, keys in kept]

    def _tracked_changed(self) -> None:
        tracked = self.tracker.tracked
        charts: List[Tuple[Optional[int], List[str]]] = [
            (index, [key for key in chart if key in tracked]) for index, chart in enumerate(self._charts)
        ]
        shown = {key for _, chart in charts for key in chart}
        charts += [(None, [key]) for key in tracked if key not in shown]
        self._set_charts(charts)
        self.layout_changed.emit()
        self.readout_changed.emit()

    def layout_to_list(self) -> List[Dict[str, Any]]:
        """The charts in their saved form (a workspace): keys, separate scales (None: by the units) and X–Y."""
        return [
            {'keys': list(keys), 'separate_scales': self._separate_scales.get(index), 'xy': self._xy.get(index, False)}
            for index, keys in enumerate(self._charts)
        ]

    def restore_layout(self, entries: Any) -> None:
        """Charts from their saved form, after the signals are tracked: keys no longer tracked are left out, tracked
        signals missing from it get charts of their own."""
        tracked = set(self.tracker.tracked)
        charts, separate, xy, shown = [], {}, {}, set()
        for entry in entries if isinstance(entries, list) else []:
            keys = entry.get('keys') if isinstance(entry, dict) else None
            keys = (
                [key for key in keys if isinstance(key, str) and key in tracked and key not in shown]
                if isinstance(keys, list)
                else []
            )
            if not keys:
                continue
            shown.update(keys)
            if isinstance(entry.get('separate_scales'), bool):
                separate[len(charts)] = entry['separate_scales']
            if entry.get('xy'):
                xy[len(charts)] = True
            charts.append(keys)
        charts += [[key] for key in self.tracker.tracked if key not in shown]
        self._charts, self._separate_scales, self._xy = charts, separate, xy
        self.layout_changed.emit()

    # Export

    @pyqtSlot(QUrl, bool, result=str)
    def export_csv(self, url: QUrl, visible_only: bool) -> str:
        """Write the plotted signals to a CSV file: one row per time any of them changed, with the values held
        between their frames. Returns a message."""
        path = _local_path(url)
        if not self.tracker.series:
            return 'No signals are plotted'
        start, end = self.time_range() if visible_only else (-math.inf, math.inf)
        keys = list(self.tracker.series)
        points = []
        for column, key in enumerate(keys):
            series = self.tracker.series[key]
            points += [
                (time, column, value)
                for time, value in zip(series.times, series.values, strict=True)
                if start <= time <= end
            ]
        points.sort(key=lambda point: (point[0], point[1]))
        offset = self.time_offset
        try:
            with path.open('w', newline='', encoding='utf-8') as file:
                writer = csv.writer(file)
                units = [self.tracker.series[key].unit for key in keys]
                writer.writerow(
                    ['time_s'] + [f'{key} [{unit}]' if unit else key for key, unit in zip(keys, units, strict=True)]
                )
                current: List[Any] = [''] * len(keys)
                rows = 0
                index = 0
                while index < len(points):
                    time = points[index][0]
                    while index < len(points) and points[index][0] == time:
                        _, column, value = points[index]
                        current[column] = f'{value:.10g}'
                        index += 1
                    writer.writerow([f'{time - offset:.6f}', *current])
                    rows += 1
        except OSError as e:
            return f'Could not write {path.name}: {e}'
        return f'Exported {rows:,} rows of {len(keys)} signals to {path.name}'

    # Notifications

    def _emit(self) -> None:
        self.changed.emit()
        self.readout_changed.emit()

    def _clock_ticked(self) -> None:
        """A refresh of the live views: following the newest values, the time axis moves on even without new
        samples (once per tick, also when new samples moved it already)."""
        if self._follow and not self._changed_this_tick:
            self.changed.emit()
        self._changed_this_tick = False

    def _signals_updated(self) -> None:
        if self._follow:
            self._changed_this_tick = True
            self.changed.emit()
        if not self._readout_timer.isActive():
            self._readout_timer.start()
