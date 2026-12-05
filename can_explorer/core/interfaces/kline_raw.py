"""K-Line through a plain "KKL" cable: a python-can bus (interface "kline_raw", class KLineRawBus) for a USB serial
chip with a K-Line level shifter and no protocol logic of its own, so CANExplorer does the initialisation, the
timing and the framing itself — which is how it speaks K-Line protocols an ELM327 cannot:

- **KWP2000 on K-Line (ISO 14230-2)**, with the 5-baud or the fast initialisation (described below);
- **VW KW1281**, the VW-group protocol before KWP2000: the link is in `core/interfaces/kw1281_link.py`, the frames
  in `core/protocols/kw1281.py`.

**Channel**: the serial port with the protocol after `@`: `/dev/ttyUSB0@kwp-fast` (the default), `COM5@kwp-slow`,
or `COM5@kw1281` with an optional baud rate (`@kw1281:9600`; 10400 by default). KWP2000 frames are represented
exactly as the `elm327_kline` backend does — the format, target and source bytes in the extended identifier, the
service payload as the data — so `KLineTransport`, the KWP2000 & coding page, the K-Line decoder and recordings work
unchanged. KW1281 frames are one block each (see `core/protocols/kw1281.py`).

**Initialisation** happens on the first request to a target, again when the target changes, and after the session
has been idle longer than P3max (5 s): the K-Line has one session at a time.

- 5-baud (`kwp-slow`): the bus is held idle (W5), the target address is sent at 5 bit/s by switching the break
  condition (start bit low, eight data bits least significant first, stop bit high, 200 ms each; the byte is sent as
  given), the module answers with the sync byte 0x55 and two keywords, the tester sends the second keyword
  inverted, the module answers with its address inverted. About 2.5 s.
- Fast (`kwp-fast`): the line is held low 25 ms and high 25 ms, then StartCommunication (0x81) is sent; the positive
  answer (0xC1) carries the keywords.

**Framing** (ISO 14230-2): a format byte (bits 7-6 the addressing: 10 physical, 11 functional; bits 5-0 the length,
or 0 with a separate length byte after the header), the target and source addresses, the payload and a checksum
that is the 8-bit sum of all bytes before it. The tester's bytes are sent with the inter-byte time P4 (5 ms), after
at least P3min (55 ms) since the last byte on the line. The K-Line is one wire, so every byte sent comes back as an
echo, which is read and compared (a mismatch means a collision or a cable without echo).

Sources: the 5-baud and fast initialisation, the StartCommunication request, the checksum and the header layout
follow the open-source OBD9141 library (Ivor Wanders, MIT licence) and agree with the header the ELM327 prints for
ISO 14230 (`elm327_kline.py`). The timing values P3min 55 ms, P3max 5 s and W5 300 ms are the commonly published ISO
14230-2 defaults; OBD9141 waits longer before an init (3 s), which `KLineTiming` allows. All timing is in
`KLineTiming` and can be changed.

Limitations. Experimental: not yet tested with a real cable and module. Bit timing comes from user space, so it is
as good as the USB serial chip and its driver: FTDI cables are the tested path; CH340 cables are known to be
unreliable for the 5-baud init on macOS and Linux. Sending does not block: a request is queued, the init and the
transmission run on the backend's thread, and a failed init is logged (the client then sees no answer). Fixed at
10400 bit/s; not CAN, not CAN FD.
"""

import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, List, Optional, Tuple

import can

from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

BAUD_RATE = 10400
PROTOCOLS = {
    'kwp-fast': 'ISO 14230 KWP2000 (fast init)',
    'kwp-slow': 'ISO 14230 KWP2000 (5-baud init)',
    'kw1281': 'VW KW1281',
}
DEFAULT_PROTOCOL = 'kwp-fast'
TESTER_ADDRESS = 0xF1

MODE_MASK = 0xC0
MODE_NONE = 0x00  # No address information in the header
MODE_PHYSICAL = 0x80
MODE_FUNCTIONAL = 0xC0
LENGTH_MASK = 0x3F
MAX_PAYLOAD = 0xFF  # With a separate length byte
SYNC_BYTE = 0x55
START_COMMUNICATION = 0x81
START_COMMUNICATION_POSITIVE = 0xC1
QUEUE_LIMIT = 64


class KLineError(Exception):
    pass


class KLineInitError(KLineError):
    pass


