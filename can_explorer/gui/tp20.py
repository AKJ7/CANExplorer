"""GUI controller of the KWP2000 & coding page: a channel to one module over VW TP 2.0, KWP2000 on ISO-TP or K-Line,
the module scan, measuring blocks (read once or live), coding records (KWP2000 local identifiers or UDS data
identifiers) edited field by field, security access and raw requests.

The channel is opened once and kept: TP 2.0 channel tests keep a TP 2.0 channel open and `KwpKeepAlive` the
diagnostic session on every transport. Module names, transports, measuring-block scaling and coding records come
from a label file the user loads (`core/diagnostics/diagnostic_labels.py`); none is built in. All logic lives in
`core/` (`kwp_transport`, `kwp_scan`, `kwp2000_client`, `measuring_blocks`, `coding`); this controller only runs it
and keeps what the view shows.
"""

import asyncio
from typing import Any, Awaitable, Callable, Dict, List, Optional

from PyQt6.QtCore import QObject, QUrl, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.app.plugin_diagnostics import TRANSPORT_LOCKS, TransportInUse, kwp_key
from can_explorer.core.bus.frames import format_hex, parse_hex_bytes
from can_explorer.core.diagnostics.coding import CodingError, CodingRecord, field_changes, write_record
from can_explorer.core.diagnostics.diagnostic_labels import LabelError, LabelFile
from can_explorer.core.diagnostics.kwp2000_client import KEEP_ALIVE_INTERVAL, KwpClient, KwpError, KwpKeepAlive
from can_explorer.core.diagnostics.kwp_scan import DEFAULT_TARGETS, parse_targets, scan_links
from can_explorer.core.diagnostics.kwp_transport import (
    TRANSPORT_NAMES,
    TRANSPORTS,
    KwpChannel,
    KwpLink,
    KwpLinkError,
    parse_transport,
)
from can_explorer.core.diagnostics.measuring_blocks import MeasuringBlock, MeasuringBlockError, read_measuring_block
from can_explorer.core.diagnostics.tp20 import Tp20Error
from can_explorer.core.diagnostics.kw1281 import describe_request as describe_kw1281
from can_explorer.core.protocols.kw1281 import Kw1281Error, login_data
from can_explorer.core.protocols.kwp2000 import describe_payload
from can_explorer.core.diagnostics.uds import UdsError, load_key_source
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

MAX_HISTORY = 200
LIVE_INTERVAL = 0.5  # Seconds between live measuring-block reads
SESSION_KEEP_ALIVE = KEEP_ALIVE_INTERVAL  # Idle seconds before TesterPresent keeps the session open
ERRORS = (
    KwpError,
    Tp20Error,
    CodingError,
    MeasuringBlockError,
    LabelError,
    UdsError,
    TransportInUse,
    ValueError,
    OSError,
)
KLINE_INTERFACES = ('elm327_kline', 'kline_raw')
SPIN_BOX_MAXIMUM = 0xFFFF  # Wider coding fields are edited as text


def _hex_byte(text: str, what: str) -> Optional[int]:
    """A byte from hex text, or None for an empty field."""
    text = str(text).strip().lower().removeprefix('0x')
    if not text:
        return None
    try:
        value = int(text, 16)
    except ValueError:
        raise ValueError(f'The {what} is a hex byte, e.g. 01') from None
    if not 0 <= value <= 0xFF:
        raise ValueError(f'The {what} must be 00-FF')
    return value


