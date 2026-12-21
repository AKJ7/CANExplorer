import os
import time

import can
from PyQt6.QtCore import QItemSelectionModel, Qt
from PyQt6.QtGui import QGuiApplication

from can_explorer.core.trace.filters import MessageFilter
from can_explorer.core.bus.frames import Frame
from can_explorer.core.trace.store import IdStatistics
from can_explorer.core.trace.trace_store import TraceStore
from can_explorer.gui.models import BOOKMARK_ROLE, RICH_TEXT_ROLE, OverviewModel, TraceModel


def frame(can_id, data=b'', timestamp=10.0, info=''):
    return Frame(can.Message(arbitration_id=can_id, is_extended_id=False, data=data, timestamp=timestamp), info)


def cell(model, row, column, role=Qt.ItemDataRole.DisplayRole):
    return model.data(model.index(row, column), role)


def store_with(frames, memory=100, history=0, directory=None):
    store = TraceStore(memory, history, directory)
    for frame_ in frames:
        store.append(frame_)
    return store


def test_trace_model_follows_the_store(qapp):
    store = store_with([frame(i, timestamp=10.0 + i) for i in range(4)], memory=5)
    model = TraceModel(store, lambda: 10.0)
    model.rebuild()
    assert model.rowCount() == 4 and cell(model, 0, 0) == '0.000000'
    removed = []
    model.rowsRemoved.connect(lambda parent, first, last: removed.append((first, last)))
    for i in range(4, 8):
        store.append(frame(i, timestamp=10.0 + i))
    model.refresh()
    assert model.rowCount() == 5 and removed == [(0, 2)]
    assert [cell(model, row, 3) for row in range(5)] == ['003', '004', '005', '006', '007']
    store.clear()
    model.refresh()
    assert model.rowCount() == 0


def test_trace_model_filter(qapp):
    store = store_with([frame(0x100, info='a'), frame(0x200, info='b')])
    model = TraceModel(store, lambda: None)
    model.set_filter(MessageFilter.parse('200'))
    assert model.rowCount() == 1 and cell(model, 0, 6) == 'b'
    store.append(frame(0x100))
    store.append(frame(0x200))
    model.refresh()
    assert model.rowCount() == 2 and model.absolute_index(1) == 3 and model.row_of(3) == 1


def test_trace_model_pages_through_frames_on_disk(qapp, tmp_path):
    from can_explorer.core.trace.trace_store import SPILL_CHUNK

    count = 3 * SPILL_CHUNK
    store = store_with(
        [frame(i % 0x800, bytes([i % 256]), timestamp=float(i), info=f'#{i}') for i in range(count)],
        memory=1000,
        history=count,
        directory=tmp_path,
    )
    assert store.uses_disk and store.disk_frames > 0
    if os.name != 'nt':  # POSIX: the temporary files have no name; Windows shows them until they are closed
        assert not any(tmp_path.iterdir())
    model = TraceModel(store, lambda: 0.0)
    model.rebuild()
    assert model.rowCount() == count
    assert cell(model, 5, 6) == '#5' and cell(model, count - 1, 6) == f'#{count - 1}'
    assert cell(model, 5, 0) == '5.000000' and cell(model, 5, 5) == '05'
    model.set_filter(MessageFilter.parse('3'))
    assert [model.absolute_index(row) for row in range(model.rowCount())] == list(range(3, count, 0x800))
    store.clear()  # Closes the files on disk, which removes them on every platform
    assert not any(tmp_path.iterdir())


def test_paused_view_keeps_its_rows(qapp):
    store = store_with([frame(i) for i in range(3)], memory=3)
    model = TraceModel(store, lambda: None)
    model.rebuild()
    for i in range(3, 5):
        store.append(frame(i))  # Not refreshed: the view is paused
    assert model.rowCount() == 3 and cell(model, 0, 3) == ''  # Frame 0 is no longer in the store
    assert cell(model, 2, 3) == '002'
    model.refresh()
    assert [cell(model, row, 3) for row in range(3)] == ['002', '003', '004']


