"""The signal mode of the transmit panel: rows sent once, cyclically, in bursts and by key; multiplexed messages;
rows kept across database changes and saved in workspaces; the panel rendering without QML warnings."""

import asyncio
import os
import uuid

import can
import pytest
from PyQt6.QtCore import QUrl
from PyQt6.QtQml import QQmlComponent, QQmlEngine

from can_explorer.gui.connection_manager import ConnectionManager
from can_explorer.util.gui import get_res_path
from tests.unit.waiting import wait_until


@pytest.fixture
def manager(qapp):
    manager = ConnectionManager()
    yield manager
    manager.close_all()


def _open(manager, data_dir, database='example.dbc'):
    channel = f'generator-{uuid.uuid4().hex}'
    manager.add_connection({'name': 'Bus', 'interface': 'VirtualBus', 'channel': channel})
    connection = manager.connections[-1]
    connection.load_database(QUrl.fromLocalFile(str(data_dir / database)))
    connection.open()
    return connection, can.Bus(interface='virtual', channel=channel)


def _received(peer):
    return list(iter(lambda: peer.recv(timeout=0), None))


async def test_send_once_burst_cycle_and_keys(manager, data_dir):
    connection, peer = _open(manager, data_dir)
    generator = connection.generator
    try:
        assert 'EngineData' in generator.messages
        assert 'No message' in generator.add_row('Nope')
        assert generator.add_row('EngineData') == ''
        assert generator.set_value(0, 'EngineSpeed', '1000') == ''
        assert generator.set_value(0, 'GearPosition', 'Second') == ''
        assert 'outside' in generator.set_value(0, 'EngineSpeed', '99999')
        row = generator.rows[0]
        assert row['data'].startswith('A0 0F') and row['fields'][2]['value'] == 'Second'

        assert generator.send_once(0) == ''
        await asyncio.sleep(0.05)
        frames = _received(peer)
        assert len(frames) == 1 and frames[0].arbitration_id == 0x100 and bytes(frames[0].data[:2]) == b'\xa0\x0f'

        assert generator.set_burst(0, 5) == ''
        assert generator.send_burst(0) == ''
        await asyncio.sleep(0.05)
        assert len(_received(peer)) == 5

        assert generator.set_key(0, 'f5') == '' and generator.keys == ['F5']
        assert 'not a key' in generator.set_key(0, 'Ctrl+')
        assert generator.send_key('F5') == ''
        await asyncio.sleep(0.05)
        assert len(_received(peer)) == 1

        assert generator.set_cycle(0, 10) == ''
        assert generator.start_cycle(0) == '' and generator.rows[0]['cycling']
        await asyncio.sleep(0.1)
        assert generator.set_value(0, 'GearPosition', 'First') == ''  # Applies to the next frames
        received = []
        assert await wait_until(
            lambda: received.extend(_received(peer)) or any(f.data[3] & 0x0F == 1 for f in received)
        )
        generator.stop_cycle(0)
        assert not generator.rows[0]['cycling'] and connection.periodic_count == 0
        generator.remove_row(0)
        assert generator.rows == [] and generator.keys == []
    finally:
        peer.shutdown()


async def test_counters_and_multiplexed_pages(manager, data_dir):
    connection, peer = _open(manager, data_dir, 'reverse.dbc')
    generator = connection.generator
    try:
        assert generator.add_row('Powertrain') == '' and generator.add_row('Battery') == ''
        assert generator.set_role(0, 'Checksum', 'checksum') == ''
        assert generator.set_burst(0, 3) == '' and generator.send_burst(0) == ''
        assert generator.set_page(1, 2) == '' and generator.set_value(1, 'CellA2', '3.3') == ''
        assert 'no page' in generator.set_page(1, 9)
        assert generator.send_once(1) == ''
        await asyncio.sleep(0.05)
        frames = _received(peer)
        counters = [frame.data[1] & 0x0F for frame in frames if frame.arbitration_id == 0x123]
        assert counters == [0, 1, 2]
        battery = next(frame for frame in frames if frame.arbitration_id == 0x600)
        assert battery.data[0] == 2 and int.from_bytes(battery.data[1:3], 'little') == 3300
        assert [field['name'] for field in generator.rows[1]['fields']][:3] == ['CellGroup', 'CellA2', 'CellB2']
    finally:
        peer.shutdown()


async def test_rows_follow_the_database_and_workspaces(manager, data_dir, tmp_path):
    connection, peer = _open(manager, data_dir)
    generator = connection.generator
    try:
        generator.add_row('EngineData')
        generator.set_value(0, 'GearPosition', 'First')
        generator.set_key(0, 'F6')
        connection.unload_database()
        assert generator.rows == [] and 'No message EngineData' in generator.problems[0]
        connection.load_database(QUrl.fromLocalFile(str(data_dir / 'example.dbc')))
        assert generator.rows[0]['key'] == 'F6' and generator.problems == []  # Made again
        workspace = tmp_path / 'generator.cxw'
        assert manager.save_workspace(QUrl.fromLocalFile(str(workspace)), 0) == ''
    finally:
        peer.shutdown()
    assert manager.open_workspace(QUrl.fromLocalFile(str(workspace))) == ''
    row = manager.connections[0].generator.rows[0]
    assert row['message'] == 'EngineData' and row['key'] == 'F6' and row['fields'][2]['value'] == 'First'


async def test_panel_renders_without_warnings(manager, data_dir):
    os.environ.setdefault('QT_QUICK_CONTROLS_STYLE', 'CanExplorerStyle')
    connection, peer = _open(manager, data_dir, 'reverse.dbc')
    engine = QQmlEngine()
    engine.addImportPath(str(get_res_path('.')))
    warnings = []
    engine.warnings.connect(lambda errors: warnings.extend(error.toString() for error in errors))
    try:
        connection.generator.add_row('Battery')
        connection.generator.add_row('Powertrain')
        component = QQmlComponent(engine)
        component.setData(
            b'import CanExplorer 1.0\nTransmitPanel { width: 1400; signalMode: true; expanded: 0 }',
            QUrl.fromLocalFile('/t.qml'),
        )
        panel = component.createWithInitialProperties({'connection': connection})
        assert panel is not None, component.errorString()
        await asyncio.sleep(0.1)
        panel.setProperty('expanded', 1)
        await asyncio.sleep(0.05)
        panel.setProperty('signalMode', False)
        await asyncio.sleep(0.05)
        assert warnings == []
        panel.deleteLater()
    finally:
        peer.shutdown()
