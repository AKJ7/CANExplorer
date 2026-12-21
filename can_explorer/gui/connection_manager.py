import asyncio
import datetime
import json
import logging
import math
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional

import can
from PyQt6.QtCore import QObject, QStandardPaths, QTimer, QUrl, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QGuiApplication

from can_explorer.core.bus.frame_batch import EXTENDED, FD, REMOTE
from can_explorer.core.trace.trace_columns import UNLIMITED, split_budget
from can_explorer.core.analysis.bushealth import BusHealth
from can_explorer.core.trace.color_rules import ColorRules
from can_explorer.core.trace.live_clock import LiveClock
from can_explorer.core.analysis.cycle_check import expectations
from can_explorer.core.analysis.math_channels import PREFIX as MATH_PREFIX
from can_explorer.core.analysis.math_channels import MathChannels
from can_explorer.core.trace.trace_view import signal_names, signal_values
from can_explorer.core.interfaces.channel_detection import (
    DETECTION_TIMEOUT,
    ERROR,
    FOUND,
    TIMEOUT,
    BackendProbe,
    configs_of,
    detect_channels,
)
from can_explorer.core.app import plugins
from can_explorer.core.app.registry import LiveMapping
from can_explorer.core.databases.database_io import WRITE_SUFFIXES, convert_database, plugin_format_names
from can_explorer.core.databases.decoding import DATABASE_SUFFIXES, FrameDecoder, open_signal_database
from can_explorer.core.security.secoc_check import SecOcError
from can_explorer.core.security.security_events import SecurityMonitor
from can_explorer.core.diagnostics.diagnostic_description import DESCRIPTION_SUFFIXES
from can_explorer.core.trace.filters import MessageFilter
from can_explorer.core.bus.frames import format_key, pad_fd_payload, parse_can_id, parse_hex_bytes
from can_explorer.core.lin.ldf import LdfDecoder
from can_explorer.core.lin.lin import DEFAULT_BAUDRATE, LIN_BAUDRATES, MAX_FRAME_ID
from can_explorer.core.lin.lin_schedule import LinScheduler
from can_explorer.core.protocols import DECODERS, PROTOCOL_DECODERS, create_protocol_decoder
from can_explorer.core.logs.recording import RecordingBlock, RecordingBlockError, Trigger, TriggeredRecorder
from can_explorer.core.reverse.fields import BitField
from can_explorer.core.bus.session import BusSession, SessionError, SessionState
from can_explorer.core.logs.log_formats import file_filters
from can_explorer.core.bus.sources import (
    GMLAN_SINGLE_WIRE_BITRATE,
    GMLAN_SINGLE_WIRE_HIGH_SPEED,
    BusConfig,
    FileSource,
    LiveSource,
    MessageSource,
)
from can_explorer.gui.app_state import AppState
from can_explorer.gui.compare import CompareController
from can_explorer.gui.updates import UpdateController
from can_explorer.gui.multibus import MultiBusController
from can_explorer.gui.database_editor import DatabaseEditorController
from can_explorer.gui.doip import DoipController
from can_explorer.gui.ethernet import EthernetController
from can_explorer.gui.someip import SomeIpController
from can_explorer.gui.gateway import GatewayController
from can_explorer.gui.panel_builder import PanelBuilderController
from can_explorer.gui.restbus import RestbusController
from can_explorer.gui.bench import BenchController
from can_explorer.gui.ethercat import EtherCatController
from can_explorer.gui.flexray import FlexRayController
from can_explorer.gui.hil_io import HilIoController
from can_explorer.gui.physical_io import PhysicalIoController
from can_explorer.gui.canopen import CanOpenController
from can_explorer.gui.bushealth import BusHealthController
from can_explorer.gui.dashboard import DashboardController
from can_explorer.gui.diagnostics import DiagnosticsController
from can_explorer.gui.flashing import FlashController
from can_explorer.gui.obd import ObdController
from can_explorer.gui.isobus import IsobusController
from can_explorer.gui.j1939 import J1939Controller
from can_explorer.gui.playback import BusReplay, ReplayPlayback
from can_explorer.gui.mcp_server import McpServerController
from can_explorer.gui.mqtt import MqttController
from can_explorer.gui.security import SecurityController
from can_explorer.gui.interactive_generator import GeneratorController
from can_explorer.gui.measurement_setup import MeasurementSetupController
from can_explorer.gui.state_tracker import StateTrackerController
from can_explorer.gui.simulation import SimulationController
from can_explorer.gui.plot_view import PlotView
from can_explorer.gui.reverse import ReverseController
from can_explorer.gui.uds_scan import UdsScanController
from can_explorer.gui.gmlan import GmlanController
from can_explorer.gui.j1850 import J1850Controller
from can_explorer.gui.tp20 import Tp20Controller
from can_explorer.gui.xcp import XcpController
from can_explorer.gui.testing import TestController
from can_explorer.gui.trace_tools import TraceTools
from can_explorer.gui.workspace import SUFFIX as WORKSPACE_SUFFIX
from can_explorer.gui.workspace import WorkspaceError, open_workspace, save_workspace
from can_explorer.gui.media import MediaController
from can_explorer.gui.models import OverviewModel, RowsModel, SecurityEventRows, TraceModel
from can_explorer.sys.log_handler import get_logger
from can_explorer.sys.system_report import application_header, system_report
from can_explorer.util import canutils

logger = get_logger(__name__)

# Seconds each interface may take to list its channels; driver libraries such as ETAS BOA can take several

STATISTICS_INTERVAL_MS = 1_000
OVERVIEW_REFRESH_S = 0.1  # The overview's rows change at most this often (see OverviewModel.refresh)
HISTORY_SECONDS = 60
TOP_IDENTIFIERS = 8
BUILTIN_DATABASE_FORMAT_NAMES = {
    '.dbc': 'Vector DBC',
    '.dbf': 'BUSMASTER DBF',
    '.arxml': 'AUTOSAR ARXML',
    '.kcd': 'Kayak KCD',
    '.sym': 'PCAN Symbol',
    '.ldf': 'LIN description LDF',
    '.cdd': 'CANdelaStudio CDD',
    '.odx': 'ODX diagnostic description',
    '.odx-d': 'ODX diagnostic description',
    '.pdx': 'Packaged ODX',
}
# Built-in names, then the plugin database formats (core/databases/database_io.py)
DATABASE_FORMAT_NAMES = LiveMapping(lambda: {**BUILTIN_DATABASE_FORMAT_NAMES, **plugin_format_names()})
FD_DATA_BITRATES = (1_000_000, 2_000_000, 4_000_000, 5_000_000, 8_000_000)


def _local_path(url: QUrl | str) -> Path:
    if isinstance(url, QUrl):
        return Path(url.toLocalFile() if url.isLocalFile() else url.toString())
    return Path(url)


