"""Bus participants for trying out and testing CANExplorer without hardware.

- UdsServer: answers UDS requests (sessions, DIDs, security access, DTCs, routines).
- UdsEcuSimulator: a UdsServer reachable over ISO-TP on CAN.
- GmlanServer / GmlanEcuSimulator: the GMLAN (GMW3110) counterparts, for GM/Opel single-wire buses.
- LinSlaveSimulator: LIN slaves answering headers, optionally with a UdsServer behind the LIN transport layer.

They run on a BusSession, typically on python-can's virtual interface next to the session under test.
"""

import asyncio
import inspect
import time
from typing import Callable, Dict, List, Optional, Tuple

import can

from can_explorer.core.diagnostics import gmlan
from can_explorer.core.diagnostics.isotp_client import IsoTpClient, IsoTpError
from can_explorer.core.lin.lin import MASTER_REQUEST_ID, SLAVE_RESPONSE_ID, LinTpReassembler
from can_explorer.core.bus.session import BusSession, SessionError
from can_explorer.core.diagnostics.uds import (
    NEGATIVE_RESPONSE,
    RESPONSE_PENDING,
    SUBFUNCTION_SERVICES,
    SUPPRESS_POSITIVE_RESPONSE,
)
from can_explorer.core.bench.uds_server_services import FUNCTIONAL_SILENT_CODES, PERIODIC_RATES, ExtendedServices


def xor_key(level: int, seed: bytes) -> bytes:
    """Demonstration seed/key algorithm of the simulator: every seed byte XOR 0xFF."""
    return bytes(byte ^ 0xFF for byte in seed)