def test_bookmarks(qapp):
    store = store_with([frame(i) for i in range(5)])
    model = TraceModel(store, lambda: None)
    model.rebuild()
    selection = QItemSelectionModel(model)
    for row in (1, 3):
        selection.select(
            model.index(row, 0), QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        )
    assert model.toggle_bookmarks(selection) == 2
    assert cell(model, 1, 0, BOOKMARK_ROLE) is True and cell(model, 2, 0, BOOKMARK_ROLE) is False
    assert [index for index, _, _ in model.bookmarks] == [1, 3]
    model.set_bookmark_note(3, 'interesting')
    assert model.bookmarks[1][1] == 'interesting'
    assert model.toggle_bookmarks(selection) == 2 and model.bookmarks == []  # All were bookmarked: removed


def test_overview_model_highlights_changes(qapp):
    statistics = IdStatistics()
    model = OverviewModel(statistics)
    statistics.update(frame(0x200, b'\x01\x02', timestamp=1.0))
    statistics.update(frame(0x100, b'\x01', timestamp=1.0))
    model.refresh(*statistics.drain_changes())
    assert [cell(model, row, 0) for row in range(2)] == ['100', '200']
    statistics.update(frame(0x200, b'\x01\x03', timestamp=1.1))
    model.refresh(*statistics.drain_changes())
    assert cell(model, 1, 3) == '2'
    assert cell(model, 1, 4) == '100.0'
    assert cell(model, 1, 13) == '01 <b>03</b>'
    assert cell(model, 1, 13, RICH_TEXT_ROLE) is True
    assert cell(model, 1, 14, RICH_TEXT_ROLE) is False


def test_select_rows_selects_a_range(qapp):
    model = TraceModel(store_with([frame(i, bytes([i])) for i in range(6)]), lambda: 10.0)
    model.rebuild()
    selection = QItemSelectionModel(model)
    model.select_rows(selection, 3, 1, False)  # Either order
    assert model.selected_rows(selection) == [1, 2, 3]
    model.select_rows(selection, 5, 5, True)  # Extends
    assert model.selected_rows(selection) == [1, 2, 3, 5]
    model.select_rows(selection, 4, 99, False)  # Replaces, clamped to the rows
    assert model.selected_rows(selection) == [4, 5]


def test_copy_and_select_all(qapp):
    store = store_with([frame(i, bytes([i])) for i in range(3)])
    model = TraceModel(store, lambda: 10.0, describe=lambda frame: f'info {frame.message.arbitration_id:X}')
    model.rebuild()
    selection = QItemSelectionModel(model)
    assert model.copy_selection(selection) == 0
    model.select_all(selection)
    assert model.selected_rows(selection) == [0, 1, 2]
    assert model.copy_selection(selection) == 3
    lines = QGuiApplication.clipboard().text().splitlines()
    assert lines[0].startswith('Time [s]\tDir')
    assert lines[2].split('\t')[3:] == ['001', '1', '01', 'info 1']
    selection.clearSelection()
    selection.select(
        model.index(1, 0), QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
    )
    assert [f.message.arbitration_id for f in model.selected_frames(selection)] == [1]
    assert len(list(model.selected_frames(None))) == 3


def test_overview_refreshes_only_changed_rows(qapp):
    statistics = IdStatistics()
    model = OverviewModel(statistics)
    for can_id in range(10):
        statistics.update(frame(can_id, b'\x00'))
    model.refresh(*statistics.drain_changes())
    changes = []
    model.dataChanged.connect(lambda top, bottom: changes.append((top.row(), bottom.row())))
    for can_id in (2, 3, 4, 7):
        statistics.update(frame(can_id, b'\x01'))
    model.refresh(*statistics.drain_changes())
    assert changes == [(2, 4), (7, 7)]
    # Only the roles new frames change: without roles, every cell asked for all of them again
    roles = []
    model.dataChanged.connect(lambda top, bottom, changed_roles: roles.append(list(changed_roles)))
    statistics.update(frame(5, b'\x02'))
    model.refresh(*statistics.drain_changes())
    assert roles == [OverviewModel.FRAME_ROLES]
    selection = QItemSelectionModel(model)
    model.select_all(selection)
    model.copy_selection(selection)
    assert '<b>' not in QGuiApplication.clipboard().text()


