"""Declared variables, bindings and HIL I/O in the application: the simulation controller's slots, the HIL I/O tool,
recordings, workspaces and the in-app MCP server's stores."""

import time
import uuid

import can
import pytest
from PyQt6.QtCore import QUrl

from can_explorer.core.hil.variables import VariableDeclaration, save_declarations
from can_explorer.core.logs.log_formats import mf4_available
from can_explorer.gui.connection_manager import ConnectionManager
from tests.unit.waiting import wait_until


@pytest.fixture
def manager(qapp):
    manager = ConnectionManager()
    yield manager
    manager._hil_io.shutdown()
    manager.close_all()


def _open(manager, data_dir):
    channel = f'hil-{uuid.uuid4().hex}'
    manager.add_connection({'name': 'Bus', 'interface': 'VirtualBus', 'channel': channel})
    connection = manager.connections[-1]
    connection.load_database(QUrl.fromLocalFile(str(data_dir / 'example.dbc')))
    connection.open()
    return connection, can.Bus(interface='virtual', channel=channel)


async def test_declaring_and_setting_variables(manager, data_dir, tmp_path):
    connection, peer = _open(manager, data_dir)
    simulation = connection.simulation
    try:
        assert simulation.declare_variable({'name': 'Bench::KL30', 'type': 'float', 'unit': 'V', 'minimum': '0',
                                            'maximum': '16', 'initial': '12'}) == ''  # fmt: skip
        assert simulation.declare_variable({'name': 'Bench::Mode', 'type': 'enum', 'values': '0=Off, 1=Run'}) == ''
        assert simulation.declare_variable({'name': 'Bench::Label', 'type': 'string', 'initial': '42'}) == ''
        assert simulation.declare_variable({'name': 'Measured', 'type': 'float', 'read_only': True}) == ''
        assert 'not a variable name' in simulation.declare_variable({'name': 'bad name', 'type': 'float'})
        assert 'enum needs value names' in simulation.declare_variable({'name': 'x', 'type': 'enum'})
        assert simulation.runtime.variables['Bench::Label'] == '42'  # Texts stay texts
        assert simulation.set_variable('Bench::Mode', 'Run') == ''
        assert simulation.runtime.variables['Bench::Mode'] == 1
        assert 'above the maximum 16 V' in simulation.set_variable('Bench::KL30', '20')
        assert 'read-only' in simulation.set_variable('Measured', '1')
        simulation.panel.set_variable('Measured', 2.0)  # Refused, logged
        assert any('read-only' in line['text'] for line in simulation.console)
        entries = {entry['name']: entry for entry in simulation.variables}
        assert entries['Bench::KL30']['value'] == '12 V' and entries['Bench::KL30']['range'] == '0 … 16'
        assert entries['Bench::Mode']['value'] == 'Run (1)' and entries['Bench::KL30']['namespace'] == 'Bench'
        assert simulation.panel.variable('Bench::KL30').unit == 'V'
        # Renaming keeps one declaration
        renamed = {'previous_name': 'Measured', 'name': 'Bench::Measured', 'type': 'float'}
        assert simulation.declare_variable(renamed) == ''
        assert 'Measured' not in simulation.runtime.variables.declarations
        # Export and import (also CANoe .vsysvar)
        exported = tmp_path / 'vars.json'
        assert simulation.export_declarations(QUrl.fromLocalFile(str(exported))) == ''
        simulation.remove_declaration('Bench::KL30')
        assert simulation.import_declarations(QUrl.fromLocalFile(str(exported))) == ''
        assert 'Bench::KL30' in simulation.runtime.variables.declarations
        assert 'Cannot read' in simulation.import_declarations(QUrl.fromLocalFile(str(tmp_path / 'none.vsysvar')))
    finally:
        peer.shutdown()


