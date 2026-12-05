"""Area edits on curves and maps: each operation on a known map, limits, undo/redo restoring exact values."""

import pytest

from can_explorer.core.calibration.map_edit import Area, MapEditError, MapEditor, edit_area, surface

MAP = [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0], [7.0, 8.0, 9.0]]


def test_set_add_multiply():
    assert edit_area(MAP, Area.of(1, 1, 0, 0), 'set', 0) == [[0, 0, 3], [0, 0, 6], [7, 8, 9]]
    assert edit_area(MAP, Area(2, 0, 2, 2), 'add', 10) == [[1, 2, 13], [4, 5, 16], [7, 8, 19]]
    assert edit_area(MAP, Area(0, 2, 2, 2), 'multiply', 0.5) == [[1, 2, 3], [4, 5, 6], [3.5, 4, 4.5]]
    assert MAP[0][0] == 1.0  # The input is not changed


def test_interpolate_between_corners():
    rows = [[0.0, 99.0, 10.0], [99.0, 99.0, 99.0], [20.0, 99.0, 40.0]]
    assert edit_area(rows, Area(0, 0, 2, 2), 'interpolate') == [[0, 5, 10], [10, 17.5, 25], [20, 30, 40]]
    assert edit_area([0.0, 9.0, 9.0, 30.0], Area(0, 0, 3, 0), 'interpolate') == [[0, 10, 20, 30]]  # A curve


def test_smooth():
    rows = [[0.0, 0.0, 0.0], [0.0, 9.0, 0.0], [0.0, 0.0, 0.0]]
    assert edit_area(rows, Area(1, 1, 1, 1), 'smooth')[1][1] == 1.0
    assert edit_area(rows, Area(0, 0, 0, 0), 'smooth')[0][0] == 2.25  # Corner: 4 cells


def test_errors_and_limits():
    with pytest.raises(MapEditError, match='Unknown'):
        edit_area(MAP, Area(0, 0, 0, 0), 'rotate')
    with pytest.raises(MapEditError, match='not inside'):
        edit_area(MAP, Area(0, 0, 3, 0), 'set', 1)
    with pytest.raises(MapEditError, match='needs a value'):
        edit_area(MAP, Area(0, 0, 0, 0), 'add')
    with pytest.raises(MapEditError, match='1 value\\(s\\) would leave the limits 0 … 10'):
        edit_area(MAP, Area(0, 2, 2, 2), 'add', 2, limits=(0, 10))


def test_editor_undo_redo_is_exact():
    editor = MapEditor([0.1, 0.2, 0.3], limits=(0, 1))
    editor.apply(Area(0, 0, 2, 0), 'multiply', 3)
    editor.set_cell(1, 0, 0.7)
    with pytest.raises(MapEditError):
        editor.apply(Area(0, 0, 0, 0), 'add', 5)
    assert editor.values == [pytest.approx(0.3), 0.7, pytest.approx(0.9)]
    assert editor.undo() and editor.undo() and editor.values == [0.1, 0.2, 0.3] and not editor.undo()
    assert editor.redo() and editor.values[1] == pytest.approx(0.6)
    editor = MapEditor(MAP)
    assert editor.row(1) == [4, 5, 6] and editor.column(2) == [3, 6, 9]


def test_surface_points():
    assert surface([[1, 2], [3, 4]], [10, 20], [0, 5]) == [(10, 0, 1), (20, 0, 2), (10, 5, 3), (20, 5, 4)]
