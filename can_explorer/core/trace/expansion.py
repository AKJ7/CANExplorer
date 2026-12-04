"""Rows of a table whose parent rows can be expanded to show child rows below them (e.g. a frame's signals).

Parents are numbered 0..n-1 in display order ("parent positions"); a few of them are expanded, each with its number
of children. `ExpansionMap` converts between visible rows and (parent position, child index), in O(log k) for k
expanded parents, so a table of millions of frames stays cheap with a handful of them open.
"""

from bisect import bisect_right
from typing import Dict, Iterable, List, Tuple

PARENT = -1  # Child index of a parent row


class ExpansionMap:
    """Visible rows of `parents` parent rows, of which the ones in `expanded` (position -> child count) are open."""

    def __init__(self, parents: int = 0, expanded: Dict[int, int] | None = None):
        self.parents = parents
        positions = sorted(position for position, children in (expanded or {}).items() if 0 <= position < parents)
        self._positions: List[int] = positions
        self._children: List[int] = [max(0, (expanded or {})[position]) for position in positions]
        self._rows: List[int] = []  # The visible row of each expanded parent
        before = 0
        for position, children in zip(positions, self._children, strict=True):
            self._rows.append(position + before)
            before += children
        self.child_rows = before

    @property
    def rows(self) -> int:
        """Visible rows: the parents and the children of the expanded ones."""
        return self.parents + self.child_rows

    def locate(self, row: int) -> Tuple[int, int]:
        """(parent position, child index or PARENT) of a visible row; (-1, PARENT) outside the table."""
        if not 0 <= row < self.rows:
            return -1, PARENT
        index = bisect_right(self._rows, row) - 1
        if index < 0:
            return row, PARENT
        parent_row, children = self._rows[index], self._children[index]
        if row == parent_row:
            return self._positions[index], PARENT
        if row <= parent_row + children:
            return self._positions[index], row - parent_row - 1
        return self._positions[index] + row - parent_row - children, PARENT

    def row_of(self, position: int) -> int:
        """The visible row of a parent (-1 outside the table)."""
        if not 0 <= position < self.parents:
            return -1
        index = bisect_right(self._positions, position) - 1
        if index < 0:
            return position
        if self._positions[index] == position:
            return self._rows[index]
        return self._rows[index] + self._children[index] + position - self._positions[index]

    def children(self, position: int) -> int:
        """Child rows shown below a parent (0 when it is collapsed)."""
        index = bisect_right(self._positions, position) - 1
        return self._children[index] if index >= 0 and self._positions[index] == position else 0

    def parent_rows(self, positions: Iterable[int]) -> List[int]:
        return [self.row_of(position) for position in positions]
