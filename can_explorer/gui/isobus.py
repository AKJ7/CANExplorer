"""The ISOBUS page of a connection: the VT object pools and Task Controller DDOPs transferred on the bus (or opened
from a file), as a tree of objects, a rough drawing of a mask, and saved to a file."""

import asyncio
import random
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QObject, QUrl, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.networks.isobus_objects import (
    MASK_TYPES,
    ddop_rows,
    looks_like_ddop,
    parse_ddop,
    parse_object_pool,
    pool_rows,
    render_svg,
)
from can_explorer.core.networks.isobus_vt_client import VtClientError, WorkingSetClient
from can_explorer.core.networks.j1939_tools import J1939Name
from can_explorer.core.protocols.isobus import TransferredPool, collect_pools, ddi_name
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

MAX_SCAN_FRAMES = 2_000_000  # Frames of the trace scanned for transfers
WORKING_SET_ADDRESS = 0x80


def working_set_name() -> J1939Name:
    """The NAME the working set claims its address with: agriculture (industry group 2), arbitrary address capable,
    a random identity number."""
    return J1939Name((1 << 63) | (2 << 60) | random.getrandbits(21))


def _path(url: QUrl) -> Path:
    return Path(url.toLocalFile() if url.isLocalFile() else url.toString())


class IsobusController(QObject):
    changed = pyqtSignal()
    drawing_changed = pyqtSignal()
    upload_changed = pyqtSignal()

    def __init__(self, connection, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._connection = connection
        self._pools: List[TransferredPool] = []
        self._labels: List[str] = []
        self._selected = -1
        self._rows: List[Dict[str, Any]] = []
        self._note = ''
        self._parsed = None
        self._drawing = ''
        self._drawings = 0
        self._directory: Optional[tempfile.TemporaryDirectory] = None
        self._client: Optional[WorkingSetClient] = None
        self._upload_state = ''

    @pyqtProperty(bool, constant=True)
    def active(self) -> bool:
        return self._connection.protocol == 'ISOBUS'

    @pyqtProperty('QVariantList', notify=changed)
    def pools(self) -> List[Dict[str, Any]]:
        return [
            {'index': index, 'label': label, 'kind': pool.kind, 'size': len(pool.data)}
            for index, (pool, label) in enumerate(zip(self._pools, self._labels, strict=True))
        ]

    @pyqtProperty(int, notify=changed)
    def selected(self) -> int:
        return self._selected

    @pyqtProperty('QVariantList', notify=changed)
    def rows(self) -> List[Dict[str, Any]]:
        return self._rows

    @pyqtProperty(str, notify=changed)
    def note(self) -> str:
        return self._note

    @pyqtProperty('QVariantList', notify=changed)
    def masks(self) -> List[Dict[str, Any]]:
        """The objects that can be drawn, in the selected VT pool."""
        if self._parsed is None or not hasattr(self._parsed, 'roots'):
            return []
        return [
            {'id': object_id, 'label': f'{object_id} {self._parsed.objects[object_id].type_name}'}
            for object_id in self._parsed.order
            if self._parsed.objects[object_id].object_type in MASK_TYPES
        ]

    @pyqtProperty(str, notify=drawing_changed)
    def drawing(self) -> str:
        """URL of the SVG of the last object drawn ('' for none)."""
        return self._drawing

    # Sources

    @pyqtSlot(result=str)
    def scan(self) -> str:
        """Collect the object pools and DDOPs transferred in the trace. Returns a message for the user."""
        trace = self._connection.session.trace
        start = max(trace.first, trace.total - MAX_SCAN_FRAMES)
        found, frames = collect_pools(frame.message for frame in trace.iter_from(start))
        kept = [pool for pool in self._pools if pool.source < 0]  # Files stay
        self._pools = kept + found
        self._labels = self._labels[: len(kept)] + [
            f'{"Object pool" if pool.kind == "vt" else "DDOP"} from 0x{pool.source:02X} ({len(pool.data)} bytes)'
            for pool in found
        ]
        if found:
            self._select(len(kept))
        self.changed.emit()
        return (
            f'{len(found)} transfer(s) in {frames} frames' if found else f'No object pool transfer in {frames} frames'
        )

    @pyqtSlot(QUrl, result=str)
    def open_file(self, url: QUrl) -> str:
        path = _path(url)
        try:
            data = path.read_bytes()
        except OSError as e:
            return f'Could not read {path.name}: {e}'
        kind = (
            'ddop' if looks_like_ddop(data) or path.suffix.lower() in ('.ddop', '.bin') and data[:3] == b'DVC' else 'vt'
        )
        self._pools.append(TransferredPool(kind, -1, data))
        self._labels.append(f'{path.name} ({len(data)} bytes)')
        self._select(len(self._pools) - 1)
        self.changed.emit()
        return ''

    @pyqtSlot(int)
    def select(self, index: int) -> None:
        self._select(index)
        self.changed.emit()

    def _select(self, index: int) -> None:
        if not 0 <= index < len(self._pools):
            return
        self._selected = index
        pool = self._pools[index]
        if pool.kind == 'ddop':
            self._parsed = parse_ddop(pool.data)
            self._rows = ddop_rows(self._parsed, ddi_name)
            count = len(self._parsed.objects)
        else:
            self._parsed = parse_object_pool(pool.data)
            self._rows = pool_rows(self._parsed)
            count = len(self._parsed.objects)
        self._note = f'{count} objects' + (f'; {self._parsed.note}' if self._parsed.note else '')
        self._drawing = ''
        self.drawing_changed.emit()

    # Results

    @pyqtSlot(int, result=str)
    def draw(self, object_id: int) -> str:
        """Draw an object of the selected VT pool; the drawing's URL is in `drawing`. Returns an error or ''."""
        if self._parsed is None or not hasattr(self._parsed, 'roots'):
            return 'Select an object pool first'
        try:
            svg = render_svg(self._parsed, object_id)
        except KeyError as e:
            return str(e)
        if self._directory is None:
            self._directory = tempfile.TemporaryDirectory(prefix='canexplorer-isobus-')
        self._drawings += 1
        path = Path(self._directory.name) / f'mask-{self._drawings}.svg'  # A new name each time: no stale cache
        path.write_text(svg, encoding='utf-8')
        self._drawing = QUrl.fromLocalFile(str(path)).toString()
        self.drawing_changed.emit()
        return ''

    @pyqtSlot(QUrl, result=str)
    def save(self, url: QUrl) -> str:
        """Write the selected pool's bytes to a file (.iop for an object pool). Returns an error or ''."""
        if not 0 <= self._selected < len(self._pools):
            return 'Select a pool first'
        path = _path(url)
        try:
            path.write_bytes(self._pools[self._selected].data)
        except OSError as e:
            return f'Could not write {path.name}: {e}'
        logger.info(f'Saved ISOBUS pool to {path}')
        return ''

    # Taking part: a minimal working set (experimental, core/networks/isobus_vt_client.py)

    @pyqtProperty(str, notify=upload_changed)
    def upload_state(self) -> str:
        """'' (none), 'uploading', 'connected', or the error of the last upload."""
        return self._upload_state

    @pyqtSlot(result=str)
    def upload_to_vt(self) -> str:
        """Upload the selected object pool to the VT on the bus as a working set. Returns an error or ''."""
        if not self._connection.can_transmit or not self._connection.connected:
            return 'Connect to a bus first'
        if not 0 <= self._selected < len(self._pools) or self._pools[self._selected].kind != 'vt':
            return 'Select a VT object pool first'
        self.stop_working_set()
        self._client = WorkingSetClient(
            self._connection.session, working_set_name(), self._pools[self._selected].data, WORKING_SET_ADDRESS
        )
        self._set_upload_state('uploading')
        asyncio.ensure_future(self._upload(self._client))
        return ''

    async def _upload(self, client: WorkingSetClient) -> None:
        try:
            result = await client.upload()
            state = 'connected'
            logger.info(f'Working set at 0x{result.address:02X} uploaded to the VT at 0x{result.vt_address:02X}')
        except VtClientError as e:
            state = str(e)
            client.close()
        except Exception as e:  # noqa: BLE001 - shown to the user
            logger.warning(f'Upload to the VT failed: {e}')
            state = f'Upload failed: {e}'
            client.close()
        if client is self._client:
            self._set_upload_state(state)

    @pyqtSlot()
    def stop_working_set(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
        self._set_upload_state('')

    def _set_upload_state(self, state: str) -> None:
        self._upload_state = state
        self.upload_changed.emit()