class UdsServer(ExtendedServices):
    """UDS server logic. handle() returns the responses to send (several when answering 'pending'). The services
    beyond sessions, DIDs, security access, DTCs, routines and downloads are in core/bench/uds_server_services.py."""

    def __init__(
        self,
        dids: Optional[Dict[int, bytes]] = None,
        dtcs: Optional[List[Tuple[int, int]]] = None,
        seed: bytes = b'\x12\x34',
        key_function: Callable[[int, bytes], bytes] = xor_key,
        slow_routines: Tuple[int, ...] = (),
        max_block_length: int = 0x402,
        download_requires_security: bool = False,
        authentication=None,
        authentication_dids: Tuple[int, ...] = (),
        seed_generator: Optional[Callable[[], bytes]] = None,
        max_attempts: int = 0,
        lockout_delay: float = 10.0,
        lockout_survives_reset: bool = True,
        clock: Callable[[], float] = time.monotonic,
        secured=None,
        service_roles: Optional[Dict[bytes, int]] = None,
        authentication_timeout: Optional[float] = None,
        s3_timeout: Optional[float] = None,
    ):
        # SecuredDataTransmission (0x84): a core/uds_secured.SecuredServerConfig (serviceNotSupported without one)
        self.secured = secured
        self.dids = dict(dids or {0xF190: b'WDB1234567890ABCD', 0xF18C: b'SN-0001'})
        # Authentication (0x29): a core/uds_auth.AuthenticationServer; the DIDs it protects need an authenticated
        # tester (NRC 0x34 authenticationRequired otherwise)
        self.authentication = authentication
        self.authentication_dids = authentication_dids
        # Role-based access (AUTOSAR Dcm): request prefix -> the role bits it needs (the longest matching prefix
        # counts; requests matching none need no role). Checked against the authenticated tester's role and white
        # lists, else the deauthenticated role; refused with NRC 0x34 authenticationRequired
        self.service_roles = dict(service_roles or {})
        # De-authentication on idle (SWS_Dcm_01482: `authentication_timeout` seconds without a request in the
        # default session) and on an S3server timeout in another session (SWS_Dcm_01483, which also falls back to
        # the default session); None: never
        self.authentication_timeout = authentication_timeout
        self.s3_timeout = s3_timeout
        self._last_activity: Optional[float] = None
        self.dtcs = list(dtcs if dtcs is not None else [(0x012345, 0x09), (0xC10000, 0x08)])
        self.seed = seed
        self.key_function = key_function
        # Security access hardening: a new seed per request (seed_generator, else the fixed `seed`); after
        # `max_attempts` wrong keys (0: unlimited) exceedNumberOfAttempts, then requiredTimeDelayNotExpired for
        # `lockout_delay` seconds, which an ECU reset ends unless `lockout_survives_reset`
        self.seed_generator = seed_generator
        self.max_attempts = max_attempts
        self.lockout_delay = lockout_delay
        self.lockout_survives_reset = lockout_survives_reset
        self.clock = clock
        self.failed_attempts = 0
        self._locked_until: Optional[float] = None
        self._current_seed = seed
        self.slow_routines = slow_routines
        self.session = 0x01
        self.unlocked_level: Optional[int] = None
        self._pending_seed_level: Optional[int] = None
        self.tester_present_count = 0
        self.requests: List[bytes] = []
        # Flashing: memory written by RequestDownload/TransferData/RequestTransferExit, erased ranges
        self.max_block_length = max_block_length
        self.download_requires_security = download_requires_security
        self.memory: Dict[int, bytes] = {}
        self.erased: List[Tuple[int, int]] = []
        self._download: Optional[Dict] = None
        self._init_extended_services()

    @staticmethod
    def _negative(sid: int, code: int) -> List[bytes]:
        return [bytes([NEGATIVE_RESPONSE, sid, code])]

    def handle(self, request: bytes, functional: bool = False) -> List[bytes]:
        """The responses to a request; for a `functional` request without the negative responses an ECU keeps to
        itself then (serviceNotSupported, subFunctionNotSupported, requestOutOfRange, not in active session)."""
        responses = self._handle(request)
        if functional:
            responses = [
                r
                for r in responses
                if not (r[0] == NEGATIVE_RESPONSE and len(r) >= 3 and r[2] in FUNCTIONAL_SILENT_CODES)
            ]
        return responses

    def _service_role(self, request: bytes) -> Optional[int]:
        matches = [prefix for prefix in self.service_roles if request.startswith(prefix)]
        return self.service_roles[max(matches, key=len)] if matches else None

    def _check_timeouts(self) -> None:
        now, last = self.clock(), self._last_activity
        self._last_activity = now
        if last is None:
            return
        idle = now - last
        if self.session != 0x01 and self.s3_timeout is not None and idle > self.s3_timeout:
            self.session, self.unlocked_level = 0x01, None
            self._reset_extended_state()
            self._end_transfers()
            if self.authentication is not None:
                self.authentication.deauthenticate()
        elif self.session == 0x01 and self.authentication_timeout is not None and idle > self.authentication_timeout:
            if self.authentication is not None:
                self.authentication.deauthenticate()

    def _handle(self, request: bytes) -> List[bytes]:
        self.requests.append(request)
        if not request:
            return []
        sid = request[0]
        self._check_timeouts()
        if self.authentication is not None and sid != 0x29 and self.service_roles:
            if not self.authentication.permits(request, self._service_role(request)):
                return self._negative(sid, 0x34)
        handler = {
            **self._extended_handlers(),
            0x10: self._session_control,
            0x11: self._ecu_reset,
            0x14: self._clear_dtcs,
            0x19: self._read_dtc_information,
            0x22: self._read_did,
            0x27: self._security_access,
            0x29: self._authentication,
            0x2E: self._write_did,
            0x31: self._routine_control,
            0x34: self._request_download,
            0x36: self._transfer_data,
            0x37: self._request_transfer_exit,
            0x3E: self._tester_present,
        }.get(sid)
        if handler is None:
            return self._negative(sid, 0x11)
        try:
            responses = handler(request)
        except (IndexError, ValueError):
            # A truncated or malformed request (e.g. from a fuzzer): a real ECU rejects it, it does not crash
            return self._negative(sid, 0x13)
        suppress = len(request) >= 2 and sid in SUBFUNCTION_SERVICES and request[1] & SUPPRESS_POSITIVE_RESPONSE
        positive = responses and responses[-1][0] == sid + 0x40
        return [] if suppress and positive else responses

    def _session_control(self, request: bytes) -> List[bytes]:
        if len(request) != 2:
            return self._negative(0x10, 0x13)
        session = request[1] & 0x7F
        if session not in (0x01, 0x02, 0x03):
            return self._negative(0x10, 0x12)
        if session != self.session:
            self._end_transfers()
        self.session = session
        if session == 0x01:
            self.unlocked_level = None
            self._reset_extended_state()
        return [bytes([0x50, session, 0x00, 0x32, 0x01, 0xF4])]

    def _ecu_reset(self, request: bytes) -> List[bytes]:
        self.session, self.unlocked_level = 0x01, None
        self._reset_extended_state()
        self._end_transfers()
        if not self.lockout_survives_reset:
            self._locked_until, self.failed_attempts = None, 0
        return [bytes([0x51, request[1] & 0x7F])]

    def _tester_present(self, request: bytes) -> List[bytes]:
        self.tester_present_count += 1
        return [bytes([0x7E, request[1] & 0x7F])]

    def _authentication(self, request: bytes) -> List[bytes]:
        if self.authentication is None:
            return self._negative(0x29, 0x11)
        return [self.authentication.handle(request)]

    def _needs_authentication(self, did: int) -> bool:
        return did in self.authentication_dids and not (self.authentication and self.authentication.authenticated)

    def _read_did(self, request: bytes) -> List[bytes]:
        if len(request) != 3:
            return self._negative(0x22, 0x13)
        did = int.from_bytes(request[1:3], 'big')
        if self._needs_authentication(did):
            return self._negative(0x22, 0x34)
        if self._needs_secured(did):
            return self._negative(0x22, 0x38)
        if did == 0xF186:
            return [bytes([0x62]) + request[1:3] + bytes([self.session])]
        dynamic = self._dynamic_data(did)
        if dynamic is not None:
            return [bytes([0x62]) + request[1:3] + dynamic]
        if did not in self.dids:
            return self._negative(0x22, 0x31)
        return [bytes([0x62]) + request[1:3] + self.dids[did]]

    def _write_did(self, request: bytes) -> List[bytes]:
        if len(request) < 4:
            return self._negative(0x2E, 0x13)
        if self._needs_authentication(int.from_bytes(request[1:3], 'big')):
            return self._negative(0x2E, 0x34)
        if self._needs_secured(int.from_bytes(request[1:3], 'big')):
            return self._negative(0x2E, 0x38)
        if self.unlocked_level is None:
            return self._negative(0x2E, 0x33)
        did = int.from_bytes(request[1:3], 'big')
        self.dids[did] = bytes(request[3:])
        self.did_changed(did)
        return [bytes([0x6E]) + request[1:3]]

    def _security_access(self, request: bytes) -> List[bytes]:
        if len(request) < 2:
            return self._negative(0x27, 0x13)
        level = request[1]
        if self.session == 0x01:
            return self._negative(0x27, 0x7F)
        if self._locked_until is not None:
            if self.clock() < self._locked_until:
                return self._negative(0x27, 0x37)  # requiredTimeDelayNotExpired
            self._locked_until, self.failed_attempts = None, 0
        if level % 2:
            self._pending_seed_level = level
            if self.unlocked_level == level:
                return [bytes([0x67, level]) + bytes(len(self.seed))]
            self._current_seed = self.seed_generator() if self.seed_generator is not None else self.seed
            return [bytes([0x67, level]) + self._current_seed]
        if self._pending_seed_level != level - 1:
            return self._negative(0x27, 0x24)
        self._pending_seed_level = None
        if bytes(request[2:]) != self.key_function(level - 1, self._current_seed):
            self.failed_attempts += 1
            if self.max_attempts and self.failed_attempts >= self.max_attempts:
                self._locked_until = self.clock() + self.lockout_delay
                return self._negative(0x27, 0x36)  # exceedNumberOfAttempts
            return self._negative(0x27, 0x35)
        self.failed_attempts = 0
        self.unlocked_level = level - 1
        return [bytes([0x67, level])]

    def _clear_dtcs(self, request: bytes) -> List[bytes]:
        self.dtcs.clear()
        return [bytes([0x54])]

    def _routine_control(self, request: bytes) -> List[bytes]:
        if len(request) < 4:
            return self._negative(0x31, 0x13)
        routine = int.from_bytes(request[2:4], 'big')
        if routine == 0xFF00 and request[1] == 0x01 and len(request) > 5:  # eraseMemory
            address, size = self._memory_range(request[4:])
            if address is None:
                return self._negative(0x31, 0x13)
            self.erased.append((address, size))
        response = bytes([0x71]) + request[1:4] + bytes([0x00])
        if routine in self.slow_routines:
            return [bytes([NEGATIVE_RESPONSE, 0x31, RESPONSE_PENDING]), response]
        return [response]

    @staticmethod
    def _memory_range(data: bytes) -> Tuple[Optional[int], int]:
        """Address and size after an addressAndLengthFormatIdentifier."""
        address_bytes, size_bytes = data[0] & 0x0F, data[0] >> 4
        if not address_bytes or not size_bytes or len(data) != 1 + address_bytes + size_bytes:
            return None, 0
        address = int.from_bytes(data[1 : 1 + address_bytes], 'big')
        return address, int.from_bytes(data[1 + address_bytes :], 'big')

    def _request_download(self, request: bytes) -> List[bytes]:
        if len(request) < 5:
            return self._negative(0x34, 0x13)
        if self.session != 0x02:
            return self._negative(0x34, 0x7F)  # Service not supported in the active session
        if self.download_requires_security and self.unlocked_level is None:
            return self._negative(0x34, 0x33)
        if self._download is not None:
            return self._negative(0x34, 0x22)
        address, size = self._memory_range(request[2:])
        if address is None:
            return self._negative(0x34, 0x13)
        if request[1] != 0x00:
            return self._negative(0x34, 0x31)  # No compression or encryption
        self._download = {'address': address, 'size': size, 'data': bytearray(), 'counter': 1}
        return [bytes([0x74, 0x20]) + self.max_block_length.to_bytes(2, 'big')]

    def _transfer_data(self, request: bytes) -> List[bytes]:
        upload = self._upload_block(request)
        if upload is not None:
            return upload
        download = self._download
        if download is None:
            return self._negative(0x36, 0x24)
        if len(request) < 2 or len(request) > self.max_block_length:
            return self._negative(0x36, 0x13)
        if request[1] != download['counter']:
            if request[1] == (download['counter'] - 1) & 0xFF:
                return [bytes([0x76, request[1]])]  # Repeated block: acknowledged, not written again
            return self._negative(0x36, 0x73)
        if len(download['data']) + len(request) - 2 > download['size']:
            return self._negative(0x36, 0x71)
        download['data'] += request[2:]
        download['counter'] = (download['counter'] + 1) & 0xFF
        return [bytes([0x76, request[1]])]

    def _request_transfer_exit(self, request: bytes) -> List[bytes]:
        finished = self._finish_file_transfer()
        if finished is not None:
            return finished
        download = self._download
        if download is None or len(download['data']) != download['size']:
            return self._negative(0x37, 0x24)
        self.memory[download['address']] = bytes(download['data'])
        self._download = None
        return [bytes([0x77])]


