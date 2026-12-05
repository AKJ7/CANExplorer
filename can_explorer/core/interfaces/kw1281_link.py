"""The VW KW1281 link on a plain K-Line cable, used by the `kline_raw` interface (`@kw1281`): the 5-baud wake-up, the
block exchange with a complement for every byte, and the block counter. Single-threaded: the backend's worker
thread owns it. Block titles and parsing are in `core/protocols/kw1281.py`; the sources are named there.

**Wake-up.** The module address is sent at 5 bit/s as seven bits and an odd-parity bit (start bit low, least
significant bit first, stop bit high). The module answers at its own baud rate — commonly 10400, some 9600 or 4800,
so the rate is configuration — with the sync byte 0x55 and the keywords 0x01 0x8A (KW1281); 25–30 ms later the
tester sends the second keyword inverted (0x75). The module then sends its identification blocks on its own.

**Blocks.** `length, counter, title, data…, 0x03`: the length counts the bytes after it, the end byte included (so
data + 3). The receiver answers every byte but the end byte with its complement; the K-Line echoes every byte the
tester sends, which is read back and checked. The counter goes up by one for each block in either direction; a
module's counter is adopted rather than enforced (some modules are known to send wrong ones) and mismatches are
counted. After a module's block other than ACK/NAK the tester answers with an ACK; the module's ACK (or NAK) gives
the turn back to the tester, which keeps the link alive by exchanging ACK blocks when it has nothing to ask.

**Timing.** In `Kw1281Timing`: 5 ms before each byte the tester sends (the sources use 1–5 ms; blafusel found
immediate answers too fast for a 9600-baud module), 30 ms before the keyword answer, 3 s for a module's block to
start, 100 ms per byte inside it.
"""

from dataclasses import dataclass
from typing import Optional, Tuple

from can_explorer.core.interfaces.kline_raw import KLineError, KLineLine, five_baud_pattern
from can_explorer.core.protocols.kw1281 import ACK, KEYWORD_VERSION, keyword_version, odd_parity

SYNC_BYTE = 0x55
BLOCK_END = 0x03
DEFAULT_BAUD = 10400


class Kw1281LinkError(KLineError):
    pass


@dataclass(frozen=True)
class Kw1281Timing:
    five_baud_bit: float = 0.2
    idle_before_init: float = 0.3  # Quiet line before the wake-up
    sync_wait: float = 2.0  # The sync byte after the address
    keyword_wait: float = 0.1  # Each keyword
    keyword_reply_delay: float = 0.03  # Before the tester's inverted keyword (25-30 ms in the sources)
    byte_delay: float = 0.005  # Before each byte the tester sends (and each complement)
    byte_timeout: float = 0.1  # A byte (or its complement) inside a block
    block_timeout: float = 3.0  # The first byte of a module's block
    inter_block: float = 0.01  # Before the tester starts a block
    keep_alive: float = 0.05  # Idle time before the tester sends an ACK to keep the link up
    latency: float = 0.05  # Added to each read for the USB serial chip

    def scaled(self, factor: float) -> 'Kw1281Timing':
        return Kw1281Timing(**{name: value * factor for name, value in self.__dict__.items()})


class Kw1281Link:
    """The tester side of a KW1281 link over a `KLineLine`."""

    def __init__(self, line: KLineLine, timing: Kw1281Timing, baud_rate: int = DEFAULT_BAUD):
        self.line, self.timing, self.baud_rate = line, timing, baud_rate
        self.address: Optional[int] = None  # The module the link is up with
        self.counter: Optional[int] = None
        self.counter_errors = 0

    def _read(self, timeout: float, what: str) -> int:
        data = self.line.read(1, timeout + self.timing.latency)
        if not data:
            raise Kw1281LinkError(f'No {what} from the module')
        return data[0]

    def wake_up(self, address: int) -> None:
        """The 5-baud wake-up of `address` (00-7F) and the keyword handshake."""
        timing = self.timing
        self.address = self.counter = None
        self.line.serial.baudrate = self.baud_rate
        self.line.sleep(timing.idle_before_init)
        self.line.drain()
        self.line.hold(five_baud_pattern(odd_parity(address), timing.five_baud_bit))
        sync = self._read(timing.sync_wait, 'sync byte')
        if sync != SYNC_BYTE:
            raise Kw1281LinkError(f'The module sent 0x{sync:02X} instead of the sync byte 0x55 (check the baud rate)')
        low = self._read(timing.keyword_wait, 'first keyword')
        high = self._read(timing.keyword_wait, 'second keyword')
        version = keyword_version(low, high)
        if version != KEYWORD_VERSION:
            raise Kw1281LinkError(
                f'The module speaks keyword protocol {version} (keywords {low:02X} {high:02X}), not KW1281'
            )
        self.line.sleep(timing.keyword_reply_delay)
        self.line.write(bytes([~high & 0xFF]))
        self.address = address

    def _send_byte(self, byte: int) -> None:
        self.line.sleep(self.timing.byte_delay)
        self.line.write(bytes([byte]))
        complement = self._read(self.timing.byte_timeout, 'complement')
        if complement != ~byte & 0xFF:
            raise Kw1281LinkError(f'The module answered 0x{byte:02X} with 0x{complement:02X}, not its complement')

    def _ack_byte(self, byte: int) -> None:
        self.line.sleep(self.timing.byte_delay)
        self.line.write(bytes([~byte & 0xFF]))

    def send_block(self, title: int, data: bytes = b'') -> None:
        """Send one block; every byte but the end byte must come back complemented."""
        if len(data) > 0xFF - 3:
            raise Kw1281LinkError(f'A KW1281 block carries at most 252 data bytes, got {len(data)}')
        counter = ((self.counter if self.counter is not None else 0) + 1) & 0xFF
        self.line.sleep(self.timing.inter_block)
        for byte in bytes([len(data) + 3, counter, title]) + bytes(data):
            self._send_byte(byte)
        self.line.sleep(self.timing.byte_delay)
        self.line.write(bytes([BLOCK_END]))
        self.counter = counter

    def receive_block(self) -> Tuple[int, bytes]:
        """Receive one block, answering each byte but the end byte with its complement; returns (title, data)."""
        length = self._read(self.timing.block_timeout, 'block')
        self._ack_byte(length)
        if length < 3:
            raise Kw1281LinkError(f'A block of length {length}: at least 3')
        body = bytearray()
        for _ in range(length - 1):  # Counter, title and data, each answered
            byte = self._read(self.timing.byte_timeout, 'byte of a block')
            self._ack_byte(byte)
            body.append(byte)
        end = self._read(self.timing.byte_timeout, 'block end')
        if end != BLOCK_END:
            raise Kw1281LinkError(f'The block ended with 0x{end:02X}, not 0x03')
        counter = body[0]
        if self.counter is not None and counter != (self.counter + 1) & 0xFF:
            self.counter_errors += 1
        self.counter = counter
        return body[1], bytes(body[2:])

    def keep_alive(self) -> Tuple[int, bytes]:
        """An ACK from the tester; returns the module's answer (normally an ACK)."""
        self.send_block(ACK)
        return self.receive_block()
