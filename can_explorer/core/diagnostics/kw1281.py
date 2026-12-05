"""VW KW1281 client: identification, measuring groups, fault codes, login and raw blocks of a Volkswagen-group
module on K-Line, over a `kline_raw` connection in KW1281 mode (`/dev/ttyUSB0@kw1281`). The interface runs the link
— wake-up, complements, counters, keep-alive — and presents each block as a frame (`core/protocols/kw1281.py`,
where the sources and what is confirmed are listed); this client sends a request block and collects the module's
blocks up to the ACK or NAK that ends the answer.

The structured services are those whose layout independent open sources agree on: identification (0x00 → 0xF6
blocks, with the coding and workshop code), group reading (0x29 → 0xE7, three bytes a value, so
`core/diagnostics/measuring_blocks.py` and label-file formulas apply), fault codes (0x07 → 0xFC), clearing them
(0x05) and login (0x2B). Adaptation, basic settings, recoding and output tests are named, but their data layouts
come from one source only: send them with `request()` and the bytes your documentation gives.

`Kw1281Client` offers the methods of `KwpClient` that make sense here (`read_local_identifier` reads a group, so
`read_measuring_block` works; `request` takes the block title and data), so the KWP2000 & coding page, the scan and
the MCP tools use it in place of a KWP2000 client.
"""

import asyncio
import time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import can

from can_explorer.core.bus.session import SessionError
from can_explorer.core.diagnostics.kwp2000_client import KwpError
from can_explorer.core.protocols.kw1281 import (
    ACK,
    CLEAR_FAULTS,
    END,
    FAULT_CODES,
    GROUP_READ,
    GROUP_RESPONSE,
    LOGIN,
    NAK,
    READ_FAULTS,
    READ_IDENT,
    FaultCode,
    Identification,
    describe_block,
    frame_address,
    frame_id,
    is_kw1281_frame,
    is_wakeup_frame,
    login_data,
    more_identification,
    parse_fault_codes,
    parse_identification,
)

BLOCK_TIMEOUT = 4.0  # A module's next block: up to 3 s to start, then byte by byte with complements
FIRST_ANSWER_TIMEOUT = 8.0  # The first answer may follow a wake-up (about 2 s) and the identification blocks
MAX_IDENT_ROUNDS = 8


class Kw1281Refused(KwpError):
    def __init__(self, title: int):
        super().__init__(f'The module answered NAK to {describe_block(title, b"")}')
        self.title = title


@dataclass(frozen=True, slots=True)
class Kw1281Block:
    title: int
    data: bytes

    @property
    def raw(self) -> bytes:
        return bytes([self.title]) + self.data

    def describe(self) -> str:
        return describe_block(self.title, self.data)


@dataclass
class Kw1281Result:
    """A request and the module's answer: its blocks up to and including the closing ACK/NAK."""

    request: bytes
    blocks: List[Kw1281Block] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def positive(self) -> bool:
        return self.error is None and bool(self.blocks) and self.blocks[-1].title != NAK

    @property
    def response(self) -> Optional[bytes]:
        return b''.join(block.raw for block in self.blocks) if self.blocks else None

    @property
    def description(self) -> str:
        if self.error:
            return self.error
        if not self.blocks:
            return 'No response'
        return ' | '.join(block.describe() for block in self.blocks)


class Kw1281Transport:
    """Block exchange with one module over a session carrying KW1281 frames. The module's blocks sent on its own
    after the wake-up are kept in `wakeup_blocks`."""

    def __init__(self, session, address: int):
        if not 0 <= address <= 0x7F:
            raise KwpError(f'A KW1281 address is 00-7F, got 0x{address:X}')
        self.session, self.address = session, address
        self.wakeup_blocks: List[Kw1281Block] = []
        self._received: asyncio.Queue[Kw1281Block] = asyncio.Queue()
        session.add_message_listener(self._on_message)

    def close(self) -> None:
        self.session.remove_message_listener(self._on_message)

    def end(self) -> None:
        """Ask the module to end the link (End, 0x06), without waiting: no answer comes."""
        try:
            self.send_block(END)
        except KwpError:
            pass

    def _on_message(self, msg: can.Message) -> None:
        if not msg.is_rx or not is_kw1281_frame(msg) or frame_address(msg) != self.address:
            return
        block = Kw1281Block(msg.data[0], bytes(msg.data[1:]))
        if is_wakeup_frame(msg):
            self.wakeup_blocks.append(block)
        else:
            self._received.put_nowait(block)

    def drain(self) -> None:
        while not self._received.empty():
            self._received.get_nowait()

    def send_block(self, title: int, data: bytes = b'') -> None:
        payload = bytes([title]) + bytes(data)
        msg = can.Message(
            arbitration_id=frame_id(self.address), is_extended_id=True, is_fd=len(payload) > 8, data=payload
        )
        try:
            self.session.send(msg)
        except SessionError as e:
            raise KwpError(str(e)) from e

    async def receive(self, timeout: Optional[float]) -> Kw1281Block:
        try:
            return await asyncio.wait_for(self._received.get(), timeout)
        except asyncio.TimeoutError:
            raise KwpError('Timeout waiting for the module (KW1281)') from None


