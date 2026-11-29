import asyncio
import socket
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, List, Optional, Protocol

import can

from can_explorer.core.log_formats import is_log_file, unsupported_message
from can_explorer.core.breakpoints import BreakpointSet
from can_explorer.core.playback import PlaybackClock, scan_log
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

# Receive timeout of the notifier thread; bounds how long closing a bus blocks the caller
NOTIFIER_TIMEOUT = 0.1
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
# LIN adapters with a vendor API (core/lin_adapter.py): they take the LIN baud rate as their bitrate
LIN_ADAPTER_INTERFACES = frozenset({'plin', 'kvaser_lin', 'vector_lin'})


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


# --------------------------------------------------------------------------------------------------
# CAN FD support for the socketcand interface (SocketCanDaemonBus)
#
# Where:  can_explorer/core/sources.py
# How:    1. Replace the previous version of this block (if present) or paste it directly above the
#            existing function `_patch_socketcand()`.
#         2. Call `_patch_socketcand_fd()` on the line BEFORE the existing module-level call
#            `_patch_socketcand()`. The order matters: `_patch_socketcand()` captures
#            `convert_ascii_message_to_can_message` when it runs, so the extended converter must
#            already be in place.
#
# Requires socketcand with CAN FD support in raw mode (master since 343fad6,
# "doc: document CAN FD frames in raw mode"). Protocol as documented in doc/protocol.md:
#   receive:  < fdframe can_id flags seconds.useconds [data] >   data uppercase hex, no spaces
#   send:     < fdsend can_id flags len [data]* >                len decimal, data hex with spaces
#   flags:    hex, 0x01 = CANFD_BRS (bit rate switch), 0x02 = CANFD_ESI (error state indicator)
# With an older socketcand nothing changes: classic frames keep working, CAN FD frames simply
# never arrive.
# --------------------------------------------------------------------------------------------------

_SOCKETCAND_CANFD_BRS = 0x01
_SOCKETCAND_CANFD_ESI = 0x02
_SOCKETCAND_CANFD_MAX_LEN = 64