class UdsEcuSimulator:
    """A UdsServer answering over ISO-TP on a session: normal addressing, or extended/mixed addressing with
    `request_address` (the address byte requests start with, e.g. the ECU's address) and `response_address`.

    It also takes functional requests on `functional_id` (single frames; None: none), sends the server's
    event-triggered (ResponseOnEvent) responses, and sends scheduled periodic data (ReadDataByPeriodicIdentifier):
    as UUDT frames (PDID + data) on `periodic_id`, or — `periodic_id` None — as 0x6A messages on the response id."""

    def __init__(
        self,
        session: BusSession,
        request_id: int = 0x7E0,
        response_id: int = 0x7E8,
        server=None,
        functional_id: Optional[int] = 0x7DF,
        periodic_id: Optional[int] = None,
        extended: bool = False,
        request_address: Optional[int] = None,
        response_address: Optional[int] = None,
    ):
        self.server = server or UdsServer()
        self.session = session
        self.response_id, self.periodic_id, self.extended = response_id, periodic_id, extended
        self._client = IsoTpClient(
            session, response_id, request_id, extended, tx_address=response_address, rx_address=request_address
        )
        functional = functional_id is not None and functional_id != request_id
        self._functional = IsoTpClient(session, response_id, functional_id, extended) if functional else None
        # Servers without functional handling (e.g. the OBD server) get functional requests like physical ones
        self._takes_functional = 'functional' in inspect.signature(self.server.handle).parameters
        self._tasks: List[asyncio.Task] = []

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._run(self._client, False), name='UDS ECU simulator')]
        if self._functional is not None:
            self._tasks.append(loop.create_task(self._run(self._functional, True), name='UDS ECU functional'))
        self._tasks.append(loop.create_task(self._periodic(), name='UDS ECU periodic'))

    def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._client.close()
        if self._functional is not None:
            self._functional.close()

    async def _run(self, receiver: IsoTpClient, functional: bool) -> None:
        while True:
            try:
                request = await receiver.receive(3600)
            except IsoTpError:
                continue
            if self._takes_functional:
                responses = self.server.handle(request, functional)
            else:
                responses = self.server.handle(request)
            for index, response in enumerate(responses):
                if index:
                    await asyncio.sleep(0.05)  # After a 'response pending'
                await self._client.send(response)
            await self._send_events()

    async def _send_events(self) -> None:
        while getattr(self.server, 'outbox', None):
            await self._client.send(self.server.outbox.pop(0))

    async def _periodic(self) -> None:
        last: Dict[int, float] = {}
        while True:
            await asyncio.sleep(0.01)
            await self._send_events()
            now = time.monotonic()
            for pdid, mode in list(getattr(self.server, 'periodic', {}).items()):
                if now - last.get(pdid, 0.0) < PERIODIC_RATES[mode]:
                    continue
                last[pdid] = now
                data = self.server.periodic_data(pdid) or b''
                try:
                    if self.periodic_id is not None:
                        frame = (bytes([pdid]) + data)[:8]
                        self.session.send(
                            can.Message(arbitration_id=self.periodic_id, is_extended_id=self.extended, data=frame)
                        )
                    else:
                        await self._client.send(bytes([0x6A, pdid]) + data)
                except (IsoTpError, SessionError):
                    pass


