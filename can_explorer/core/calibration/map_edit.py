"""Edits on a selected area of a curve or map, as calibration engineers make them: set, add, multiply, interpolate
between the corners, and smooth; with undo and redo, and the A2L limits enforced.

Values are `rows[y][x]` (a curve is one row). An area is (x0, y0, x1, y1), inclusive, in any corner order. An edit
that would put any value outside the limits is refused as a whole, so the map never holds half an edit; undo
restores the exact previous values.

Qt-free; the calibration grid editor and the MCP tools use it.
"""

import copy
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from can_explorer.core.databases.edit_history import EditHistory

SET, ADD, MULTIPLY, INTERPOLATE, SMOOTH = 'set', 'add', 'multiply', 'interpolate', 'smooth'
OPERATIONS = (SET, ADD, MULTIPLY, INTERPOLATE, SMOOTH)
Rows = List[List[float]]


class MapEditError(ValueError):
    """An edit that cannot be made: unknown operation, an area outside the map, values beyond the limits."""


@dataclass(frozen=True)
class Area:
    x0: int
    y0: int
    x1: int
    y1: int

    @classmethod
    def of(cls, x0: int, y0: int, x1: int, y1: int) -> 'Area':
        return cls(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))

    def cells(self):
        for y in range(self.y0, self.y1 + 1):
            for x in range(self.x0, self.x1 + 1):
                yield x, y


def _rows(values) -> Rows:
    if values and not isinstance(values[0], (list, tuple)):
        return [list(values)]  # A curve
    return [list(row) for row in values]


def edit_area(
    values,
    area: Area,
    operation: str,
    operand: Optional[float] = None,
    limits: Tuple[Optional[float], Optional[float]] = (None, None),
) -> Rows:
    """The map (or curve, as one row) after an area edit; the input is not changed."""
    rows = _rows(values)
    if operation not in OPERATIONS:
        raise MapEditError(f'Unknown edit {operation!r}; one of {", ".join(OPERATIONS)}')
    height, width = len(rows), len(rows[0]) if rows else 0
    if not (0 <= area.x0 <= area.x1 < width and 0 <= area.y0 <= area.y1 < height):
        raise MapEditError(
            f'The area ({area.x0},{area.y0})–({area.x1},{area.y1}) is not inside the {width} × {height} map'
        )
    if operation in (SET, ADD, MULTIPLY) and operand is None:
        raise MapEditError(f'{operation} needs a value')
    result = [list(row) for row in rows]
    if operation == SET:
        for x, y in area.cells():
            result[y][x] = float(operand)
    elif operation == ADD:
        for x, y in area.cells():
            result[y][x] = rows[y][x] + float(operand)
    elif operation == MULTIPLY:
        for x, y in area.cells():
            result[y][x] = rows[y][x] * float(operand)
    elif operation == INTERPOLATE:
        corners = {
            (area.x0, area.y0): rows[area.y0][area.x0],
            (area.x1, area.y0): rows[area.y0][area.x1],
            (area.x0, area.y1): rows[area.y1][area.x0],
            (area.x1, area.y1): rows[area.y1][area.x1],
        }
        for x, y in area.cells():
            tx = (x - area.x0) / (area.x1 - area.x0) if area.x1 > area.x0 else 0.0
            ty = (y - area.y0) / (area.y1 - area.y0) if area.y1 > area.y0 else 0.0
            top = corners[(area.x0, area.y0)] * (1 - tx) + corners[(area.x1, area.y0)] * tx
            bottom = corners[(area.x0, area.y1)] * (1 - tx) + corners[(area.x1, area.y1)] * tx
            result[y][x] = top * (1 - ty) + bottom * ty
    else:  # SMOOTH: the mean of each cell and its neighbours (3 × 3, within the map)
        for x, y in area.cells():
            neighbours = [
                rows[j][i]
                for j in range(max(0, y - 1), min(height, y + 2))
                for i in range(max(0, x - 1), min(width, x + 2))
            ]
            result[y][x] = sum(neighbours) / len(neighbours)
    low, high = limits
    outside = [
        (x, y, result[y][x])
        for x, y in area.cells()
        if (low is not None and result[y][x] < low) or (high is not None and result[y][x] > high)
    ]
    if outside:
        x, y, value = outside[0]
        raise MapEditError(
            f'{len(outside)} value(s) would leave the limits {low:g} … {high:g}, e.g. {value:g} at ({x}, {y}): '
            'nothing was changed'
        )
    return result


class MapEditor:
    """A curve or map being edited, with undo and redo of area edits."""

    def __init__(self, values, limits: Tuple[Optional[float], Optional[float]] = (None, None)):
        self.curve = bool(values) and not isinstance(values[0], (list, tuple))
        self.rows: Rows = _rows(values)
        self.limits = limits
        self.history = EditHistory()

    @property
    def values(self):
        """The values in the shape they came in (a list for a curve, rows for a map)."""
        return list(self.rows[0]) if self.curve else [list(row) for row in self.rows]

    def apply(self, area: Area, operation: str, operand: Optional[float] = None) -> None:
        before = copy.deepcopy(self.rows)
        self.rows = edit_area(self.rows, area, operation, operand, self.limits)
        self.history.push(before, copy.deepcopy(self.rows))

    def set_cell(self, x: int, y: int, value: float) -> None:
        self.apply(Area(x, y, x, y), SET, value)

    def undo(self) -> bool:
        step = self.history.undo()
        if step is None:
            return False
        self.rows = copy.deepcopy(step[0])
        return True

    def redo(self) -> bool:
        step = self.history.redo()
        if step is None:
            return False
        self.rows = copy.deepcopy(step[1])
        return True

    def row(self, y: int) -> List[float]:
        """One row (for the line view along X)."""
        return list(self.rows[y])

    def column(self, x: int) -> List[float]:
        """One column (for the line view along Y)."""
        return [row[x] for row in self.rows]


def surface(values, x_axis: Sequence[float], y_axis: Sequence[float]) -> List[Tuple[float, float, float]]:
    """The (x, y, value) points of a map for a 3D surface view."""
    rows = _rows(values)
    return [
        (float(x_axis[i]), float(y_axis[j]), float(rows[j][i])) for j in range(len(rows)) for i in range(len(rows[0]))
    ]
