from PyQt6.QtCore import Qt

from can_explorer.gui.models import RowsModel, SecurityEventRows


def _model():
    model = RowsModel(('name',), key=lambda row: row['id'])
    events = {'reset': 0, 'changed': [], 'count': 0}
    model.modelReset.connect(lambda: events.__setitem__('reset', events['reset'] + 1))
    model.dataChanged.connect(lambda first, last: events['changed'].append(first.row()))
    model.count_changed.connect(lambda: events.__setitem__('count', events['count'] + 1))
    return model, events


def test_roles_give_the_row_and_its_fields(qapp):
    model, _ = _model()
    model.set_rows([{'id': 1, 'name': 'a'}, {'id': 2, 'name': 'b'}])
    roles = {name: role for role, name in model.roleNames().items()}
    assert set(roles) == {b'modelData', b'name'}
    index = model.index(1)
    assert model.data(index, roles[b'modelData']) == {'id': 2, 'name': 'b'}
    assert model.data(index, roles[b'name']) == 'b'
    assert model.data(index, Qt.ItemDataRole.DisplayRole) is None
    assert model.data(model.index(5), roles[b'name']) is None
    assert model.rowCount() == model.count == 2


def test_same_keys_update_in_place_other_changes_reset(qapp):
    model, events = _model()
    model.set_rows([{'id': 1, 'name': 'a'}, {'id': 2, 'name': 'b'}])
    assert events == {'reset': 1, 'changed': [], 'count': 1}
    model.set_rows([{'id': 1, 'name': 'a'}, {'id': 2, 'name': 'B'}])  # Same keys: only row 1 changes
    assert events == {'reset': 1, 'changed': [1], 'count': 1}
    model.set_rows([{'id': 1, 'name': 'a'}, {'id': 2, 'name': 'B'}])  # Nothing changed: nothing emitted
    assert events == {'reset': 1, 'changed': [1], 'count': 1}
    model.set_rows([{'id': 3, 'name': 'c'}])
    assert events['reset'] == 2 and events['count'] == 2 and model.rows() == [{'id': 3, 'name': 'c'}]


def test_filter_and_rows_without_key(qapp):
    model = RowsModel(('text',))
    model.set_rows({'text': text} for text in ('alpha', 'beta', 'gamma'))  # Any iterable
    model.set_filter(lambda row: 'a' in row['text'] and row['text'] != 'alpha')
    assert [row['text'] for row in model.rows()] == ['beta', 'gamma']
    model.set_rows([{'text': 'delta'}, {'text': 'zeta'}])  # The filter stays for new rows
    assert [row['text'] for row in model.rows()] == ['delta', 'zeta']
    model.set_filter(None)
    assert model.count == 2


def test_large_list_filters_fast(qapp):
    """The reason for the model: filtering 20,000 rows takes milliseconds (a QML filter took minutes)."""
    import time

    model = RowsModel(key=lambda row: row['key'])
    model.set_rows(
        {'key': f'Message{i // 20}.Signal{i}', 'search': f'message{i // 20}.signal{i}'} for i in range(20_000)
    )
    start = time.perf_counter()
    for text in ('m', 'me', 'mes', 'message1', 'message12', 'message123'):
        model.set_filter(lambda row, text=text: text in row['search'])
    assert model.count == 20  # Message123's signals
    assert time.perf_counter() - start < 1.0


def test_security_event_rows_follow_the_collector_in_place(qapp):
    from can_explorer.core.security.security_events import EventCollector

    collector = EventCollector()
    rows = SecurityEventRows(collector)
    resets, changed = [], []
    rows.modelReset.connect(lambda: resets.append(1))
    rows.dataChanged.connect(lambda first, last: changed.append(first.row()))
    collector.add('unknown', '123', 'not in the database', 1.0)
    collector.add('unknown', '456', 'not in the database', 2.0)
    rows.refresh()
    assert [row['identifier'] for row in rows.rows()] == ['456', '123']  # Most recent first
    assert len(resets) == 1
    version = collector.version
    rows.refresh()  # Nothing new: the rows are not even rebuilt
    assert collector.version == version and len(resets) == 1 and changed == []
    collector.add('unknown', '123', 'not in the database', 3.0)
    rows.refresh()  # The order changed, the number of rows did not: updated in place, delegates kept
    assert [row['identifier'] for row in rows.rows()] == ['123', '456']
    assert len(resets) == 1 and changed == [0, 1]
    collector.clear()
    rows.refresh()
    assert rows.count == 0


def test_log_lines_arrive_in_batches_and_keep_the_newest(qapp):
    from can_explorer.gui.models import LogLinesModel

    model = LogLinesModel(max_lines=3, interval_ms=1000)
    inserts, removes = [], []
    model.rowsInserted.connect(lambda parent, first, last: inserts.append((first, last)))
    model.rowsRemoved.connect(lambda parent, first, last: removes.append((first, last)))
    for text in 'ab':
        model.append({'text': text})
    assert model.count == 0  # Not yet: one insertion when the interval is over (or on flush)
    model.flush()
    assert inserts == [(0, 1)] and model.count == 2
    for text in 'cde':
        model.append({'text': text})
    model.flush()
    assert removes == [(0, 1)] and inserts[-1] == (0, 2)  # Both old lines dropped, the three new ones in
    role = next(iter(model.roleNames()))
    assert [model.data(model.index(row), role)['text'] for row in range(model.count)] == ['c', 'd', 'e']
    model.clear()
    assert model.count == 0