def test_fade_colour_helpers():
    from can_explorer.gui.models import _fade_byte_markup, _lerp_color, _parse_hex_color

    assert _parse_hex_color('#f39c12') == (0xF3, 0x9C, 0x12)
    assert _parse_hex_color('#abc') == (0xAA, 0xBB, 0xCC)
    assert _parse_hex_color('nonsense') == (128, 128, 128)
    assert _lerp_color((0, 0, 0), (255, 255, 255), 0.0) == '#000000'
    assert _lerp_color((0, 0, 0), (255, 255, 255), 1.0) == '#ffffff'
    assert _lerp_color((0, 0, 0), (200, 0, 0), 0.5) == '#640000'
    # A fresh change is bold in the highlight colour; a fully cooled byte is plain text.
    hi, text = (0xFF, 0x00, 0x00), (0x20, 0x20, 0x20)
    assert _fade_byte_markup(0xAB, 0.0, hi, text) == '<font color="#ff0000"><b>AB</b></font>'
    assert _fade_byte_markup(0xAB, 1.0, hi, text) == 'AB'
    assert '<b>' not in _fade_byte_markup(0xAB, 0.7, hi, text)  # Past halfway: no longer bold


def test_overview_fade_mode(qapp):
    statistics = IdStatistics()
    model = OverviewModel(statistics)
    model.highlight_color = '#ff0000'
    model.text_color = '#202020'
    clock = {'now': 100.0}
    model._fade_clock = lambda: clock['now']  # Deterministic clock for the fade ages

    statistics.update(frame(0x100, b'\x01\x02', timestamp=1.0))
    model.refresh(*statistics.drain_changes())
    model.set_fade(True)
    assert model.fade

    # Byte 1 changes 0x02 -> 0x03 at t=100; byte 0 stays 0x01.
    statistics.update(frame(0x100, b'\x01\x03', timestamp=1.1))
    model.refresh(*statistics.drain_changes())
    fresh = cell(model, 0, 13)
    assert fresh.startswith('01 ') and '<b>03</b>' in fresh  # stable byte plain, changed byte glowing+bold
    assert cell(model, 0, 13, RICH_TEXT_ROLE) is True

    # Half a window later the changed byte has cooled past bold but is still coloured.
    clock['now'] = 100.0 + model._fade_window * 0.75
    midway = cell(model, 0, 13)
    assert '<b>' not in midway and '<font' in midway

    # After the full window, everything is plain again.
    clock['now'] = 100.0 + model._fade_window + 0.1
    assert cell(model, 0, 13) == '01 03'

    # Turning fade off reverts to the instant "differs from previous frame" highlight (byte 1 still differs).
    model.set_fade(False)
    assert not model.fade
    assert cell(model, 0, 13) == '01 <font color="#ff0000"><b>03</b></font>'


def test_overview_highlight_color(qapp):
    statistics = IdStatistics()
    model = OverviewModel(statistics)
    statistics.update(frame(0x100, b'\x01\x02', timestamp=1.0))
    statistics.update(frame(0x100, b'\x01\x03', timestamp=1.1))
    model.refresh(*statistics.drain_changes())
    changes = []
    model.dataChanged.connect(lambda top, bottom: changes.append((top.column(), bottom.column())))
    model.highlight_color = '#f39c12'
    assert changes == [(13, 13)]
    assert cell(model, 0, 13) == '01 <font color="#f39c12"><b>03</b></font>'


def test_overview_sorting(qapp):
    statistics = IdStatistics()
    model = OverviewModel(statistics)
    for can_id, count in ((0x300, 1), (0x100, 3), (0x200, 2)):
        for i in range(count):
            statistics.update(frame(can_id, bytes([can_id >> 8]), timestamp=1.0 + i))
    model.refresh(*statistics.drain_changes())

    def ids():
        return [cell(model, row, 0) for row in range(model.rowCount())]

    assert ids() == ['100', '200', '300']
    model.sort_by(3)  # Count, ascending
    assert ids() == ['300', '200', '100'] and model.headerData(3, Qt.Orientation.Horizontal) == 'Count ▲'
    model.sort_by(3)
    assert ids() == ['100', '200', '300'] and model.headerData(3, Qt.Orientation.Horizontal) == 'Count ▼'

    # Live updates keep the order, and selections stay on their identifiers
    selection = QItemSelectionModel(model)
    selection.select(
        model.index(2, 0), QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
    )
    for i in range(5):
        statistics.update(frame(0x300, b'\x03', timestamp=5.0 + i))
    model.refresh(*statistics.drain_changes())
    assert ids() == ['300', '100', '200']
    assert model.selected_rows(selection) == [0]

    model.sort_by(4)  # Cycle time: 0x300 has none
    model.sort_by(4)
    model.sort_by(4)  # Third click: back to the identifiers
    assert ids() == ['100', '200', '300'] and model.headerData(4, Qt.Orientation.Horizontal) == 'Cycle [ms]'

    # New identifiers are inserted in the sort order
    model.sort_by(13)
    statistics.update(frame(0x050, b'\x02', timestamp=9.0))
    model.refresh(*statistics.drain_changes())
    assert ids() == ['100', '050', '200', '300']