class CanConnection(QObject):
    """Qt adapter around a BusSession: exposes its state and models to QML."""

    state_changed = pyqtSignal()
    statistics_changed = pyqtSignal()
    bus_statistics_changed = pyqtSignal()
    recording_changed = pyqtSignal()
    database_changed = pyqtSignal()
    secoc_changed = pyqtSignal()  # The secured PDUs, or the keys to check them
    filter_changed = pyqtSignal()
    paused_changed = pyqtSignal()
    periodic_changed = pyqtSignal()
    tracked_signals_changed = pyqtSignal()
    signals_updated = pyqtSignal()
    clock_ticked = pyqtSignal()  # Each refresh of an open bus while the views are not paused: live views move on
    schedule_changed = pyqtSignal()
    error_occurred = pyqtSignal(str)
    recording_event = pyqtSignal(str)  # Trigger events of a triggered recording
    cursor_changed = pyqtSignal()  # The time cursor shared by the views
    alert_raised = pyqtSignal(str)  # A bus health alert fired

    def __init__(
        self,
        name: str,
        session: BusSession,
        protocol: str,
        max_rows: int,
        refresh_interval_ms: int,
        parent: Optional[QObject] = None,
        app_state: Optional[AppState] = None,
    ):
        super().__init__(parent)
        self._name = name
        self._protocol = protocol
        self.session = session
        self._newest_time: Optional[float] = None  # The newest frame's timestamp, as of the last refresh
        self._live_clock = LiveClock()  # The frames' clock, moving on smoothly while a live bus is open
        self._cursor_time = math.nan
        self.math = MathChannels()  # Derived signals of the Signals view
        describe = session.decoder.full_description

        def database():
            return session.decoder.database

        def names(frame):
            return signal_names(session.decoder.database, frame.message)

        def values(frame):
            return signal_values(session.decoder.database, frame.message)

        self._trace = TraceModel(
            session.trace,
            lambda: self.session.start_time,
            describe,
            parent=self,
            signal_names=names,
            signal_values=values,
            database=database,
        )
        self._overview = OverviewModel(
            session.statistics,
            describe,
            parent=self,
            clock=self.session_now,
            bitrates=lambda: getattr(session.source, 'bitrates', None),
            signal_names=names,
            signal_values=values,
            min_refresh_interval=OVERVIEW_REFRESH_S,
        )
        self._plot_view = PlotView(self, parent=self)
        # The Signals page's list: filtered in Python, as a QML filter over database_signals took O(n²) per key
        self._signal_rows: List[Dict[str, Any]] = []
        self._signal_search = ''
        self._signal_list = RowsModel(('key', 'tracked'), key=lambda row: row['key'], parent=self)
        self._signal_keys = RowsModel(('key',), parent=self)  # Choices of the dashboard's pin dialog
        # The dashboard's top identifiers, keyed by rank: rows update in place once a second. As a list property
        # the ListView re-created every row each second, a ~40 ms stall of the window at any frame rate.
        self._top_rows = RowsModel(key=lambda row: row['rank'], parent=self)
        self.bus_statistics_changed.connect(self._update_top_rows)
        self.database_changed.connect(self._database_signals_changed)
        self.tracked_signals_changed.connect(self._update_signal_list)
        self._database_signals_changed()
        self._trace_tools = TraceTools(self._trace, lambda: session.decoder.database, describe, parent=self)
        self._filter = MessageFilter()
        self._filter_error = ''
        self._paused = False
        self._secure_transmit = True
        self._frame_count = 0
        self._recording_status = ''
        self._blocks: List[RecordingBlock] = []  # Recording blocks (measurement setup), saved in workspaces
        self._block_runs: Dict[int, int] = {}  # Index of a block -> its session recording, while it records
        self.origin: Dict[str, Any] = {}  # How the connection was created, for workspaces
        self._scheduler: Optional[LinScheduler] = None
        self._history: deque = deque(maxlen=HISTORY_SECONDS)
        self.health = BusHealth()  # Error frames, states and load over the last hour
        session.add_batch_listener(self.health.on_batch)  # Error frames and the identifier before each
        self.security_monitor = SecurityMonitor(session.decoder)  # SecOC/E2E failures, unknown ids, refusals …
        session.add_batch_listener(self.security_monitor.on_batch)
        self._security_rows = SecurityEventRows(self.security_monitor, parent=self)
        self.statistics_changed.connect(self._security_rows.refresh)
        self._diagnostics = DiagnosticsController(self, parent=self)
        self._obd = ObdController(self, parent=self)
        self._j1939 = J1939Controller(self, parent=self)
        self._canopen = CanOpenController(self, parent=self)
        self._isobus = IsobusController(self, parent=self)
        self._flashing = FlashController(self._diagnostics, parent=self)
        self._uds_scan = UdsScanController(self, parent=self)
        self._xcp = XcpController(self, parent=self)
        self._gmlan = GmlanController(self, parent=self)
        self._tp20 = Tp20Controller(self, parent=self)
        self._j1850 = J1850Controller(self, parent=self)
        self._bus_health = BusHealthController(self, parent=self, app_state=app_state)
        self._bus_health.alert.connect(self.alert_raised)
        self._dashboard = DashboardController(self, parent=self)
        self._reverse = ReverseController(self, parent=self)
        self._simulation = SimulationController(self, parent=self)
        self._restbus = RestbusController(self, parent=self)
        self._bench = BenchController(self, parent=self)  # Generators, fault injection, NM
        self._generator = GeneratorController(self, parent=self)  # The signal mode of the transmit panel
        self._state_tracker = StateTrackerController(self, parent=self)  # After the simulation: shows its variables
        self._panel_builder = PanelBuilderController(self, parent=self)
        self._mqtt = MqttController(self, parent=self)
        self._mcp_server = McpServerController(self, parent=self)
        self._tests = TestController(self, parent=self)
        self._replay = ReplayPlayback(self, parent=self)
        self._bus_replay = BusReplay(self, parent=self)
        self._media = MediaController(self, parent=self)
        self._replay.changed.connect(self._media.refresh)  # Seeking and pausing, also after the replay finished
        self._timer = QTimer(self)
        self._timer.setInterval(refresh_interval_ms)
        self._timer.timeout.connect(self._refresh)
        self._statistics_timer = QTimer(self)
        self._statistics_timer.setInterval(STATISTICS_INTERVAL_MS)
        self._statistics_timer.timeout.connect(self._sample_bus_statistics)
        session.add_state_listener(self._on_session_state)
        session.add_periodic_listener(lambda _: self.periodic_changed.emit())
        session.add_error_listener(self._on_session_error)

    # Properties

    @pyqtProperty(str, constant=True)
    def name(self) -> str:
        return self._name

    @pyqtProperty(str, constant=True)
    def description(self) -> str:
        return self.session.source.description

    @pyqtProperty(str, constant=True)
    def protocol(self) -> str:
        return self._protocol

    @pyqtProperty(bool, constant=True)
    def can_transmit(self) -> bool:
        return self.session.source.can_send

    @pyqtProperty(bool, constant=True)
    def is_replay(self) -> bool:
        return isinstance(self.session.source, FileSource)

    @pyqtProperty(bool, constant=True)
    def fd(self) -> bool:
        source = self.session.source
        return isinstance(source, LiveSource) and source.config.fd

    @pyqtProperty(bool, constant=True)
    def is_lin(self) -> bool:
        source = self.session.source
        return isinstance(source, LiveSource) and source.config.is_lin

    @pyqtProperty(bool, constant=True)
    def is_j1850(self) -> bool:
        """A GM Class 2 / SAE J1850 VPW connection (the elm327_vpw interface)."""
        source = self.session.source
        return isinstance(source, LiveSource) and source.config.interface == 'elm327_vpw'

    @pyqtProperty(str, notify=state_changed)
    def state(self) -> str:
        return self.session.state.value

    @pyqtProperty(bool, notify=state_changed)
    def connected(self) -> bool:
        return self.session.is_open

    @pyqtProperty(QObject, constant=True)
    def trace(self) -> TraceModel:
        return self._trace

    @pyqtProperty(QObject, constant=True)
    def overview(self) -> OverviewModel:
        return self._overview

    @pyqtProperty(int, notify=statistics_changed)
    def frame_count(self) -> int:
        return self._frame_count

    @pyqtProperty(bool, notify=recording_changed)
    def recording(self) -> bool:
        return self.session.recording

    @pyqtProperty(str, notify=recording_changed)
    def recording_file(self) -> str:
        return str(self.session.recording_path or '')

    @pyqtProperty(str, notify=recording_changed)
    def recording_status(self) -> str:
        """E.g. 'recording to trace_002.blf (2 files)' or 'armed: EngineData.EngineSpeed > 6000'."""
        recorder = self.session.recorder
        return recorder.describe() if recorder is not None else ''

    @pyqtProperty(bool, notify=recording_changed)
    def recording_triggered(self) -> bool:
        return isinstance(self.session.recorder, TriggeredRecorder)

    @pyqtProperty(str, notify=database_changed)
    def database_file(self) -> str:
        database = self.session.decoder.database
        return str(database.path) if database is not None else ''

    @pyqtProperty(str, notify=filter_changed)
    def filter_text(self) -> str:
        return self._filter.text

    @pyqtProperty(str, notify=filter_changed)
    def filter_error(self) -> str:
        return self._filter_error

    @pyqtProperty(bool, notify=paused_changed)
    def paused(self) -> bool:
        return self._paused

    @pyqtProperty(int, notify=periodic_changed)
    def periodic_count(self) -> int:
        return len(self.session.periodic)

    # Bus statistics

    @pyqtProperty(float, notify=bus_statistics_changed)
    def rx_rate(self) -> float:
        return self.session.bus_statistics.last.rx_rate

    @pyqtProperty(float, notify=bus_statistics_changed)
    def tx_rate(self) -> float:
        return self.session.bus_statistics.last.tx_rate

    @pyqtProperty(float, notify=bus_statistics_changed)
    def bus_load(self) -> float:
        """Estimated bus load in percent, or -1 when the bitrate is unknown."""
        load = self.session.bus_statistics.last.load
        return -1.0 if load is None else load * 100

    @pyqtProperty(int, notify=bus_statistics_changed)
    def error_frames(self) -> int:
        return self.session.bus_statistics.error_frames

    @pyqtProperty(int, notify=bus_statistics_changed)
    def dropped_frames(self) -> int:
        """Frames lost before they were read (kernel receive buffer overflow on SocketCAN); 0 where unknown."""
        return self.session.bus_statistics.dropped or 0

    @pyqtProperty('QVariantMap', notify=bus_statistics_changed)
    def trace_storage(self) -> Dict[str, Any]:
        """Memory the trace takes and the frames per tier: rows, compressed in memory, on disk."""
        storage = getattr(self.session.trace, 'storage', None)
        if storage is None:
            return {'memory_mb': -1.0, 'rows': 0, 'compressed': 0, 'disk': 0}
        tiers = storage()
        return {
            'memory_mb': (tiers['hot_bytes'] + tiers['warm_bytes']) / (1024 * 1024),
            'rows': tiers['hot_frames'],
            'compressed': tiers['warm_frames'],
            'disk': tiers['disk_frames'],
        }

    @pyqtProperty(str, notify=bus_statistics_changed)
    def bus_state(self) -> str:
        return self.session.bus_state or ''

    def _sample_bus_statistics(self):
        snapshot = self.session.sample_bus_statistics()
        sample = self.health.sample(
            time.time(), snapshot.rx_rate, snapshot.tx_rate, snapshot.load, self.session.bus_state
        )
        self._bus_health.on_sample(sample)  # Alerts fire also while the views are paused
        self._history.append(
            (snapshot.rx_rate, snapshot.tx_rate, -1.0 if snapshot.load is None else snapshot.load * 100)
        )
        if not self._paused:  # Paused views keep showing the moment they were paused
            self.bus_statistics_changed.emit()

    # The frames' clock, the shared time cursor and click-through

    def session_now(self) -> Optional[float]:
        """The current time on the frames' clock: while a live bus is open, a clock running on smoothly from the
        frames' timestamps (core/trace/live_clock.py; so the age of silent identifiers grows when the bus goes quiet
        and the live plot scrolls evenly), otherwise the newest frame's timestamp. None before the first frame."""
        if self._newest_time is None:
            return None
        if self.session.is_open and not self.is_replay:
            return self._live_clock.now()
        return self._newest_time

    @pyqtProperty(float, notify=cursor_changed)
    def cursor_time(self) -> float:
        """The time cursor shared by the views (a frame timestamp), NaN when not set."""
        return self._cursor_time

    @pyqtProperty(str, notify=cursor_changed)
    def cursor_text(self) -> str:
        """The cursor as seconds since the start of the session, '' when not set."""
        if math.isnan(self._cursor_time):
            return ''
        start = self.session.start_time
        return f'{self._cursor_time - (start or 0.0):.6f} s'

    @pyqtSlot(float)
    def set_cursor_time(self, timestamp: float):
        """Move the shared cursor (from a trace row, a chart cursor or an error event)."""
        if math.isfinite(timestamp) and timestamp != self._cursor_time:
            self._cursor_time = timestamp
            self.cursor_changed.emit()

    @pyqtSlot()
    def clear_cursor(self):
        if not math.isnan(self._cursor_time):
            self._cursor_time = math.nan
            self.cursor_changed.emit()

    @pyqtSlot(str, result=str)
    def focus_identifier(self, identifier: str) -> str:
        """Filter the views to one identifier (hex), e.g. clicked on the dashboard. Returns an error or ''."""
        text = identifier.strip()
        try:
            int(text, 16)
        except ValueError:
            return f'Not an identifier: {identifier}'
        self.set_filter(text)
        return self._filter_error

    def start_alert_recording(self) -> str:
        """Start recording because an alert fired; returns a note for the alert's text."""
        if self.session.recording:
            return ' (already recording)'
        documents = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        directory = Path(documents or Path.home()) / 'CANExplorer'
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return f' (could not record: {e})'
        path = directory / f'alert-{datetime.datetime.now():%Y%m%d-%H%M%S}.blf'
        error = self.record(QUrl.fromLocalFile(str(path)), {})
        return f' (could not record: {error})' if error else f' (recording to {path})'

    @pyqtProperty(QObject, constant=True)
    def dashboard(self) -> DashboardController:
        return self._dashboard

    # Dashboard

    @pyqtProperty('QVariantList', notify=bus_statistics_changed)
    def rx_history(self) -> List[float]:
        """Received frames per second over the last minute, one value per second."""
        return [rx for rx, _, _ in self._history]

    @pyqtProperty('QVariantList', notify=bus_statistics_changed)
    def tx_history(self) -> List[float]:
        return [tx for _, tx, _ in self._history]

    @pyqtProperty('QVariantList', notify=bus_statistics_changed)
    def load_history(self) -> List[float]:
        """Bus load in percent over the last minute (empty when the bitrate is unknown)."""
        return [load for _, _, load in self._history if load >= 0]

    @pyqtProperty(int, notify=bus_statistics_changed)
    def identifier_count(self) -> int:
        return len(self.session.statistics.entries)

    @pyqtProperty('QVariantList', notify=bus_statistics_changed)
    def traffic_breakdown(self) -> List[Dict[str, Any]]:
        """Frames by kind, for the dashboard's donut chart."""
        _, flags, frames, _ = self.session.statistics.columns()  # The last frame's flags of each identifier
        remote = (flags & REMOTE) != 0
        if self.is_lin:
            kinds = {'Headers': remote, 'Responses': ~remote}
        else:
            fd = ~remote & ((flags & FD) != 0)
            classic = ~remote & ~fd
            extended = (flags & EXTENDED) != 0
            kinds = {'Remote': remote, 'CAN FD': fd, 'Extended': classic & extended, 'Standard': classic & ~extended}
        counts: Dict[str, int] = {kind: int(frames[mask].sum()) for kind, mask in kinds.items() if mask.any()}
        if self.session.statistics.other_frames:
            counts['Other identifiers'] = self.session.statistics.other_frames
        if self.session.bus_statistics.error_frames:
            counts['Error'] = self.session.bus_statistics.error_frames
        return [{'label': label, 'value': value} for label, value in sorted(counts.items(), key=lambda item: -item[1])]

    @pyqtProperty('QVariantList', notify=bus_statistics_changed)
    def top_identifiers(self) -> List[Dict[str, Any]]:
        """The most frequent identifiers with their share, cycle time and database name."""
        entries = self.session.statistics.top(TOP_IDENTIFIERS)
        if not entries:
            return []
        maximum = entries[0].count
        database = self.session.decoder.database
        result = []
        for entry in entries:
            msg = entry.last.message
            definition = database.message_definition(msg) if database is not None else None
            result.append(
                {
                    'id': format_key(msg.arbitration_id, msg.is_extended_id),
                    'name': definition.name if definition is not None else '',
                    'direction': 'Rx' if msg.is_rx else 'Tx',
                    'count': entry.count,
                    'share': entry.count / maximum,
                    'cycle': '' if entry.cycle_time is None else f'{entry.cycle_time * 1000:.1f} ms',
                    'bus_share': self._overview.bus_share(self.session.statistics.key(entry.last)) or 0.0,
                }
            )
        return result

    @pyqtProperty(QObject, constant=True)
    def top_identifier_rows(self) -> RowsModel:
        """`top_identifiers` as a model for the dashboard, each row with its 'rank' (0 for the most frequent)."""
        return self._top_rows

    def _update_top_rows(self) -> None:
        self._top_rows.set_rows({**row, 'rank': rank} for rank, row in enumerate(self.top_identifiers))

    # Session control

    @pyqtSlot()
    def open(self):
        try:
            self.session.start()
        except SessionError as e:
            self.error_occurred.emit(str(e))

    @pyqtSlot()
    def close(self):
        self.stop_schedule()
        self._bus_replay.stop()
        self._tests.shutdown()
        self._uds_scan.shutdown()
        self._xcp.shutdown()
        self._gmlan.shutdown()
        self._tp20.shutdown()
        self._j1850.shutdown()
        self._flashing.shutdown()
        self._obd.shutdown()
        self._diagnostics.shutdown()
        self._simulation.shutdown()
        self._bench.shutdown()
        self._restbus.shutdown()
        self._reverse.shutdown()
        self._mcp_server.shutdown()
        self._generator.stop_all()
        self.session.stop()  # Stops the recording blocks as well
        self._block_runs.clear()
        self._media.stop_camera()

    def set_refresh_interval(self, interval_ms: int):
        self._timer.setInterval(interval_ms)

    def _on_session_state(self, session: BusSession):
        if not session.is_open:
            self._bus_replay.stop()
            self._tests.shutdown()
        self._replay.refresh()
        if session.is_open:
            self._timer.start()
            self._statistics_timer.start()
            self.session.sample_bus_statistics()
        else:
            self._timer.stop()
            self._statistics_timer.stop()
            self._refresh()
            self.bus_statistics_changed.emit()
            self.schedule_changed.emit()
        if session.state is SessionState.ERROR and session.error:
            self.error_occurred.emit(session.error)
        self.state_changed.emit()
        self.recording_changed.emit()

    def _on_session_error(self, message: str):
        self.error_occurred.emit(message)
        self.recording_changed.emit()

    def _refresh(self):
        added, changed = self.session.statistics.drain_changes()
        if changed:
            newest = self.session.statistics.newest_time
            if newest is not None:
                self._newest_time = newest
                self._live_clock.observe(newest)
        if not self._paused:
            self._trace.refresh()
            self._overview.refresh(added, changed)
            derived = bool(self.math.channels) and self.math.update(self.session.signals)
            if self.session.signals.drain_changed() or derived:
                self.signals_updated.emit()
        if self._frame_count != self.session.trace.total:
            self._frame_count = self.session.trace.total
            self.statistics_changed.emit()
        if not self._paused:
            self.clock_ticked.emit()
        self._replay.refresh()
        self._bus_replay.refresh()
        self._media.refresh()
        status = self.recording_status
        if status != self._recording_status:  # E.g. a split recording started its next file
            self._recording_status = status
            self.recording_changed.emit()

    @pyqtSlot()
    def clear(self):
        self._history.clear()
        self.session.clear()
        self.math.reset()
        self._newest_time = None
        self._live_clock.reset()
        self.clear_cursor()
        self._reverse.clear()
        self._state_tracker.clear()
        self._trace.rebuild()
        self._overview.rebuild()
        self._frame_count = 0
        self.statistics_changed.emit()
        self.bus_statistics_changed.emit()
        self.signals_updated.emit()

    @pyqtSlot(bool)
    def set_paused(self, paused: bool):
        if paused == self._paused:
            return
        self._paused = paused
        if not paused:
            # Catch up with everything received while the views were frozen
            self._trace.refresh()
            self._overview.rebuild()
            self.signals_updated.emit()
            self.bus_statistics_changed.emit()
        self.paused_changed.emit()

    @pyqtSlot(str)
    def set_filter(self, text: str):
        try:
            message_filter = MessageFilter.parse(text)
        except ValueError as e:
            self._filter_error = str(e)
        else:
            self._filter, self._filter_error = message_filter, ''
            self._trace.set_filter(message_filter)
            self._overview.set_filter(message_filter)
        self.filter_changed.emit()

    # Recording, export and databases

    @pyqtSlot(QUrl)
    def start_recording(self, url: QUrl):
        try:
            self.session.start_recording(_local_path(url))
        except SessionError as e:
            self.error_occurred.emit(str(e))
        self.recording_changed.emit()

    @pyqtSlot(QUrl, 'QVariantMap', result=str)
    def record(self, url: QUrl, options: Dict[str, Any]) -> str:
        """Start recording with options: split_mb, split_minutes, camera (the id of a camera to record a video
        with), and for a triggered recording trigger (bool), start, stop, pre, post (seconds) and repeat. Returns an
        error, or ''."""
        try:
            split_bytes = int(float(options.get('split_mb') or 0) * 1_000_000)
            split_seconds = float(options.get('split_minutes') or 0) * 60
            trigger = None
            if options.get('trigger'):
                trigger = Trigger(
                    start=str(options.get('start', '')),
                    stop=str(options.get('stop', '')),
                    pre=max(0.0, float(options.get('pre') or 0)),
                    post=max(0.0, float(options.get('post') or 0)),
                    repeat=bool(options.get('repeat')),
                )
        except (TypeError, ValueError) as e:
            return f'Invalid recording options: {e}'
        try:
            self.session.start_recording(
                _local_path(url), split_bytes, split_seconds, trigger, on_event=self._on_recording_event
            )
        except SessionError as e:
            return str(e)
        finally:
            self.recording_changed.emit()
        camera_error = self._media.start_camera(str(options.get('camera') or ''), _local_path(url))
        if camera_error:
            self.error_occurred.emit(camera_error)  # The CAN recording runs anyway
        return ''

    # Recording blocks: further recordings with their own filters and triggers, running next to the main one

    @staticmethod
    def _block_from_options(options: Dict[str, Any]) -> RecordingBlock:
        """name, path (or url), filter, split_mb, split_minutes, and trigger (bool) with start, stop, pre, post,
        repeat."""
        trigger = None
        if options.get('trigger'):
            trigger = Trigger(
                start=str(options.get('start', '')),
                stop=str(options.get('stop', '')),
                pre=max(0.0, float(options.get('pre') or 0)),
                post=max(0.0, float(options.get('post') or 0)),
                repeat=bool(options.get('repeat')),
            )
        url = options.get('url')
        path = str(_local_path(url)) if url else str(options.get('path') or '')
        return RecordingBlock(
            str(options.get('name') or '').strip() or (Path(path).stem if path else ''),
            path,
            str(options.get('filter') or '').strip(),
            trigger,
            int(float(options.get('split_mb') or 0) * 1_000_000),
            float(options.get('split_minutes') or 0) * 60,
        )

    @pyqtProperty('QVariantList', notify=recording_changed)
    def recording_blocks(self) -> List[Dict[str, Any]]:
        blocks = self.session.blocks
        rows = []
        for index, block in enumerate(self._blocks):
            running = blocks.get(self._block_runs.get(index, -1))
            rows.append(
                {
                    'index': index,
                    'name': block.name,
                    'path': block.path,
                    'file': running.path.name if running is not None else Path(block.path).name,
                    'filter': block.filter,
                    'trigger': block.trigger.start if block.trigger is not None else '',
                    'active': running is not None,
                    'status': running.describe() if running is not None else '',
                    'frames': running.frames if running is not None else 0,
                }
            )
        return rows

    @pyqtSlot('QVariantMap', result=str)
    def add_recording_block(self, options: Dict[str, Any]) -> str:
        """Add a recording block (options as in `_block_from_options`) and, with record_now=True, start it. Returns an
        error, or ''."""
        try:
            block = self._block_from_options(options)
        except (RecordingBlockError, TypeError, ValueError) as e:
            return str(e)
        self._blocks.append(block)
        self.recording_changed.emit()
        if options.get('record_now'):
            return self.start_recording_block(len(self._blocks) - 1)
        return ''

    @pyqtSlot(int)
    def remove_recording_block(self, index: int):
        if 0 <= index < len(self._blocks):
            self.stop_recording_block(index)
            del self._blocks[index]
            self._block_runs = {(i if i < index else i - 1): run for i, run in self._block_runs.items() if i != index}
            self.recording_changed.emit()

    @pyqtSlot(int, result=str)
    def start_recording_block(self, index: int) -> str:
        if not 0 <= index < len(self._blocks):
            return 'No such recording'
        if not self.connected:
            return 'Connect first'
        if index in self._block_runs and self._block_runs[index] in self.session.blocks:
            return ''
        try:
            self._block_runs[index] = self.session.start_block(self._blocks[index], on_event=self._on_recording_event)
        except SessionError as e:
            return str(e)
        finally:
            self.recording_changed.emit()
        return ''

    @pyqtSlot(int)
    def stop_recording_block(self, index: int):
        run = self._block_runs.pop(index, None)
        if run is not None:
            self.session.stop_block(run)
            self.recording_changed.emit()

    @pyqtSlot(int, str, result=str)
    def set_recording_block_filter(self, index: int, text: str) -> str:
        """Change a block's filter; a block that is recording keeps only the matching frames from now on."""
        if not 0 <= index < len(self._blocks):
            return 'No such recording'
        block = self._blocks[index]
        try:
            changed = RecordingBlock(
                block.name, block.path, text.strip(), block.trigger, block.split_bytes, block.split_seconds
            )
        except RecordingBlockError as e:
            return str(e)
        self._blocks[index] = changed
        running = self.session.blocks.get(self._block_runs.get(index, -1))
        if running is not None:
            running.block, running.message_filter = changed, changed.message_filter
        self.recording_changed.emit()
        return ''

    def recording_blocks_to_list(self) -> List[Dict[str, Any]]:
        return [block.to_dict() for block in self._blocks]

    def restore_recording_blocks(self, entries: Any) -> List[str]:
        """Blocks from their saved form (paths as given), stopped."""
        for run in list(self._block_runs.values()):
            self.session.stop_block(run)
        self._blocks, self._block_runs, problems = [], {}, []
        for entry in entries if isinstance(entries, list) else []:
            try:
                self._blocks.append(RecordingBlock.from_dict(entry))
            except RecordingBlockError as e:
                problems.append(str(e))
        self.recording_changed.emit()
        return problems

    def _on_recording_event(self, text: str) -> None:
        self.recording_event.emit(text)
        self.recording_changed.emit()

    @pyqtSlot()
    def stop_recording(self):
        self.session.stop_recording()
        self._media.stop_camera()
        self.recording_changed.emit()

    @pyqtSlot(QUrl, QObject, result=str)
    def export_trace(self, url: QUrl, selection_model: Optional[QObject]) -> str:
        """Write the selected trace rows (all displayed rows without a selection) to a log file."""
        frames = self._trace.selected_frames(selection_model)
        path = _local_path(url)
        try:
            count = BusSession.export(frames, path)
        except SessionError as e:
            self.error_occurred.emit(str(e))
            return ''
        return f'Exported {count} frames to {path.name}'

    @pyqtSlot(QUrl)
    def load_database(self, url: QUrl):
        path = _local_path(url)
        if path.suffix.lower() in DESCRIPTION_SUFFIXES:
            # Diagnostic descriptions describe the ECU's data identifiers, not bus signals
            error = self._diagnostics.load_description(url)
            if error:
                self.error_occurred.emit(error)
            return
        try:
            database = open_signal_database(path)
        except Exception as e:
            self.error_occurred.emit(f'Could not load {path.name}: {e}')
            return
        self.stop_schedule()
        self._scheduler = None
        self._select_bus(database)
        self.session.decoder.database = database
        logger.info(f'Loaded signal database {path}')
        self._database_changed()

    def _select_bus(self, database) -> None:
        """For databases describing several buses, pick the one whose bitrate matches the connection."""
        buses = getattr(database, 'database', None) and database.database.buses
        source = self.session.source
        if not buses or len(buses) < 2 or not isinstance(source, LiveSource):
            return
        matching = [bus.name for bus in buses if bus.baudrate == source.config.bitrate]
        if len(matching) == 1:
            database.set_bus(matching[0])
            logger.info(f'Decoding with bus {matching[0]!r} of {database.path.name} (matching bitrate)')

    @pyqtProperty('QStringList', notify=database_changed)
    def database_buses(self) -> List[str]:
        database = self.session.decoder.database
        return list(getattr(database, 'buses', []) or [])

    @pyqtProperty('QVariantList', notify=database_changed)
    def e2e_protections(self) -> List[Dict[str, Any]]:
        """The AUTOSAR E2E protections of the database (from an ARXML), checked live in the trace."""
        database = self.session.decoder.database
        protected = database.e2e_protected() if hasattr(database, 'e2e_protected') else []
        return [
            {'message': name, 'profile': config.label, 'checked': not config.problem, 'reason': config.problem}
            for name, config in protected
        ]

    @pyqtProperty('QVariantList', notify=secoc_changed)
    def secoc_protections(self) -> List[Dict[str, Any]]:
        """The secured PDUs (AUTOSAR SecOC, from an ARXML) checked live in the trace, and the key each one uses."""
        decoder = self.session.decoder
        database = decoder.database
        configs = database.secoc_protected() if hasattr(database, 'secoc_protected') else []
        rows = []
        for config in configs:
            problem, key = config.problem, ''
            if not problem and decoder.secoc is not None:
                found, reason = decoder.secoc.keys.key_for(config)
                key, problem = (found.entry, '') if found is not None else ('', reason)
            elif decoder.secoc is None:
                problem = 'no security manager'
            data_id = f'0x{config.data_id:X}' if config.data_id is not None else '?'
            rows.append(
                {'message': config.pdu, 'data_id': data_id, 'key': key, 'checked': not problem, 'reason': problem}
            )
        return rows

    @pyqtProperty(str, notify=database_changed)
    def database_bus(self) -> str:
        return getattr(self.session.decoder.database, 'bus', None) or ''

    @pyqtSlot(str)
    def set_database_bus(self, bus: str):
        """Decode with the messages of one bus of the database ('' for all buses)."""
        database = self.session.decoder.database
        if database is None or not hasattr(database, 'set_bus'):
            return
        try:
            database.set_bus(bus or None)
        except ValueError as e:
            self.error_occurred.emit(str(e))
            return
        self.session.decoder.database = database  # Invalidates cached descriptions
        self._database_changed()

    @pyqtSlot()
    def unload_database(self):
        self.stop_schedule()
        self._scheduler = None
        self.session.decoder.database = None
        self.session.signals.untrack_all(fields=False)  # Bit fields do not need the database
        self._database_changed()

    def _database_changed(self):
        self._simulation.database_changed()
        self._restbus.database_changed()
        self._trace.refresh_descriptions()
        self._overview.refresh_descriptions()
        self._overview.set_expectations(expectations(self.session.decoder.database))
        self.database_changed.emit()
        self.secoc_changed.emit()
        self.tracked_signals_changed.emit()
        self.schedule_changed.emit()

    # Signals

    @pyqtProperty('QVariantList', notify=database_changed)
    def database_signals(self) -> List[Dict[str, str]]:
        database = self.session.decoder.database
        if database is None:
            return []
        return [
            {'key': info.key, 'message': info.message, 'signal': info.signal, 'unit': info.unit}
            for info in database.signals()
        ]

    @pyqtProperty(QObject, constant=True)
    def signal_list(self) -> RowsModel:
        """The database signals matching the search (`set_signal_search`), each with whether it is plotted."""
        return self._signal_list

    @pyqtSlot(str)
    def set_signal_search(self, text: str):
        """Show the signals whose key contains `text` (case ignored)."""
        self._signal_search = text.strip().lower()
        search = self._signal_search
        self._signal_list.set_filter((lambda row: search in row['search']) if search else None)

    def _database_signals_changed(self) -> None:
        self._signal_rows = self.database_signals
        for row in self._signal_rows:
            row['search'] = row['key'].lower()
        self._update_signal_list()

    @pyqtProperty(QObject, constant=True)
    def signal_keys(self) -> RowsModel:
        """Every signal that can be pinned: those of the database, then plotted ones it lacks (bit fields, math)."""
        return self._signal_keys

    def _update_signal_list(self) -> None:
        tracked = self.session.signals.tracked
        tracked_set = set(tracked)
        self._signal_list.set_rows({**row, 'tracked': row['key'] in tracked_set} for row in self._signal_rows)
        known = {row['key'] for row in self._signal_rows}
        keys = [row['key'] for row in self._signal_rows] + [key for key in tracked if key not in known]
        self._signal_keys.set_rows({'key': key} for key in keys)

    @pyqtProperty('QStringList', notify=tracked_signals_changed)
    def tracked_signals(self) -> List[str]:
        return self.session.signals.tracked

    @pyqtSlot(str, str, str)
    def track_signal(self, message: str, signal: str, unit: str):
        self.session.signals.track(message, signal, unit)
        self.tracked_signals_changed.emit()

    @pyqtSlot(str, str)
    def untrack_signal(self, message: str, signal: str):
        self.session.signals.untrack(message, signal)
        self.tracked_signals_changed.emit()

    @pyqtSlot(str)
    def untrack_key(self, key: str):
        """Stop plotting a database signal ('Message.Signal'), a bit field ('1A0[16|8@1+]') or a math channel."""
        if key.startswith(MATH_PREFIX):
            self.math.remove(key.removeprefix(MATH_PREFIX))
            self._plot_view.math_changed.emit()
        self.session.signals.untrack_key(key)
        self.tracked_signals_changed.emit()

    def track_field(
        self, field: BitField, unit: str = '', multiplexer: Optional[BitField] = None, mux_value: Optional[int] = None
    ) -> str:
        """Plot a bit field (of the frames with multiplexer == mux_value), with its values in the trace so far."""
        signals = self.session.signals
        key = signals.track_field(field, unit, multiplexer, mux_value)
        signals.backfill(key, (frame.message for frame in self.session.trace))
        self.tracked_signals_changed.emit()
        self.signals_updated.emit()
        return key

    def track_interval(self, frame_id: int, extended: bool) -> str:
        """Plot an identifier's inter-frame interval (Δt) over time, from the trace so far on."""
        signals = self.session.signals
        key = signals.track_interval(frame_id, extended)
        signals.backfill_interval(key, (frame.message for frame in self.session.trace))
        self.tracked_signals_changed.emit()
        self.signals_updated.emit()
        return key

    # Transmission

    @pyqtSlot(str, str, bool, bool, int, bool, bool, result=str)
    @pyqtSlot(str, str, bool, bool, int, bool, bool, bool, bool, result=str)
    def send(
        self,
        can_id: str,
        data: str,
        extended: bool,
        fd: bool,
        period_ms: int,
        hardware: bool,
        remote: bool,
        brs: bool = True,
        esi: bool = False,
    ) -> str:
        """Send once (period_ms == 0) or periodically. Returns an error message, or '' on success.

        remote: send an RTR frame; on LIN connections this is a header only, answered by a slave.
        brs, esi: the CAN FD flags bit rate switch and error state indicator; ignored for classic CAN frames. A
        CAN FD payload is zero-padded to the next length a DLC can give (e.g. 13 bytes to 16).
        """
        try:
            payload = b'' if remote else parse_hex_bytes(data)
            max_length = 64 if fd else 8
            if len(payload) > max_length:
                raise ValueError(f'At most {max_length} data bytes allowed')
            if fd:
                payload = pad_fd_payload(payload)
            frame_id = parse_can_id(can_id, extended)
            if self.is_lin:
                if extended or fd:
                    raise ValueError('LIN frames have a 6-bit identifier and at most 8 data bytes')
                if frame_id > MAX_FRAME_ID:
                    raise ValueError(f'LIN frame identifiers are 00-3F, got {frame_id:02X}')
                if not remote and not payload:
                    raise ValueError('A LIN response needs 1-8 data bytes')
            msg = can.Message(
                arbitration_id=frame_id,
                is_extended_id=extended,
                is_fd=fd,
                bitrate_switch=fd and brs,
                error_state_indicator=fd and esi,
                is_remote_frame=remote,
                dlc=8 if remote else None,
                data=payload,
            )
            prepare = None
            if self._secure_transmit and self.session.decoder.is_secured(frame_id, extended):
                # A SecOC secured PDU, or a container of secured PDUs: new freshness values and MACs per frame
                prepare = self.session.decoder.secure
                msg = prepare(msg)  # Fails here without a key
            if period_ms > 0:
                self.session.start_periodic(msg, period_ms / 1000, hardware=hardware, prepare=prepare)
            else:
                self.session.send(msg)
        except (ValueError, SessionError, SecOcError) as e:
            return str(e)
        return ''

    @pyqtProperty('QVariantMap', notify=statistics_changed)
    def secoc_statistics(self) -> Dict[str, Any]:
        """Per secured PDU name: frames verified ok, MAC errors, freshness errors, not checked, sent secured, and
        the last result."""
        verifier = self.session.decoder.secoc
        if verifier is None:
            return {}
        return {pdu: statistics.as_dict() for pdu, statistics in verifier.statistics.items()}

    @pyqtProperty('QVariantList', notify=statistics_changed)
    def security_events(self) -> List[Dict[str, Any]]:
        """The security events seen on the bus (core/security/security_events.py), most recent first."""
        return self.security_monitor.rows()

    @pyqtProperty(QObject, constant=True)
    def security_event_rows(self) -> SecurityEventRows:
        """security_events as a list model, for the view."""
        return self._security_rows

    @pyqtProperty('QVariantMap', notify=statistics_changed)
    def security_event_counts(self) -> Dict[str, int]:
        return self.security_monitor.counts()

    @pyqtSlot()
    def clear_security_events(self):
        self.security_monitor.clear()
        self.statistics_changed.emit()

    @pyqtSlot(QUrl, result=str)
    def export_security_events(self, url: QUrl) -> str:
        """Write the events to a CSV or JSON file (by suffix). Returns a status message."""
        path = _local_path(url)
        if not path.suffix:
            path = path.with_suffix('.csv')
        try:
            count = self.security_monitor.export(path)
        except OSError as e:
            return f'Could not write {path.name}: {e}'
        return f'Exported {count} events to {path.name}'

    @pyqtProperty(bool, notify=secoc_changed)
    def secure_transmit(self) -> bool:
        """Whether frames of SecOC secured PDUs sent from the transmit panel are secured (freshness value and MAC);
        off, they are sent as typed, e.g. to test that an ECU rejects them."""
        return self._secure_transmit

    @pyqtSlot(bool)
    def set_secure_transmit(self, secure: bool):
        self._secure_transmit = secure
        self.secoc_changed.emit()

    @pyqtSlot()
    def stop_periodic(self):
        self.session.stop_periodic()

    # Diagnostics and simulation

    @pyqtProperty(QObject, constant=True)
    def diagnostics(self) -> DiagnosticsController:
        return self._diagnostics

    @pyqtProperty(QObject, constant=True)
    def obd(self) -> ObdController:
        """OBD-II (SAE J1979): live data, trouble codes and the VIN."""
        return self._obd

    @pyqtProperty(QObject, constant=True)
    def j1939(self) -> J1939Controller:
        """Nodes, trouble codes and sending of parameter groups on J1939 connections."""
        return self._j1939

    @pyqtProperty(QObject, constant=True)
    def bus_health(self) -> BusHealthController:
        """Error frames, error states and the load over time."""
        return self._bus_health

    @pyqtProperty(QObject, constant=True)
    def reverse(self) -> ReverseController:
        """Bit and byte statistics and bit fields, for finding unknown signals."""
        return self._reverse

    @pyqtProperty(QObject, constant=True)
    def flashing(self) -> FlashController:
        """Programming ECUs over UDS."""
        return self._flashing

    @pyqtProperty(QObject, constant=True)
    def uds_scan(self) -> UdsScanController:
        """Interactive UDS discovery: services, DIDs, subfunctions, routines and byte sweeps."""
        return self._uds_scan

    @pyqtProperty(QObject, constant=True)
    def xcp(self) -> XcpController:
        """XCP/CCP measurement and calibration."""
        return self._xcp

    @pyqtProperty(QObject, constant=True)
    def gmlan(self) -> GmlanController:
        """GMLAN (GMW3110) diagnostics."""
        return self._gmlan

    @pyqtProperty(QObject, constant=True)
    def tp20(self) -> Tp20Controller:
        """VW TP 2.0 / KWP2000 diagnostics: module scan, measuring blocks, coding."""
        return self._tp20

    @pyqtProperty(QObject, constant=True)
    def j1850(self) -> J1850Controller:
        """SAE J1850 VPW / GM Class 2 (SAE J1979) diagnostics."""
        return self._j1850

    @pyqtProperty(QObject, constant=True)
    def isobus(self) -> IsobusController:
        """VT object pools and Task Controller DDOPs on ISOBUS connections."""
        return self._isobus

    @pyqtProperty(QObject, constant=True)
    def canopen(self) -> CanOpenController:
        """NMT, SDO access and PDOs on CANopen connections."""
        return self._canopen

    @pyqtProperty(QObject, constant=True)
    def simulation(self) -> SimulationController:
        return self._simulation

    @pyqtProperty(QObject, constant=True)
    def restbus(self) -> RestbusController:
        return self._restbus

    @pyqtProperty(QObject, constant=True)
    def bench(self) -> BenchController:
        """Signal generators, fault injection rules, protection faults and the NM node of the connection."""
        return self._bench

    @pyqtProperty(QObject, constant=True)
    def panel_builder(self) -> PanelBuilderController:
        """The visual builder of simulation panels."""
        return self._panel_builder

    @pyqtProperty(QObject, constant=True)
    def mqtt(self) -> MqttController:
        """Publishing the connection to an MQTT broker."""
        return self._mqtt

    @pyqtProperty(QObject, constant=True)
    def mcp_server(self) -> McpServerController:
        """The in-app MCP server exposing this connection to an AI agent."""
        return self._mcp_server

    @pyqtProperty(QObject, constant=True)
    def generator(self) -> GeneratorController:
        return self._generator

    @pyqtProperty(QObject, constant=True)
    def state_tracker(self) -> StateTrackerController:
        return self._state_tracker

    @pyqtProperty(QObject, constant=True)
    def plot_view(self) -> PlotView:
        """Time range, cursors and charts of the signal plots."""
        return self._plot_view

    @pyqtProperty(QObject, constant=True)
    def trace_tools(self) -> TraceTools:
        """Search and bookmarks of the trace."""
        return self._trace_tools

    @pyqtSlot(int)
    def replay_from_row(self, row: int):
        """Continue a replay at the frame of a trace row."""
        frame = self._trace.frame(row)
        if frame is not None and self.is_replay:
            self._replay.seek(self._trace.time(frame))

    @pyqtSlot(str, QObject, result=str)
    def run_plugin_trace_action(self, key: str, selection_model: Optional[QObject]) -> str:
        """Run a plugin's trace context-menu action on the selected frames (all displayed frames without a
        selection). Returns the text to show: the action's answer, or why it failed."""
        messages = (frame.message for frame in self._trace.selected_frames(selection_model))
        return plugins.run_trace_action(key, messages)

    @pyqtProperty(QObject, constant=True)
    def tests(self) -> TestController:
        """Test scripts, running them and their results."""
        return self._tests

    @pyqtProperty(QObject, constant=True)
    def replay(self) -> ReplayPlayback:
        """Playback of a log file replay connection (pause, speed, progress)."""
        return self._replay

    @pyqtProperty(QObject, constant=True)
    def media(self) -> MediaController:
        """Camera video and GPS track, in step with a replay."""
        return self._media

    @pyqtProperty(QObject, constant=True)
    def bus_replay(self) -> BusReplay:
        """Transmission of a log file on the bus of a live connection."""
        return self._bus_replay

    # LIN master schedule

    def _ldf(self) -> Optional[LdfDecoder]:
        database = self.session.decoder.database
        return database if isinstance(database, LdfDecoder) else None

    @pyqtProperty('QStringList', notify=database_changed)
    def schedule_tables(self) -> List[str]:
        ldf = self._ldf()
        return LinScheduler.tables(ldf) if ldf is not None else []

    @pyqtProperty(bool, notify=schedule_changed)
    def schedule_running(self) -> bool:
        return self._scheduler is not None and self._scheduler.running

    @pyqtProperty(str, notify=schedule_changed)
    def schedule_table(self) -> str:
        return self._scheduler.table.name if self._scheduler is not None else ''

    @pyqtProperty('QVariantList', notify=schedule_changed)
    def master_signals(self) -> List[Dict[str, Any]]:
        ldf = self._ldf()
        if ldf is None:
            return []
        values = self._scheduler.values if self._scheduler is not None else {}
        return [{**entry, 'value': str(values.get(entry['signal'], entry['value']))} for entry in ldf.master_signals()]

    @pyqtSlot(str, result=str)
    def start_schedule(self, table: str) -> str:
        """Run an LDF schedule table as LIN master. Returns an error or ''."""
        ldf = self._ldf()
        if ldf is None:
            return 'Load an LDF file first'
        if not self.session.is_open:
            return 'Connect first'
        previous = self._scheduler.values if self._scheduler is not None else {}
        self.stop_schedule()
        try:
            self._scheduler = LinScheduler(self.session, ldf, table)
        except ValueError as e:
            return str(e)
        self._scheduler.values.update({k: v for k, v in previous.items() if k in self._scheduler.values})
        self._scheduler.start()
        self.schedule_changed.emit()
        return ''

    @pyqtSlot()
    def stop_schedule(self):
        if self._scheduler is not None:
            self._scheduler.stop()
        self.schedule_changed.emit()

    @pyqtSlot(str, str, result=str)
    def set_master_signal(self, signal: str, text: str) -> str:
        """Set a master signal from text: a number (decimal or 0x hex) or a logical value name."""
        ldf = self._ldf()
        if ldf is None:
            return 'Load an LDF file first'
        if self._scheduler is None:
            tables = LinScheduler.tables(ldf)
            if not tables:
                return 'The LDF has no schedule table'
            self._scheduler = LinScheduler(self.session, ldf, tables[0])
        text = text.strip()
        try:
            value = int(text, 0)
        except ValueError:
            try:
                value = float(text)
            except ValueError:
                value = text
        try:
            self._scheduler.set_signal(signal, value)
        except Exception as e:
            return f'Invalid value for {signal}: {e}'
        self.schedule_changed.emit()
        return ''