class GmlanServer:
    """GMLAN (GMW3110) server logic. handle() returns the responses to send to a request."""

    def __init__(
        self,
        dids: Optional[Dict[int, bytes]] = None,
        dtcs: Optional[List[Tuple[int, int, int]]] = None,
        seed: bytes = b'\x12\x34',
        key_function: Callable[[int, bytes], bytes] = xor_key,
    ):
        # GMLAN data identifiers are one byte: 0x90 is the VIN, 0xB0 a part number, …
        self.dids = dict(dids or {0x90: b'W0L0000000000000', 0xB0: b'12345678'})
        # Each DTC is (two-byte code, failure-type byte, status byte)
        self.dtcs = list(dtcs if dtcs is not None else [(0x0123, 0x04, 0x60), (0xC100, 0x08, 0x20)])
        self.seed = seed
        self.key_function = key_function
        self.normal_communication = True
        self.programmed_state = 0x00
        self.unlocked_level: Optional[int] = None
        self._pending_seed_level: Optional[int] = None
        self.tester_present_count = 0
        self.requests: List[bytes] = []

    @staticmethod
    def _negative(sid: int, code: int) -> List[bytes]:
        return [bytes([NEGATIVE_RESPONSE, sid, code])]

    def handle(self, request: bytes) -> List[bytes]:
        self.requests.append(request)
        if not request:
            return []
        sid = request[0]
        handler = {
            0x04: self._clear_dtcs,
            0x10: self._initiate,
            0x1A: self._read_did,
            0x20: self._return_to_normal,
            0x27: self._security_access,
            0x28: self._disable_normal,
            0x3B: self._write_did,
            0x3E: self._tester_present,
            0xA2: self._report_programmed_state,
            0xA9: self._read_dtcs,
            0xAE: self._device_control,
        }.get(sid)
        if handler is None:
            return self._negative(sid, 0x11)
        try:
            return handler(request)
        except (IndexError, ValueError):
            return self._negative(sid, 0x31)  # requestOutOfRange: a truncated/malformed request, not a crash

    def _initiate(self, request: bytes) -> List[bytes]:
        if len(request) < 2 or request[1] not in gmlan.DIAGNOSTIC_OPERATIONS:
            return self._negative(0x10, 0x12)
        return [bytes([0x50, request[1]])]

    def _return_to_normal(self, request: bytes) -> List[bytes]:
        self.normal_communication, self.unlocked_level = True, None
        return [bytes([0x60])]

    def _disable_normal(self, request: bytes) -> List[bytes]:
        self.normal_communication = False
        return [bytes([0x68])]

    def _tester_present(self, request: bytes) -> List[bytes]:
        self.tester_present_count += 1
        return [bytes([0x7E])]

    def _read_did(self, request: bytes) -> List[bytes]:
        did = request[1]
        if did not in self.dids:
            return self._negative(0x1A, 0x31)
        return [bytes([0x5A, did]) + self.dids[did]]

    def _write_did(self, request: bytes) -> List[bytes]:
        did = request[1]
        self.dids[did] = bytes(request[2:])
        return [bytes([0x7B, did])]

    def _security_access(self, request: bytes) -> List[bytes]:
        level = request[1]
        if level % 2 == 1:  # Request a seed
            if self.unlocked_level == level + 1:
                return [bytes([0x67, level]) + b'\x00' * len(self.seed)]  # Already unlocked: zero seed
            self._pending_seed_level = level
            return [bytes([0x67, level]) + self.seed]
        if self._pending_seed_level != level - 1:  # Send a key
            return self._negative(0x27, 0x37)  # requiredTimeDelayNotExpired / wrong sequence
        if bytes(request[2:]) == self.key_function(level - 1, self.seed):
            self.unlocked_level = level
            self._pending_seed_level = None
            return [bytes([0x67, level])]
        return self._negative(0x27, 0x35)  # invalidKey

    def _report_programmed_state(self, request: bytes) -> List[bytes]:
        return [bytes([0xE2, self.programmed_state])]

    def _read_dtcs(self, request: bytes) -> List[bytes]:
        if len(request) < 3 or request[1] != 0x80:
            return self._negative(0xA9, 0x12)
        records = b''.join(bytes([code >> 8, code & 0xFF, ftb, status]) for code, ftb, status in self.dtcs)
        return [bytes([0xE9, 0x80]) + records]

    def _clear_dtcs(self, request: bytes) -> List[bytes]:
        self.dtcs = []
        return [bytes([0x44])]

    def _device_control(self, request: bytes) -> List[bytes]:
        return [bytes([0xEE, request[1]])]