@dataclass(frozen=True)
class KLineTiming:
    """Every wait of the K-Line, in seconds. `latency` is added to each read window for the USB serial chip's
    delivery delay (an FTDI chip buffers up to 16 ms by default)."""

    five_baud_bit: float = 0.2  # One bit of the 5-baud address
    idle_before_init: float = 0.3  # W5: the bus idle before an initialisation
    sync_wait: float = 0.3  # W1: the module's sync byte after the address (20-300 ms)
    keyword_wait: float = 0.02  # W2/W3: each keyword (5-20 ms)
    tester_keyword_delay: float = 0.03  # W4: before the tester's inverted keyword (25-50 ms)
    address_wait: float = 0.05  # The module's inverted address after it
    fast_low: float = 0.025  # Fast init: the line low (TiniL)...
    fast_high: float = 0.025  # ...then high, before StartCommunication
    response_wait: float = 0.5  # The answer to StartCommunication
    p4: float = 0.005  # Between the tester's bytes
    p3_min: float = 0.055  # Before a request, since the last byte on the line
    p3_max: float = 5.0  # Idle longer and the module ends the session: initialise again
    frame_gap: float = 0.05  # A pause inside a frame this long drops the partial frame
    latency: float = 0.05

    def scaled(self, factor: float) -> 'KLineTiming':
        """All times multiplied by `factor` (tests)."""
        return KLineTiming(**{name: value * factor for name, value in self.__dict__.items()})


def checksum(data: bytes) -> int:
    """The ISO 14230-2 checksum: the 8-bit sum of all bytes."""
    return sum(data) & 0xFF


def encode_frame(mode: int, target: int, source: int, payload: bytes) -> bytes:
    """A KWP2000 K-Line frame: format byte (addressing `mode` and the length, or a length byte for more than 63
    bytes), target and source (unless `mode` is MODE_NONE), payload and checksum."""
    payload = bytes(payload)
    if not 0 < len(payload) <= MAX_PAYLOAD:
        raise KLineError(f'A K-Line frame carries 1-{MAX_PAYLOAD} payload bytes, got {len(payload)}')
    mode &= MODE_MASK
    short = len(payload) <= LENGTH_MASK
    header = bytes([mode | (len(payload) if short else 0)])
    if mode != MODE_NONE:
        header += bytes([target, source])
    if not short:
        header += bytes([len(payload)])
    frame = header + payload
    return frame + bytes([checksum(frame)])


@dataclass(frozen=True)
class KLineFrame:
    format: int  # As received: the addressing bits and the length bits (0 when a length byte followed)
    target: int
    source: int
    payload: bytes

    def to_message(self, channel: Optional[str] = None, timestamp: Optional[float] = None) -> can.Message:
        """As a python-can frame, the way `elm327_kline` delivers K-Line frames."""
        return can.Message(
            timestamp=time.time() if timestamp is None else timestamp,
            arbitration_id=(self.format << 16) | (self.target << 8) | self.source,
            is_extended_id=True,
            is_fd=len(self.payload) > 8,
            dlc=len(self.payload),
            data=self.payload,
            channel=channel,
            is_rx=True,
        )


class FrameParser:
    """Reassembles KWP2000 K-Line frames from received bytes. A pause longer than `gap` inside a frame drops it
    (resynchronisation after noise); a frame with a wrong checksum is dropped and counted."""

    def __init__(self, gap: float):
        self.gap = gap
        self.checksum_errors = 0
        self.dropped_bytes = 0
        self._buffer = bytearray()
        self._last: Optional[float] = None

    def _expected(self) -> Optional[int]:
        """The length of the frame in the buffer, once its header says it."""
        if not self._buffer:
            return None
        fmt = self._buffer[0]
        header = 1 if fmt & MODE_MASK == MODE_NONE else 3
        length = fmt & LENGTH_MASK
        if length == 0:
            if len(self._buffer) <= header:
                return None
            length = self._buffer[header]
            header += 1
            if length == 0:
                return header + 1  # Invalid; consumed and dropped by the checksum test
        return header + length + 1

    def feed(self, data: bytes, now: float) -> List[KLineFrame]:
        if self._buffer and self._last is not None and now - self._last > self.gap:
            self.dropped_bytes += len(self._buffer)
            self._buffer.clear()
        self._last = now
        frames: List[KLineFrame] = []
        for byte in data:
            self._buffer.append(byte)
            expected = self._expected()
            if expected is None or len(self._buffer) < expected:
                continue
            frame, self._buffer = bytes(self._buffer), bytearray()
            if checksum(frame[:-1]) != frame[-1]:
                self.checksum_errors += 1
                continue
            fmt = frame[0]
            addressed = fmt & MODE_MASK != MODE_NONE
            target, source = (frame[1], frame[2]) if addressed else (0, 0)
            start = (3 if addressed else 1) + (1 if fmt & LENGTH_MASK == 0 else 0)
            frames.append(KLineFrame(fmt, target, source, frame[start:-1]))
        return frames


