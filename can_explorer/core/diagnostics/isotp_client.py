import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional, Tuple

import can

from can_explorer.core.bus.frames import parse_can_id
from can_explorer.core.bus.session import BusSession, SessionError

CLASSIC_FRAME = 8
FD_FRAME = 64
FD_LENGTHS = (8, 12, 16, 20, 24, 32, 48, 64)
MAX_WAIT_FRAMES = 10
# Waits shorter than this are busy-waited: the event loop cannot time them (Windows: 15.6 ms resolution)
SPIN_TIME = 0.002


class IsoTpError(Exception):
    pass


def parse_isotp_address(text: str, extended: bool = False) -> Tuple[int, Optional[int]]:
    """A CAN identifier with an optional address byte, e.g. '7E0' (normal addressing) or '6F1:12' (extended or
    mixed addressing: the byte after the colon is the first data byte of every frame, N_TA or N_AE)."""
    can_id, colon, address = str(text).strip().partition(':')
    identifier = parse_can_id(can_id.strip().lower().removeprefix('0x'), extended)
    if not colon:
        return identifier, None
    try:
        value = int(address.strip(), 16)
    except ValueError:
        raise ValueError(f'Invalid hex address byte: {address.strip()!r}') from None
    if not 0 <= value <= 0xFF:
        raise ValueError(f'Address byte out of range: 0x{value:X}')
    return identifier, value


def format_isotp_address(can_id: int, address: Optional[int], extended: bool = False) -> str:
    text = f'{can_id:08X}' if extended else f'{can_id:03X}'
    return text if address is None else f'{text}:{address:02X}'


async def _wait_until(deadline: float) -> None:
    """Wait until a time.perf_counter() deadline, precisely: event loop timers are only as fine as the system
    timer (about 15.6 ms on Windows), which would make separation times below that (e.g. 100 µs) far longer."""
    remaining = deadline - time.perf_counter()
    if remaining > SPIN_TIME:
        await asyncio.sleep(remaining - SPIN_TIME)
    while time.perf_counter() < deadline:
        pass  # At most SPIN_TIME of busy waiting


def parse_st_min(st_min: int) -> float:
    """Minimum separation time in seconds (ISO 15765-2); reserved values mean the maximum of 127 ms."""
    if st_min <= 0x7F:
        return st_min / 1000
    if 0xF1 <= st_min <= 0xF9:
        return (st_min - 0xF0) / 10_000
    return 0.127


@dataclass(slots=True)
class _Reception:
    length: int
    data: bytearray
    next_sn: int = 1
    block_count: int = 0
    last: float = field(default_factory=time.monotonic)  # Time of the last frame, for the N_Cr timeout