class GmlanEcuSimulator:
    """A GmlanServer answering over ISO-TP (USDT) on a session, for GM/Opel single-wire buses."""

    def __init__(
        self,
        session: BusSession,
        request_id: int = gmlan.DEFAULT_REQUEST_ID,
        response_id: int = gmlan.DEFAULT_RESPONSE_ID,
        server=None,
    ):
        self.server = server or GmlanServer()
        self._client = IsoTpClient(session, response_id, request_id)
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._run(), name='GMLAN ECU simulator')

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        self._client.close()

    async def _run(self) -> None:
        while True:
            try:
                request = await self._client.receive(3600)
            except IsoTpError:
                continue
            for response in self.server.handle(request):
                await self._client.send(response)


class LinSlaveSimulator:
    """LIN slaves: answer headers with the configured responses (bytes, or a callable returning bytes).

    With a UdsServer, diagnostic master requests addressed to `nad` are answered over the LIN transport
    layer: the response frames are returned for the following slave response headers.
    """

    def __init__(
        self,
        session: BusSession,
        responses: Optional[Dict[int, bytes | Callable[[], bytes]]] = None,
        nad: int = 0x01,
        server: Optional[UdsServer] = None,
    ):
        self.session = session
        self.responses = dict(responses or {})
        self.nad = nad
        self.server = server
        self.headers_seen = 0
        self._reassembler = LinTpReassembler()
        self._pending_frames: List[bytes] = []
        session.add_message_listener(self._on_message)

    def close(self) -> None:
        self.session.remove_message_listener(self._on_message)

    def _respond(self, frame_id: int, data: bytes) -> None:
        try:
            self.session.send(can.Message(arbitration_id=frame_id, is_extended_id=False, data=data))
        except SessionError:
            pass

    def _queue_response(self, payload: bytes) -> None:
        if len(payload) <= 6:
            frames = [bytes([self.nad, len(payload)]) + payload]
        else:
            frames = [bytes([self.nad, 0x10 | (len(payload) >> 8), len(payload) & 0xFF]) + payload[:5]]
            sequence = 1
            for offset in range(5, len(payload), 6):
                frames.append(bytes([self.nad, 0x20 | sequence]) + payload[offset : offset + 6])
                sequence = (sequence + 1) & 0x0F
        self._pending_frames.extend(frame.ljust(8, b'\xff') for frame in frames)

    def _on_message(self, msg: can.Message) -> None:
        if not msg.is_rx or msg.is_extended_id:
            return
        frame_id = msg.arbitration_id
        if msg.is_remote_frame:
            self.headers_seen += 1
            if frame_id == SLAVE_RESPONSE_ID:
                if self._pending_frames:
                    self._respond(SLAVE_RESPONSE_ID, self._pending_frames.pop(0))
                return
            response = self.responses.get(frame_id)
            if response is not None:
                self._respond(frame_id, response() if callable(response) else response)
            return
        if frame_id == MASTER_REQUEST_ID and self.server is not None and msg.data and msg.data[0] == self.nad:
            _, payload = self._reassembler.feed(MASTER_REQUEST_ID, bytes(msg.data))
            if payload is not None:
                responses = self.server.handle(payload)
                self._pending_frames.clear()
                for response in responses:
                    self._queue_response(response)
