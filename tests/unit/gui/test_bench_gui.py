"""The "Stimulus & faults" controller and view: generators, fault injection rules (and the banner state), the NM
node, workspaces, and the view rendering without QML warnings."""

import asyncio
import os
import uuid
from pathlib import Path

import can
from PyQt6.QtCore import QObject, QUrl, pyqtProperty, pyqtSignal
from PyQt6.QtQml import QQmlComponent, QQmlEngine

from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.databases.decoding import DbcDecoder, FrameDecoder
from can_explorer.gui.bench import BenchController
from can_explorer.util.gui import get_res_path

DATA = Path(__file__).resolve().parents[2] / 'data'


class FakeConnection(QObject):
    state_changed = pyqtSignal()

    def __init__(self, session):
        super().__init__()
        self.session = session
        self.connected = True
        self.can_transmit = True
        self._bench = BenchController(self)

    @pyqtProperty(QObject, constant=True)
    def bench(self):
        return self._bench


def _connection():
    channel = f'bench-{uuid.uuid4().hex}'
    session = BusSession(
        LiveSource(BusConfig('virtual', channel)), FrameDecoder(database=DbcDecoder(DATA / 'example.dbc'))
    )
    session.start()
    return FakeConnection(session), can.Bus(interface='virtual', channel=channel)


def frames(peer):
    return list(iter(lambda: peer.recv(timeout=0), None))


async def wait_until(predicate, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, 'timed out'
        await asyncio.sleep(0.01)


async def test_generators(qapp):
    connection, peer = _connection()
    bench = connection.bench
    try:
        assert 'EngineData.EngineSpeed' in bench.signal_targets and 'sine' in bench.waveforms
        assert bench.add_generator('EngineData.EngineSpeed', 'constant', '{"offset": 1200}') == ''
        assert 'Unknown waveform' in bench.add_generator('EngineData.EngineSpeed', 'zigzag', '{}')
        assert bench.start_generators() == '' and bench.generators_running
        await wait_until(lambda: any(frame.arbitration_id == 256 for frame in frames(peer)))
        assert bench.generators[0]['value'] == 1200
        assert len(bench.preview('sine', '{"period": 2}')) == 60 and bench.preview('nope', '{}') == []
        bench.stop_generators()
        assert not bench.generators_running and bench.generators[0]['target'] == 'EngineData.EngineSpeed'
    finally:
        bench.shutdown()
        peer.shutdown()
        connection.session.stop()


async def test_rules_banner_and_workspace(qapp):
    connection, peer = _connection()
    bench = connection.bench
    try:
        assert not bench.manipulation_active
        assert bench.add_rule('{"name": "drop", "action": "drop", "selector": "100"}') == ''
        assert 'Unknown action' in bench.add_rule('{"name": "x", "action": "explode"}')
        assert bench.manipulation_active and connection.session.manipulator is not None
        connection.session.send(can.Message(arbitration_id=0x100, is_extended_id=False, data=b'1'))
        connection.session.send(can.Message(arbitration_id=0x200, is_extended_id=False, data=b'2'))
        await asyncio.sleep(0.05)
        assert [frame.arbitration_id for frame in frames(peer)] == [0x200]
        assert bench.rules[0]['applied'] == 1
        bench.add_generator('EngineData.CoolantTemp', 'ramp', '{"amplitude": 50}')
        saved = bench.to_dict()
        assert saved['manipulation']['rules'][0]['name'] == 'drop' and saved['generators'][0]['kind'] == 'ramp'
        bench.clear_rules()
        assert not bench.manipulation_active and connection.session.manipulator is None
        assert bench.apply(saved) == []
        assert not bench.manipulation_active and bench.rules[0]['enabled'] is False  # Restored disabled
        bench.set_rule_enabled('drop', True)
        assert bench.manipulation_active
        assert 'restbus' in bench.set_protection_fault('EngineData', 'wrong_crc')
    finally:
        bench.shutdown()
        peer.shutdown()
        connection.session.stop()


async def test_nm_node(qapp):
    connection, peer = _connection()
    bench = connection.bench
    try:
        assert bench.nm_start('21', '521', 0.02, 0.1) == ''
        assert bench.nm_state == 'bus_sleep'
        bench.nm_request()
        await wait_until(lambda: bench.nm_state == 'normal_operation')
        assert any(frame.arbitration_id == 0x521 for frame in frames(peer)) and bench.nm_events
        assert 'byte' in bench.nm_start('1FF', '521', 0.02, 0.1)
    finally:
        bench.shutdown()
        peer.shutdown()
        connection.session.stop()


async def test_view_renders_without_warnings(qapp):
    os.environ.setdefault('QT_QUICK_CONTROLS_STYLE', 'CanExplorerStyle')
    connection, peer = _connection()
    engine = QQmlEngine()
    engine.addImportPath(str(get_res_path('.')))
    warnings = []
    engine.warnings.connect(lambda errors: warnings.extend(error.toString() for error in errors))
    try:
        connection.bench.add_generator('EngineData.EngineSpeed', 'sine', '{}')
        connection.bench.add_rule('{"name": "d", "action": "delay", "delay": 0.01}')
        component = QQmlComponent(engine)
        component.setData(
            b'import CanExplorer 1.0\nBenchView { width: 1300; height: 900 }', QUrl.fromLocalFile('/bench.qml')
        )
        view = component.createWithInitialProperties({'connection': connection})
        assert view is not None, component.errorString()
        await asyncio.sleep(0.1)
        assert warnings == []
        view.deleteLater()
    finally:
        connection.bench.shutdown()
        peer.shutdown()
        connection.session.stop()


async def test_with_a_restbus(qapp):
    from can_explorer.gui.restbus import RestbusController

    connection, peer = _connection()
    connection.restbus = RestbusController(connection)
    bench = connection.bench
    try:
        assert bench.protected_messages == []  # example.dbc has no E2E or SecOC
        assert 'no usable E2E' in bench.set_protection_fault('EngineData', 'wrong_crc')
        assert 'Unknown protection fault' in bench.set_protection_fault('EngineData', 'melt')
        assert bench.add_generator('EngineData.EngineSpeed', 'constant', '{"offset": 700}') == ''
        connection.restbus.set_enabled('EngineData', True)
        assert connection.restbus.start() == ''
        assert bench.start_generators() == ''
        await wait_until(lambda: connection.restbus._sim.by_name('EngineData').values['EngineSpeed'] == 700)
        assert bench.add_rule('{"name": "slow", "action": "min_cycle", "cycle": 0.5}') == ''  # Retimes the restbus
    finally:
        bench.shutdown()
        connection.restbus.shutdown()
        peer.shutdown()
        connection.session.stop()
