from PyQt6.QtCore import Qt

from can_explorer.gui.models import RowsModel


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