async def test_plotting_variables(manager, data_dir):
    connection, peer = _open(manager, data_dir)
    simulation = connection.simulation
    try:
        simulation.declare_variable({'name': 'speed', 'type': 'float', 'unit': 'km/h'})
        simulation.plot_variable('speed', True)
        tracker = connection.session.signals
        assert 'var:speed' in tracker.external and tracker.series['var:speed'].unit == 'km/h'
        simulation.set_variable('speed', '50')
        assert len(tracker.series['var:speed']) == 2  # The value when plotting started, and the change
        assert next(e for e in simulation.variables if e['name'] == 'speed')['plotted']
        simulation.plot_variable('speed', False)
        assert 'var:speed' not in tracker.series
    finally:
        peer.shutdown()


async def test_bindings_between_bus_variables_and_hil_io(manager, data_dir):
    connection, peer = _open(manager, data_dir)
    simulation, hil = connection.simulation, manager.hil_io
    try:
        assert hil.open_device('sim', 'simulated', '', '') == ''
        assert await wait_until(lambda: hil.is_open and not hil.busy)
        assert 'not JSON' in hil.open_device('x', 'simulated', '', '{nope')
        simulation.declare_variable({'name': 'rpm', 'type': 'float', 'maximum': '10000'})
        assert simulation.add_binding('EngineData.EngineSpeed', 'var:rpm', '', '', '', 'engine') == ''
        assert simulation.add_binding('var:rpm', 'io:sim/ao0', '0.001', '', '', '') == ''
        assert simulation.add_binding('io:sim/ai0', 'var:volts', '', '', '0:0, 10:100', '') == ''
        assert 'x:y' in simulation.add_binding('var:a', 'var:b', '', '', '1', '')
        assert 'feed itself' in simulation.add_binding('var:a', 'var:a', '', '', '', '')
        assert 'var:rpm' in simulation.binding_endpoints and 'io:sim/ao0' in simulation.binding_endpoints
        assert 'EngineData.EngineSpeed' in simulation.binding_endpoints
        problems = simulation.binding_problems
        assert problems == ['io:sim/ai0 → var:volts: variable volts is not declared'], problems
        assert [flow['via'] for flow in simulation.value_flows] == ['binding'] * 3
        assert simulation.start() == ''
        peer.send(can.Message(arbitration_id=0x100, is_extended_id=False, data=bytes([0x40, 0x1F, 0, 0, 0, 0, 0, 0])))
        assert await wait_until(lambda: simulation.runtime.variables.get('rpm') == 2000.0)
        assert await wait_until(lambda: simulation.runtime.variables.get('volts') == pytest.approx(20.0))
        bindings = simulation.bindings
        assert bindings[0]['writes'] >= 1 and bindings[1]['conversion'] == '× 0.001 + 0'
        assert bindings[2]['conversion'] == 'table 0:0 10:100'
        simulation.set_binding_enabled(1, False)
        assert not simulation.bindings[1]['enabled']
        simulation.remove_binding(2)
        assert len(simulation.bindings) == 2
        simulation.stop()
    finally:
        peer.shutdown()


async def test_restbus_takes_bound_signals_it_sends(manager, data_dir):
    connection, peer = _open(manager, data_dir)
    simulation = connection.simulation
    try:
        from can_explorer.core.bench.generators import Target

        assert simulation._write_signal(Target('EngineData', 'EngineSpeed'), 1.0) is False  # Restbus not running
    finally:
        peer.shutdown()


