import time
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QObject, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.analysis.alerts import AlertMonitor
from can_explorer.core.analysis.bushealth import (
    BUS_OFF_LIMIT,
    ERROR_TYPE_NAMES,
    ERROR_TYPES,
    PASSIVE_LIMIT,
    WARNING_LIMIT,
    BusHealth,
    HealthEvent,
    HealthSample,
    buckets,
)
from can_explorer.core.analysis.cycle_check import expectations, node_presence
from can_explorer.core.bus.frame_batch import EXTENDED

WINDOWS = ((60, '1 min'), (600, '10 min'), (3600, '1 h'))
CHART_POINTS = 120
STATE_NAMES = {'active': 'Error active', 'warning': 'Error warning', 'passive': 'Error passive', 'bus-off': 'Bus off'}


class BusHealthController(QObject):
    """The Bus health page of a connection: error frames, error counters, states and the load over time."""

    changed = pyqtSignal()
    alerts_changed = pyqtSignal()
    alert = pyqtSignal(str)  # An alert fired (its text)

    def __init__(self, connection, parent: Optional[QObject] = None, app_state=None):
        super().__init__(parent)
        self._connection = connection
        self._app_state = app_state
        self._window = 60
        self._alerts = AlertMonitor.from_list(app_state.alert_rules if app_state is not None else [])
        self._last_alert = ''
        connection.bus_statistics_changed.connect(self.changed)
        if app_state is not None:
            app_state.preferences_changed.connect(self._reload_alert_rules)

    @property
    def health(self) -> BusHealth:
        return self._connection.health

    @pyqtProperty('QVariantList', constant=True)
    def windows(self) -> List[Dict[str, Any]]:
        return [{'value': seconds, 'name': name} for seconds, name in WINDOWS]

    @pyqtProperty(int, notify=changed)
    def window(self) -> int:
        return self._window

    @pyqtSlot(int)
    def set_window(self, seconds: int):
        self._window = max(10, seconds)
        self.changed.emit()

    @pyqtProperty(str, notify=changed)
    def window_text(self) -> str:
        return next((name for seconds, name in WINDOWS if seconds == self._window), f'{self._window} s')

    # Current values

    @pyqtProperty(str, notify=changed)
    def state(self) -> str:
        """'active', 'warning', 'passive', 'bus-off' or '' while unknown."""
        return self.health.state or ''

    @pyqtProperty(int, notify=changed)
    def error_frames(self) -> int:
        return self.health.error_frames

    @pyqtProperty(bool, notify=changed)
    def has_counters(self) -> bool:
        return self.health.tec is not None

    @pyqtProperty(str, notify=changed)
    def counters_text(self) -> str:
        health = self.health
        return f'TEC {health.tec} · REC {health.rec}' if health.tec is not None else ''

    @pyqtProperty(int, notify=changed)
    def bus_off_count(self) -> int:
        return self.health.transitions.get('bus-off', 0)

    @pyqtProperty(int, notify=changed)
    def passive_count(self) -> int:
        return self.health.transitions.get('passive', 0)

    # Over the window

    def _samples(self):
        return self.health.window(self._window)

    def _series(self, values) -> List[float]:
        return buckets(values, self.bucket)[-self.points :]

    @pyqtProperty(int, notify=changed)
    def bucket(self) -> int:
        """Seconds per chart point."""
        return max(1, self._window // CHART_POINTS)

    @pyqtProperty(int, notify=changed)
    def points(self) -> int:
        """Chart points of a full window."""
        return self._window // self.bucket

    @pyqtProperty('QVariantList', notify=changed)
    def load(self) -> List[float]:
        values = [sample.load * 100 for sample in self._samples() if sample.load is not None]
        return self._series(values)

    @pyqtProperty('QVariantList', notify=changed)
    def frame_rate(self) -> List[float]:
        return self._series([sample.rx_rate + sample.tx_rate for sample in self._samples()])

    @pyqtProperty('QVariantList', notify=changed)
    def errors(self) -> List[float]:
        return self._series([float(sample.errors) for sample in self._samples()])

    @pyqtProperty('QVariantList', notify=changed)
    def tec(self) -> List[float]:
        return self._series([sample.tec for sample in self._samples()])

    @pyqtProperty('QVariantList', notify=changed)
    def rec(self) -> List[float]:
        return self._series([sample.rec for sample in self._samples()])

    @pyqtProperty('QVariantList', notify=changed)
    def timeline(self) -> List[Dict[str, Any]]:
        return self.health.timeline(self._window)

    @pyqtProperty(float, notify=changed)
    def peak_errors(self) -> float:
        return max((sample.errors for sample in self._samples()), default=0)

    @pyqtProperty(float, notify=changed)
    def peak_load(self) -> float:
        return max((sample.load * 100 for sample in self._samples() if sample.load is not None), default=-1.0)

    @pyqtProperty('QVariantList', notify=changed)
    def events(self) -> List[Dict[str, str]]:
        """The latest error events, newest first."""
        return [
            {
                'time': (
                    time.strftime('%H:%M:%S', time.localtime(event.time)) if event.time > 1e9 else f'{event.time:.3f}'
                ),
                'timestamp': event.time,
                'text': event.text,
                'state': event.state or '',
                'previous_id': event.previous_id,
            }
            for event in reversed(list(self.health.events)[-100:])
        ]

    @pyqtSlot()
    def clear(self):
        self.health.reset()
        self._alerts.reset()
        self.changed.emit()

    # Error counter thresholds (ISO 11898-1): warning, error passive, bus off

    @pyqtProperty('QVariantList', constant=True)
    def thresholds(self) -> List[Dict[str, Any]]:
        return [
            {'value': WARNING_LIMIT, 'label': 'warning', 'state': 'warning'},
            {'value': PASSIVE_LIMIT, 'label': 'passive', 'state': 'passive'},
            {'value': BUS_OFF_LIMIT - 1, 'label': 'bus off', 'state': 'bus-off'},
        ]

    @pyqtProperty('QVariantList', notify=changed)
    def state_times(self) -> List[Dict[str, Any]]:
        """Seconds spent in each state over the window, with the share of the window, worst state last."""
        durations = self.health.state_durations(self._window)
        total = sum(durations.values())
        return [
            {
                'state': state,
                'name': STATE_NAMES.get(state, 'Unknown'),
                'seconds': seconds,
                'share': seconds / total if total else 0.0,
            }
            for state in ('active', 'warning', 'passive', 'bus-off', 'unknown')
            if (seconds := durations.get(state, 0.0)) > 0
        ]

    # Error breakdown and the identifiers before the errors

    @pyqtProperty('QVariantList', notify=changed)
    def error_types(self) -> List[Dict[str, Any]]:
        """Error frames by type (bit, stuff, form, CRC, ACK …), in the order of core/bushealth.ERROR_TYPES."""
        counts = self.health.error_types
        return [
            {'type': kind, 'name': ERROR_TYPE_NAMES[kind], 'count': counts[kind]}
            for kind in ERROR_TYPES
            if counts.get(kind)
        ]

    @pyqtProperty('QVariantMap', notify=changed)
    def error_directions(self) -> Dict[str, int]:
        """Protocol errors while this node transmitted ('tx') or received ('rx')."""
        return {'tx': self.health.error_directions.get('tx', 0), 'rx': self.health.error_directions.get('rx', 0)}

    @pyqtProperty('QVariantList', notify=changed)
    def error_locations(self) -> List[Dict[str, Any]]:
        """Protocol errors by where in the frame they happened, most first."""
        return [
            {'location': location, 'count': count}
            for location, count in sorted(self.health.error_locations.items(), key=lambda item: -item[1])
        ]

    @pyqtProperty('QVariantList', notify=changed)
    def preceding_ids(self) -> List[Dict[str, Any]]:
        """The identifiers most often on the bus just before an error, with their database name and share."""
        top = self.health.top_preceding_ids(5)
        total = sum(self.health.preceding_ids.values())
        database = self._connection.session.decoder.database
        known = database.identifiers() if hasattr(database, 'identifiers') else {}
        result = []
        for identifier, count in top:
            definition = known.get((int(identifier, 16), len(identifier) > 3))
            result.append(
                {
                    'id': identifier,
                    'name': getattr(definition, 'name', ''),
                    'senders': ', '.join(getattr(definition, 'senders', None) or []),
                    'count': count,
                    'share': count / total if total else 0.0,
                }
            )
        return result

    # Node presence: nodes of the database whose cyclic messages stopped

    @pyqtProperty('QVariantList', notify=changed)
    def nodes(self) -> List[Dict[str, Any]]:
        expected = expectations(self._connection.session.decoder.database)
        if not expected:
            return []
        statistics = self._connection.session.statistics
        ids, flags, _, _ = statistics.columns()
        last_times = statistics.last_times()
        latest: Dict[tuple, float] = {}
        for can_id, flag, last in zip(ids.tolist(), flags.tolist(), last_times.tolist(), strict=True):
            key = (can_id, bool(flag & EXTENDED))
            latest[key] = max(latest.get(key, last), last)
        return [
            {'name': node.name, 'state': node.state, 'messages': node.messages, 'missing': ', '.join(node.missing)}
            for node in node_presence(expected, latest, self._connection.session_now())
        ]

    # CAN FD

    @pyqtProperty(bool, constant=True)
    def fd(self) -> bool:
        return bool(getattr(self._connection, 'fd', False))

    @pyqtProperty(float, notify=changed)
    def brs_share(self) -> float:
        """Percent of the CAN FD frames sent with bit rate switch (-1 before the first FD frame)."""
        share = self._connection.session.bus_statistics.brs_share
        return -1.0 if share is None else share * 100

    @pyqtProperty(float, notify=changed)
    def data_load(self) -> float:
        """Percent of the time spent in data phases at the data bitrate (-1 when the data bitrate is unknown)."""
        load = self._connection.session.bus_statistics.last.data_load
        return -1.0 if load is None else load * 100

    # Alerts

    @pyqtProperty('QVariantList', notify=alerts_changed)
    def alert_rules(self) -> List[Dict[str, Any]]:
        return [{**rule.to_dict(), 'text': rule.describe()} for rule in self._alerts.rules]

    @pyqtSlot('QVariantList')
    def set_alert_rules(self, rules: List[Dict[str, Any]]):
        monitor = AlertMonitor.from_list([dict(rule) for rule in rules])
        if self._app_state is not None:
            self._app_state.set_alert_rules(monitor.to_list())  # Reloads through preferences_changed
        else:
            self._alerts = monitor
            self.alerts_changed.emit()

    def _reload_alert_rules(self) -> None:
        rules = self._app_state.alert_rules
        if rules != self._alerts.to_list():
            self._alerts = AlertMonitor.from_list(rules)
            self.alerts_changed.emit()

    @pyqtProperty(str, notify=alerts_changed)
    def last_alert(self) -> str:
        return self._last_alert

    def on_sample(self, sample: HealthSample) -> None:
        """Check the alert rules at a sample of the bus health; notify or start a recording."""
        for alert in self._alerts.check(sample.load, float(sample.errors), sample.state):
            text = alert.text
            if alert.rule.action == 'record':
                text += self._connection.start_alert_recording()
            self.health.events.append(HealthEvent(sample.time, f'Alert: {text}', None))
            self._last_alert = f'{time.strftime("%H:%M:%S", time.localtime(sample.time))} {text}'
            self.alert.emit(text)
            self.alerts_changed.emit()
