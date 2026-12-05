"""The Measurement setup tool: the graph of the open connections, edits through it changing the same settings as the
other views, recording blocks running next to the main recording, workspaces, and the view without QML warnings."""

import asyncio
import os
import uuid
from pathlib import Path

import can
import pytest
from PyQt6.QtCore import QUrl
from PyQt6.QtQml import QQmlComponent, QQmlEngine

from can_explorer.gui.connection_manager import ConnectionManager
from can_explorer.util.gui import get_res_path
from tests.unit.waiting import wait_until

EXAMPLES = Path(__file__).resolve().parents[3] / 'examples' / 'simulation'


@pytest.fixture
def manager(qapp):
    manager = ConnectionManager()
    yield manager
    manager.close_all()


def _add(manager, name):
    channel = f'setup-{uuid.uuid4().hex}'
    manager.add_connection({'name': name, 'interface': 'VirtualBus', 'channel': channel})
    connection = manager.connections[-1]
    connection.open()
    return connection, can.Bus(interface='virtual', channel=channel)


def _nodes(manager):
    return {node['id']: node for node in manager.measurement_setup.graph['nodes']}


async def test_graph_and_edits_through_it(manager, tmp_path):
    powertrain, peer = _add(manager, 'Powertrain')
    body, body_peer = _add(manager, 'Body')
    setup = manager.measurement_setup
    try:
        powertrain.load_database(QUrl.fromLocalFile(str(EXAMPLES / 'vehicle.dbc')))
        assert powertrain.simulation.load_script(QUrl.fromLocalFile(str(EXAMPLES / 'engine_simulation.py'))) == ''
        assert manager.gateway.add_rule({'source': 'Powertrain', 'destination': 'Body', 'filter': '100'}) == ''

        # Two recordings at once: the main one unfiltered, a block with its own filter
        powertrain.start_recording(QUrl.fromLocalFile(str(tmp_path / 'all.asc')))
        url = QUrl.fromLocalFile(str(tmp_path / 'engine.asc'))
        assert setup.add_recording(0, url, {'name': 'Engine', 'filter': '100-1FF'}) == ''
        assert 'Invalid filter' in setup.add_recording(0, url, {'name': 'Bad', 'filter': 'zz'})
        for can_id in (0x100, 0x200, 0x150):
            peer.send(can.Message(arbitration_id=can_id, is_extended_id=False, data=b'\x01'))
        assert await wait_until(lambda: powertrain.session.trace.total == 3)

        nodes = _nodes(manager)
        main, block = nodes['c0:recording:main'], nodes['c0:recording:block:0']
        assert main['active'] and block['active'] and main['detail'] == 'all.asc, every frame'
        assert block['detail'] == 'engine.asc, filter 100-1FF' and powertrain.recording_blocks[0]['frames'] == 2
        assert any(node['kind'] == 'sender' and node['label'] == 'Engine' for node in nodes.values())
        assert nodes['gateway:0']['connection'] == 1
        assert nodes['c1:source']['label'] == 'Body'

        # Edits change the settings the other views show
        assert setup.set_filter('c0:filter', '100 200') == ''
        assert powertrain.filter_text == '100 200'
        assert setup.set_filter('c0:filter', 'zz') != ''
        assert setup.set_filter('c0:recording:block:0', '150') == ''
        assert powertrain.recording_blocks[0]['filter'] == '150'
        assert setup.toggle('gateway:0') == '' and not manager.gateway.rules[0]['enabled']
        assert setup.toggle('c0:recording:block:0') == '' and not powertrain.recording_blocks[0]['active']
        assert setup.toggle('c0:recording:block:0') == '' and powertrain.recording_blocks[0]['active']
        assert powertrain.recording_blocks[0]['file'] == 'engine_2.asc'  # The first file is kept
        assert setup.toggle('c0:recording:main') == '' and not powertrain.recording
        assert setup.toggle('c0:recording:main') == 'record'  # The record dialog asks for a file
        assert setup.toggle('c0:sender:node:engine_simulation.py:Engine') == '' and powertrain.simulation.running
        assert setup.toggle('c0:sender:node:engine_simulation.py:Engine') == ''
        assert not powertrain.simulation.running

        opened = []
        setup.open_requested.connect(lambda tool, index, page: opened.append((tool, index, page)))
        setup.open('gateway:0')
        setup.open('c1:filter')
        setup.open('c0:recording:main')
        assert opened == [('gateway', -1, ''), ('', 1, 'trace'), ('record', 0, '')]

        setup.remove('c0:recording:block:0')
        assert powertrain.recording_blocks == [] and 'c0:recording:block:0' not in _nodes(manager)
    finally:
        peer.shutdown()
        body_peer.shutdown()


async def test_recording_blocks_and_gateway_rules_in_workspaces(manager, tmp_path):
    powertrain, peer = _add(manager, 'Powertrain')
    body, body_peer = _add(manager, 'Body')
    try:
        assert (
            powertrain.add_recording_block(
                {
                    'name': 'Faults',
                    'path': str(tmp_path / 'logs' / 'faults.blf'),
                    'filter': '7E8',
                    'trigger': True,
                    'start': '7E0',
                    'pre': 1,
                    'post': 2,
                }
            )
            == ''
        )
        assert manager.gateway.add_rule({'source': 'Powertrain', 'destination': 'Body', 'filter': '100'}) == ''
        workspace = tmp_path / 'setup.cxw'
        assert manager.save_workspace(QUrl.fromLocalFile(str(workspace)), 0) == ''
    finally:
        peer.shutdown()
        body_peer.shutdown()
    text = workspace.read_text()
    assert '"logs/faults.blf"' in text and '"gateway"' in text
    assert manager.open_workspace(QUrl.fromLocalFile(str(workspace))) == ''
    blocks = manager.connections[0].recording_blocks
    assert blocks[0]['name'] == 'Faults' and blocks[0]['trigger'] == '7E0' and not blocks[0]['active']
    assert Path(blocks[0]['path']) == tmp_path / 'logs' / 'faults.blf'
    rules = manager.gateway.rules
    assert len(rules) == 1 and rules[0]['filter'] == '100' and not manager.gateway.running


async def test_view_renders_without_warnings(manager):
    os.environ.setdefault('QT_QUICK_CONTROLS_STYLE', 'CanExplorerStyle')
    connection, peer = _add(manager, 'Bus')
    engine = QQmlEngine()
    engine.addImportPath(str(get_res_path('.')))
    engine.rootContext().setContextProperty('connectionManager', manager)
    warnings = []
    engine.warnings.connect(lambda errors: warnings.extend(error.toString() for error in errors))
    try:
        component = QQmlComponent(engine)
        component.setData(
            b'import CanExplorer 1.0\nMeasurementSetupView { width: 1300; height: 800 }', QUrl.fromLocalFile('/m.qml')
        )
        view = component.create()
        assert view is not None, component.errorString()
        await asyncio.sleep(0.1)
        assert warnings == []
        assert manager.measurement_setup.active
        view.deleteLater()
    finally:
        peer.shutdown()