class IsoTpClient:
    """Active ISO 15765-2 endpoint on top of a BusSession: normal (and normal fixed) addressing, or extended and
    mixed addressing with `tx_address`/`rx_address`, the address byte that starts the data of every frame (N_TA of
    extended addressing, N_AE of mixed addressing; it takes one byte of every frame).

    Sends single or segmented messages honouring the receiver's flow control, and receives
    segmented messages sending flow control itself.
    """

    def __init__(
        self,
        session: BusSession,
        tx_id: int,
        rx_id: int,
        extended: bool = False,
        fd: bool = False,
        padding: Optional[int] = 0xCC,
        block_size: int = 0,
        st_min: int = 0,
        timeout: float = 1.0,
        listen: bool = True,
        on_payload=None,
        tx_address: Optional[int] = None,
        rx_address: Optional[int] = None,
    ):
        """`listen` False: frames are not taken from the session but passed to `feed` (e.g. by a functional
        transport serving several ECUs); `on_payload` receives the reassembled payloads instead of `receive`."""
        self.session = session
        self.tx_id, self.rx_id, self.extended, self.fd = tx_id, rx_id, extended, fd
        self.padding = padding
        self.block_size, self.st_min = block_size, st_min
        self.timeout = timeout
        self._frame_size = FD_FRAME if fd else CLASSIC_FRAME
        self.tx_address, self.rx_address = tx_address, rx_address
        self._prefix = bytes([tx_address]) if tx_address is not None else b''
        self._received: asyncio.Queue[bytes] = asyncio.Queue()
        self._flow_control: asyncio.Queue[bytes] = asyncio.Queue()
        self._reception: Optional[_Reception] = None
        self._on_payload = on_payload
        self._listening = listen
        if listen:
            session.add_message_listener(self._on_message, ids=[rx_id])

    def close(self) -> None:
        if self._listening:
            self.session.remove_message_listener(self._on_message)
            self._listening = False

    def feed(self, msg: can.Message) -> None:
        """Process a received frame (for a client created with listen=False)."""
        self._on_message(msg)

    def _deliver(self, payload: bytes) -> None:
        if self._on_payload is not None:
            self._on_payload(payload)
        else:
            self._received.put_nowait(payload)

    def __enter__(self) -> 'IsoTpClient':
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # Transmission

    def _send_frame(self, data: bytes) -> None:
        data = self._prefix + data
        if self.padding is not None:
            target = CLASSIC_FRAME if len(data) <= CLASSIC_FRAME else next(n for n in FD_LENGTHS if n >= len(data))
            data = data + bytes([self.padding]) * (target - len(data))
        try:
            self.session.send(
                can.Message(arbitration_id=self.tx_id, is_extended_id=self.extended, is_fd=self.fd, data=data)
            )
        except SessionError as e:
            raise IsoTpError(str(e)) from e

    async def send(self, payload: bytes) -> None:
        length = len(payload)
        if length == 0:
            raise IsoTpError('Cannot send an empty payload')
        room = self._frame_size - len(self._prefix)  # Bytes of a frame after the address byte
        if length <= CLASSIC_FRAME - 1 - len(self._prefix):
            self._send_frame(bytes([length]) + payload)
            return
        if self.fd and length <= room - 2:  # CAN FD single frame: escape sequence, length in the second byte
            self._send_frame(bytes([0x00, length]) + payload)
            return
        if length <= 0xFFF:
            header = bytes([0x10 | (length >> 8), length & 0xFF])
        else:
            header = bytes([0x10, 0x00]) + length.to_bytes(4, 'big')
        first = room - len(header)
        self._drain(self._flow_control)
        self._send_frame(header + payload[:first])
        offset, sequence = first, 1
        chunk = room - 1
        last_sent = time.perf_counter()
        while offset < length:
            block_size, separation = await self._wait_flow_control()
            sent_in_block = 0
            while offset < length and (block_size == 0 or sent_in_block < block_size):
                if separation:
                    await _wait_until(last_sent + separation)
                elif sent_in_block:
                    await asyncio.sleep(0)  # Let the receiver and the GUI run between frames
                self._send_frame(bytes([0x20 | sequence]) + payload[offset : offset + chunk])
                last_sent = time.perf_counter()
                offset += chunk
                sequence = (sequence + 1) & 0x0F
                sent_in_block += 1

    async def _wait_flow_control(self) -> tuple[int, float]:
        for _ in range(MAX_WAIT_FRAMES + 1):
            try:
                frame = await asyncio.wait_for(self._flow_control.get(), self.timeout)
            except asyncio.TimeoutError:
                raise IsoTpError('Timeout waiting for flow control (N_Bs)') from None
            status = frame[0] & 0x0F
            if status == 0:
                return frame[1], parse_st_min(frame[2])
            if status == 2:
                raise IsoTpError('Receiver reported overflow')
            if status != 1:
                raise IsoTpError(f'Invalid flow status {status}')
        raise IsoTpError('Too many flow control WAIT frames')

    # Reception

    async def receive(self, timeout: Optional[float] = None) -> bytes:
        try:
            return await asyncio.wait_for(self._received.get(), self.timeout if timeout is None else timeout)
        except asyncio.TimeoutError:
            raise IsoTpError('Timeout waiting for a response') from None

    async def request(self, payload: bytes, timeout: Optional[float] = None) -> bytes:
        self._drain(self._received)
        await self.send(payload)
        return await self.receive(timeout)

    @staticmethod
    def _drain(queue: asyncio.Queue) -> None:
        while not queue.empty():
            queue.get_nowait()

    def _send_own_flow_control(self) -> None:
        self._send_frame(bytes([0x30, self.block_size, self.st_min]))

    def _on_message(self, msg: can.Message) -> None:
        if not msg.is_rx or msg.arbitration_id != self.rx_id or msg.is_extended_id != self.extended or not msg.data:
            return
        data = msg.data
        if self.rx_address is not None:
            if len(data) < 2 or data[0] != self.rx_address:
                return  # Another node's address byte
            data = data[1:]
        match data[0] >> 4:
            case 0:
                length, offset = data[0] & 0x0F, 1
                if length == 0 and len(msg.data) > CLASSIC_FRAME and len(data) > 2:  # CAN FD escape sequence
                    length, offset = data[1], 2
                if 0 < length <= len(data) - offset:
                    self._reception = None
                    self._deliver(bytes(data[offset : offset + length]))
            case 1:
                if len(data) < 2:
                    return
                length, offset = ((data[0] & 0x0F) << 8) | data[1], 2
                if length == 0 and len(data) >= 6:
                    length, offset = int.from_bytes(data[2:6], 'big'), 6
                self._reception = _Reception(length, bytearray(data[offset:]))
                self._send_own_flow_control()
            case 2:
                reception = self._reception
                if reception is None:
                    return
                now = time.monotonic()
                if now - reception.last > self.timeout:
                    self._reception = None  # N_Cr expired: the sender gave up on this transfer
                    return
                if data[0] & 0x0F != reception.next_sn:
                    self._reception = None  # Sequence error: drop the transfer
                    return
                reception.last = now
                reception.data.extend(data[1:])
                reception.next_sn = (reception.next_sn + 1) & 0x0F
                if len(reception.data) >= reception.length:
                    self._reception = None
                    self._deliver(bytes(reception.data[: reception.length]))
                    return
                reception.block_count += 1
                if self.block_size and reception.block_count % self.block_size == 0:
                    self._send_own_flow_control()
            case 3:
                if len(data) >= 3:
                    self._flow_control.put_nowait(bytes(data[:3]))
