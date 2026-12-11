"""A minimal ISOBUS working set: claims an address, uploads a VT object pool to a Virtual Terminal and keeps the
connection alive. EXPERIMENTAL: written from AgIsoStack++'s VT client (isobus_virtual_terminal_client.cpp, MIT),
tested against a simulated VT, not yet against a real one.

The sequence is AgIsoStack++'s, without the steps it only needs to scale a pool to the VT's screen (number of soft
keys, text font data, hardware) and without stored versions:

1. Claim an address with the NAME given (J1939-81).
2. Wait for a VT Status message (at most 3 s): its sender is the VT.
3. Send Working Set Master (one member: this working set), then Working Set Maintenance with the "initiating" bit;
   maintenance then goes out every second, as long as the client runs.
4. Get Memory with the pool's size; the VT answers with its version and whether there is enough memory.
5. Object Pool Transfer: function 0x11 followed by the pool, over TP or ETP.
6. End of Object Pool; the VT answers with error codes (0: the pool is accepted), the faulty object and its parent.

The working set is then shown on the VT. Answering its soft key and button events, and keeping the pool's values
up to date, is the application's work and not done here.
"""

import asyncio
from dataclasses import dataclass
from typing import Callable, Optional

import can

from can_explorer.core.networks.j1939_tools import (
    GLOBAL_ADDRESS,
    AddressClaimer,
    J1939Name,
    J1939Sender,
    TransportResponder,
    build_can_id,
)
from can_explorer.core.protocols.j1939 import J1939Id

PGN_VT_TO_ECU = 0xE600
PGN_ECU_TO_VT = 0xE700
PGN_WORKING_SET_MASTER = 0xFE0D
VT_STATUS = 0xFE
WORKING_SET_MAINTENANCE = 0xFF
GET_MEMORY = 0xC0
OBJECT_POOL_TRANSFER = 0x11
END_OF_OBJECT_POOL = 0x12
VT_STATUS_TIMEOUT = 3.0  # AgIsoStack++ VT_STATUS_TIMEOUT_MS
MAINTENANCE_INTERVAL = 1.0  # AgIsoStack++ WORKING_SET_MAINTENANCE_TIMEOUT_MS
RESPONSE_TIMEOUT = 3.0
SUPPORTED_VT_VERSION = 6  # What the maintenance message announces, as AgIsoStack++ does
# End of Object Pool response: error codes (byte 1) and object pool error codes (byte 6), as AgIsoStack++ prints them
END_OF_POOL_ERRORS = {
    0x01: 'errors in the object pool',
    0x02: 'the VT ran out of memory during transfer',
    0x10: 'other error',
}
POOL_ERRORS = {
    0x01: 'method or attribute not supported by the VT',
    0x02: 'unknown object reference (missing object)',
    0x04: 'other error',
    0x08: 'the pool was deleted from volatile memory',
}


class VtClientError(Exception):
    pass


@dataclass
class UploadResult:
    vt_address: int
    vt_version: int
    address: int


def _filled(*values: int) -> bytes:
    return bytes(values).ljust(8, b'\xff')


