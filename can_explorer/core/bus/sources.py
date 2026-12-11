import asyncio
import socket
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, List, Optional, Protocol

import can

from can_explorer.core.logs.log_formats import is_log_file, unsupported_message
from can_explorer.core.bus.batch_reader import BatchReader
from can_explorer.core.logs.breakpoints import BreakpointSet
from can_explorer.core.logs.canxl_logs import open_log_reader
from can_explorer.core.bus.frame_batch import FrameBatch
from can_explorer.core.logs.playback import PlaybackClock, scan_log
from can_explorer.core.bus.socket_tuning import RECEIVE_BUFFER, enlarge_receive_buffer, socket_drops
from can_explorer.core.bus.canxl import XlMessage
from can_explorer.core.bus.canxl import build as canxl_build
from can_explorer.core.bus.canxl_socket import enable_canxl, supports_canxl
from can_explorer.core.bus.socketcan_reader import SocketCanReader
from can_explorer.core.interfaces.usb_backend import prepare_interface
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

# Receive timeout of the notifier thread; bounds how long closing a bus blocks the caller
NOTIFIER_TIMEOUT = 0.1
COLUMNAR_RECEIVE = True  # SocketCAN: receive straight into columns (core/bus/socketcan_reader.py) instead of python-can
# How long send() waits for the bus to accept a frame before failing. A real CAN interface accepts it at once, but
# a serial adapter (ELM327, GVRET, …) runs a short dialogue per frame — stop monitoring, set the header, write the
# data — of several round-trips, so a tight bound makes a working-but-slow adapter fail spuriously on a loaded
# machine. This caps how long a stuck bus can block the caller; the adapters keep their own, longer internal limit.
SEND_TIMEOUT = 1.0
# Upper bound of messages handed to the event loop at once, so a burst cannot stall the GUI
MAX_BATCH = 5_000
# Messages read from a log file per chunk, and chunks buffered ahead of the consumer
FILE_CHUNK = 1_000
FILE_CHUNKS_AHEAD = 8

_EOF = object()


class SourceError(Exception):
    pass


# GMLAN single-wire CAN (SWCAN) runs at 33.333 kbit/s, with an optional 83.333 kbit/s high-speed mode for flashing
GMLAN_SINGLE_WIRE_BITRATE = 33_333
GMLAN_SINGLE_WIRE_HIGH_SPEED = 83_333
# python-can backends whose can.Bus accepts a single_wire option to switch the transceiver
SINGLE_WIRE_INTERFACES = frozenset({'kvaser'})
# LIN adapters with a vendor API (core/interfaces/lin_adapter.py): they take the LIN baud rate as their bitrate
LIN_ADAPTER_INTERFACES = frozenset({'plin', 'kvaser_lin', 'vector_lin', 'tosun_lin'})


def _queue_socketcand_frames(bus, text: str, convert) -> str:
    """Parse the complete '< ... >' messages in `text` into the bus's receive queue; return the incomplete rest.

    python-can parses its receive buffer only after the next TCP read, so frames that arrive together with the
    handshake reply would otherwise wait for the next packet (forever on a quiet bus).
    """
    while True:
        start = text.find('<')
        end = text.find('>', start)
        if start == -1 or end == -1:
            return text[start:] if start != -1 else ''
        message = convert(text[start : end + 1])
        if message is not None:
            message.channel = bus.channel
            bus._SocketCanDaemonBus__message_buffer.append(message)
        text = text[end + 1 :]


# Valid CAN FD payload lengths (DLC 0..15)
_SOCKETCAND_FD_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
# socketcand's CAN FD flags (linux/can.h)
_CANFD_BRS = 0x01
_CANFD_ESI = 0x02
# An unfinished '< ... >' message longer than this is garbage: no socketcand message (a 64-byte CAN FD frame is about
# 170 characters) comes close, so the receive buffer cannot grow without bound on a corrupt stream
_SOCKETCAND_MAX_PENDING = 512