class Tp20Controller(QObject):
    """KWP2000 diagnostics (VW TP 2.0, ISO-TP or K-Line) over the connection's session."""

    changed = pyqtSignal()

    def __init__(self, connection, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._connection = connection
        self._labels: Optional[LabelFile] = None
        self._channel: Optional[KwpChannel] = None
        self._release_claim: Callable[[], None] = lambda: None  # The page's claim on the module's address
        self._kwp: Optional[KwpClient] = None
        self._keep_alive: Optional[KwpKeepAlive] = None
        self._transport: Optional[str] = None  # None: chosen from the connection (K-Line or CAN)
        self._module: Optional[int] = 0x01
        self._identification = ''  # KW1281: read when the channel opens
        self._busy = False
        self._error = ''
        self._history: List[Dict[str, Any]] = []
        # Scan
        self._scan_task: Optional[asyncio.Task] = None
        self._scan_results: List[Dict[str, Any]] = []
        self._scan_position = 0
        self._scan_total = 0
        # Measuring blocks
        self._block: Optional[MeasuringBlock] = None
        self._live_task: Optional[asyncio.Task] = None
        # Coding
        self._record: Optional[CodingRecord] = None
        self._coding_read: Optional[bytes] = None  # As read from the module
        self._coding_edit: Optional[bytes] = None  # As edited
        self._coding_backup: Optional[bytes] = None  # Before the last write
        self._coding_status = ''

    @property
    def session(self):
        return self._connection.session

    def _notify(self) -> None:
        self.changed.emit()

    # Properties: channel and labels

    @pyqtProperty(bool, notify=changed)
    def busy(self) -> bool:
        return self._busy

    @pyqtProperty(str, notify=changed)
    def error(self) -> str:
        """The last background error (a failed live read, a channel the module closed)."""
        return self._error

    @pyqtProperty(bool, notify=changed)
    def channel_open(self) -> bool:
        return self._channel is not None and self._channel.is_open

    @pyqtProperty(str, notify=changed)
    def module(self) -> str:
        return f'{self._module:02X}' if self._module is not None else ''

    @pyqtProperty(str, notify=changed)
    def module_name(self) -> str:
        return self._labels.module_name(self._module) if self._labels and self._module is not None else ''

    @pyqtProperty(str, notify=changed)
    def channel_text(self) -> str:
        if not self.channel_open:
            return ''
        text = self._channel.describe()
        return f'{text} — {self._identification}' if self._identification else text

    @pyqtProperty(bool, notify=changed)
    def kw1281(self) -> bool:
        """Whether the page uses VW KW1281 (login and fault codes instead of sessions and seed & key)."""
        return self.transport == 'kw1281'

    # Transport

    def _connection_config(self):
        return getattr(getattr(self.session, 'source', None), 'config', None)

    def _connection_is_kline(self) -> bool:
        return getattr(self._connection_config(), 'interface', '') in KLINE_INTERFACES

    def _connection_is_kw1281(self) -> bool:
        config = self._connection_config()
        return getattr(config, 'interface', '') == 'kline_raw' and '@kw1281' in str(getattr(config, 'channel', ''))

    @pyqtProperty(str, notify=changed)
    def transport(self) -> str:
        """'tp20', 'isotp', 'kline' or 'kw1281'; until chosen, KW1281 on a kline_raw connection in KW1281 mode, K-Line
        on another K-Line connection and TP 2.0 otherwise."""
        if self._transport is not None:
            return self._transport
        if self._connection_is_kw1281():
            return 'kw1281'
        return 'kline' if self._connection_is_kline() else 'tp20'

    @pyqtProperty('QVariantList', constant=True)
    def transports(self) -> List[Dict[str, str]]:
        return [{'key': key, 'name': TRANSPORT_NAMES[key]} for key in TRANSPORTS]

    @pyqtProperty(str, notify=changed)
    def default_targets(self) -> str:
        """What the scan visits by default on the chosen transport."""
        return DEFAULT_TARGETS[self.transport]

    @pyqtSlot(str, result=str)
    def set_transport(self, kind: str) -> str:
        try:
            kind = parse_transport(kind)
        except KwpLinkError as e:
            return str(e)
        if kind == self.transport:
            return ''
        if self.channel_open:
            return 'Close the channel before changing the transport'
        if self._scan_task is not None:
            return 'Wait for the scan to finish'
        self._transport = kind
        self._scan_results = []
        self._scan_position = self._scan_total = 0
        self._notify()
        return ''

    def _link(self, module: str, request: str, response: str) -> KwpLink:
        """The link the page's fields describe; on ISO-TP, identifiers left empty come from the label file's entry
        for the module."""
        kind = self.transport
        if kind == 'isotp' and not (str(request).strip() and str(response).strip()) and str(module).strip():
            address = _hex_byte(module, 'module address')
            known = self._labels.link(address) if self._labels else None
            if known is None or known.kind != 'isotp':
                raise KwpLinkError(
                    'Enter the request and response identifiers, e.g. 7E0 and 7E8 (or a module the label file gives '
                    'identifiers for)'
                )
            return known.with_address(address)
        link = KwpLink.build(kind, module, request, response)
        if link.kind == 'isotp' and link.address is None and self._labels is not None:
            link = link.with_address(self._labels.module_for(link))
        return link

    @pyqtProperty(str, notify=changed)
    def labels_name(self) -> str:
        return self._labels.path.name if self._labels and self._labels.path else ''

    @pyqtProperty('QVariantList', notify=changed)
    def history(self) -> List[Dict[str, Any]]:
        return list(self._history)

    def transport_error(self) -> str:
        if not self._connection.can_transmit:
            return 'This connection cannot send'
        if self.session is None or not self.session.is_open:
            return 'Connect first'
        return ''

    # Running operations

    def _record_history(self, request: bytes, response: Optional[bytes], description: str, positive: bool) -> None:
        self._history.append(
            {
                'request': format_hex(request),
                'request_description': describe_kw1281(request) if self.kw1281 else describe_payload(request),
                'response': format_hex(response) if response else '',
                'description': description,
                'positive': positive,
            }
        )
        del self._history[:-MAX_HISTORY]

    def _start(self, operation: Callable[[], Awaitable[None]], needs_channel: bool = True) -> str:
        if self._busy:
            return 'An operation is already in progress'
        error = self.transport_error()
        if error:
            return error
        if needs_channel and not self.channel_open:
            return 'Open a channel to the module first'
        self._busy = True
        self._error = ''
        self._notify()
        asyncio.ensure_future(self._run(operation))
        return ''

    async def _run(self, operation: Callable[[], Awaitable[None]]) -> None:
        try:
            await operation()
        except ERRORS as e:
            self._error = str(e)
        except Exception as e:  # Unexpected: keep the page usable
            logger.warning(f'TP 2.0 operation failed: {e}')
            self._error = str(e) or type(e).__name__
        finally:
            self._busy = False
            self._notify()

    # Labels

    @pyqtSlot(QUrl, result=str)
    def load_labels(self, url: QUrl) -> str:
        path = url.toLocalFile() if url.isLocalFile() else url.toString()
        try:
            self._labels = LabelFile.load(path)
        except LabelError as e:
            return str(e)
        if self._block is not None:
            self._block = self._labels.formula_table(self._module).apply(self._strip(self._block))
        self._notify()
        return ''

    @pyqtSlot()
    def unload_labels(self) -> None:
        self._labels = None
        self._notify()

    @staticmethod
    def _strip(block: MeasuringBlock) -> MeasuringBlock:
        from dataclasses import replace

        return replace(block, values=tuple(replace(v, name='', value=None, unit='', error='') for v in block.values))

    # Channel

    @pyqtSlot(str, str, result=str)
    @pyqtSlot(str, str, str, str, result=str)
    def open_channel(self, module: str, session: str, request: str = '', response: str = '') -> str:
        """Open a channel to `module` (TP 2.0 logical address, K-Line target, or the label key of an ISO-TP module)
        or — on ISO-TP — to the `request`/`response` identifiers, and start `session` (hex; empty: none)."""
        if self.channel_open:
            return 'A channel is already open; close it first'
        if self._scan_task is not None:
            return 'Wait for the scan to finish'
        try:
            link = self._link(module, request, response)
            session_byte = _hex_byte(session, 'session')
        except ValueError as e:
            return str(e)

        async def operation():
            self._module = link.address
            self._clear_module_state()
            self._release_claim()  # A channel the module closed by itself
            self._release_claim = TRANSPORT_LOCKS.claim(self.session, kwp_key(link), 'the TP 2.0 page', link.describe())
            channel = KwpChannel(self.session, link)
            try:
                await channel.open()
            except BaseException:
                channel.close()
                self._release_claim()
                raise
            self._channel = channel
            self._kwp = channel.client
            if link.kind == 'kw1281':  # No sessions; the interface keeps the link alive
                self._identification = (await self._kwp.read_identification()).describe()
                return
            if session_byte is not None:
                request = bytes([0x10, session_byte])
                result = await self._kwp.request(request)
                self._record_history(request, result.response, result.description, result.positive)
                if not result.positive:
                    self._error = f'The channel is open, but the session was not started: {result.description}'
                    return
            self._keep_alive = KwpKeepAlive(self._kwp, SESSION_KEEP_ALIVE)
            self._keep_alive.start()

        return self._start(operation, needs_channel=False)

    def _clear_module_state(self) -> None:
        self._identification = ''
        self._block = None
        self._record = None
        self._coding_read = self._coding_edit = self._coding_backup = None
        self._coding_status = ''

    @pyqtSlot()
    def close_channel(self) -> None:
        self._stop_live()
        if self._keep_alive is not None:
            self._keep_alive.stop()
            self._keep_alive = None
        channel, self._channel, self._kwp = self._channel, None, None
        if channel is not None:
            channel.close()  # TP 2.0: sends the disconnect synchronously; no background task to outlive the page
        self._release_claim()
        self._notify()

    # Scan

    @pyqtProperty(bool, notify=changed)
    def scanning(self) -> bool:
        return self._scan_task is not None

    @pyqtProperty(str, notify=changed)
    def scan_progress(self) -> str:
        if not self._scan_total:
            return ''
        found = len(self._scan_results)
        what = 'identifier pairs' if self.transport == 'isotp' else 'addresses'
        return f'{self._scan_position} of {self._scan_total} {what}, {found} module(s) found'

    @pyqtProperty('QVariantList', notify=changed)
    def scan_results(self) -> List[Dict[str, Any]]:
        return list(self._scan_results)

    @pyqtSlot(str, str, str, result=str)
    def scan(self, addresses: str, identification: str, session: str) -> str:
        if self._scan_task is not None:
            return 'A scan is already running'
        error = self.transport_error()
        if error:
            return error
        if self.channel_open:
            return 'Close the channel first: the scan opens channels of its own'
        try:
            targets = parse_targets(self.transport, addresses)
            option = _hex_byte(identification, 'identification option')
            session_byte = _hex_byte(session, 'session') if option is not None else None
        except ValueError as e:
            return str(e)
        self._scan_results = []
        self._scan_position, self._scan_total = 0, len(targets)
        self._error = ''
        task = asyncio.ensure_future(self._run_scan(targets, option, session_byte))
        # A done callback, not a finally: a task cancelled before it starts never runs its body
        task.add_done_callback(self._scan_done)
        self._scan_task = task
        self._notify()
        return ''

    async def _run_scan(self, targets: List[KwpLink], option: Optional[int], session_byte: Optional[int]) -> None:
        try:
            results = scan_links(
                self.session, targets, identification=option, diagnostic_session=session_byte, labels=self._labels
            )
            async for result in results:
                self._scan_position += 1
                if result.found:
                    entry = result.as_dict()
                    for key in ('name', 'identification_text', 'error', 'request', 'response'):
                        entry.setdefault(key, '')
                    self._scan_results.append(entry)
                self._notify()
        except ERRORS as e:
            self._error = str(e)

    def _scan_done(self, task: asyncio.Task) -> None:
        if self._scan_task is task:
            self._scan_task = None
        self._notify()

    @pyqtSlot()
    def stop_scan(self) -> None:
        if self._scan_task is not None:
            self._scan_task.cancel()

    # Measuring blocks

    @pyqtProperty('QVariantMap', notify=changed)
    def block(self) -> Dict[str, Any]:
        if self._block is None:
            return {}
        values = [{'name': v.name, 'text': v.text, 'raw': v.raw, 'error': v.error} for v in self._block.values]
        return {'group': self._block.group, 'values': values, 'unparsed': format_hex(self._block.rest)}

    @pyqtProperty(bool, notify=changed)
    def live(self) -> bool:
        return self._live_task is not None

    async def _read_block(self, group: int) -> None:
        table = self._labels.formula_table(self._module) if self._labels else None
        self._block = await read_measuring_block(self._kwp, group, table)

    @staticmethod
    def _group(text: str) -> int:
        try:
            group = int(str(text).strip(), 10)
        except ValueError:
            raise ValueError('The group is a number, 0-255') from None
        if not 0 <= group <= 255:
            raise ValueError('The group is a number, 0-255')
        return group

    @pyqtSlot(str, result=str)
    def read_group(self, group: str) -> str:
        try:
            number = self._group(group)
        except ValueError as e:
            return str(e)
        return self._start(lambda: self._read_block(number))

    @pyqtSlot(bool, str, result=str)
    def set_live(self, on: bool, group: str) -> str:
        if not on:
            self._stop_live()
            self._notify()
            return ''
        if not self.channel_open:
            return 'Open a channel to the module first'
        try:
            number = self._group(group)
        except ValueError as e:
            return str(e)
        self._stop_live()
        self._live_task = asyncio.ensure_future(self._run_live(number))
        self._notify()
        return ''

    async def _run_live(self, group: int) -> None:
        try:
            while self.channel_open:
                try:
                    await self._read_block(group)
                except ERRORS as e:
                    self._error = str(e)
                    return
                self._notify()
                await asyncio.sleep(LIVE_INTERVAL)
        finally:
            # Let a cancel propagate (cancel-safe), but do not clear a newer live task started since
            if self._live_task is asyncio.current_task():
                self._live_task = None
            self._notify()

    def _stop_live(self) -> None:
        if self._live_task is not None:
            self._live_task.cancel()
            self._live_task = None

    # Coding

    @pyqtProperty('QVariantList', notify=changed)
    def coding_records(self) -> List[str]:
        if self._labels is None or self._module is None:
            return []
        return [r.name for r in self._labels.coding_records(self._module)]

    @pyqtProperty(str, notify=changed)
    def coding_record(self) -> str:
        return f'{self._record.name} ({self._record.location()})' if self._record else ''

    @pyqtProperty(str, notify=changed)
    def coding_hex(self) -> str:
        return format_hex(self._coding_edit) if self._coding_edit is not None else ''

    @pyqtProperty(str, notify=changed)
    def coding_original_hex(self) -> str:
        return format_hex(self._coding_read) if self._coding_read is not None else ''

    @pyqtProperty(str, notify=changed)
    def coding_backup_hex(self) -> str:
        return format_hex(self._coding_backup) if self._coding_backup is not None else ''

    @pyqtProperty(bool, notify=changed)
    def coding_modified(self) -> bool:
        return self._coding_edit is not None and self._coding_edit != self._coding_read

    @pyqtProperty(str, notify=changed)
    def coding_status(self) -> str:
        return self._coding_status

    @pyqtProperty('QVariantList', notify=changed)
    def coding_fields(self) -> List[Dict[str, Any]]:
        if self._record is None or self._coding_edit is None:
            return []
        original = {v.field.name: v.value for v in self._record.decode(self._coding_read or b'')}
        fields = []
        for value in self._record.decode(self._coding_edit):
            definition = value.field
            options = [{'value': v, 'text': f'{v} — {name}'} for v, name in sorted(definition.values.items())]
            fields.append(
                {
                    'name': definition.name,
                    'location': definition.location(),
                    'value': value.value,
                    'text': value.text,
                    'maximum': definition.maximum,
                    'wide': definition.maximum > SPIN_BOX_MAXIMUM,
                    'options': options,
                    'description': definition.description,
                    'changed': original.get(definition.name) != value.value,
                }
            )
        return fields

    @pyqtProperty('QVariantList', notify=changed)
    def coding_changes(self) -> List[str]:
        """The edits as text, for the confirmation before writing."""
        if not self.coding_modified:
            return []
        if self._record.fields:
            lines = [
                f'{f.name}: {f.text(before)} → {f.text(after)}'
                for f, before, after in field_changes(self._record, self._coding_read, self._coding_edit)
            ]
            if lines:
                return lines
        return [f'{format_hex(self._coding_read)} → {format_hex(self._coding_edit)}']

    def _resolve_record(self, name: str, location: str) -> CodingRecord:
        """A label file's record by name, or a raw location: '9A' or 'kwp:9A' (KWP2000 local identifier), 'uds:0600'
        (UDS data identifier, read with 0x22 and written with 0x2E)."""
        if self.kw1281:
            raise CodingError(
                "KW1281 keeps a module's coding in its identification (shown above). Recoding (block 0x10) is not "
                'structured — its layout is confirmed by one source only; send it from Requests with your bytes'
            )
        if str(location).strip():
            protocol, colon, identifier = str(location).strip().partition(':')
            if not colon:
                identifier, protocol = protocol, 'kwp'
            protocol = protocol.strip().lower()
            if protocol == 'kwp':
                value = _hex_byte(identifier, 'local identifier')
                if value is None:
                    raise CodingError('Enter the local identifier, e.g. 9A')
                return CodingRecord(f'local identifier 0x{value:02X}', 'kwp', value)
            if protocol == 'uds':
                text = identifier.strip().lower().removeprefix('0x')
                try:
                    value = int(text, 16)
                except ValueError:
                    raise CodingError('The data identifier is hex, e.g. uds:0600') from None
                return CodingRecord(f'data identifier 0x{value:04X}', 'uds', value)
            raise CodingError('Give a local identifier (9A or kwp:9A) or a UDS data identifier (uds:0600)')
        if self._labels is None:
            raise CodingError('Load a label file, or enter the identifier of the record')
        if self._module is None:
            raise CodingError('This module has no label-file entry; enter the identifier of the record')
        return self._labels.coding_record(self._module, name)

    @pyqtSlot(str, str, result=str)
    def read_coding(self, name: str, location: str) -> str:
        try:
            record = self._resolve_record(name, location)
        except ValueError as e:  # CodingError, LabelError
            return str(e)

        async def operation():
            data = await record.read(self._kwp)
            self._record, self._coding_read, self._coding_edit = record, data, data
            self._coding_status = f'Read {len(data)} bytes'

        return self._start(operation)

    @pyqtSlot(str, int, result=str)
    def set_field(self, name: str, value: int) -> str:
        if self._record is None or self._coding_edit is None:
            return 'Read the coding first'
        try:
            self._coding_edit = self._record.apply(self._coding_edit, {name: int(value)})
        except CodingError as e:
            return str(e)
        self._notify()
        return ''

    @pyqtSlot(str, str, result=str)
    def set_field_text(self, name: str, text: str) -> str:
        """Set a field from text, decimal or 0x hex (for fields too wide for a spin box)."""
        text = str(text).strip()
        try:
            value = int(text, 16) if text.lower().startswith('0x') else int(text, 10)
        except ValueError:
            return f'{name}: enter a whole number, decimal or 0x hex'
        return self.set_field(name, value)

    @pyqtSlot(str, result=str)
    def set_coding_bytes(self, text: str) -> str:
        if self._record is None or self._coding_read is None:
            return 'Read the coding first'
        try:
            data = parse_hex_bytes(text)
        except ValueError as e:
            return str(e)
        if len(data) != len(self._coding_read):
            return f'The record is {len(self._coding_read)} bytes, got {len(data)}'
        self._coding_edit = data
        self._notify()
        return ''

    @pyqtSlot()
    def revert_coding(self) -> None:
        self._coding_edit = self._coding_read
        self._notify()

    @pyqtSlot(result=str)
    def write_coding(self) -> str:
        if self._record is None or self._coding_read is None:
            return 'Read the coding first'
        if not self.coding_modified:
            return 'Nothing changed'
        record, before, target = self._record, self._coding_read, self._coding_edit

        async def operation():
            result = await write_record(self._kwp, record, target, expected_before=before)
            self._coding_backup = result.before
            if result.verified:
                self._coding_read = self._coding_edit = result.read_back
                self._coding_status = 'Written and read back: the module kept the new coding'
            else:
                kept = format_hex(result.read_back) if result.read_back is not None else 'nothing'
                self._coding_read = self._coding_edit = result.read_back or before
                self._coding_status = f'Written, but the module reads back {kept}: it did not keep the new coding'
            where = self._channel.link.describe() if self._channel is not None else 'the module'
            logger.info(f'Coding of {where} {record.name}: {format_hex(before)} -> {format_hex(target)}')

        return self._start(operation)

    # Security access and raw requests

    @pyqtSlot(str, str, result=str)
    def security_access(self, level: str, source: str) -> str:
        if self.kw1281:
            return 'KW1281 has no seed & key: use Login with the login code'
        try:
            number = int(str(level).strip() or '1', 16)
            if not 1 <= number <= 0x7F or number % 2 == 0:
                return 'The level is odd, 01-7F'
            source = str(source).strip()
            if not source:
                return 'Choose a key file (compute_key) or enter keystore:<entry>'
            if source.startswith('file://'):
                source = QUrl(source).toLocalFile()
            compute_key = load_key_source(source)
        except (ValueError, UdsError) as e:
            return str(e)

        async def operation():
            unlocked = await self._kwp.security_access(number, compute_key)
            description = f'Level {number} unlocked' if unlocked else f'Level {number} was already unlocked'
            self._record_history(bytes([0x27, number]), None, description, True)

        return self._start(operation)

    @pyqtSlot(str, result=str)
    def raw_request(self, payload: str) -> str:
        try:
            request = parse_hex_bytes(payload)
        except ValueError as e:
            return str(e)
        if not request:
            return 'Enter the request bytes, e.g. 21 01'

        async def operation():
            result = await self._kwp.request(request)
            self._record_history(request, result.response, result.description, result.positive)

        return self._start(operation)

    # KW1281

    @pyqtSlot(str, str, result=str)
    def login(self, code: str, workshop_code: str) -> str:
        """KW1281 Login (0x2B) with the login code and a workshop code (decimal)."""
        if not self.kw1281:
            return 'Login is a KW1281 service'
        try:
            code_value = int(str(code).strip(), 10)
            workshop = int(str(workshop_code).strip() or '0', 10)
            data = login_data(code_value, workshop)
        except ValueError:
            return 'The login code and workshop code are decimal numbers'
        except Kw1281Error as e:
            return str(e)

        async def operation():
            result = await self._kwp.request(bytes([0x2B]) + data)
            self._record_history(bytes([0x2B]) + data, result.response, result.description, result.positive)

        return self._start(operation)

    @pyqtSlot(result=str)
    def read_fault_codes(self) -> str:
        if not self.kw1281:
            return 'Fault codes are read here for KW1281; use the raw request for KWP2000 (0x18)'

        async def operation():
            codes = await self._kwp.read_fault_codes()
            text = ', '.join(code.describe() for code in codes) or 'No fault codes'
            self._record_history(b'\x07', None, f'{len(codes)} fault code(s): {text}', True)

        return self._start(operation)

    @pyqtSlot(result=str)
    def clear_fault_codes(self) -> str:
        if not self.kw1281:
            return 'Fault codes are cleared here for KW1281; use the raw request for KWP2000 (0x14)'

        async def operation():
            result = await self._kwp.request(b'\x05')
            self._record_history(b'\x05', result.response, result.description, result.positive)

        return self._start(operation)

    @pyqtSlot()
    def clear_history(self) -> None:
        self._history = []
        self._notify()

    def shutdown(self) -> None:
        self.stop_scan()
        self._stop_live()
        if self._keep_alive is not None:
            self._keep_alive.stop()
            self._keep_alive = None
        if self._channel is not None:
            self._channel.close()  # TP 2.0: sends the disconnect without waiting
            self._channel = None
        self._release_claim()
