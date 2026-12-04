"""The controllers of the monitoring features: dashboard tiles; bus health alerts; limits, math
channels and the log overlay of the Signals view; the shared cursor, pause and click-through."""

import math
import time

import can
import pytest
from PyQt6.QtCore import QStandardPaths, QUrl

from can_explorer.core.analysis.bushealth import ERR_PROT
from can_explorer.gui.connection_manager import ConnectionManager
from tests.unit.waiting import wait_until


@pytest.fixture
def manager(qapp):
    manager = ConnectionManager()
    yield manager
    manager.close_all()


def engine_frame(definition, speed, timestamp):
    data = definition.encode({'EngineSpeed': speed, 'CoolantTemp': 20, 'GearPosition': 1}, strict=False)
    return can.Message(arbitration_id=definition.frame_id, is_extended_id=False, data=data, timestamp=timestamp)


@pytest.fixture
async def replay(manager, qapp, tmp_path, data_dir):
    """A replayed log of engine frames, 0x7E8 responses and error frames, with the example database."""
    from can_explorer.core.databases.decoding import DbcDecoder

    definition = next(m for m in DbcDecoder(data_dir / 'example.dbc').messages() if m.name == 'EngineData')
    path = tmp_path / 'engine.asc'
    with can.Logger(path) as logger:
        for i in range(200):
            logger.on_message_received(engine_frame(definition, 500 + i * 20, i * 0.01))
            logger.on_message_received(
                can.Message(
                    arbitration_id=0x7E8, is_extended_id=False, data=[3, 0x7F, 0x22], timestamp=i * 0.01 + 0.005
                )
            )
            if i in (50, 150):
                logger.on_message_received(
                    can.Message(arbitration_id=ERR_PROT, is_error_frame=True, timestamp=i * 0.01 + 0.006)
                )
    manager.open_log_file(QUrl.fromLocalFile(str(path)), 'Raw', 0.0)
    connection = manager.connections[-1]
    assert await wait_until(lambda: connection.session.trace.total == 402, pump=qapp.processEvents)
    connection.load_database(QUrl.fromLocalFile(str(data_dir / 'example.dbc')))
    connection._refresh()
    return connection, definition, path


async def test_dashboard_tiles(replay):
    connection, _, _ = replay
    dashboard = connection.dashboard
    assert dashboard.pin_signal('EngineData.EngineSpeed', 'gauge') == ''
    assert 'EngineData.EngineSpeed' in connection.tracked_signals  # Plotted while pinned
    assert dashboard.pin_identifier('7E8', 'sparkline') == ''
    assert dashboard.pin_identifier('xyz', 'number').startswith('Not an identifier')
    assert dashboard.pin_signal('Nope.Signal', 'number').endswith('not a database signal or a plotted signal')
    tiles = dashboard.tiles
    assert [tile['ident'] for tile in tiles] == ['signal:EngineData.EngineSpeed', 'id:7E8']
    assert tiles[0]['minimum'] == 0 and tiles[0]['maximum'] == 16383.75  # The database range
    dashboard.set_style('id:7E8', 'gauge')
    dashboard.unpin('signal:EngineData.EngineSpeed')
    assert [(tile['ident'], tile['style']) for tile in dashboard.tiles] == [('id:7E8', 'gauge')]


async def test_restoring_tiles_and_limits_from_a_workspace(replay):
    """Saved tiles plot their database signals; unknown signals and broken entries are reported, not restored."""
    connection, _, _ = replay
    problems = connection.dashboard.restore(
        [
            {'kind': 'signal', 'key': 'EngineData.EngineSpeed', 'style': 'gauge', 'minimum': 0, 'maximum': 8000},
            {'kind': 'signal', 'key': 'Gone.Signal'},
            {'kind': 'id', 'key': '7E8', 'style': 'sparkline'},
            {'kind': 'nonsense', 'key': '1'},
        ]
    )
    assert problems == ['pinned tile: Gone.Signal is not a database signal or a plotted signal']
    assert 'EngineData.EngineSpeed' in connection.tracked_signals
    assert [tile['ident'] for tile in connection.dashboard.tiles] == ['signal:EngineData.EngineSpeed', 'id:7E8']
    assert connection.dashboard.tile_set.tiles[0].maximum == 8000

    plot = connection.plot_view
    problems = plot.restore_limits(
        [{'key': 'A.B', 'low': 1, 'high': None}, {'key': 'C.D', 'low': 5, 'high': 1}, {'low': 'x'}, 'junk']
    )
    assert problems[0] == 'limits of C.D: the low limit is above the high limit' and len(problems) == 3
    assert plot.limits_to_list() == [{'key': 'A.B', 'low': 1.0, 'high': None}]