class WorkingSetClient:
    """Uploads `pool` to the first VT that announces itself and keeps the working set alive until `close`."""

    def __init__(
        self,
        session,
        name: J1939Name,
        pool: bytes,
        address: int = 0x80,
        log: Optional[Callable[[str], None]] = None,
        status_timeout: float = VT_STATUS_TIMEOUT,
        response_timeout: float = RESPONSE_TIMEOUT,
    ):
        self.session = session
        self.name = name
        self.pool = bytes(pool)
        self._wanted = address
        self._log = log or (lambda text: None)
        self._status_timeout = status_timeout
        self._response_timeout = response_timeout
        self._claimer = AddressClaimer(session, name, address, self._log)
        self._sender = J1939Sender(session, self._log)
        self._responder: Optional[TransportResponder] = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self._maintenance: Optional[asyncio.Task] = None
        self.address: Optional[int] = None
        self.vt_address: Optional[int] = None
        self.connected = False

    def _on_message(self, msg: can.Message) -> None:
        if not msg.is_extended_id or not msg.is_rx or not msg.data:
            return
        ident = J1939Id.from_can_id(msg.arbitration_id)
        if ident.pgn == PGN_VT_TO_ECU and ident.destination_address in (GLOBAL_ADDRESS, self.address):
            self._queue.put_nowait((ident.source_address, bytes(msg.data)))

    async def _wait_for(self, function: int, timeout: float, source: Optional[int] = None) -> tuple:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            sender, data = await asyncio.wait_for(self._queue.get(), remaining)
            if data[0] == function and (source is None or sender == source):
                return sender, data

    def _to_vt(self, data: bytes) -> None:
        self.session.send(
            can.Message(
                arbitration_id=build_can_id(PGN_ECU_TO_VT, self.address, self.vt_address, 5),
                is_extended_id=True,
                data=data,
            )
        )

    async def _maintain(self) -> None:
        while True:
            await asyncio.sleep(MAINTENANCE_INTERVAL)
            self._to_vt(_filled(WORKING_SET_MAINTENANCE, 0x00, SUPPORTED_VT_VERSION))

    async def upload(self) -> UploadResult:
        """Run the connection sequence (module notes). Raises VtClientError with the step that failed."""
        if not self.pool:
            raise VtClientError('The object pool is empty')
        self.session.add_message_listener(self._on_message)
        try:
            self.address = await self._claimer.claim()
        except Exception as e:
            raise VtClientError(f'Address claim failed: {e}') from e
        self._responder = TransportResponder.attach(self.session, self.address)  # Long answers to this address
        try:
            self.vt_address, _ = await self._wait_for(VT_STATUS, self._status_timeout)
        except asyncio.TimeoutError:
            raise VtClientError(f'No VT on the bus: no VT Status message within {self._status_timeout:g} s') from None
        self._log(f'VT found at 0x{self.vt_address:02X}')
        self.session.send(
            can.Message(
                arbitration_id=build_can_id(PGN_WORKING_SET_MASTER, self.address, GLOBAL_ADDRESS, 5),
                is_extended_id=True,
                data=_filled(1),
            )
        )
        self._to_vt(_filled(WORKING_SET_MAINTENANCE, 0x01, SUPPORTED_VT_VERSION))  # Initiating
        self._maintenance = asyncio.ensure_future(self._maintain())
        size = len(self.pool)
        self._to_vt(bytes([GET_MEMORY, 0xFF]) + size.to_bytes(4, 'little') + b'\xff\xff')
        try:
            _, memory = await self._wait_for(GET_MEMORY, self._response_timeout, self.vt_address)
        except asyncio.TimeoutError:
            raise VtClientError('The VT did not answer Get Memory') from None
        version = memory[1] if len(memory) > 1 else 0
        if len(memory) > 2 and memory[2] != 0:
            raise VtClientError(f'The VT (version {version}) has not enough memory for {size} bytes')
        self._log(f'VT version {version} has memory for {size} bytes; uploading')
        try:
            await self._sender.send(
                PGN_ECU_TO_VT, bytes([OBJECT_POOL_TRANSFER]) + self.pool, self.address, self.vt_address, 7
            )
        except Exception as e:
            raise VtClientError(f'Object pool transfer failed: {e}') from e
        self._to_vt(_filled(END_OF_OBJECT_POOL))
        try:
            _, answer = await self._wait_for(END_OF_OBJECT_POOL, self._response_timeout * 3, self.vt_address)
        except asyncio.TimeoutError:
            raise VtClientError('The VT did not answer End of Object Pool') from None
        errors = answer[1] if len(answer) > 1 else 0xFF
        pool_errors = answer[6] if len(answer) > 6 else 0
        if errors or pool_errors:
            reasons = [text for bit, text in END_OF_POOL_ERRORS.items() if errors & bit]
            reasons += [text for bit, text in POOL_ERRORS.items() if pool_errors & bit]
            detail = ''
            if len(answer) >= 6:
                parent, faulty = int.from_bytes(answer[2:4], 'little'), int.from_bytes(answer[4:6], 'little')
                detail = f' (object {faulty}, parent {parent})'
            raise VtClientError('The VT refused the pool: ' + (', '.join(reasons) or f'error 0x{errors:02X}') + detail)
        self.connected = True
        self._log('Object pool accepted: the working set is shown on the VT')
        return UploadResult(self.vt_address, version, self.address)

    def close(self) -> None:
        if self._maintenance is not None:
            self._maintenance.cancel()
            self._maintenance = None
        self.session.remove_message_listener(self._on_message)
        if self._responder is not None:
            self._responder.close()
            self._responder = None
        self._claimer.close()
        self.connected = False