def _socketcand_fd_length(length: int) -> int:
    """Return the smallest valid CAN FD payload length that holds `length` bytes."""
    for valid in _SOCKETCAND_FD_LENGTHS:
        if valid >= length:
            return valid
    raise ValueError(f'A CAN FD frame carries at most 64 bytes, got {length}')


def _parse_socketcand_fd_frame(text: str) -> tuple[Optional[can.Message], bool]:
    """Parse socketcand's '< fdframe ... >' raw-mode message into a CAN FD can.Message (None if it is malformed).

    Returns the message and whether it came in the legacy format.

    Current socketcand sends '< fdframe ID FLAGS SECS.USECS DATA >' (FLAGS hex: 0x01 BRS, 0x02 ESI). Its 2020
    rawmode-canfd branch sent '< fdframe ID SECS.USECS DATA >' without flags; both are accepted, told apart by the
    second field (a timestamp has a dot, flags have none).
    """
    if not text.endswith('>'):
        logger.warning(f'socketcand: incomplete CAN FD frame {text!r}')
        return None, False
    parts = text[len('< fdframe ') : -1].split()
    legacy = False
    try:
        legacy = '.' in parts[1]
        if legacy:
            identifier, flags, timestamp, data = parts[0], 0, parts[1], parts[2:]
        else:
            identifier, flags, timestamp, data = parts[0], int(parts[1], 16), parts[2], parts[3:]
        if len(data) > 1:
            raise ValueError('unexpected field after the data')
        message = can.Message(
            timestamp=float(timestamp),
            arbitration_id=int(identifier, 16) & 0x1FFFFFFF,
            is_extended_id=len(identifier) == 8,
            is_fd=True,
            bitrate_switch=bool(flags & _CANFD_BRS),
            error_state_indicator=bool(flags & _CANFD_ESI),
            data=bytes.fromhex(data[0]) if data else b'',
            is_rx=True,
            check=True,
        )
    except (IndexError, ValueError) as error:
        logger.warning(f'socketcand: cannot parse CAN FD frame {text!r}: {error}')
        return None, legacy
    return message, legacy


def _socketcand_fd_command(msg: can.Message, legacy: bool = False) -> str:
    """The raw-mode command that sends the CAN FD frame `msg`.

    Current socketcand takes '< fdsend ID FLAGS LEN B0 B1 ... >' (FLAGS and bytes hex, LEN decimal); its 2020
    rawmode-canfd branch took '< sendfd ID LEN B0 B1 ... >' without flags (`legacy`). The data is zero-padded to a
    valid CAN FD length, which the legacy branch requires and current socketcand would do itself.
    """
    length = _socketcand_fd_length(len(msg.data))
    data = bytes(msg.data).ljust(length, b'\x00')
    if msg.is_extended_id:
        identifier = f'{msg.arbitration_id & 0x1FFFFFFF:08X}'
    else:
        identifier = f'{msg.arbitration_id & 0x7FF:03X}'
    fields = [identifier]
    if not legacy:
        flags = (_CANFD_BRS if msg.bitrate_switch else 0) | (_CANFD_ESI if msg.error_state_indicator else 0)
        fields.append(f'{flags:02X}')
    fields.append(str(length))
    fields.extend(f'{byte:02X}' for byte in data)
    return f'< {"sendfd" if legacy else "fdsend"} {" ".join(fields)} >'