def test_trace_model_time_formats(qapp):
    store = store_with([frame(0x100, timestamp=t) for t in (1763040010.0, 1763040010.25, 1763040011.0)])
    model = TraceModel(store, lambda: 1763040000.0)
    model.rebuild()
    header = lambda: model.headerData(0, Qt.Orientation.Horizontal)  # noqa: E731
    assert model.time_format == 'relative' and header() == 'Time [s]'
    assert [cell(model, row, 0) for row in range(3)] == ['10.000000', '10.250000', '11.000000']

    changed = []
    model.dataChanged.connect(lambda first, last, roles=(): changed.append((first.row(), last.row(), first.column())))
    headers = []
    model.headerDataChanged.connect(lambda orientation, first, last: headers.append((first, last)))
    model.set_time_format('delta')
    assert headers == [(0, 0)] and changed == [(0, 2, 0)] and header() == 'Δt [s]'
    assert [cell(model, row, 0) for row in range(3)] == ['0.000000', '0.250000', '0.750000']

    model.set_time_format('unix')
    assert cell(model, 2, 0) == '1763040011.000000' and header() == 'Unix time [s]'
    model.set_time_format('absolute')
    assert cell(model, 0, 0).count(':') == 2 and header() == 'Time'
    model.set_time_format('bogus')
    assert model.time_format == 'relative'
    assert model.time(store.get(0)) == 10.0  # Replay seeks by the relative time, whatever is shown


def test_trace_model_delta_follows_the_filter(qapp):
    store = store_with([frame(0x100, timestamp=1.0), frame(0x200, timestamp=2.0), frame(0x100, timestamp=4.0)])
    model = TraceModel(store, lambda: 0.0)
    model.set_time_format('delta')
    model.set_filter(MessageFilter.parse('100'))
    assert [cell(model, row, 0) for row in range(2)] == ['0.000000', '3.000000']


def test_overview_shows_frames_beyond_the_identifier_limit_in_one_row(qapp):
    statistics = IdStatistics(max_identifiers=2)
    model = OverviewModel(statistics)
    for can_id in (0x100, 0x200):
        statistics.update(frame(can_id, b'\x01', timestamp=1.0))
    model.refresh(*statistics.drain_changes())
    assert model.rowCount() == 2
    statistics.update(frame(0x300, b'\x01', timestamp=1.1))
    model.refresh(*statistics.drain_changes())
    assert model.rowCount() == 3 and cell(model, 2, 0) == 'Other' and cell(model, 2, 3) == '1'
    assert 'first 2' in cell(model, 2, 14)
    statistics.update(frame(0x400, b'\x01', timestamp=1.2))
    model.refresh(*statistics.drain_changes())
    assert model.rowCount() == 3 and cell(model, 2, 3) == '2'
    model.sort_by(3)  # By count: the other row stays last
    assert cell(model, 2, 0) == 'Other' and model.plain(2, 13) == ''


def test_trace_delta_to_the_identifier_and_to_a_bookmark(qapp):
    store = store_with(
        [
            frame(0x100, timestamp=1.0),
            frame(0x200, timestamp=1.5),
            frame(0x100, timestamp=2.25),
            frame(0x7E8, timestamp=3.0),
        ]
    )
    model = TraceModel(store, lambda: 0.0)
    model.rebuild()
    model.set_time_format('delta_id')
    assert [cell(model, row, 0) for row in range(4)] == ['', '', '1.250000', '']
    model.set_time_format('delta_bookmark')
    assert [cell(model, row, 0) for row in range(4)] == ['', '', '', '']
    selection = QItemSelectionModel(model)
    model.select_rows(selection, 1, 1)
    changed = []
    model.dataChanged.connect(lambda first, last, roles=(): changed.append(first.column()))
    model.toggle_bookmarks(selection)  # The request; the response is two frames later
    assert 0 in changed  # The time column follows the bookmarks
    assert [cell(model, row, 0) for row in range(4)] == ['', '0.000000', '0.750000', '1.500000']