def five_baud_pattern(address: int, bit_time: float) -> List[Tuple[bool, float]]:
    """The line levels of `address` sent at 5 bit/s: (low, seconds) steps — start bit low, eight data bits least
    significant first (a 0 bit is low), stop bit high — with equal neighbouring bits merged."""
    if not 0 <= address <= 0xFF:
        raise KLineError(f'An initialisation address is 00-FF, got 0x{address:X}')
    levels = [True] + [not (address >> bit) & 1 for bit in range(8)] + [False]
    steps: List[Tuple[bool, float]] = []
    for low in levels:
        if steps and steps[-1][0] == low:
            steps[-1] = (low, steps[-1][1] + bit_time)
        else:
            steps.append((low, bit_time))
    return steps


class KLineLine:
    """The serial byte level of a K-Line cable: line levels through the break condition, bytes sent with the
    inter-byte time and their echo read back, bytes read with a timeout. Single-threaded: owned by one thread."""

    def __init__(self, serial_port: Any, timing: KLineTiming, sleep: Callable[[float], None] = time.sleep):
        self.serial = serial_port
        self.timing = timing
        self.sleep = sleep
        self.last_byte = time.monotonic()  # When the line last carried a byte (sent or received)

    def hold(self, steps: List[Tuple[bool, float]]) -> None:
        """Drive the line: (low, seconds) steps; it is left high."""
        for low, seconds in steps:
            self.serial.break_condition = low
            self.sleep(seconds)
        self.serial.break_condition = False

    def drain(self) -> None:
        self.serial.reset_input_buffer()

    def read(self, count: int, timeout: float) -> bytes:
        """Up to `count` bytes within `timeout` seconds."""
        deadline = time.monotonic() + timeout
        data = bytearray()
        while len(data) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.serial.timeout = remaining
            chunk = self.serial.read(count - len(data))
            if chunk:
                data.extend(chunk)
        if data:
            self.last_byte = time.monotonic()
        return bytes(data)

    def read_byte(self, timeout: float, what: str) -> int:
        data = self.read(1, timeout)
        if not data:
            raise KLineInitError(f'No {what} from the module')
        return data[0]

    def poll(self) -> bytes:
        """The bytes waiting now (does not wait)."""
        waiting = self.serial.in_waiting
        if not waiting:
            return b''
        self.serial.timeout = 0
        data = self.serial.read(waiting)
        if data:
            self.last_byte = time.monotonic()
        return bytes(data)

    def write(self, data: bytes) -> None:
        """Send bytes P4 apart and check their echo."""
        for index, byte in enumerate(data):
            if index:
                self.sleep(self.timing.p4)
            self.serial.write(bytes([byte]))
            flush = getattr(self.serial, 'flush', None)
            if flush is not None:
                flush()
        byte_time = 10 / BAUD_RATE
        echo = self.read(len(data), self.timing.latency + len(data) * (byte_time + self.timing.p4))
        if echo != bytes(data):
            raise KLineError(
                f'The K-Line echo was {echo.hex(" ").upper() or "nothing"} for {bytes(data).hex(" ").upper()}: a '
                'collision, or a cable without echo'
            )
        self.last_byte = time.monotonic()

    def wait_idle(self, seconds: float) -> None:
        """Wait until the line has been quiet for `seconds`."""
        remaining = self.last_byte + seconds - time.monotonic()
        if remaining > 0:
            self.sleep(remaining)


