"""The dashboard's tiles pinned by the user, database coverage and session totals of a connection."""

import math
import time
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QObject, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.analysis.cycle_check import coverage
from can_explorer.core.analysis.dashboard_tiles import (
    RateHistory,
    Tile,
    TileSet,
    id_tile_key,
    parse_id_tile_key,
    resample,
)
from can_explorer.core.bus.frame_batch import ERROR, EXTENDED

UNKNOWN_LISTED = 20  # Unknown identifiers listed on the coverage card


def _format_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f'{hours}:{minutes:02d}:{seconds:02d}' if hours else f'{minutes}:{seconds:02d}'


def _format_bytes(count: int) -> str:
    for unit, size in (('GB', 1e9), ('MB', 1e6), ('kB', 1e3)):
        if count >= size:
            return f'{count / size:.1f} {unit}'
    return f'{count} B'


def _format_value(value: Optional[float]) -> str:
    if value is None or not math.isfinite(value):
        return '–'
    return f'{value:.6g}'


class DashboardController(QObject):
    changed = pyqtSignal()  # Values (once a second, with the bus statistics)
    tiles_changed = pyqtSignal()  # The tiles pinned

    def __init__(self, connection, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._connection = connection
        self._tiles = TileSet()
        self._rates: Dict[str, RateHistory] = {}
        connection.bus_statistics_changed.connect(self._sample)
        connection.database_changed.connect(self.changed)

    @property
    def tile_set(self) -> TileSet:
        return self._tiles

    # Pinning

    @pyqtSlot(str, str, result=str)
    def pin_signal(self, key: str, style: str) -> str:
        """Pin a signal ('Message.Signal', or any tracked key) as 'gauge', 'number' or 'sparkline'; database
        signals are plotted while pinned. Returns an error or ''."""
        connection = self._connection
        tracker = connection.session.signals
        if key not in tracker.series:
            message, _, signal = key.partition('.')
            known = {info['key']: info for info in connection.database_signals}
            if key not in known:
                return f'{key} is not a database signal or a plotted signal'
            connection.track_signal(message, signal, known[key]['unit'])
        return self._pin(Tile('signal', key, style))

    @pyqtSlot(str, str, result=str)
    def pin_identifier(self, identifier: str, style: str) -> str:
        """Pin an identifier ('7E8', '18FEF1FE' or '18FEF1FE x'): its frame rate. Returns an error or ''."""
        try:
            can_id, extended = parse_id_tile_key(identifier)
        except ValueError as e:
            return f'Not an identifier: {identifier} ({e})'
        return self._pin(Tile('id', id_tile_key(can_id, extended), style))

    def _pin(self, tile: Tile) -> str:
        try:
            self._tiles.add(tile)
        except ValueError as e:
            return str(e)
        self.tiles_changed.emit()
        self.changed.emit()
        return ''

    @pyqtSlot(str)
    def unpin(self, ident: str):
        self._tiles.remove(ident)
        self._rates.pop(ident, None)
        self.tiles_changed.emit()
        self.changed.emit()

    @pyqtSlot(str, str)
    def set_style(self, ident: str, style: str):
        tile = self._tiles.get(ident)
        if tile is not None and style in ('gauge', 'number', 'sparkline'):
            tile.style = style
            self.tiles_changed.emit()
            self.changed.emit()

    def restore(self, entries: Any) -> None:
        """Tiles from their saved form (a workspace)."""
        self._tiles = TileSet.from_list(entries)
        self.tiles_changed.emit()
        self.changed.emit()

    # Values

    def _id_count(self, tile: Tile) -> int:
        can_id, extended = parse_id_tile_key(tile.key)
        entries = self._connection.session.statistics.entries
        return sum(
            entries[key].count for key in ((can_id, extended, True), (can_id, extended, False)) if key in entries
        )

    def _sample(self) -> None:
        now = time.monotonic()
        for tile in self._tiles.tiles:
            if tile.kind == 'id':
                self._rates.setdefault(tile.ident, RateHistory()).sample(now, self._id_count(tile))
        self.changed.emit()

    def _signal_range(self, tile: Tile, values: List[float]) -> tuple:
        low, high = tile.minimum, tile.maximum
        if low is None or high is None:
            message, _, signal = tile.key.partition('.')
            database = self._connection.session.decoder.database
            definition = database.signal_definition(message, signal) if hasattr(database, 'signal_definition') else None
            if definition is not None and definition.minimum is not None and definition.maximum is not None:
                low = definition.minimum if low is None else low
                high = definition.maximum if high is None else high
        if (low is None or high is None) and values:
            low = min(values) if low is None else low
            high = max(values) if high is None else high
        if low is None or high is None or high <= low:
            low, high = (low or 0.0), (low or 0.0) + 1.0
        return float(low), float(high)

    @pyqtProperty('QVariantList', notify=changed)
    def tiles(self) -> List[Dict[str, Any]]:
        """Per tile: ident, kind, key, style, value text, value, minimum, maximum (gauges), unit, history."""
        tracker = self._connection.session.signals
        result = []
        for tile in self._tiles.tiles:
            entry: Dict[str, Any] = {'ident': tile.ident, 'kind': tile.kind, 'key': tile.key, 'style': tile.style}
            if tile.kind == 'signal':
                series = tracker.series.get(tile.key)
                last = series.last if series is not None else None
                history = resample(series.times, series.values, last[0]) if last is not None else []
                low, high = self._signal_range(tile, history)
                entry.update(
                    {
                        'title': tile.key,
                        'value': last[1] if last is not None else 0.0,
                        'text': _format_value(last[1] if last is not None else None),
                        'unit': series.unit if series is not None else '',
                        'history': history,
                        'minimum': low,
                        'maximum': high,
                    }
                )
            else:
                rates = self._rates.get(tile.ident)
                history = list(rates.history) if rates is not None else []
                rate = history[-1] if history else 0.0
                database = self._connection.session.decoder.database
                can_id, extended = parse_id_tile_key(tile.key)
                definition = (
                    database.identifiers().get((can_id, extended)) if hasattr(database, 'identifiers') else None
                )
                name = getattr(definition, 'name', '')
                entry.update(
                    {
                        'title': f'{tile.key.removesuffix(" x")}' + (f' {name}' if name else ''),
                        'value': rate,
                        'text': f'{rate:.1f}',
                        'unit': 'frames/s',
                        'history': history,
                        'minimum': 0.0,
                        'maximum': max([1.0, *history]) * 1.2,
                    }
                )
            result.append(entry)
        return result

    # Database coverage

    @pyqtProperty('QVariantMap', notify=changed)
    def coverage(self) -> Dict[str, Any]:
        """How much of the traffic the loaded database knows: known/total identifiers and frames, the shares in
        percent (-1 without traffic or without a database) and the unknown identifiers with the most frames."""
        database = self._connection.session.decoder.database
        statistics = self._connection.session.statistics
        ids, flags, counts, _ = statistics.columns()
        frames = (flags & ERROR) == 0
        known = database.identifiers().keys() if hasattr(database, 'identifiers') else ()
        result = coverage(
            ids[frames].tolist(), ((flags[frames] & EXTENDED) != 0).tolist(), counts[frames].tolist(), known
        )
        loaded = database is not None
        return {
            'loaded': loaded,
            'known_ids': result.known_ids,
            'total_ids': result.total_ids,
            'id_share': result.id_share * 100 if loaded and result.id_share is not None else -1.0,
            'traffic_share': result.traffic_share * 100 if loaded and result.traffic_share is not None else -1.0,
            'unknown': [
                {'id': f'{can_id:08X}' if extended else f'{can_id:03X}', 'extended': extended, 'count': count}
                for can_id, extended, count in result.unknown[:UNKNOWN_LISTED]
            ],
            'unknown_count': len(result.unknown),
        }

    # Session totals

    @pyqtProperty('QVariantMap', notify=changed)
    def totals(self) -> Dict[str, Any]:
        """Duration, frames, payload bytes and the peak frame rate of the session."""
        session = self._connection.session
        statistics = session.bus_statistics
        start = session.start_time
        now = self._connection.session_now()
        duration = (now - start) if start is not None and now is not None else 0.0
        frames = statistics.last.rx_total + statistics.last.tx_total
        return {
            'duration': _format_duration(duration),
            'seconds': duration,
            'frames': frames,
            'bytes': statistics.total_bytes,
            'bytes_text': _format_bytes(statistics.total_bytes),
            'peak_rate': statistics.peak_rate,
            'errors': statistics.error_frames,
        }

    @pyqtProperty(float, notify=changed)
    def brs_share(self) -> float:
        """CAN FD: percent of FD frames sent with bit rate switch (-1 before the first FD frame)."""
        share = self._connection.session.bus_statistics.brs_share
        return -1.0 if share is None else share * 100

    @pyqtProperty(float, notify=changed)
    def data_load(self) -> float:
        """CAN FD: percent of the time spent in data phases at the data bitrate (-1 when unknown)."""
        load = self._connection.session.bus_statistics.last.data_load
        return -1.0 if load is None else load * 100