def test_trace_rows_expand_into_signals(qapp):
    from can_explorer.gui.models import EXPAND_CHILD, EXPAND_COLLAPSED, EXPAND_EXPANDED, EXPAND_NONE, EXPAND_ROLE

    store = store_with(
        [frame(0x100, b'\x01', timestamp=1.0), frame(0x200, timestamp=2.0), frame(0x100, b'\x02', timestamp=3.0)]
    )
    names = lambda f: ['A', 'B'] if f.message.arbitration_id == 0x100 else []  # noqa: E731
    values = lambda f: {'A': str(f.message.data[0]), 'B': 'x'}  # noqa: E731

    class Database:
        def message_definition(self, msg):
            return object() if msg.arbitration_id == 0x100 else None

    model = TraceModel(store, lambda: 0.0, signal_names=names, signal_values=values, database=Database)
    model.rebuild()
    assert [cell(model, row, 0, EXPAND_ROLE) for row in range(3)] == [EXPAND_COLLAPSED, EXPAND_NONE, EXPAND_COLLAPSED]
    model.toggle_expanded(2)
    model.toggle_expanded(0)
    assert model.rowCount() == 7
    assert [cell(model, row, 5) for row in range(7)][1:3] == ['  ↳ A', '  ↳ B']
    assert cell(model, 2, 6) == 'x' and cell(model, 6, 6) == 'x' and cell(model, 5, 6) == '2'
    assert cell(model, 0, 0, EXPAND_ROLE) == EXPAND_EXPANDED and cell(model, 1, 0, EXPAND_ROLE) == EXPAND_CHILD
    assert model.absolute_index(2) == 0 and model.row_of(1) == 3 and model.row_of(2) == 4
    selection = QItemSelectionModel(model)
    model.select_rows(selection, 0, 2)  # A frame and its child rows: the frame once
    assert [f.message.timestamp for f in model.selected_frames(selection)] == [1.0]
    # Frames dropped from the store take their child rows with them
    removed = []
    model.rowsRemoved.connect(lambda parent, first, last: removed.append((first, last)))
    small = store_with([frame(0x100, b'\x01', timestamp=1.0), frame(0x200, timestamp=2.0)], memory=3)
    model = TraceModel(small, lambda: 0.0, signal_names=names, signal_values=values, database=Database)
    model.rebuild()
    model.toggle_expanded(0)
    model.rowsRemoved.connect(lambda parent, first, last: removed.append((first, last)))
    for timestamp in (3.0, 4.0):
        small.append(frame(0x300, timestamp=timestamp))
    model.refresh()
    assert removed == [(0, 2)] and model.rowCount() == 3 and cell(model, 0, 3) == '200'


def test_trace_colour_rules_and_time_lookup(qapp):
    from can_explorer.core.trace.color_rules import ColorRules
    from can_explorer.gui.models import ROW_COLOR_ROLE

    store = store_with([frame(0x7E8, b'\x03\x7f\x22', timestamp=1.0), frame(0x7E8, b'\x02\x50', timestamp=2.0)])
    model = TraceModel(store, lambda: 0.0)
    model.rebuild()
    assert cell(model, 0, 0, ROW_COLOR_ROLE) == ''
    model.set_color_rules(ColorRules.from_list([{'condition': 'data[1] == 0x7F', 'color': '#ff0000'}]))
    assert cell(model, 0, 3, ROW_COLOR_ROLE) == '#ff0000' and cell(model, 1, 3, ROW_COLOR_ROLE) == ''
    assert model.row_at_time(1.5) == 0 and model.row_at_time(9.0) == 1 and model.timestamp_of_row(1) == 2.0


def test_overview_sends_changed_rows_at_most_every_interval(qapp):
    statistics = IdStatistics()
    model = OverviewModel(statistics, min_refresh_interval=0.2)
    for can_id in range(5):
        statistics.update(frame(can_id, b'\x00'))
    model.refresh(*statistics.drain_changes())
    changes, resets = [], []
    model.dataChanged.connect(lambda top, bottom: changes.append((top.row(), bottom.row())))
    model.modelReset.connect(lambda: resets.append(1))

    statistics.update(frame(1, b'\x01'))
    model.refresh(*statistics.drain_changes())  # Within the interval of the reset: kept for later
    statistics.update(frame(3, b'\x01'))
    model.refresh(*statistics.drain_changes())
    assert changes == []
    deadline = time.monotonic() + 5
    while not changes and time.monotonic() < deadline:  # Sent together when the interval is over
        qapp.processEvents()
        time.sleep(0.01)
    assert sorted(changes) == [(1, 1), (3, 3)]

    statistics.update(frame(9, b'\x00'))  # A new identifier: its row comes at once
    model.refresh(*statistics.drain_changes())
    assert resets == [1] and model.rowCount() == 6