def _patch_socketcand_fd() -> None:
    """Teach python-can's SocketCanDaemonBus the CAN FD frames of socketcand's raw mode.

    python-can only knows '< frame ... >' and '< send ... >': it drops received CAN FD frames and cannot send any.
    socketcand passes CAN FD frames when the CAN interface on its side is in FD mode (MTU of CANFD_MTU, e.g.
    'ip link set can0 type can bitrate 500000 dbitrate 2000000 fd on'); with a socketcand or an interface without
    CAN FD, nothing changes: classic frames keep working and CAN FD frames never arrive.

    The patch
      * wraps convert_ascii_message_to_can_message so that '< fdframe ... >' becomes a CAN FD can.Message (all other
        messages go to the original converter),
      * replaces _recv_internal with a parser that splits the TCP stream at '< ... >', runs every complete message
        through the converter and reports a closed connection instead of spinning on it,
      * sends messages with is_fd=True as '< fdsend ... >' — or as the legacy '< sendfd ... >' once the server has
        shown it speaks the 2020 rawmode-canfd format; classic frames still use the original send().
    """
    import select

    try:
        from can.interfaces.socketcand import socketcand as module

        bus_class = module.SocketCanDaemonBus
        original_convert = module.convert_ascii_message_to_can_message
    except (ImportError, AttributeError):
        return
    if getattr(bus_class, '_canexplorer_fd_patched', False):
        return

    def convert(text: str):
        if text.startswith('< fdframe '):
            return _parse_socketcand_fd_frame(text)[0]
        return original_convert(text)

    def queue_frames(bus, text: str) -> str:
        def convert_and_note_format(message_text: str):
            if not message_text.startswith('< fdframe '):
                return original_convert(message_text)
            message, legacy = _parse_socketcand_fd_frame(message_text)
            if message is not None and legacy:
                bus._canexplorer_fd_legacy = True  # this server answers '< sendfd ... >', not '< fdsend ... >'
            return message

        rest = _queue_socketcand_frames(bus, text, convert_and_note_format)
        if len(rest) > _SOCKETCAND_MAX_PENDING:
            logger.warning(f'socketcand: discarding unterminated message {rest[:80]!r}…')
            return ''
        return rest

    def recv_internal(self, timeout):
        queue = self._SocketCanDaemonBus__message_buffer
        if queue:
            return queue.popleft(), False
        sock = self._SocketCanDaemonBus__socket
        try:
            ready, _, _ = select.select([sock], [], [], timeout)
            if not ready:
                return None, False
            chunk = sock.recv(4096)
            if self._SocketCanDaemonBus__tcp_tune and hasattr(socket, 'TCP_QUICKACK'):
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK, 1)
                except OSError:
                    pass  # only a latency tweak: never lose the chunk just received over it
            text = chunk.decode('ascii')
        except (OSError, UnicodeDecodeError) as error:
            raise can.CanOperationError(f'socketcand: receiving failed: {error}') from error
        if not chunk:
            raise can.CanOperationError('socketcand: connection closed by the server')
        self._SocketCanDaemonBus__receive_buffer = queue_frames(self, self._SocketCanDaemonBus__receive_buffer + text)
        if queue:
            return queue.popleft(), False
        return None, False

    original_send = bus_class.send

    def send(self, msg, timeout=None):
        if not msg.is_fd:
            return original_send(self, msg, timeout)
        command = _socketcand_fd_command(msg, legacy=getattr(self, '_canexplorer_fd_legacy', False))
        try:
            self._tcp_send(command)
        except OSError as error:
            raise can.CanOperationError(f'socketcand: sending failed: {error}') from error

    module.convert_ascii_message_to_can_message = convert
    bus_class._recv_internal = recv_internal
    bus_class.send = send
    bus_class._canexplorer_fd_patched = True