def slow_init(line: KLineLine, address: int) -> Tuple[int, int]:
    """The 5-baud initialisation of `address`; returns the keywords."""
    timing = line.timing
    line.sleep(timing.idle_before_init)
    line.drain()
    line.hold(five_baud_pattern(address, timing.five_baud_bit))
    sync = line.read_byte(timing.sync_wait + timing.latency, 'sync byte')
    if sync != SYNC_BYTE:
        raise KLineInitError(f'The module sent 0x{sync:02X} instead of the sync byte 0x55')
    keyword_1 = line.read_byte(timing.keyword_wait + timing.latency, 'first keyword')
    keyword_2 = line.read_byte(timing.keyword_wait + timing.latency, 'second keyword')
    line.sleep(timing.tester_keyword_delay)
    line.write(bytes([~keyword_2 & 0xFF]))
    answer = line.read_byte(timing.address_wait + timing.latency, 'inverted address')
    if answer != ~address & 0xFF:
        raise KLineInitError(f'The module answered 0x{answer:02X}, not the inverted address 0x{~address & 0xFF:02X}')
    return keyword_1, keyword_2


def fast_init(line: KLineLine, target: int, source: int, functional: bool, parser: FrameParser) -> Tuple[int, int]:
    """The fast initialisation and StartCommunication to `target`; returns the keywords."""
    timing = line.timing
    line.sleep(timing.idle_before_init)
    line.drain()
    line.hold([(True, timing.fast_low), (False, timing.fast_high)])
    mode = MODE_FUNCTIONAL if functional else MODE_PHYSICAL
    line.write(encode_frame(mode, target, source, bytes([START_COMMUNICATION])))
    deadline = time.monotonic() + timing.response_wait + timing.latency
    while time.monotonic() < deadline:
        data = line.read(1, deadline - time.monotonic())
        for frame in parser.feed(data, time.monotonic()):
            if frame.payload[:1] == bytes([START_COMMUNICATION_POSITIVE]) and frame.target == source:
                keywords = frame.payload[1:3]
                if len(keywords) < 2:
                    raise KLineInitError('The StartCommunication answer has no keywords')
                return keywords[0], keywords[1]
            if frame.payload[:2] == bytes([0x7F, START_COMMUNICATION]):
                raise KLineInitError(f'StartCommunication was refused (0x{frame.payload[2:3].hex().upper()})')
    raise KLineInitError('No answer to StartCommunication')


def parse_channel(channel: str) -> Tuple[str, str, int]:
    """The serial port, the protocol and the baud rate from '<port>@<protocol>[:<baud>]' (default kwp-fast; the
    baud rate can be chosen for KW1281 only, KWP2000 on K-Line is 10400)."""
    port, at, protocol = str(channel).rpartition('@')
    if not at:
        return str(channel), DEFAULT_PROTOCOL, BAUD_RATE
    protocol, colon, baud_text = protocol.strip().lower().partition(':')
    if protocol not in PROTOCOLS:
        choices = ', '.join(PROTOCOLS)
        raise can.CanInitializationError(f'Unknown K-Line protocol {protocol!r}; use one of {choices}')
    baud = BAUD_RATE
    if colon:
        if protocol != 'kw1281':
            raise can.CanInitializationError('KWP2000 on K-Line runs at 10400 baud; a baud rate is for kw1281 only')
        try:
            baud = int(baud_text)
        except ValueError:
            raise can.CanInitializationError(f'Invalid baud rate {baud_text!r}, e.g. kw1281:9600') from None
        if not 1200 <= baud <= 115200:
            raise can.CanInitializationError(f'The baud rate {baud} is outside 1200-115200')
    return port, protocol, baud