def test_overview_sends_muted_and_status_only_when_they_change(qapp):
    from can_explorer.core.analysis.cycle_check import Expectation
    from can_explorer.gui.models import CELL_COLOR_ROLE, MUTED_ROLE

    statistics = IdStatistics()
    now = {'time': 0.02}
    model = OverviewModel(statistics, clock=lambda: now['time'])
    for timestamp in (0.0, 0.010, 0.020):
        statistics.update(frame(0x100, b'\x01', timestamp=timestamp))
    model.set_expectations({(0x100, False): Expectation(0x100, False, 'Engine', 0.010, ('ECU',))})
    model.refresh(*statistics.drain_changes())
    O = OverviewModel  # noqa: N806
    assert cell(model, 0, 0, MUTED_ROLE) is False and cell(model, 0, O.STATUS, CELL_COLOR_ROLE) == 'success'
    roles = []
    model.dataChanged.connect(lambda top, bottom, changed: roles.append((top.column(), list(changed))))

    now['time'] = 0.03
    statistics.update(frame(0x100, b'\x02', timestamp=0.03))
    model.refresh(*statistics.drain_changes())
    assert roles == [(0, OverviewModel.FRAME_ROLES)]  # Only the text: still on time, not muted

    now['time'] = 5.0  # Silent and missing, as the view has seen it at the clock's tick
    assert cell(model, 0, 0, MUTED_ROLE) is True and cell(model, 0, O.STATUS, CELL_COLOR_ROLE) == 'danger'
    roles.clear()
    statistics.update(frame(0x100, b'\x03', timestamp=5.0))  # Back: the view learns it with the frame
    model.refresh(*statistics.drain_changes())
    assert sorted(roles) == sorted([(0, [MUTED_ROLE]), (0, OverviewModel.FRAME_ROLES), (O.STATUS, [CELL_COLOR_ROLE])])


def test_overview_cycle_quality_and_database_expectations(qapp):
    from can_explorer.core.analysis.cycle_check import Expectation
    from can_explorer.gui.models import BADGE_ROLE, CELL_COLOR_ROLE, MUTED_ROLE

    statistics = IdStatistics()
    now = {'time': 1.0}
    model = OverviewModel(statistics, clock=lambda: now['time'])
    for timestamp in (0.0, 0.010, 0.025):
        statistics.update(frame(0x100, b'\x01', timestamp=timestamp))
    statistics.update(frame(0x200, b'\x01', timestamp=0.5))
    model.set_expectations(
        {
            (0x100, False): Expectation(0x100, False, 'Engine', 0.010, ('ECU',)),
            (0x300, False): Expectation(0x300, False, 'Brakes', 0.100, ('ABS',)),
        }
    )
    assert [cell(model, row, 0) for row in range(model.rowCount())] == ['100', '200', '300']
    O = OverviewModel  # noqa: N806
    assert [cell(model, 0, column) for column in (O.CYCLE, O.MIN, O.MAX, O.JITTER, O.EXPECTED)] == [
        '15.0',
        '10.0',
        '15.0',
        '2.5',
        '10',
    ]
    assert cell(model, 0, O.STATUS) == 'MISSING' and cell(model, 0, O.STATUS, CELL_COLOR_ROLE) == 'danger'  # 975 ms ago
    now['time'] = 0.03
    assert cell(model, 0, O.STATUS) == 'LATE' and cell(model, 0, O.AGE) == '0.0'
    assert cell(model, 2, O.STATUS) == 'MISSING' and cell(model, 2, O.INFO_COLUMN) == 'Brakes: never seen'
    assert cell(model, 2, 0, MUTED_ROLE) is True and cell(model, 0, 0, MUTED_ROLE) is False
    now['time'] = 5.0
    assert cell(model, 1, 0, MUTED_ROLE) is True  # 0x200: silent
    model.set_show_missing(False)
    assert model.rowCount() == 2
    # Bus share: three frames of 0x100 and one of 0x200, all the same length
    assert cell(model, 0, O.SHARE) == '75.0' and cell(model, 1, O.SHARE) == '25.0'
    # Baseline: identifiers first seen afterwards get a badge
    model.set_baseline()
    statistics.update(frame(0x400, b'\x01', timestamp=6.0))
    model.refresh(*statistics.drain_changes())
    assert [cell(model, row, 0, BADGE_ROLE) for row in range(3)] == ['', '', 'NEW']
    assert model.new_keys() == [(0x400, False, True)] and model.row_of_identifier(0x400, False) == 2