def _patch_socketcand() -> None:
    """Work around python-can's SocketCanDaemonBus._expect_msg, which requires one TCP read to be exactly '< ok >'.

    With traffic on the bus, socketcand's reply to 'rawmode' and the first frames arrive in one read
    ('< ok >< frame ... >') and opening fails. The replacement waits for the expected reply in the buffered data and
    queues the frames that came with it.
    """
    try:
        from can.interfaces.socketcand import socketcand as module

        bus_class = module.SocketCanDaemonBus
    except (ImportError, AttributeError):
        return
    if getattr(bus_class, '_canexplorer_patched', False):
        return

    def _expect_msg(self, msg: str) -> None:
        sock = self._SocketCanDaemonBus__socket
        buffer = self._SocketCanDaemonBus__receive_buffer
        while msg not in buffer:
            if '< error' in buffer:
                raise can.CanError(f"Expected '{msg}' got: '{buffer}'")
            chunk = sock.recv(1024).decode('ascii')
            if not chunk:
                raise can.CanError(f"Connection closed while expecting '{msg}', got: '{buffer}'")
            if self._SocketCanDaemonBus__tcp_tune and hasattr(socket, 'TCP_QUICKACK'):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK, 1)
            buffer += chunk
        index = buffer.find(msg)
        rest = buffer[:index] + buffer[index + len(msg) :]
        self._SocketCanDaemonBus__receive_buffer = _queue_socketcand_frames(
            self, rest, module.convert_ascii_message_to_can_message
        )

    bus_class._expect_msg = _expect_msg
    bus_class._canexplorer_patched = True


_patch_socketcand_fd()
_patch_socketcand()


def gs_usb_device_options(channel: str) -> dict:
    """The device selection of python-can's gs_usb backend from the channel text: a device number ('0', the first
    adapter found) or a USB bus and address ('1:5'). Empty means the first adapter.

    Without `index`, `bus` or `address` the backend uses the channel itself as the device number and compares it
    with the number of devices, which fails for text ("'<=' not supported between instances of 'int' and 'str'").
    """
    text = (channel or '').strip()
    if not text:
        return {'index': 0}
    if text.isdigit():
        return {'index': int(text)}
    bus, separator, address = text.partition(':')
    if separator and bus.strip().isdigit() and address.strip().isdigit():
        return {'bus': int(bus), 'address': int(address)}
    raise SourceError(
        f"gs_usb channel '{channel}' is not a device number (0 for the first adapter) "
        f"or a USB bus and address such as '1:5'"
    )


@dataclass(frozen=True, slots=True)
class BusConfig:
    interface: str
    channel: str
    bitrate: int = 500_000
    fd: bool = False
    data_bitrate: Optional[int] = None
    receive_own_messages: bool = False
    # 'CAN', or 'LIN' for LIN carried as CAN frames (sllin convention, see core/lin/lin.py)
    bus_type: str = 'CAN'
    lin_baudrate: int = 19200
    # GMLAN single-wire CAN (SWCAN): one-wire physical layer at 33.3 kbit/s. The frames are ordinary CAN frames;
    # the flag selects the single-wire transceiver on interfaces that have one (e.g. Kvaser) and labels the bus.
    single_wire: bool = False
    host: Optional[str] = None
    port: Optional[int] = None

    @property
    def is_lin(self) -> bool:
        return self.bus_type == 'LIN'


class MessageSource(Protocol):
    @property
    def description(self) -> str: ...

    @property
    def can_send(self) -> bool: ...

    @property
    def echoes_tx(self) -> bool:
        """True when transmitted messages are received back from the source."""
        ...

    @property
    def bitrates(self) -> Optional[tuple[int, Optional[int]]]:
        """(nominal, data) bitrate in bit/s when known, used to estimate the bus load."""
        ...

    def open(self, loop: asyncio.AbstractEventLoop) -> None: ...

    def close(self) -> None: ...

    def batches(self) -> AsyncIterator[List[can.Message]]: ...

    def send(self, msg: can.Message) -> None: ...


