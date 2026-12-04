"""Tiles pinned to the dashboard: a signal or an identifier shown as a gauge, a number or a sparkline.

A signal tile shows the signal's latest value (the signal is plotted while pinned); an identifier tile shows the
identifier's frame rate, from its frame count sampled once per second.
"""

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np

KINDS = ('signal', 'id')
STYLES = ('gauge', 'number', 'sparkline')
HISTORY = 60  # Values of a tile's sparkline: one per second


@dataclass
class Tile:
    kind: str  # 'signal' or 'id'
    key: str  # A signal key ('Message.Signal', a bit field …) or an identifier ('7E8', '18FEF1FE x' when extended)
    style: str = 'number'
    minimum: Optional[float] = None  # Gauge range; None: from the database or the values seen
    maximum: Optional[float] = None

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f'Unknown tile kind {self.kind!r}')
        if self.style not in STYLES:
            raise ValueError(f'Unknown tile style {self.style!r}')

    @property
    def ident(self) -> str:
        return f'{self.kind}:{self.key}'

    def to_dict(self) -> Dict[str, Any]:
        return {
            'kind': self.kind,
            'key': self.key,
            'style': self.style,
            'minimum': self.minimum,
            'maximum': self.maximum,
        }


def id_tile_key(can_id: int, extended: bool) -> str:
    return f'{can_id:08X} x' if extended else f'{can_id:03X}'


def parse_id_tile_key(key: str) -> Tuple[int, bool]:
    """(identifier, extended) of an identifier tile's key; raises ValueError."""
    text = key.strip()
    extended = text.endswith(' x') or len(text) > 3
    can_id = int(text.removesuffix(' x'), 16)
    if can_id > (0x1FFFFFFF if extended else 0x7FF):
        raise ValueError(f'Identifier {text} out of range')
    return can_id, extended


@dataclass
class TileSet:
    tiles: List[Tile] = field(default_factory=list)

    def add(self, tile: Tile) -> bool:
        """Pin a tile; a tile of the same signal or identifier changes its style instead. True when added."""
        for existing in self.tiles:
            if existing.ident == tile.ident:
                existing.style = tile.style
                return False
        self.tiles.append(tile)
        return True

    def remove(self, ident: str) -> None:
        self.tiles = [tile for tile in self.tiles if tile.ident != ident]

    def get(self, ident: str) -> Optional[Tile]:
        return next((tile for tile in self.tiles if tile.ident == ident), None)

    @classmethod
    def from_list(cls, entries: Any) -> 'TileSet':
        tiles = []
        for entry in entries if isinstance(entries, list) else []:
            try:
                tiles.append(
                    Tile(
                        str(entry['kind']),
                        str(entry['key']),
                        str(entry.get('style', 'number')),
                        entry.get('minimum'),
                        entry.get('maximum'),
                    )
                )
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        return cls(tiles)

    def to_list(self) -> List[Dict[str, Any]]:
        return [tile.to_dict() for tile in self.tiles]


def resample(
    times: np.ndarray, values: np.ndarray, end: float, points: int = HISTORY, step: float = 1.0
) -> List[float]:
    """The value of a step-function series at `points` times `step` apart, the last at `end`; times before the
    first point are left out (so a new signal's sparkline starts short)."""
    times, values = np.asarray(times, float), np.asarray(values, float)
    if not times.size:
        return []
    at = end - step * np.arange(points - 1, -1, -1)
    index = np.searchsorted(times, at, 'right') - 1
    known = index >= 0
    result = values[index[known]]
    return [float(value) if math.isfinite(value) else 0.0 for value in result]


class RateHistory:
    """Frames per second of a count sampled about once a second."""

    def __init__(self, length: int = HISTORY):
        self.history: Deque[float] = deque(maxlen=length)
        self._last: Optional[Tuple[float, int]] = None

    def sample(self, now: float, count: int) -> float:
        rate = 0.0
        if self._last is not None:
            elapsed = now - self._last[0]
            if elapsed > 0:
                rate = max(0, count - self._last[1]) / elapsed
        if self._last is None or now > self._last[0]:
            self._last = (now, count)
            self.history.append(rate)
        return self.history[-1] if self.history else 0.0
