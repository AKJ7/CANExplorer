"""The State tracker view of a connection: rows fed live and from the trace, the readout and edge jumps on the
cursors of the signal plots, drawing, workspaces, and the view loading without QML warnings."""

import asyncio
import os
import uuid

import can
import pytest
from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QColor, QImage, QPainter
from PyQt6.QtQml import QQmlComponent, QQmlEngine

from can_explorer.gui.connection_manager import ConnectionManager
from can_explorer.gui.signal_plot import register_qml_types
from can_explorer.gui.state_tracker import StateTrackerPlot
from can_explorer.gui.state_tracker import register_qml_types as register_state_tracker
from can_explorer.util.gui import get_res_path
from tests.unit.waiting import wait_until


@pytest.fixture
def manager(qapp):
    manager = ConnectionManager()
    yield manager
    manager.close_all()


def _open(manager, data_dir):
    channel = f'state-{uuid.uuid4().hex}'
    manager.add_connection({'name': 'Bus', 'interface': 'VirtualBus', 'channel': channel})
    connection = manager.connections[-1]
    connection.load_database(QUrl.fromLocalFile(str(data_dir / 'example.dbc')))
    connection.open()
    return connection, can.Bus(interface='virtual', channel=channel)


def _engine(gear):
    return can.Message(arbitration_id=0x100, is_extended_id=False, data=bytes([0, 0, 0, gear, 0, 0, 0, 0]))


async def test_rows_live_and_from_the_trace(manager, data_dir):
    connection, peer = _open(manager, data_dir)
    tracker = connection.state_tracker
    try:
        for gear in (0, 0, 1, 1, 2):
            peer.send(_engine(gear))
            await asyncio.sleep(0.03)  # Distinct timestamps: time.time() ticks every ~16 ms on Windows (Python < 3.13)
        assert await wait_until(lambda: connection.session.trace.total == 5)
        # Added after the frames: filled from the trace
        assert tracker.add_row('signal', 'EngineData.GearPosition', 'Gear') == ''
        assert tracker.add_row('message', 'EngineData', '') == ''
        assert 'needs a target' in tracker.add_row('condition', ' ', '')
        assert 'No message' in tracker.add_row('signal', 'Nope.Signal', '')  # Kept, with its problem
        assert tracker.count == 3 and 'EngineData.GearPosition' in tracker.signal_targets
        tracker.remove_row(2)
        assert len(tracker.tracker.edges(0)) == 2 and len(tracker.tracker.edges(1)) == 5

        peer.send(_engine(0))  # Live
        assert await wait_until(lambda: len(tracker.tracker.edges(0)) == 3)

        view = connection.plot_view
        times = tracker.tracker.edges(0)
        view.set_cursor(0, float(times[0]) - 0.001)
        assert tracker.jump(0, 0, True) == '' and view.cursor(0) == pytest.approx(float(times[0]))
        assert tracker.jump(0, 1, True) == '' and view.cursor(1) == pytest.approx(float(times[0]))
        assert tracker.jump(0, 1, True) == '' and view.cursor(1) == pytest.approx(float(times[1]))
        rows = tracker.rows
        assert rows[0]['title'] == 'Gear' and rows[0]['c1'] == 'First' and rows[0]['c2'] == 'Second'
        assert rows[0]['edges'] == 2 and 'ms' in rows[0]['span']
        assert 'No further edge' in tracker.jump(0, 0, True) or tracker.jump(0, 0, True) == ''

        # The plot follows the tracker's data even without plotted signals
        start, end = view.time_range()
        assert start < float(times[-1]) <= end

        # Drawing: bands and ticks
        plot = StateTrackerPlot()
        plot.view = view
        plot.controller = tracker
        plot.palette = [QColor('red'), QColor('lime')]
        plot.text_color = QColor('white')
        plot.setWidth(600)
        plot.setHeight(120)
        view.fit_all()
        image = QImage(600, 120, QImage.Format.Format_ARGB32)
        image.fill(0)
        painter = QPainter(image)
        plot.paint(painter)
        painter.end()
        colours = [QColor(image.pixel(x, y)) for x in range(170, 600) for y in range(0, 76)]
        assert sum(1 for colour in colours if colour.red() > 150 and colour.green() < 100) > 50  # Gear bands
        assert sum(1 for colour in colours if colour.green() > 200 and colour.red() < 100) >= 5  # Message ticks
        assert plot.row_at(10) == 0 and plot.row_at(50) == 1 and plot.row_at(500) == -1

        connection.clear()
        assert len(tracker.tracker.edges(1)) == 0 and tracker.count == 2
    finally:
        peer.shutdown()