async def test_bus_health_alert_starts_a_recording(replay, tmp_path, monkeypatch):
    connection, _, _ = replay
    monkeypatch.setattr(QStandardPaths, 'writableLocation', lambda location: str(tmp_path))
    health = connection.bus_health
    health.set_alert_rules([{'kind': 'error_rate', 'threshold': 1, 'action': 'record'}])
    assert health.alert_rules[0]['text'] == 'error frames > 1/s → start recording'
    fired = []
    connection.alert_raised.connect(fired.append)
    connection.health.on_message(can.Message(arbitration_id=ERR_PROT, is_error_frame=True, data=[0, 0, 4]))
    connection.health.on_message(can.Message(arbitration_id=ERR_PROT, is_error_frame=True, data=[0, 0, 4]))
    connection._sample_bus_statistics()
    assert len(fired) == 1 and 'recording to' in fired[0]
    assert connection.session.recording and (tmp_path / 'CANExplorer').is_dir()
    connection.stop_recording()
    assert health.last_alert and connection.health.events[-1].text.startswith('Alert: ')
    # The rules are a preference of all connections
    assert connection.parent().app_state.alert_rules[0]['action'] == 'record'


async def test_signals_limits_labels_and_math(replay):
    connection, _, _ = replay
    view = connection.plot_view
    connection.track_signal('EngineData', 'EngineSpeed', 'rpm')
    connection.track_signal('EngineData', 'GearPosition', '')
    for frame in connection.session.trace:  # Database signals fill from new frames: feed the replayed ones
        connection.session.signals.update(frame.message, connection.session.decoder.database)
    assert view.labels('EngineData.GearPosition') == {0.0: 'Neutral', 1.0: 'First', 2.0: 'Second'}
    assert view.limits('EngineData.EngineSpeed')['database_high'] == 16383.75
    assert view.set_limits('EngineData.EngineSpeed', '600', '4000') == ''
    assert view.set_limits('EngineData.EngineSpeed', '5', '1') == 'The low limit is above the high limit'
    view.fit_all()
    readout = {row['key']: row for row in view.readout}
    assert readout['EngineData.EngineSpeed']['violations'] == 2  # Below 600 at the start, over 4000 at the end
    assert readout['EngineData.EngineSpeed']['alarm']  # The latest value, 4480 rpm, is over 4000
    assert view.add_math_channel('krpm', 'EngineData.EngineSpeed / 1000', 'krpm') == ''
    assert view.add_math_channel('bad', 'import os', '') != ''
    assert view.add_math_channel('other', 'Unknown.Signal * 2', '').endswith('is not a plotted or database signal')
    connection._refresh()
    series = connection.session.signals.series['ƒ krpm']
    assert series.values[0] == 0.5 and series.unit == 'krpm'
    assert [channel['name'] for channel in view.math_channels] == ['krpm']
    connection.untrack_key('ƒ krpm')  # Stopping the plot removes the channel
    assert view.math_channels == [] and 'ƒ krpm' not in connection.tracked_signals


async def test_overlay_of_a_log_aligned_on_a_trigger(replay, qapp):
    connection, _, path = replay
    view = connection.plot_view
    connection.track_signal('EngineData', 'EngineSpeed', 'rpm')
    view.load_overlay(QUrl.fromLocalFile(str(path)), 'EngineData.EngineSpeed > 3000')
    assert await wait_until(lambda: view.has_overlay and not view.overlay_loading, pump=qapp.processEvents)
    assert 'aligned on EngineData.EngineSpeed > 3000' in view.overlay_status
    times, values = view.overlay('EngineData.EngineSpeed')
    assert len(times) == 200
    # The log's first match (engine frame 126, 3020 rpm) lies on the newest live match (the last engine frame)
    newest = max(f.message.timestamp for f in connection.session.trace if f.message.arbitration_id == 0x100)
    assert newest == pytest.approx(1.99) and times[126] == pytest.approx(newest)
    view.clear_overlay()
    assert not view.has_overlay and view.overlay('EngineData.EngineSpeed') is None


async def test_shared_cursor_pause_and_click_through(replay):
    connection, _, _ = replay
    view = connection.plot_view
    timestamp = connection.trace.timestamp_of_row(5)
    view.set_cursor(0, timestamp)
    assert connection.cursor_time == timestamp and connection.cursor_text == f'{timestamp:.6f} s'
    connection.set_cursor_time(connection.trace.timestamp_of_row(9))
    assert view.cursor(0) == connection.trace.timestamp_of_row(9)  # C1 follows the other views
    assert connection.trace.row_at_time(connection.cursor_time) == 9
    view.clear_cursors()
    assert math.isnan(connection.cursor_time)
    emitted = []
    connection.bus_statistics_changed.connect(lambda: emitted.append(time.monotonic()))
    connection.set_paused(True)
    connection._sample_bus_statistics()
    assert emitted == []  # Paused views keep their figures
    connection.set_paused(False)
    assert len(emitted) == 1
    assert connection.focus_identifier('7E8') == '' and connection.filter_text == '7E8'
    assert connection.overview.rowCount() == 1
    assert connection.focus_identifier('zz') == 'Not an identifier: zz'