class ThreadBridge:
    """Hands items from worker threads to the event loop in batches.

    Waking the loop costs a system call, so it is only woken when the consumer has drained
    everything; items arriving in the meantime are collected and delivered together.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self._items: deque = deque()
        self._lock = threading.Lock()
        self._wakeup_scheduled = False
        self._event = asyncio.Event()

    def _wake(self) -> None:
        with self._lock:
            if self._wakeup_scheduled:
                return
            self._wakeup_scheduled = True
        try:
            self._loop.call_soon_threadsafe(self._event.set)
        except RuntimeError:  # Loop already closed
            pass

    def put(self, item) -> None:
        """Thread-safe."""
        self._items.append(item)
        self._wake()

    async def get_batch(self) -> list:
        while True:
            with self._lock:
                self._wakeup_scheduled = False
            batch = []
            items = self._items
            while items and len(batch) < MAX_BATCH:
                batch.append(items.popleft())
            if batch:
                if items:
                    self._wake()
                return batch
            await self._event.wait()
            self._event.clear()


class _BridgeListener(can.Listener):
    """Forwards messages and errors from the python-can notifier thread to the event loop (a ThreadBridge), or to
    another sink with a thread-safe `put`."""

    def __init__(self, bridge):
        self._bridge = bridge

    def on_message_received(self, msg: can.Message) -> None:
        self._bridge.put(msg)

    def on_error(self, exc: Exception) -> None:
        self._bridge.put(exc)

    def stop(self) -> None:
        pass


class LiveSource:
    """Messages from a python-can bus. Reception runs in the notifier thread on every platform."""

    def __init__(self, config: BusConfig):
        self.config = config
        self._bus: Optional[can.BusABC] = None
        self._notifier: Optional[can.Notifier] = None
        self._bridge: Optional[ThreadBridge] = None
        self._socket: Optional[socket.socket] = None  # The SocketCAN socket, for its buffer size and drop count
        self.canxl = False  # The SocketCAN interface delivers CAN XL frames
        self._reader: Optional['SocketCanReader | BatchReader'] = None
        self.receive_buffer: Optional[int] = None  # Bytes the kernel granted the SocketCAN socket, when known

    @property
    def description(self) -> str:
        config = self.config
        if config.is_lin:
            return f'{config.interface}:{config.channel} LIN @ {config.lin_baudrate} baud'
        rate = f'{config.bitrate} bit/s'
        if config.fd:
            rate += f' (FD{f", data {config.data_bitrate} bit/s" if config.data_bitrate else ""})'
        elif config.single_wire:
            rate += ' (single-wire)'
        if config.host:
            endpoint = (
                f'{config.host}:{config.port}/{config.channel}' if config.port else f'{config.host}/{config.channel}'
            )
            return f'{config.interface}:{endpoint} @ {rate}'
        return f'{config.interface}:{config.channel} @ {rate}'

    @property
    def can_send(self) -> bool:
        return True

    @property
    def echoes_tx(self) -> bool:
        return self.config.receive_own_messages

    @property
    def bitrates(self) -> Optional[tuple[int, Optional[int]]]:
        if self.config.is_lin:
            return None
        return self.config.bitrate, self.config.data_bitrate if self.config.fd else None

    @property
    def lin_baudrate(self) -> Optional[int]:
        return self.config.lin_baudrate if self.config.is_lin else None

    @property
    def bus_state(self) -> Optional[str]:
        """'active', 'passive' or 'error' (bus off) where the interface reports it."""
        if self._bus is None:
            return None
        try:
            return self._bus.state.name.lower()
        except (NotImplementedError, AttributeError, can.CanError):
            return None

    def open(self, loop: asyncio.AbstractEventLoop) -> None:
        """Open the bus; `batches()` then delivers its frames on the event loop."""
        self._open_bus()
        self._bridge = ThreadBridge(loop)
        channel = getattr(self._bus, 'channel', '')
        if COLUMNAR_RECEIVE and self._socket is not None and self.config.interface == 'socketcan' and channel:
            # Straight into columns, without a can.Message per frame (core/bus/socketcan_reader.py); an interface set
            # up for CAN XL (MTU 2060) also delivers its CAN XL frames (python-can's own receive is not used here)
            xl = supports_canxl(channel) and enable_canxl(self._socket)
            self.canxl = xl
            self._reader = SocketCanReader(self._socket, channel, self._bridge.put, xl=xl)
            self._reader.start()
        elif (
            COLUMNAR_RECEIVE
            and isinstance(self._bus, can.BusABC)
            and callable(getattr(type(self._bus), 'recv_batch', None))
        ):
            # Our own adapter backends that read arrays of frames from their driver (core/bus/batch_reader.py)
            self._reader = BatchReader(self._bus, self._bridge.put, name=f'Receive-{self.description}')
            self._reader.start()
        else:
            self._notifier = can.Notifier(self._bus, [_BridgeListener(self._bridge)], timeout=NOTIFIER_TIMEOUT)

    @property
    def paced(self) -> bool:
        """Whether the session should gather frames into larger batches itself; the column readers do."""
        return self._reader is None

    def _open_bus(self) -> None:
        config = self.config
        logger.info(f'Opening bus: {config=}')
        options = dict(
            interface=config.interface,
            channel=config.channel,
            receive_own_messages=config.receive_own_messages,
        )
        if config.host:
            options['host'] = config.host
        elif config.interface == 'socketcand':
            options['host'] = '127.0.0.1'
        if config.port is not None:
            options['port'] = config.port
        elif config.interface == 'socketcand':
            options['port'] = 29536
        if not config.is_lin:  # The LIN baud rate is a setting of the LIN driver, not of the CAN socket
            options.update(bitrate=config.bitrate, fd=config.fd)
        elif config.interface in LIN_ADAPTER_INTERFACES:  # … except for adapters that set it themselves
            options['bitrate'] = config.lin_baudrate
        if config.fd and config.data_bitrate and not config.is_lin:
            options['data_bitrate'] = config.data_bitrate
        # Select the single-wire transceiver on interfaces whose python-can backend accepts the option; on others
        # (SocketCAN, virtual) single-wire is just the 33.3 kbit/s bitrate, set here or on the link.
        if config.single_wire and config.interface in SINGLE_WIRE_INTERFACES:
            options['single_wire'] = True
        if config.interface == 'gs_usb':
            options.update(gs_usb_device_options(config.channel))
        prepare_interface(config.interface)  # gs_usb, CANalyst-II: the bundled libusb
        try:
            self._bus = can.Bus(**options)
        except Exception as e:
            raise SourceError(f'Could not open {self.description}: {e}') from e
        self._tune_socket()

    def _tune_socket(self) -> None:
        """SocketCAN: a receive buffer large enough to ride out short stalls (see core/bus/socket_tuning.py)."""
        sock = getattr(self._bus, 'socket', None)
        if not isinstance(sock, socket.socket) or getattr(sock, 'family', None) != getattr(socket, 'AF_CAN', None):
            return
        self._socket = sock
        self.receive_buffer = enlarge_receive_buffer(sock, RECEIVE_BUFFER)
        logger.info(f'{self.description}: receive buffer {self.receive_buffer} bytes')

    @property
    def kernel_drops(self) -> Optional[int]:
        """Frames the kernel dropped because they were not read in time (SocketCAN only; None elsewhere)."""
        return socket_drops(self._socket) if self._socket is not None else None

    def close(self) -> None:
        if self._notifier is not None:
            self._notifier.stop()
            self._notifier = None
        if self._reader is not None:
            self._reader.stop()
            self._reader = None
        if self._bus is not None:
            self._bus.shutdown()
            self._bus = None
        self._socket = None
        if self._bridge is not None:
            self._bridge.put(_EOF)

    async def batches(self) -> AsyncIterator[List[can.Message]]:
        bridge = self._bridge
        while True:
            batch = await bridge.get_batch()
            messages = []
            for item in batch:
                if isinstance(item, can.Message):
                    messages.append(item)
                    continue
                if messages:
                    yield messages
                    messages = []
                if isinstance(item, FrameBatch):  # From the SocketCAN reader
                    yield item
                    continue
                if item is _EOF:
                    return
                raise SourceError(f'Bus error on {self.description}: {item}') from item
            yield messages

    def send(self, msg: can.Message) -> None:
        if self._bus is None:
            raise SourceError('Bus is not open')
        if isinstance(msg, XlMessage):  # python-can cannot send CAN XL: written to the SocketCAN socket directly
            if not self.canxl or self._socket is None:
                raise SourceError(f'{self.description} does not carry CAN XL frames')
            try:
                self._socket.send(canxl_build(msg.to_frame()))
            except (OSError, ValueError) as e:
                raise SourceError(f'Failed to send the CAN XL frame: {e}') from e
            return
        try:
            self._bus.send(msg, timeout=SEND_TIMEOUT)
        except can.CanError as e:
            raise SourceError(f'Could not send: {e}') from e

    def send_periodic(self, msg: can.Message, period: float) -> can.broadcastmanager.CyclicSendTaskABC:
        """Periodic transmission scheduled by the interface (in hardware where supported)."""
        if self._bus is None:
            raise SourceError('Bus is not open')
        try:
            return self._bus.send_periodic(msg, period)
        except can.CanError as e:
            raise SourceError(f'Could not start periodic transmission: {e}') from e


class FileSource:
    """Replays a log file with its recorded timing scaled by `speed` (0: as fast as possible).

    The playback can be paused and its speed changed through `clock`; `duration` is known once a background
    scan of the file is done.
    """

    def __init__(self, path: str | Path, realtime: bool = True, speed: Optional[float] = None):
        self.path = Path(path)
        self.clock = PlaybackClock((1.0 if realtime else 0.0) if speed is None else speed)
        self.breakpoints = BreakpointSet()  # Pause after a frame hitting one (see core/logs/breakpoints.py)
        self.duration: Optional[float] = None
        self.first_timestamp: Optional[float] = None  # Of the log's first frame, once read
        self._bridge: Optional[ThreadBridge] = None
        self._generation = 0  # Of the reader thread; seeking back starts a new one
        self._stop = threading.Event()
        self._slots: Optional[threading.Semaphore] = None
        self._thread: Optional[threading.Thread] = None

    paced = False  # The replay clock times the batches itself (see BusSession.PACE)

    @property
    def realtime(self) -> bool:
        return self.clock.speed > 0

    @property
    def description(self) -> str:
        return f'Replay of {self.path.name}'

    @property
    def can_send(self) -> bool:
        return False

    @property
    def echoes_tx(self) -> bool:
        return False

    @property
    def bitrates(self) -> Optional[tuple[int, Optional[int]]]:
        return None

    @property
    def lin_baudrate(self) -> Optional[int]:
        return None

    @property
    def bus_state(self) -> Optional[str]:
        return None

    def open(self, loop: asyncio.AbstractEventLoop) -> None:
        if not self.path.is_file():
            raise SourceError(f'Log file not found: {self.path}')
        if not is_log_file(self.path):
            raise SourceError(unsupported_message(self.path))
        self._bridge = ThreadBridge(loop)
        self.clock.reset()  # A new replay starts at the beginning (unless seek() moves it before the first frame)
        self.breakpoints.restart()
        self._start_reader()
        if self.duration is None:
            threading.Thread(target=self._scan, name=f'FileScan-{self.path.name}', daemon=True).start()

    def _start_reader(self) -> None:
        """Read the file from its beginning in a new thread; items of earlier readers are dropped."""
        self._stop.set()
        self._generation += 1
        self._stop = threading.Event()
        self._slots = threading.Semaphore(FILE_CHUNKS_AHEAD)
        self._thread = threading.Thread(
            target=self._read,
            args=(self._generation, self._stop, self._slots),
            name=f'FileSource-{self.path.name}',
            daemon=True,
        )
        self._thread.start()

    def _scan(self) -> None:
        try:
            _, self.duration = scan_log(self.path)
        except Exception as e:  # The playback reports read errors itself
            logger.debug(f'Could not scan {self.path}: {e}')

    def _read(self, generation: int, stop: threading.Event, slots: threading.Semaphore) -> None:
        def put_chunk(chunk: list) -> bool:
            # Backpressure: wait until the consumer has taken an earlier chunk
            while not slots.acquire(timeout=0.2):
                if stop.is_set():
                    return False
            self._bridge.put((generation, chunk))
            return not stop.is_set()

        try:
            with open_log_reader(self.path, canxl=True) as reader:
                chunk = []
                for msg in reader:
                    chunk.append(msg)
                    if len(chunk) >= FILE_CHUNK:
                        if not put_chunk(chunk):
                            return
                        chunk = []
                if chunk and not put_chunk(chunk):
                    return
        except Exception as e:
            logger.error(f'Could not read {self.path}: {e}')
            self._bridge.put((generation, e))
            return
        self._bridge.put((generation, _EOF))

    def close(self) -> None:
        self._stop.set()
        if self._bridge is not None:
            self._bridge.put((self._generation, _EOF))

    def seek(self, position: float) -> bool:
        """Continue the replay at `position` seconds of the recording.

        Forward, the frames in between are delivered at once (so statistics stay complete). Backward, the file is
        read again from its beginning up to the position; then True is returned, and the frames delivered so far
        should be cleared.
        """
        if self._bridge is None:
            raise SourceError('The replay is not running')
        position = max(0.0, position)
        restart = position < self.clock.position
        if restart:
            self._start_reader()
        self.breakpoints.seeked(position)
        self.clock.seek(position)
        return restart

    async def batches(self) -> AsyncIterator[List[can.Message]]:
        clock = self.clock
        first_timestamp = None
        while True:
            for generation, item in await self._bridge.get_batch():
                if generation != self._generation:
                    continue  # From a reader replaced by seeking back
                if item is _EOF:
                    return
                if isinstance(item, BaseException):
                    raise SourceError(f'Could not read {self.path.name}: {item}') from item
                self._slots.release()
                if first_timestamp is None and item:
                    first_timestamp = self.first_timestamp = item[0].timestamp
                    if not clock.started:
                        clock.start()
                if self.breakpoints.items or clock.stepping or clock.paused:
                    # Frame by frame: a breakpoint or a single step pauses right after its frame
                    async for due in self._frames_checked(item, first_timestamp, generation):
                        yield due
                    continue
                if clock.speed <= 0:
                    # Only waits while paused
                    await clock.wait_until(
                        item[-1].timestamp - first_timestamp,
                        lambda generation=generation: generation != self._generation,
                    )
                    if generation == self._generation:
                        yield item
                    continue
                # Yield the messages that are due, wait until the next one
                due = []
                for msg in item:
                    position = msg.timestamp - first_timestamp
                    if not clock.is_due(position):
                        if due:
                            yield due
                            due = []
                        if generation != self._generation:
                            break
                        await clock.wait_until(position, lambda generation=generation: generation != self._generation)
                        if generation != self._generation:
                            break
                    due.append(msg)
                if due and generation == self._generation:
                    yield due

    async def _frames_checked(self, chunk, first_timestamp: float, generation: int):
        """The frames of a chunk when they are due, each checked against the breakpoints; after a hit (or a single
        step) the frames up to it are delivered and the replay holds until resumed, stepped or sought."""
        clock = self.clock
        due = []
        for msg in chunk:
            if generation != self._generation:
                return
            position = msg.timestamp - first_timestamp
            if not clock.is_due(position):
                if due:
                    yield due
                    due = []
                await clock.wait_until(position, lambda: generation != self._generation)
                if generation != self._generation:
                    return
            stepping = clock.stepping
            due.append(msg)
            if msg.is_error_frame and not stepping:
                continue
            if self.breakpoints.check(msg, position, stepping) is not None:
                yield due
                due = []
                clock.pause_at(position)
                await clock.wait_while_paused()
        if due and generation == self._generation:
            yield due

    def send(self, msg: can.Message) -> None:
        raise SourceError('Cannot transmit on a replayed log file')