async def test_rows_follow_the_database_and_variables(manager, data_dir):
    connection, peer = _open(manager, data_dir)
    tracker = connection.state_tracker
    try:
        connection.simulation.runtime.variables.set('ignition', False)
        assert tracker.add_row('variable', 'ignition', '') == ''
        assert 'ignition' in tracker.variable_targets
        peer.send(_engine(1))
        assert await wait_until(lambda: connection.session.trace.total == 1)
        connection.simulation.runtime.variables.set('ignition', True)
        assert tracker.add_row('signal', 'EngineData.GearPosition', '') == ''
        assert tracker.tracker.value_at(0, tracker.tracker.newest) == 'true'
        connection.unload_database()
        assert 'database' in tracker.tracker.problem(1)
        connection.load_database(QUrl.fromLocalFile(str(data_dir / 'example.dbc')))
        assert not tracker.tracker.problem(1) and len(tracker.tracker.series(1)[0]) == 1  # Read again
    finally:
        peer.shutdown()


async def test_rows_saved_in_workspaces(manager, data_dir, tmp_path):
    connection, peer = _open(manager, data_dir)
    try:
        connection.state_tracker.add_row('signal', 'EngineData.GearPosition', 'Gear')
        connection.state_tracker.add_row('bus_off', '', '')
        workspace = tmp_path / 'state.cxw'
        assert manager.save_workspace(QUrl.fromLocalFile(str(workspace)), 0) == ''
    finally:
        peer.shutdown()
    assert manager.open_workspace(QUrl.fromLocalFile(str(workspace))) == ''
    rows = manager.connections[0].state_tracker.rows
    assert [row['title'] for row in rows] == ['Gear', 'Bus off'] and not rows[0]['problem']


async def test_view_renders_without_warnings(manager, data_dir):
    os.environ.setdefault('QT_QUICK_CONTROLS_STYLE', 'CanExplorerStyle')
    register_qml_types()
    register_state_tracker()
    connection, peer = _open(manager, data_dir)
    engine = QQmlEngine()
    engine.addImportPath(str(get_res_path('.')))
    warnings = []
    engine.warnings.connect(lambda errors: warnings.extend(error.toString() for error in errors))
    try:
        connection.state_tracker.add_row('signal', 'EngineData.GearPosition', '')
        connection.state_tracker.add_row('diagnostics', '', '')
        component = QQmlComponent(engine)
        component.setData(
            b'import CanExplorer 1.0\nStateTrackerView { width: 1200; height: 800 }', QUrl.fromLocalFile('/s.qml')
        )
        view = component.createWithInitialProperties({'connection': connection})
        assert view is not None, component.errorString()
        await asyncio.sleep(0.1)
        assert warnings == []
        view.deleteLater()
    finally:
        peer.shutdown()


async def test_gate_simulation_example(manager, qapp):
    """Phase 8 gate: on the simulation example, gear position and ignition as bands with the engine frames as
    events, and the C1/C2 measurement the same as the signal plot's."""
    from pathlib import Path

    examples = Path(__file__).resolve().parents[3] / 'examples' / 'simulation'
    channel = f'state-{uuid.uuid4().hex}'
    manager.add_connection({'name': 'Bus', 'interface': 'VirtualBus', 'channel': channel})
    connection = manager.connections[-1]
    connection.load_database(QUrl.fromLocalFile(str(examples / 'vehicle.dbc')))
    connection.open()
    tracker = connection.state_tracker
    simulation = connection.simulation
    assert simulation.load_script(QUrl.fromLocalFile(str(examples / 'engine_simulation.py'))) == ''
    for kind, target in (('signal', 'EngineData.GearPosition'), ('variable', 'ignition'), ('message', 'EngineData')):
        assert tracker.add_row(kind, target, '') == ''
    connection.track_signal('EngineData', 'GearPosition', '')
    assert simulation.start() == ''
    try:
        simulation.runtime.variables.set('target_speed', 3000)
        simulation.runtime.variables.set('ignition', True)
        assert await wait_until(lambda: tracker.tracker.value_at(0, tracker.tracker.newest or 0) == 'Second', 10)
        rows = tracker.tracker
        gear_edges = rows.edges(0)
        assert len(gear_edges) == 2  # Neutral → First → Second
        assert rows.value_at(1, rows.newest) == 'true'
        assert len(rows.edges(2)) > 5  # Engine frames every 100 ms
        view = connection.plot_view
        view.set_cursor(0, view.time_range()[0])
        assert tracker.jump(0, 0, True) == '' and tracker.jump(0, 1, True) == '' and tracker.jump(0, 1, True) == ''
        measured = rows.measure(0, view.cursor(0), view.cursor(1))
        assert measured.edges == 2
        expected = abs(view.cursor(1) - view.cursor(0)) * 1000
        assert view.cursor_times['delta'] == f'{expected:.3f} ms'
        assert float(tracker.rows[0]['span'].split('(')[1].split()[0]) == pytest.approx(expected, abs=0.001)
        plot_row = next(row for row in view.readout if row['key'] == 'EngineData.GearPosition')
        assert (plot_row['c1'], plot_row['c2']) == (1.0, 2.0)  # The plot agrees: First at C1, Second at C2
    finally:
        simulation.stop()
