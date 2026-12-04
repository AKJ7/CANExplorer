import pytest

from can_explorer.core.trace.expansion import PARENT, ExpansionMap


def test_rows_without_expansion():
    rows = ExpansionMap(3)
    assert rows.rows == 3 and rows.locate(2) == (2, PARENT) and rows.row_of(1) == 1 and rows.locate(3) == (-1, PARENT)


def test_rows_with_expanded_parents():
    rows = ExpansionMap(5, {1: 2, 3: 1, 9: 4})  # 9 is out of range and ignored
    # Rows: P0, P1, c0, c1, P2, P3, c0, P4
    expected = [(0, PARENT), (1, PARENT), (1, 0), (1, 1), (2, PARENT), (3, PARENT), (3, 0), (4, PARENT)]
    assert rows.rows == 8 and [rows.locate(row) for row in range(8)] == expected
    assert [rows.row_of(position) for position in range(5)] == [0, 1, 4, 5, 7]
    assert rows.children(1) == 2 and rows.children(2) == 0


@pytest.mark.parametrize('expanded', [{0: 3}, {4: 2}, {0: 1, 1: 1, 2: 1}])
def test_locate_and_row_of_agree(expanded):
    rows = ExpansionMap(5, expanded)
    for position in range(5):
        assert rows.locate(rows.row_of(position)) == (position, PARENT)