class ConnectionManager(QObject):
    connections_changed = pyqtSignal()
    detected_channels_changed = pyqtSignal()
    system_report_copied = pyqtSignal()
    error_occurred = pyqtSignal(str)
    protocols_changed = pyqtSignal()  # A plugin added or withdrew a protocol decoder

    def __init__(self, app_state: Optional[AppState] = None, parent: Optional[QObject] = None):
        super().__init__(parent)
        DECODERS.on_change(self._decoders_changed)  # Held weakly
        self._connections: List[CanConnection] = []
        self._app_state = app_state if app_state is not None else AppState(parent=self)
        self._app_state.preferences_changed.connect(self._apply_preferences)
        self._detected_channels: Dict[str, List[str]] = {}
        self._detecting = False
        self._detection: Optional[asyncio.Future] = None
        self._last_detection: List[BackendProbe] = []
        self._detected_at: Optional[datetime.datetime] = None
        self._system_report: Optional[asyncio.Future] = None
        self._workspace_file = ''
        self._security = SecurityController(settings=self._app_state.settings, parent=self)
        self._database_editor = DatabaseEditorController(parent=self)
        self._compare = CompareController(parent=self)
        self._multi_bus = MultiBusController(self, parent=self)
        self._multi_bus.trace.set_time_format(self._app_state.trace_time_format)
        self._ethercat = EtherCatController(parent=self)
        self._flexray = FlexRayController(parent=self)
        self._physical_io = PhysicalIoController(parent=self)
        self._hil_io = HilIoController(parent=self)
        self._doip = DoipController(security=self._security, parent=self)
        self._someip = SomeIpController(self._app_state.settings, parent=self)
        self._ethernet = EthernetController(security=self._security, someip=self._someip, parent=self)
        self._gateway = GatewayController(self, parent=self)
        self._measurement_setup = MeasurementSetupController(self, parent=self)
        self._updates = UpdateController(self._app_state.settings, parent=self)
        self._database_editor.saved.connect(self._reload_database)
        self._security.notice.connect(self.error_occurred)  # Notifications, e.g. certificates about to expire
        self._security.report_events = self._security_event_rows
        QTimer.singleShot(0, self._security.check_expiry)  # Once the window listens
        QGuiApplication.instance().aboutToQuit.connect(self.close_all)

    # Workspaces

    workspace_changed = pyqtSignal()

    @pyqtProperty(str, notify=workspace_changed)
    def workspace_file(self) -> str:
        return self._workspace_file

    @pyqtProperty(str, notify=workspace_changed)
    def workspace_name(self) -> str:
        return Path(self._workspace_file).stem if self._workspace_file else ''

    @pyqtProperty('QStringList', constant=True)
    def workspace_filters(self) -> List[str]:
        return [f'CANExplorer workspaces (*{WORKSPACE_SUFFIX})']

    @pyqtSlot(QUrl, int, result=str)
    def save_workspace(self, url: QUrl, current: int = -1) -> str:
        """Save the connections and their setup; `current` is the selected connection. Returns an error, or ''."""
        path = _local_path(url)
        if not path.suffix:
            path = path.with_suffix(WORKSPACE_SUFFIX)
        try:
            save_workspace(self, path, current)
        except OSError as e:
            return f'Could not save the workspace: {e}'
        self._workspace_file = str(path)
        self._app_state.add_recent_workspace(str(path))
        self.workspace_changed.emit()
        return ''

    @pyqtSlot(int, result=str)
    def save_current_workspace(self, current: int) -> str:
        """Save to the workspace file opened or saved last."""
        if not self._workspace_file:
            return 'No workspace file yet; use "Save Workspace As"'
        return self.save_workspace(QUrl.fromLocalFile(self._workspace_file), current)

    @pyqtSlot(QUrl, result=str)
    def open_workspace(self, url: QUrl) -> str:
        """Replace the connections with those of a workspace. Returns problems, one per line, or ''."""
        path = _local_path(url)
        try:
            problems = open_workspace(self, path)
        except WorkspaceError as e:
            return str(e)
        self._workspace_file = str(path)
        self._app_state.add_recent_workspace(str(path))
        self.workspace_changed.emit()
        return '\n'.join(problems)

    @pyqtSlot(int, result=str)
    def open_recent_workspace(self, index: int) -> str:
        recent = self._app_state.recent_workspaces
        if not 0 <= index < len(recent):
            return ''
        return self.open_workspace(QUrl.fromLocalFile(recent[index]['path']))

    @pyqtSlot(result=int)
    def workspace_current(self) -> int:
        """The connection selected when the workspace was saved (read after opening it)."""
        try:
            return int(json.loads(Path(self._workspace_file).read_text(encoding='utf-8')).get('current', -1))
        except (OSError, ValueError):
            return -1

    @pyqtProperty(QObject, constant=True)
    def database_editor(self) -> DatabaseEditorController:
        return self._database_editor

    @pyqtProperty(QObject, constant=True)
    def updates(self) -> UpdateController:
        """New releases on GitHub."""
        return self._updates

    @pyqtProperty(QObject, constant=True)
    def multi_bus(self) -> MultiBusController:
        """Several connections in one trace."""
        return self._multi_bus

    @pyqtProperty(QObject, constant=True)
    def compare(self) -> CompareController:
        """Comparing two recordings."""
        return self._compare

    @pyqtProperty(QObject, constant=True)
    def ethercat(self) -> EtherCatController:
        """CANopen over EtherCAT: the slaves of a network adapter."""
        return self._ethercat

    @pyqtProperty(QObject, constant=True)
    def flexray(self) -> FlexRayController:
        """FlexRay: frames from a simulated cluster, a capture or a Vector interface."""
        return self._flexray

    @pyqtProperty(QObject, constant=True)
    def physical_io(self) -> PhysicalIoController:
        """Digital lines and analogue inputs of an I/O adapter."""
        return self._physical_io

    @pyqtProperty(QObject, constant=True)
    def hil_io(self) -> HilIoController:
        """The I/O devices of a HIL bench, read and written by bindings and tests."""
        return self._hil_io

    @pyqtProperty(QObject, constant=True)
    def measurement_setup(self) -> MeasurementSetupController:
        """The graph of all connections, their senders, filters, recordings and the gateway."""
        return self._measurement_setup

    @pyqtProperty(QObject, constant=True)
    def gateway(self) -> GatewayController:
        """Forwarding frames between connections."""
        return self._gateway

    @pyqtProperty(QObject, constant=True)
    def doip(self) -> DoipController:
        """Diagnostics over IP: DoIP entities, routing activation and UDS over it."""
        return self._doip

    @pyqtProperty(QObject, constant=True)
    def someip(self) -> SomeIpController:
        """SOME/IP over Ethernet: service discovery and decoded messages."""
        return self._someip

    @pyqtProperty(QObject, constant=True)
    def ethernet(self) -> EthernetController:
        """Automotive Ethernet capture: pcap files and live capture, decoded."""
        return self._ethernet

    def _security_event_rows(self) -> List[Dict[str, Any]]:
        """The security events of every connection and of the Ethernet view, for a signed report."""
        rows = []
        for connection in self._connections:
            rows += [{'source': connection.name, **row} for row in connection.security_events]
        rows += [{'source': 'Ethernet', **row} for row in self._ethernet.security_events]
        return rows

    @pyqtProperty(QObject, constant=True)
    def security(self) -> SecurityController:
        """The security manager: the key store, used for SecOC, DoIP over TLS and IPsec/MACsec decryption."""
        return self._security

    def _reload_database(self, path: str) -> None:
        """Connections decoding with a database that was edited and saved use the new version."""
        saved = Path(path).resolve()
        for connection in self._connections:
            if connection.database_file and Path(connection.database_file).resolve() == saved:
                connection.load_database(QUrl.fromLocalFile(str(saved)))

    @pyqtProperty(QObject, constant=True)
    def app_state(self) -> AppState:
        return self._app_state

    @pyqtProperty('QVariantList', notify=connections_changed)
    def connections(self) -> List[CanConnection]:
        return list(self._connections)

    @pyqtProperty('QStringList', constant=True)
    def interfaces(self) -> List[str]:
        return sorted(description for _, description in canutils.get_supported_interfaces())

    @pyqtProperty('QStringList', constant=True)
    def bitrates(self) -> List[str]:
        rates = set(canutils.CLASSIC_CAN_BITRATES) | {GMLAN_SINGLE_WIRE_BITRATE, GMLAN_SINGLE_WIRE_HIGH_SPEED}
        return [str(bitrate) for bitrate in sorted(rates)]

    @pyqtProperty('QStringList', constant=True)
    def data_bitrates(self) -> List[str]:
        return [str(bitrate) for bitrate in FD_DATA_BITRATES]

    @pyqtProperty('QStringList', constant=True)
    def lin_baudrates(self) -> List[str]:
        return [str(baudrate) for baudrate in LIN_BAUDRATES]

    def _decoders_changed(self) -> None:
        self.protocols_changed.emit()

    @pyqtProperty('QStringList', notify=protocols_changed)
    def protocols(self) -> List[str]:
        return list(PROTOCOL_DECODERS)

    @pyqtProperty('QStringList', notify=protocols_changed)
    def log_file_filters(self) -> List[str]:
        return file_filters()

    @pyqtProperty('QStringList', notify=protocols_changed)
    def database_file_filters(self) -> List[str]:
        suffixes = DATABASE_SUFFIXES + DESCRIPTION_SUFFIXES
        return [
            f'Signal databases and diagnostic descriptions ({" ".join(f"*{suffix}" for suffix in suffixes)})',
            *(f'{name} (*{suffix})' for suffix, name in DATABASE_FORMAT_NAMES.items()),
            'All files (*)',
        ]

    @pyqtProperty('QStringList', notify=protocols_changed)
    def database_output_filters(self) -> List[str]:
        return [f'{DATABASE_FORMAT_NAMES[suffix]} (*{suffix})' for suffix in WRITE_SUFFIXES]

    @pyqtSlot(QUrl, QUrl, result=str)
    def convert_database(self, source: QUrl, destination: QUrl) -> str:
        """Convert a signal database, e.g. DBC <-> DBF. Returns a summary, or '' after reporting an error."""
        try:
            report = convert_database(_local_path(source), _local_path(destination))
        except Exception as e:
            self.error_occurred.emit(f'Could not convert {_local_path(source).name}: {e}')
            return ''
        logger.info(report.summary())
        return report.summary()

    # Channel detection

    @pyqtProperty('QVariantMap', notify=detected_channels_changed)
    def detected_channels(self) -> Dict[str, List[str]]:
        """Detected channels per interface description."""
        return dict(self._detected_channels)

    @pyqtProperty(bool, notify=detected_channels_changed)
    def detecting(self) -> bool:
        return self._detecting

    @pyqtSlot()
    def detect_channels(self):
        """Probe all interfaces for channels in a worker thread (some backends take seconds)."""
        if self._detecting:
            return
        self._detecting = True
        self.detected_channels_changed.emit()
        self._detection = asyncio.ensure_future(self._detect_channels())

    @property
    def last_detection(self) -> List[BackendProbe]:
        """What each backend reported in the last channel detection (empty before the first one)."""
        return list(self._last_detection)

    @staticmethod
    def _probe_interfaces() -> List[BackendProbe]:
        """Probe each backend on its own thread, so that one backend raising an error or taking long (driver
        libraries such as ETAS BOA enumerate their devices slowly) does not lose the channels of all others."""
        # Probing every backend logs a warning for each missing driver; the outcome of each is logged below instead
        can_logger = logging.getLogger('can')
        level = can_logger.level
        can_logger.setLevel(logging.ERROR)
        try:
            return detect_channels(timeout=DETECTION_TIMEOUT)
        finally:
            can_logger.setLevel(level)

    @staticmethod
    def _log_detection(probes: List[BackendProbe]) -> None:
        for probe in probes:
            if probe.status in (ERROR, TIMEOUT) or (probe.alone and probe.status == FOUND):
                logger.warning(f'Channel detection: {probe.summary()}')  # Worth a look: a device may be missed
            elif probe.status == FOUND:
                logger.info(f'Channel detection: {probe.summary()}')
            else:
                logger.debug(f'Channel detection: {probe.summary()}')  # No device, or no driver installed

    async def _detect_channels(self):
        try:
            probes = await asyncio.to_thread(self._probe_interfaces)
        except Exception as e:
            logger.warning(f'Channel detection failed: {e}')
            probes = []
        self._last_detection = probes
        self._log_detection(probes)
        configs = configs_of(probes)
        descriptions = dict(canutils.get_supported_interfaces())
        detected: Dict[str, List[str]] = {}
        for config in configs:
            interface = config.get('interface')
            channel = config.get('channel')
            if interface is None or channel is None:
                continue
            channels = detected.setdefault(descriptions.get(interface, interface), [])
            if str(channel) not in channels:
                channels.append(str(channel))
        logger.info(f'Detected channels: {detected}')
        self._detected_channels = detected
        self._detected_at = datetime.datetime.now().astimezone()
        self._detecting = False
        self.detected_channels_changed.emit()

    # System report (for bug reports)

    @pyqtSlot(result=bool)
    def copy_system_report(self) -> bool:
        """Copy the system report (sys/system_report.py) to the clipboard and emit system_report_copied. When no
        channel detection ran yet, one runs first: returns False while it does, True when copied at once."""
        if self._last_detection and not self._detecting:
            self._copy_system_report()
            return True
        if self._system_report is None or self._system_report.done():
            self._system_report = asyncio.ensure_future(self._detect_then_copy_system_report())
        return False

    async def _detect_then_copy_system_report(self):
        if not self._detecting:
            self.detect_channels()
        if self._detection is not None:
            await asyncio.shield(self._detection)  # Not cancelled by this task
        self._copy_system_report()

    def _copy_system_report(self) -> None:
        text = system_report(application_header(), self._last_detection, self._detected_at)
        QGuiApplication.clipboard().setText(text)
        logger.info('Copied the system report to the clipboard')
        self.system_report_copied.emit()

    # Connections

    def _add(self, name: str, source: MessageSource, protocol: str) -> CanConnection:
        decoder = FrameDecoder(protocol=create_protocol_decoder(protocol))
        self._security.attach(decoder)
        state = self._app_state
        rows, compressed = split_budget(state.trace_memory_mb * 1024 * 1024)
        history = state.trace_history
        session = BusSession(
            source,
            decoder,
            buffer_size=rows,
            history_size=history or UNLIMITED,  # 0: as much as fits in memory, nothing on disk
            history_directory=Path(state.trace_directory),
            memory_budget=compressed,
            disk=history > 0,
        )
        connection = CanConnection(
            name, session, protocol, rows, state.refresh_interval_ms, parent=self, app_state=state
        )
        connection.trace.set_time_format(state.trace_time_format)
        connection.trace.set_color_rules(ColorRules.from_list(state.color_rules))
        connection.error_occurred.connect(self.error_occurred)
        self._security.keys_changed.connect(connection.secoc_changed)
        self._connections.append(connection)
        self.connections_changed.emit()
        return connection

    @pyqtSlot('QVariantMap')
    def add_connection(self, options: Dict[str, Any]):
        """Options: name, interface (description), channel, bus ('CAN' or 'LIN'), protocol, receive_own_messages;
        for CAN bitrate, fd, data_bitrate; for LIN lin_baudrate."""
        try:
            bus_type = str(options.get('bus', 'CAN')).upper()
            if bus_type not in ('CAN', 'LIN'):
                raise ValueError(f'Unknown bus type {bus_type!r}')
            lin = bus_type == 'LIN'
            fd = bool(options.get('fd', False)) and not lin
            single_wire = bool(options.get('single_wire', False)) and not lin and not fd
            data_bitrate = str(options.get('data_bitrate') or '')
            host = options.get('host')
            host = str(host).strip() if host else None
            port = options.get('port')
            if port not in (None, ''):
                port = int(port)
                if not (1 <= port <= 65535):
                    raise ValueError(f'Port must be between 1 and 65535, got {port}')
            else:
                port = None
            config = BusConfig(
                interface=canutils.get_interface_name(options['interface']) or options['interface'],
                channel=str(options['channel']),
                bitrate=int(options.get('bitrate') or (GMLAN_SINGLE_WIRE_BITRATE if single_wire else 500_000)),
                fd=fd,
                data_bitrate=int(data_bitrate) if fd and data_bitrate else None,
                receive_own_messages=bool(options.get('receive_own_messages', False)),
                bus_type=bus_type,
                lin_baudrate=int(options.get('lin_baudrate') or DEFAULT_BAUDRATE),
                single_wire=single_wire,
                host=host,
                port=port,
            )
            protocol = options.get('protocol') or ('LIN' if lin else 'Raw')
            create_protocol_decoder(protocol)
        except (KeyError, ValueError) as e:
            self.error_occurred.emit(f'Invalid connection settings: {e}')
            return
        name = options.get('name') or f'Connection {len(self._connections) + 1}'
        logger.info(f'Adding new connection {name!r}: {config=}')
        settings = {
            'name': name,
            'interface': options['interface'],
            'channel': config.channel,
            'bus': bus_type,
            'bitrate': config.bitrate,
            'data_bitrate': config.data_bitrate or '',
            'lin_baudrate': config.lin_baudrate,
            'protocol': protocol,
            'fd': config.fd,
            'single_wire': config.single_wire,
            'receive_own_messages': config.receive_own_messages,
            'host': config.host or '',
            'port': config.port if config.port is not None else '',
        }
        connection = self._add(name, LiveSource(config), protocol)
        connection.origin = {'kind': 'bus', 'settings': settings}
        self._app_state.add_recent_connection(settings)

    @pyqtSlot(int)
    def open_recent_connection(self, index: int):
        recent = self._app_state.recent_connections
        if 0 <= index < len(recent):
            self.add_connection(recent[index])

    @pyqtSlot(QUrl, str, float)
    def open_log_file(self, url: QUrl, protocol: str, speed: float):
        """Replay a log file into a new connection at `speed` times the recorded timing (0: as fast as possible)."""
        path = _local_path(url)
        connection = self._add(path.name, FileSource(path, speed=speed), protocol)
        connection.origin = {'kind': 'replay', 'path': str(path), 'protocol': protocol, 'speed': speed}
        self._app_state.add_recent_log_file(str(path), protocol, speed)
        connection.open()

    @pyqtSlot(int)
    def open_recent_log_file(self, index: int):
        recent = self._app_state.recent_log_files
        if 0 <= index < len(recent):
            entry = recent[index]
            # Entries written before the speed was introduced only tell whether the timing was reproduced
            speed = entry.get('speed', 1.0 if entry.get('realtime', True) else 0.0)
            self.open_log_file(QUrl.fromLocalFile(entry['path']), entry.get('protocol', 'Raw'), float(speed))

    @pyqtSlot(int)
    def remove_connection(self, index: int):
        if not 0 <= index < len(self._connections):
            return
        connection = self._connections.pop(index)
        connection.close()
        self.connections_changed.emit()
        connection.deleteLater()

    @pyqtSlot()
    def close_all(self):
        for task in (self._detection, self._system_report):
            if task is not None and not task.done():
                task.cancel()
        for connection in self._connections:
            connection.close()
        self._ethercat.shutdown()
        self._flexray.shutdown()
        self._physical_io.shutdown()
        self._hil_io.shutdown()  # Outputs to their safe values
        self._doip.shutdown()
        self._someip.shutdown()
        self._ethernet.shutdown()
        self._gateway.shutdown()

    def _apply_preferences(self):
        time_format = self._app_state.trace_time_format
        rules = self._app_state.color_rules
        for connection in self._connections:
            connection.set_refresh_interval(self._app_state.refresh_interval_ms)
            connection.trace.set_time_format(time_format)
            connection.trace.set_color_rules(ColorRules.from_list(rules))
        self._multi_bus.trace.set_time_format(time_format)