@pytest.mark.skipif(not mf4_available(), reason='needs asammdf (mf4 extra)')
async def test_variables_and_io_values_go_into_mf4_recordings(manager, data_dir, tmp_path):
    from asammdf import MDF

    connection, peer = _open(manager, data_dir)
    simulation, hil = connection.simulation, manager.hil_io
    path = tmp_path / 'bench.mf4'
    try:
        hil.manager.open('sim', 'simulated')
        simulation.declare_variable({'name': 'KL30', 'type': 'float', 'unit': 'V'})
        connection.start_recording(QUrl.fromLocalFile(str(path)))
        assert connection.session.recorder is not None
        peer.send(can.Message(arbitration_id=0x100, is_extended_id=False, data=bytes(8)))
        assert await wait_until(lambda: connection.session.trace.total >= 1)
        time.sleep(0.01)
        simulation.set_variable('KL30', '13.5')
        hil.manager.write('sim', 'ao1', 4.0, wait=True)
        hil.manager.poll_sync()
        connection.stop_recording()
    finally:
        peer.shutdown()
    with MDF(str(path)) as mdf:
        assert list(mdf.get('var:KL30').samples) == [13.5] and mdf.get('var:KL30').unit == 'V'
        assert 4.0 in list(mdf.get('io:sim/ai1').samples) and mdf.get('io:sim/ai1').unit == 'V'
        assert list(mdf.get('io:sim/ao1').samples) == [4.0]  # The written output, too


async def test_workspace_keeps_variables_bindings_and_io_devices(manager, data_dir, tmp_path):
    connection, peer = _open(manager, data_dir)
    simulation = connection.simulation
    try:
        manager.hil_io.manager.open('bench', 'simulated')
        simulation.declare_variable({'name': 'Bench::KL15', 'type': 'bool', 'initial': 'true'})
        simulation.add_binding('var:Bench::KL15', 'io:bench/do0', '', '', '', 'ignition')
        simulation.plot_variable('Bench::KL15', True)
        workspace = tmp_path / 'hil.cxw'
        assert manager.save_workspace(QUrl.fromLocalFile(str(workspace)), 0) == ''
    finally:
        peer.shutdown()
    manager.hil_io.manager.close_all()
    assert manager.open_workspace(QUrl.fromLocalFile(str(workspace))) == ''
    restored = manager.connections[0].simulation
    assert restored.runtime.variables['Bench::KL15'] is True
    assert [(b['source'], b['target'], b['name']) for b in restored.bindings] == [
        ('var:Bench::KL15', 'io:bench/do0', 'ignition')
    ]
    assert 'var:Bench::KL15' in manager.connections[0].session.signals.external
    assert list(manager.hil_io.manager.devices) == ['bench']
    import json

    data = json.loads(workspace.read_text())
    assert data['io'] == [{'alias': 'bench', 'driver': 'simulated', 'device_id': '', 'options': {}}]
    assert not any(signal['key'].startswith('var:') for signal in data['connections'][0]['signals'])


async def test_vsysvar_import_in_the_gui(manager, data_dir, tmp_path):
    connection, peer = _open(manager, data_dir)
    try:
        path = tmp_path / 'bench.vsysvar'
        path.write_text(
            '<systemvariables><namespace name="Bench"><variable name="KL30" type="float" unit="V" '
            'struct="x"/><variable name="S" type="struct"/></namespace></systemvariables>'
        )
        problems = connection.simulation.import_declarations(QUrl.fromLocalFile(str(path)))
        assert 'struct' in problems and 'Bench::KL30' in connection.simulation.runtime.variables.declarations
        json_path = save_declarations([VariableDeclaration('A', 'int')], tmp_path / 'a.json')
        assert connection.simulation.import_declarations(QUrl.fromLocalFile(str(json_path))) == ''
    finally:
        peer.shutdown()


async def test_in_app_mcp_server_uses_the_connection_variables_and_the_hil_devices(manager, data_dir, monkeypatch):
    pytest.importorskip('mcp')
    connection, peer = _open(manager, data_dir)
    captured = {}

    class FakeServer:
        def __init__(self, service):
            captured['service'] = service

    import can_explorer.mcp.http_server as http_server

    monkeypatch.setattr(http_server, 'InAppMcpServer', FakeServer)
    monkeypatch.setattr('asyncio.ensure_future', lambda coroutine: coroutine.close())
    try:
        assert connection.mcp_server.start('read-only') == ''
        service = captured['service']
        assert service.variables is connection.simulation.runtime.variables
        assert service.io is manager.hil_io.manager
    finally:
        peer.shutdown()
