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
from tests.unit.waiting import wait_until as wait_by_deadline

EXAMPLES = Path(__file__).resolve().parents[3] / 'examples' / 'simulation'


async def wait_until(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, 'Timed out waiting for condition'
        await asyncio.sleep(0.02)


@pytest.fixture
def connection(qapp):
    manager = ConnectionManager()
    channel = f'simulation-{uuid.uuid4().hex}'
    manager.add_connection({'name': 'Sim', 'interface': 'VirtualBus', 'channel': channel})
    connection = manager.connections[0]
    yield connection, channel
    manager.close_all()


async def test_example_simulation(connection):
    connection, channel = connection
    simulation = connection.simulation
    assert simulation.load_script(QUrl.fromLocalFile(str(EXAMPLES / 'engine_simulation.py'))) == ''
    assert simulation.scripts[0]['nodes'] == 'Engine, Gearbox'
    assert simulation.start() == 'Connect before starting the simulation'
    connection.open()
    assert 'Load a signal database' not in simulation.start()  # Starts; sending fails until a database is loaded
    await wait_by_deadline(
        lambda: any(
            line['level'] == 'error' and 'Load a signal database' in line['text'] for line in simulation.console
        )
    )
    assert any(line['level'] == 'error' and 'Load a signal database' in line['text'] for line in simulation.console)
    simulation.stop()
    simulation.clear_console()
    connection.load_database(QUrl.fromLocalFile(str(EXAMPLES / 'vehicle.dbc')))
    assert simulation.start() == '' and simulation.running

    panel = simulation.panel
    engine_speed = panel.signal('EngineData.EngineSpeed')
    gear = panel.variable('gear')
    assert engine_speed.unit == 'rpm' and engine_speed.text == '–'
    assert simulation.set_variable('ignition', 'true') == ''
    assert simulation.set_variable('target_speed', '3000') == ''
    await wait_until(lambda: simulation.runtime.variables.get('gear') == 'Second')
    await wait_by_deadline(lambda: (panel._flush(), engine_speed.number > 2500)[1])
    assert engine_speed.number > 2500 and engine_speed.text.endswith(' rpm')
    assert gear.value == 'Second' and gear.text == 'Second'
    ignition = next(entry for entry in simulation.variables if entry['name'] == 'ignition')
    assert ignition['value'] == 'true' and not ignition['declared']  # The text set_variable accepts
    assert any('shifted to Second' in line['text'] for line in simulation.console)

    # OBD request from another bus participant, answered by the Gearbox node
    peer = can.Bus(interface='virtual', channel=channel)
    peer.send(can.Message(arbitration_id=0x7DF, is_extended_id=False, data=bytes([2, 1, 0x0D, 0, 0, 0, 0, 0])))
    await wait_until(lambda: any(f.message.arbitration_id == 0x7E8 for f in connection.session.trace))
    peer.shutdown()

    # Sending from panels
    assert panel.send('VehicleSpeed', {'WheelSpeed': 12}) == ''
    assert 'Unknown message' in panel.send('Nope', {})
    assert panel.send_raw('123', '01 02') == ''
    assert 'Invalid hex' in panel.send_raw('xyz', '')
    panel.log('hello')
    assert simulation.console[-1]['source'] == 'panel' and simulation.console[-1]['text'] == 'hello'

    connection.close()
    assert not simulation.running


async def test_database_loaded_while_running_restarts_the_simulation(connection):
    connection, _ = connection
    simulation = connection.simulation
    simulation.load_script(QUrl.fromLocalFile(str(EXAMPLES / 'engine_simulation.py')))
    connection.open()
    assert simulation.start() == ''
    await wait_by_deadline(lambda: any('Load a signal database' in line['text'] for line in simulation.console))
    assert any('Load a signal database' in line['text'] for line in simulation.console)
    connection.load_database(QUrl.fromLocalFile(str(EXAMPLES / 'vehicle.dbc')))
    assert simulation.running
    assert any('Signal database changed: restarting' in line['text'] for line in simulation.console)
    simulation.clear_console()
    simulation.set_variable('ignition', 'true')
    simulation.set_variable('target_speed', '3000')
    await wait_until(lambda: simulation.runtime.variables.get('gear') == 'Second')
    assert not any(line['level'] == 'error' for line in simulation.console)
    connection.unload_database()  # Restarted again: the nodes now report the missing database
    await wait_by_deadline(lambda: any(line['level'] == 'error' for line in simulation.console))
    assert simulation.running and any(line['level'] == 'error' for line in simulation.console)
    simulation.stop()


async def test_scripts_and_panels_management(connection, tmp_path):
    connection, _ = connection
    simulation = connection.simulation
    broken = tmp_path / 'broken.py'
    broken.write_text('import nothing_like_this\n')
    error = simulation.load_script(QUrl.fromLocalFile(str(broken)))
    assert 'ModuleNotFoundError' in error and simulation.scripts[0]['error'] == error
    broken.write_text('from can_explorer.scripting import Node\nclass Fixed(Node):\n    pass\n')
    assert simulation.reload_script(0) == '' and simulation.scripts[0]['nodes'] == 'Fixed'
    simulation.remove_script(0)
    assert simulation.scripts == []
    assert simulation.add_panel(QUrl.fromLocalFile(str(EXAMPLES / 'engine_panel.qml'))) == ''
    assert simulation.add_panel(QUrl.fromLocalFile(str(EXAMPLES / 'engine_panel.qml'))) == ''  # Not twice
    assert [panel['name'] for panel in simulation.panels] == ['engine_panel']
    assert 'Not a QML file' in simulation.add_panel(QUrl.fromLocalFile(str(broken)))
    simulation.remove_panel(0)
    assert simulation.panels == []
    assert simulation.set_variable('', '1') == 'Enter a variable name'
    simulation.set_variable('mode', '0x10')
    simulation.set_variable('ratio', '1.5')
    simulation.set_variable('label', 'eco')
    assert simulation.runtime.variables.get('mode') == 16
    assert simulation.runtime.variables.get('ratio') == 1.5
    assert simulation.runtime.variables.get('label') == 'eco'


RVC_EXAMPLE = EXAMPLES.parent / 'rvc'


@pytest.fixture
def engine(qapp):
    """A QML engine with the application's controls style, collecting warnings; it outlives the test's items."""
    os.environ.setdefault('QT_QUICK_CONTROLS_STYLE', 'CanExplorerStyle')
    engine = QQmlEngine()
    engine.addImportPath(str(get_res_path('.')))
    engine.collected_warnings = []
    engine.warnings.connect(lambda errors: engine.collected_warnings.extend(error.toString() for error in errors))
    return engine


async def test_rvc_example_and_its_panel(connection, engine):
    """The RV-C example: the panel loads, its controls steer the nodes and its watches keep the instances apart."""
    connection, _ = connection
    simulation = connection.simulation
    connection.open()
    connection.load_database(QUrl.fromLocalFile(str(RVC_EXAMPLE / 'rvc.dbc')))
    assert simulation.load_script(QUrl.fromLocalFile(str(RVC_EXAMPLE / 'rv_simulation.py'))) == ''
    assert simulation.add_panel(QUrl.fromLocalFile(str(RVC_EXAMPLE / 'rv_panel.qml'))) == ''

    component = QQmlComponent(engine, QUrl.fromLocalFile(str(RVC_EXAMPLE / 'rv_panel.qml')))
    item = component.createWithInitialProperties({'panel': simulation.panel})
    assert item is not None, component.errorString()

    panel = simulation.panel
    fresh = panel.signal('TANK_STATUS.relative_level', {'instance': 'fresh water'})
    grey = panel.signal('TANK_STATUS.relative_level', {'instance': 'gray waste'})
    light = panel.signal('DC_DIMMER_STATUS_3.operating_status_brightness', {'instance': 2})
    voltage = item.property('voltage')
    assert voltage is panel.signal('DC_SOURCE_STATUS_1.dc_voltage', {'instance': 'main house battery bank'})

    simulation.set_variable('lights', '50')
    simulation.set_variable('pump', 'true')
    assert simulation.start() == ''

    def settled():
        panel._flush()
        return fresh.value is not None and grey.value is not None and light.value is not None and voltage.value

    await wait_by_deadline(settled)
    assert fresh.number == 80 and grey.number == 30  # 120 of 150 L and 30 of 100 L: not mixed up by instance
    assert light.number == 50
    assert 12 < voltage.number < 13.2  # The lights and the pump draw from the battery
    assert not any(line['level'] == 'error' for line in simulation.console)
    assert engine.collected_warnings == []
    simulation.stop()


def test_frequent_variables_and_log_lines_reach_the_view_in_batches(connection):
    connection, _ = connection
    simulation = connection.simulation
    changes = []
    simulation.variables_changed.connect(lambda: changes.append(1))
    for step in range(50):  # A script setting a variable at every step
        simulation.runtime.variables['speed'] = step
        simulation.log_line('info', 'Plant', f'step {step}')
    assert changes == []  # Not one refresh of the view per value
    rows, console = simulation.variable_rows, simulation.console_rows
    assert simulation._variables_timer.isActive() and console.count == 0
    simulation._variables_timer.timeout.emit()  # The interval is over (this loop runs no Qt timers)
    console.flush()
    assert len(changes) == 1 and console.count == 50
    speed = next(row for row in rows.rows() if row['name'] == 'speed')
    assert speed['value'] == '49'
    assert [line['text'] for line in simulation.console][-1] == 'step 49'
    simulation.clear_console()
    assert console.count == 0 and simulation.console == []


def test_frames_are_decoded_for_panels_only_once_a_panel_watches_a_signal(connection):
    connection, _ = connection
    simulation = connection.simulation
    listeners = connection.session._listeners
    assert not any(listener.callback == simulation.panel.on_message for listener in listeners)
    simulation.panel.signal('EngineData.EngineSpeed')
    simulation.panel.signal('EngineData.CoolantTemp')
    assert sum(listener.callback == simulation.panel.on_message for listener in listeners) == 1