class KLineRawBus(can.BusABC):
    """KWP2000 on K-Line through a plain KKL cable, as a python-can interface ("kline_raw"). Experimental.

    `timing` (a KLineTiming), `serial_port` (an open pyserial-like object instead of opening the channel's port)
    and `sleep` are for tests and unusual cables."""

    def __init__(
        self,
        channel: str,
        bitrate: Optional[int] = None,
        receive_own_messages: bool = False,
        fd: bool = False,
        timing: Optional[KLineTiming] = None,
        kw1281_timing: Any = None,
        serial_port: Any = None,
        sleep: Optional[Callable[[float], None]] = None,
        **kwargs: Any,
    ):
        if fd:
            raise can.CanInterfaceNotImplementedError('K-Line is a 10.4 kbit/s serial bus, not CAN FD; turn off CAN FD')
        self.port, self.kline_protocol, self.baud_rate = parse_channel(channel)
        self.receive_own_messages = receive_own_messages
        self.timing = timing or KLineTiming()
        if serial_port is None:
            import serial  # pyserial, installed with python-can[serial]

            try:
                serial_port = serial.serial_for_url(self.port, baudrate=BAUD_RATE, timeout=0)
            except (serial.SerialException, ValueError) as e:
                raise can.CanInitializationError(f'Could not open {self.port}: {e}') from e
        self._line = KLineLine(serial_port, self.timing, sleep or time.sleep)
        self._parser = FrameParser(self.timing.frame_gap)
        self._received: queue.Queue = queue.Queue()
        self._requests: queue.Queue = queue.Queue(maxsize=QUEUE_LIMIT)
        self._session: Optional[Tuple[int, bool]] = None  # (target, functional) of the initialised session
        self.keywords: Optional[Tuple[int, int]] = None
        self.init_errors = 0
        self.last_error = ''
        self._closed = threading.Event()
        self.channel_info = f'K-Line ({PROTOCOLS[self.kline_protocol]}) on {self.port}, plain cable'
        self._kw1281 = None
        if self.kline_protocol == 'kw1281':
            from can_explorer.core.interfaces.kw1281_link import Kw1281Link, Kw1281Timing

            self._kw1281 = Kw1281Link(self._line, kw1281_timing or Kw1281Timing(), self.baud_rate)
            self.channel_info = f'K-Line (VW KW1281, {self.baud_rate} baud) on {self.port}, plain cable'
        super().__init__(channel=channel, **kwargs)
        self._worker = threading.Thread(target=self._run, name=f'K-Line on {self.port}', daemon=True)
        self._worker.start()

    @property
    def checksum_errors(self) -> int:
        return self._parser.checksum_errors

    @property
    def counter_errors(self) -> int:
        """KW1281: blocks whose counter was not the expected one (adopted, not refused)."""
        return self._kw1281.counter_errors if self._kw1281 is not None else 0

    # python-can

    def _recv_internal(self, timeout: Optional[float]) -> Tuple[Optional[can.Message], bool]:
        try:
            item = (
                self._received.get(timeout=timeout) if timeout is None or timeout > 0 else self._received.get_nowait()
            )
        except queue.Empty:
            return None, False
        return item, False

    def send(self, msg: can.Message, timeout: Optional[float] = None) -> None:
        """Queue a request: the format, target and source in the extended identifier (as `KLineTransport` builds
        them), the payload as the data. Returns at once; the initialisation and transmission run on the backend's
        thread."""
        if self._closed.is_set():
            raise can.CanOperationError('The K-Line bus is closed')
        if self._kw1281 is not None:
            from can_explorer.core.protocols.kw1281 import is_kw1281_frame

            if not is_kw1281_frame(msg) or len(msg.data) > 253:
                raise can.CanOperationError(
                    'A KW1281 frame has the identifier 0x12810000 | address and the block title and data (at most 253 '
                    'bytes) as its data'
                )
        elif not msg.is_extended_id or not 0 < len(msg.data) <= MAX_PAYLOAD:
            raise can.CanOperationError(
                'A K-Line frame has the format, target and source in an extended identifier and 1-255 data bytes'
            )
        try:
            self._requests.put_nowait(msg)
        except queue.Full:
            raise can.CanOperationError('Too many K-Line requests waiting') from None

    def shutdown(self) -> None:
        self._closed.set()
        self._worker.join(timeout=2.0)
        try:
            self._line.serial.close()
        except Exception as e:  # Closing a vanished port
            logger.debug(f'Closing {self.port}: {e}')
        super().shutdown()

    # Worker thread

    def _post(self, frames: List[KLineFrame]) -> None:
        now = time.time()
        for frame in frames:
            self._received.put(frame.to_message(self.port, now))

    def _run(self) -> None:
        if self._kw1281 is not None:
            self._run_kw1281()
            return
        while not self._closed.is_set():
            try:
                msg = self._requests.get(timeout=0.005)
            except queue.Empty:
                msg = None
            try:
                data = self._line.poll()
                if data:
                    self._post(self._parser.feed(data, time.monotonic()))
                if msg is not None:
                    self._transmit(msg)
            except Exception as e:  # A vanished port, a failed init: keep serving
                self.last_error = str(e) or type(e).__name__
                logger.warning(f'K-Line on {self.port}: {self.last_error}')
                if msg is not None:
                    self._session = None

    def _initialise(self, target: int, source: int, functional: bool) -> None:
        self._session = None
        try:
            if self.kline_protocol == 'kwp-slow':
                self.keywords = slow_init(self._line, target)
            else:
                self.keywords = fast_init(self._line, target, source, functional, self._parser)
        except KLineError:
            self.init_errors += 1
            raise
        self._session = (target, functional)
        logger.info(
            f'K-Line on {self.port}: initialised 0x{target:02X}, keywords {self.keywords[0]:02X} {self.keywords[1]:02X}'
        )

    def _transmit(self, msg: can.Message) -> None:
        arbitration = msg.arbitration_id
        mode = (arbitration >> 16) & MODE_MASK or MODE_PHYSICAL
        target, source = (arbitration >> 8) & 0xFF, arbitration & 0xFF
        functional = mode == MODE_FUNCTIONAL
        idle = time.monotonic() - self._line.last_byte
        if self._session != (target, functional) or idle > self.timing.p3_max:
            self._initialise(target, source, functional)
        self._line.wait_idle(self.timing.p3_min)
        data = self._line.poll()  # Late bytes of an earlier answer
        if data:
            self._post(self._parser.feed(data, time.monotonic()))
            self._line.wait_idle(self.timing.p3_min)
        self._line.write(encode_frame(mode, target, source, bytes(msg.data)))
        if self.receive_own_messages:
            echo = msg.__copy__()
            echo.timestamp, echo.is_rx, echo.channel = time.time(), False, self.port
            self._received.put(echo)

    # KW1281 (worker thread)

    def _post_block(self, address: int, title: int, data: bytes, wakeup: bool = False) -> None:
        from can_explorer.core.protocols.kw1281 import frame_id

        payload = bytes([title]) + bytes(data)
        self._received.put(
            can.Message(
                timestamp=time.time(),
                arbitration_id=frame_id(address, wakeup),
                is_extended_id=True,
                is_fd=len(payload) > 8,
                dlc=len(payload),
                data=payload,
                channel=self.port,
                is_rx=True,
            )
        )

    def _kw1281_receive(self, awaiting: bool, wakeup: bool = False) -> None:
        """Receive the module's blocks until it gives the turn back: each block other than ACK/NAK is presented and
        acknowledged; the closing ACK/NAK is presented only when it ends the answer to a request."""
        from can_explorer.core.protocols.kw1281 import ACK, NAK

        link = self._kw1281
        while True:
            title, data = link.receive_block()
            if title in (ACK, NAK):
                if awaiting:
                    self._post_block(link.address, title, data)
                return
            self._post_block(link.address, title, data, wakeup)
            link.send_block(ACK)

    def _run_kw1281(self) -> None:
        from can_explorer.core.protocols.kw1281 import ACK, END, NAK, frame_address

        link = self._kw1281
        while not self._closed.is_set():
            idle = link.address is not None
            try:
                msg = self._requests.get(timeout=link.timing.keep_alive if idle else 0.05)
            except queue.Empty:
                msg = None
            try:
                if msg is None:
                    if idle:
                        title, data = link.keep_alive()
                        if title not in (ACK, NAK):  # The module had something to say
                            self._post_block(link.address, title, data)
                            link.send_block(ACK)
                            self._kw1281_receive(awaiting=False)
                    continue
                address, payload = frame_address(msg), bytes(msg.data)
                if payload[0] == END and link.address != address:
                    continue  # Ending a link that is not up: nothing to do (and no wake-up for it)
                if link.address != address:
                    if link.address is not None:
                        link.send_block(END)
                    self._session = None
                    try:
                        link.wake_up(address)
                    except KLineError:
                        self.init_errors += 1
                        raise
                    logger.info(f'K-Line on {self.port}: KW1281 link up with 0x{address:02X}')
                    self._kw1281_receive(awaiting=False, wakeup=True)
                link.send_block(payload[0], payload[1:])
                if self.receive_own_messages:
                    echo = msg.__copy__()
                    echo.timestamp, echo.is_rx, echo.channel = time.time(), False, self.port
                    self._received.put(echo)
                if payload[0] == END:
                    link.address = None  # The module ends the link without an answer
                    continue
                self._kw1281_receive(awaiting=True)
            except Exception as e:  # A lost link, a module that does not answer: wake up again next time
                self.last_error = str(e) or type(e).__name__
                logger.warning(f'K-Line on {self.port}: {self.last_error}')
                link.address = None