class Kw1281Client:
    """KW1281 services over a `Kw1281Transport`. One request at a time."""

    def __init__(
        self,
        transport: Kw1281Transport,
        timeout: float = BLOCK_TIMEOUT,
        first_timeout: float = FIRST_ANSWER_TIMEOUT,
    ):
        self.transport = transport
        self.timeout, self.first_timeout = timeout, first_timeout
        self.unsolicited: list = []
        self.last_activity = time.monotonic()
        self._answered = False
        self._lock = asyncio.Lock()

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    async def exchange(self, title: int, data: bytes = b'') -> List[Kw1281Block]:
        """Send a block and return the module's blocks up to the closing ACK/NAK (included). Raises KwpError on a
        timeout."""
        async with self._lock:
            try:
                self.transport.drain()
                self.transport.send_block(title, data)
                if title == END:
                    return []
                blocks: List[Kw1281Block] = []
                while True:
                    wait = self.timeout if self._answered else max(self.timeout, self.first_timeout)
                    block = await self.transport.receive(wait)
                    self._answered = True
                    blocks.append(block)
                    if block.title in (ACK, NAK):
                        return blocks
            finally:
                self.last_activity = time.monotonic()

    async def request(self, payload: bytes) -> Kw1281Result:
        """Send a raw block — the title, then its data — and return the answer. Never raises."""
        payload = bytes(payload)
        if not payload:
            return Kw1281Result(payload, error='A KW1281 request is a block title and its data')
        try:
            return Kw1281Result(payload, await self.exchange(payload[0], payload[1:]))
        except KwpError as e:
            return Kw1281Result(payload, error=str(e))

    async def call(self, title: int, data: bytes = b'') -> List[Kw1281Block]:
        """Like exchange(), but raises Kw1281Refused when the answer ends with NAK."""
        blocks = await self.exchange(title, data)
        if blocks and blocks[-1].title == NAK:
            raise Kw1281Refused(title)
        return blocks

    # Services

    async def read_identification(self) -> Identification:
        """ReadIdentification (0x00), repeated while the module says more identification can be read."""
        blocks: List[Tuple[int, bytes]] = []
        for _ in range(MAX_IDENT_ROUNDS):
            answer = [block for block in await self.call(READ_IDENT) if block.title != ACK]
            blocks.extend((block.title, block.data) for block in answer)
            if not answer or not more_identification(answer[0].data):
                break
        return parse_identification(blocks)

    async def read_group(self, group: int) -> bytes:
        """GroupRead (0x29): the values of the answer (0xE7), three bytes each. A group without values answers ACK
        only: no bytes."""
        if not 0 <= group <= 0xFF:
            raise KwpError(f'A group is 0-255, got {group}')
        blocks = await self.call(GROUP_READ, bytes([group]))
        values = [block for block in blocks if block.title == GROUP_RESPONSE]
        if not values:
            others = [block for block in blocks if block.title != ACK]
            if others:
                raise KwpError(f'Unexpected answer to the group read: {others[0].describe()}')
            return b''
        return b''.join(block.data for block in values)

    async def read_local_identifier(self, identifier: int) -> bytes:
        """A measuring group, for `read_measuring_block` (the KWP2000 client's name for it)."""
        return await self.read_group(identifier)

    async def read_fault_codes(self) -> List[FaultCode]:
        """ReadFaultCodes (0x07): every fault code of the module (several 0xFC blocks are joined)."""
        codes: List[FaultCode] = []
        for block in await self.call(READ_FAULTS):
            if block.title == FAULT_CODES:
                codes.extend(parse_fault_codes(block.data)[0])
        return codes

    async def clear_fault_codes(self) -> None:
        """ClearFaultCodes (0x05). Raises Kw1281Refused if the module answers NAK."""
        await self.call(CLEAR_FAULTS)

    async def login(self, code: int, workshop_code: int = 0) -> None:
        """Login (0x2B) with the login code and a workshop code. Raises Kw1281Refused on NAK."""
        await self.call(LOGIN, login_data(code, workshop_code))

    async def end(self) -> None:
        """End the link (0x06); the module does not answer."""
        await self.exchange(END)

    # The KwpClient surface the page and tools use

    async def read_ecu_identification(self, option: int = 0) -> bytes:
        """The identification as text bytes (KW1281 has no identification options)."""
        return (await self.read_identification()).describe().encode('ascii', 'replace')

    async def start_diagnostic_session(self, session: int, baud_rate: Optional[int] = None) -> bytes:
        raise KwpError('KW1281 has no diagnostic sessions: leave the session empty')

    async def security_access(self, level: int, compute_key) -> bool:
        raise KwpError('KW1281 has no seed & key: use Login with the login code')


def describe_request(payload: bytes) -> str:
    """A raw request (title and data) for a history line."""
    return describe_block(payload[0], bytes(payload[1:])) if payload else ''