def _patch_socketcand_fd() -> None:
    """Teach python-can's SocketCanDaemonBus the CAN FD messages of socketcand's raw mode.

    python-can only knows '< frame ... >' and '< send ... >': it drops received '< fdframe ... >'
    messages and cannot send CAN FD frames. The patch

      * wraps convert_ascii_message_to_can_message so that '< fdframe ... >' becomes a
        can.Message with is_fd=True, bitrate_switch and error_state_indicator taken from the flags
        (all other messages go to the original converter),
      * replaces _recv_internal with a parser that splits the TCP stream at '< ... >' and runs
        every complete message through the converter, raising can.CanOperationError on socket
        errors like the original implementation,
      * routes messages with is_fd=True to '< fdsend ... >'; classic frames still use the original
        send(). socketcand pads payloads to the next valid CAN FD length itself.

    Must run before _patch_socketcand(), which captures the converter.
    """
    import select
    import socket

    try:
        from can.interfaces.socketcand import socketcand as module

        bus_class = module.SocketCanDaemonBus
        original_convert = module.convert_ascii_message_to_can_message
    except (ImportError, AttributeError):
        return
    if getattr(bus_class, '_canexplorer_fd_patched', False):
        return

    def convert(text: str):
        if not text.startswith('< fdframe '):
            return original_convert(text)
        if not text.endswith('>'):
            logger.warning(f'socketcand: incomplete CAN FD frame {text!r}')
            return None
        parts = text[len('< fdframe ') : -1].split()
        try:
            identifier = parts[0]
            flags = int(parts[1], 16)
            timestamp = float(parts[2])
            data = bytes.fromhex(parts[3]) if len(parts) > 3 else b''
            return can.Message(
                timestamp=timestamp,
                arbitration_id=int(identifier, 16),
                is_extended_id=len(identifier) == 8,
                is_fd=True,
                bitrate_switch=bool(flags & _SOCKETCAND_CANFD_BRS),
                error_state_indicator=bool(flags & _SOCKETCAND_CANFD_ESI),
                data=data,
                is_rx=True,
            )
        except (IndexError, ValueError) as error:
            logger.warning(f'socketcand: cannot parse CAN FD frame {text!r}: {error}')
            return None

    def queue_frames(bus, text: str) -> str:
        """Move the complete '< ... >' messages of `text` into the receive queue; return the rest."""
        queue = bus._SocketCanDaemonBus__message_buffer
        while True:
            start = text.find('<')
            if start == -1:
                return ''
            end = text.find('>', start)
            if end == -1:
                return text[start:]
            message = convert(text[start : end + 1])
            if message is not None:
                message.channel = bus.channel
                queue.append(message)
            text = text[end + 1 :]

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
                    pass
            text = chunk.decode('ascii')
        except (OSError, UnicodeDecodeError) as error:
            raise can.CanOperationError(f'socketcand: receiving failed: {error}') from error
        if not chunk:
            raise can.CanOperationError('socketcand: connection closed by the server')
        self._SocketCanDaemonBus__receive_buffer = queue_frames(
            self, self._SocketCanDaemonBus__receive_buffer + text
        )
        if queue:
            return queue.popleft(), False
        return None, False

    original_send = bus_class.send

    def send(self, msg, timeout=None):
        if not msg.is_fd:
            return original_send(self, msg, timeout)
        length = len(msg.data)
        if length > _SOCKETCAND_CANFD_MAX_LEN:
            raise ValueError(f'A CAN FD frame carries at most 64 bytes, got {length}')
        if msg.is_extended_id:
            identifier = f'{msg.arbitration_id & 0x1FFFFFFF:08X}'
        else:
            identifier = f'{msg.arbitration_id & 0x7FF:03X}'
        flags = (_SOCKETCAND_CANFD_BRS if msg.bitrate_switch else 0) | (
            _SOCKETCAND_CANFD_ESI if msg.error_state_indicator else 0
        )
        payload = ''.join(f' {byte:x}' for byte in msg.data)
        command = f'< fdsend {identifier} {flags:02X} {length}{payload} >'
        try:
            self._SocketCanDaemonBus__socket.sendall(command.encode('ascii'))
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
        convert = module.convert_ascii_message_to_can_message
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
        self._SocketCanDaemonBus__receive_buffer = _queue_socketcand_frames(self, rest, convert)

    bus_class._expect_msg = _expect_msg
    bus_class._canexplorer_patched = True

_patch_socketcand_fd()
_patch_socketcand()


@dataclass(frozen=True, slots=True)
class BusConfig:
    interface: str
    channel: str
    bitrate: int = 500_000
    fd: bool = False
    data_bitrate: Optional[int] = None
    receive_own_messages: bool = False
    # 'CAN', or 'LIN' for LIN carried as CAN frames (sllin convention, see core/lin.py)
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
    """Forwards messages and errors from the python-can notifier thread to the event loop."""

    def __init__(self, bridge: ThreadBridge):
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
        try:
            self._bus = can.Bus(**options)
        except Exception as e:
            raise SourceError(f'Could not open {self.description}: {e}') from e
        self._bridge = ThreadBridge(loop)
        self._notifier = can.Notifier(self._bus, [_BridgeListener(self._bridge)], timeout=NOTIFIER_TIMEOUT)

    def close(self) -> None:
        if self._notifier is not None:
            self._notifier.stop()
            self._notifier = None
        if self._bus is not None:
            self._bus.shutdown()
            self._bus = None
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
                if item is _EOF:
                    return
                raise SourceError(f'Bus error on {self.description}: {item}') from item
            yield messages

    def send(self, msg: can.Message) -> None:
        if self._bus is None:
            raise SourceError('Bus is not open')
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
        self.breakpoints = BreakpointSet()  # Pause after a frame hitting one (see core/breakpoints.py)
        self.duration: Optional[float] = None
        self.first_timestamp: Optional[float] = None  # Of the log's first frame, once read
        self._bridge: Optional[ThreadBridge] = None
        self._generation = 0  # Of the reader thread; seeking back starts a new one
        self._stop = threading.Event()
        self._slots: Optional[threading.Semaphore] = None
        self._thread: Optional[threading.Thread] = None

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
            with can.LogReader(self.path) as reader:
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