def test_overview_rows_expand_into_signals(qapp):
    statistics = IdStatistics()
    model = OverviewModel(
        statistics,
        signal_names=lambda f: ['Speed', 'Gear'] if f.message.arbitration_id == 0x100 else [],
        signal_values=lambda f: {'Speed': f'{f.message.data[0]} km/h', 'Gear': 'Second'},
    )
    statistics.update(frame(0x100, b'\x05'))
    statistics.update(frame(0x200, b'\x01'))
    model.refresh(*statistics.drain_changes())
    model.toggle_expanded(0)
    assert model.rowCount() == 4 and cell(model, 2, OverviewModel.DATA_COLUMN) == '  ↳ Gear'
    assert cell(model, 1, OverviewModel.INFO_COLUMN) == '5 km/h' and cell(model, 3, 0) == '200'
    statistics.update(frame(0x100, b'\x07', timestamp=11.0))
    changes = []
    model.dataChanged.connect(lambda top, bottom: changes.append((top.row(), bottom.row())))
    model.refresh(*statistics.drain_changes())
    assert changes == [(0, 2)] and cell(model, 1, OverviewModel.INFO_COLUMN) == '7 km/h'
    model.sort_by(0)
    model.sort_by(0)  # Descending: the child rows move with their identifier
    assert [cell(model, row, 0) for row in range(4)] == ['200', '100', '', '']
    model.toggle_expanded(1)
    assert model.rowCount() == 2


def test_canxl_frames_in_the_trace_and_overview(qapp):
    from can_explorer.core.bus.canxl import XlMessage
    from can_explorer.core.trace.trace_columns import ColumnarTraceStore
    from can_explorer.gui.models import EXPAND_COLLAPSED, EXPAND_ROLE

    payload = bytes(range(200))
    xl = XlMessage(10.5, 0x123, 7, 0x04, 0xCAFE0001, payload, sec=True)
    store = ColumnarTraceStore(100)
    store.append(Frame(xl, xl.describe()))
    store.append(frame(0x123, b'\x01', timestamp=10.6))
    model = TraceModel(store, lambda: 10.0)
    model.rebuild()
    assert [cell(model, 0, column) for column in (1, 2, 3, 4)] == ['Rx', 'XL SEC', '123 VCID 7', '200']
    assert cell(model, 0, 5).endswith('3F …') and cell(model, 0, 6).startswith('SDT 04 IEEE 802.3')
    assert cell(model, 0, 0, EXPAND_ROLE) == EXPAND_COLLAPSED
    model.toggle_expanded(0)  # The rest of the payload, 64 bytes a row
    assert model.rowCount() == 5
    assert [cell(model, row, 6) for row in (1, 2, 3)] == ['bytes 64–127', 'bytes 128–191', 'bytes 192–199']
    assert cell(model, 3, 5) == '  ↳ C0 C1 C2 C3 C4 C5 C6 C7'
    assert model.plain(0, 5) == payload.hex(' ').upper()  # Copying gives all of it
    model.set_filter(MessageFilter.parse('xl'))
    model.collapse_all()
    model.rebuild()
    assert model.rowCount() == 1

    statistics = IdStatistics()
    overview = OverviewModel(statistics)
    statistics.update(Frame(xl, ''))
    statistics.update(frame(0x123, b'\x01', timestamp=1.0))
    overview.refresh(*statistics.drain_changes())
    assert sorted(cell(overview, row, 0) for row in range(2)) == ['123', '123 VCID 7']
    xl_row = next(row for row in range(2) if cell(overview, row, 2) == 'XL SEC')
    assert cell(overview, xl_row, 12) == '200' and cell(overview, xl_row, 13).endswith(' …')
