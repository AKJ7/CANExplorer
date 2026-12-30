"""Kvaser USB CAN and CAN FD on macOS through the MacCAN CAN API V3 driver.

The optional libUVCANKVL.dylib (MacCAN 0.3.4) is loaded only when opening or detecting a bus. The macOS application
bundle ships one built with tools/maccan-leaf-v3.patch (packaging/maccan.py), in the folder BUNDLED_LIBRARY names.
The ctypes layouts and constants follow CANAPI_Types.h and can_api.h in MacCAN-KvaserCAN
(UV Software, BSD-2-Clause, https://github.com/mac-can/KvaserCAN-Library).
Tested with a Leaf v3 (USB detection, initialization and listen-only bus start/stop in CAN and CAN FD).
"""

import ctypes as C
import logging
import math
import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

import can

logger = logging.getLogger(__name__)

INTERFACE = 'kvaser_mac'
CHANNELS = range(8)  # MacCAN 0.3.4 exposes channel indices 0–7.
MODE_MONITOR, MODE_ERROR_FRAMES, MODE_FD, MODE_BRS = 0x01, 0x02, 0x80, 0x40
FLAG_EXTENDED, FLAG_REMOTE, FLAG_FD, FLAG_BRS, FLAG_ESI, FLAG_ERROR = 1, 2, 4, 8, 16, 128
PROPERTY_CAN_CLOCK, PROPERTY_RX_OVERFLOWS = 23, 29
# can_test results (CANBRD_*): present and free, present but opened by someone (this application included)
BOARD_PRESENT, BOARD_OCCUPIED = 0, 1
# CAN API V3 return codes the backend handles itself
RX_EMPTY, TIMEOUT, TX_BUSY, QUEUE_OVERRUN, MESSAGE_LOST = -30, -50, -20, -40, -10
# The driver itself cannot be used: detection stops instead of skipping the channel
DRIVER_FAILURES = (-95, -97, -99)
# can_read waits at most this long per call (ms), so shutdown never waits long for the receive lock
READ_SLICE_MS = 10
# can_write never waits for space in the transmit queue (it returns TX_BUSY at once, and a timeout only waits for the
# acknowledge on the bus), so a full queue is retried at this interval until the caller's timeout
SEND_RETRY_S = 0.001
# can_read reports neither frames dropped by a full receive queue nor an unplugged adapter (it only looks at the
# driver's queue), so the receive loop asks the driver for both at this interval
HEALTH_CHECK_S = 0.5
# The library the macOS bundle ships, next to this module (PyInstaller and Nuitka keep the package layout)
BUNDLED_LIBRARY = Path(__file__).resolve().parent / 'maccan' / 'libUVCANKVL.dylib'
LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
CLASSIC = dict(
    zip((1000000, 800000, 500000, 250000, 125000, 100000, 50000, 20000, 10000), range(0, -9, -1), strict=True)
)
ERROR_NAMES = {
    -9: 'offline',
    -20: 'transmitter busy',
    -30: 'receive queue empty',
    -40: 'queue overrun',
    -50: 'timeout',
    -90: 'USB resource unavailable',
    -91: 'invalid bitrate',
    -92: 'invalid handle',
    -93: 'invalid parameter or unsupported mode',
    -95: 'driver not initialized',
    -96: 'channel already in use',
    -98: 'unsupported operation',
    -99: 'driver failure',
}
_DRIVER_LOCK = threading.RLock()
_DRIVER = None


class Nominal(C.Structure):
    _fields_ = [
        ('brp', C.c_uint16),
        ('tseg1', C.c_uint16),
        ('tseg2', C.c_uint16),
        ('sjw', C.c_uint16),
        ('sam', C.c_uint8),
    ]


class Data(C.Structure):
    _fields_ = Nominal._fields_[:4]


class Timing(C.Structure):
    _fields_ = [('frequency', C.c_int32), ('nominal', Nominal), ('data', Data)]


class Bitrate(C.Union):
    _fields_ = [('index', C.c_int32), ('btr', Timing)]


class Timestamp(C.Structure):
    _fields_ = [('sec', C.c_long), ('nsec', C.c_long)]


class Frame(C.Structure):
    _fields_ = [
        ('id', C.c_uint32),
        ('flags', C.c_uint8),
        ('dlc', C.c_uint8),
        ('data', C.c_uint8 * 64),
        ('timestamp', Timestamp),
    ]


SIGNATURES = {
    'can_test': [C.c_int32, C.c_uint8, C.c_void_p, C.POINTER(C.c_int)],
    'can_init': [C.c_int32, C.c_uint8, C.c_void_p],
    'can_start': [C.c_int, C.POINTER(Bitrate)],
    'can_read': [C.c_int, C.POINTER(Frame), C.c_uint16],
    'can_write': [C.c_int, C.POINTER(Frame), C.c_uint16],
    'can_exit': [C.c_int],
    'can_property': [C.c_int, C.c_uint16, C.c_void_p, C.c_uint32],
}


def open_library(path: Path) -> Any:
    """Load a MacCAN library and declare the functions the backend calls (OSError or AttributeError when it fails)."""
    lib = C.CDLL(str(path))
    for name, args in SIGNATURES.items():
        fn = getattr(lib, name)
        fn.argtypes = args
        fn.restype = C.c_int
    return lib


def load_driver() -> Any:
    """Load the optional MacCAN driver: an explicit path, the bundled library or a standard installation."""
    global _DRIVER
    if sys.platform != 'darwin':
        raise can.CanInterfaceNotImplementedError('Kvaser Mac requires macOS')
    with _DRIVER_LOCK:
        if _DRIVER is None:
            configured = os.environ.get('CANEXPLORER_KVASER_MAC_LIBRARY')
            # The bundled library (built with the Leaf v3 patch) comes before an installed MacCAN
            candidates = (
                [Path(configured).expanduser().resolve()]
                if configured
                else [
                    BUNDLED_LIBRARY,
                    Path('/usr/local/lib/libUVCANKVL.dylib'),
                    Path('/opt/homebrew/lib/libUVCANKVL.dylib'),
                ]
            )
            path = next((candidate for candidate in candidates if candidate.is_file()), None)
            hint = 'Install libUVCANKVL.dylib or set CANEXPLORER_KVASER_MAC_LIBRARY to its absolute path.'
            if path is None:
                looked = ', '.join(str(candidate) for candidate in candidates)
                raise can.CanInterfaceNotImplementedError(f'MacCAN driver not found (looked for {looked}). {hint}')
            try:
                _DRIVER = open_library(path)
            except (OSError, AttributeError) as exc:
                raise can.CanInterfaceNotImplementedError(f'Cannot load MacCAN driver {path}: {exc}. {hint}') from exc
        return _DRIVER


def check(rc: int, operation: str, exception: type[can.CanError] = can.CanOperationError) -> int:
    if rc < 0:
        raise exception(f'MacCAN {operation}: {ERROR_NAMES.get(rc, "driver error")} ({rc})', error_code=rc)
    return rc


def classic_timing(clock: int, bitrate: int, sample_point: float = 80.0) -> Nominal:
    """The classic CAN timing closest to a bitrate, then to a sample point (ValueError when there is none).

    can.BitTiming limits the prescaler to 32, too little for low bitrates at 80 MHz. MacCAN accepts up to 1024; the
    segments keep the classic controller limits, which every supported adapter takes.
    """
    solutions = []
    for quanta in range(8, 26):
        brp = round(clock / (bitrate * quanta))
        if not 1 <= brp <= 1024:
            continue
        error = abs(clock / (brp * quanta) - bitrate)
        if error > bitrate / 256:
            continue
        tseg1 = min(round(sample_point / 100 * quanta) - 1, 16)
        tseg2 = quanta - tseg1 - 1
        if tseg2 <= 8:
            deviation = abs((1 + tseg1) / quanta * 100 - sample_point)
            solutions.append((error, deviation, brp, tseg1, tseg2))
    if not solutions:
        raise ValueError('no suitable bit timing found')
    _, _, brp, tseg1, tseg2 = min(solutions)
    return Nominal(brp, tseg1, tseg2, min(tseg2, 4), 0)


def make_bitrate(lib: Any, handle: int, bitrate: int, fd: bool, data_bitrate: int) -> Bitrate:
    result = Bitrate()
    if not fd and bitrate in CLASSIC:
        result.index = CLASSIC[bitrate]
        return result
    clock = C.c_int32()
    check(
        lib.can_property(handle, PROPERTY_CAN_CLOCK, C.byref(clock), C.sizeof(clock)),
        'CAN clock',
        can.CanInitializationError,
    )
    try:
        if fd:
            timing = can.BitTimingFd.from_sample_point(clock.value, bitrate, 80.0, data_bitrate, 75.0)
            result.btr = Timing(
                clock.value,
                Nominal(timing.nom_brp, timing.nom_tseg1, timing.nom_tseg2, timing.nom_sjw, 0),
                Data(timing.data_brp, timing.data_tseg1, timing.data_tseg2, timing.data_sjw),
            )
        else:
            result.btr = Timing(clock.value, classic_timing(clock.value, bitrate), Data())
    except ValueError as exc:
        raise can.CanInitializationError(
            f'Cannot calculate exact bit timing for {bitrate} / {data_bitrate}: {exc}'
        ) from exc
    return result


def encode(msg: can.Message) -> Frame:
    """Convert python-can byte lengths and flags to the CAN API V3 wire DLC and flags."""
    # python-can stores DLC in bytes, while CAN API V3 stores the four-bit wire DLC.
    if msg.is_error_frame:
        raise can.CanOperationError('MacCAN cannot transmit error frames')
    if not 0 <= msg.arbitration_id <= (0x1FFFFFFF if msg.is_extended_id else 0x7FF):
        raise can.CanOperationError('Invalid CAN identifier')
    if msg.is_remote_frame and (msg.is_fd or msg.data):
        raise can.CanOperationError('Invalid remote frame')
    if not msg.is_fd and (msg.bitrate_switch or msg.error_state_indicator):
        raise can.CanOperationError('FD flags require CAN FD')
    if msg.dlc not in (LENGTHS if msg.is_fd else LENGTHS[:9]):
        raise can.CanOperationError('Unsupported CAN payload length')
    if not msg.is_remote_frame and len(msg.data) != msg.dlc:
        raise can.CanOperationError('CAN DLC must equal payload length')
    frame = Frame()
    frame.id = msg.arbitration_id
    frame.flags = (
        (FLAG_EXTENDED if msg.is_extended_id else 0)
        | (FLAG_REMOTE if msg.is_remote_frame else 0)
        | (FLAG_FD if msg.is_fd else 0)
        | (FLAG_BRS if msg.bitrate_switch else 0)
        | (FLAG_ESI if msg.error_state_indicator else 0)
    )
    frame.dlc = LENGTHS.index(msg.dlc)
    frame.data[: len(msg.data)] = msg.data
    return frame


def decode(frame: Frame, timestamp: float, channel: int) -> can.Message:
    """Convert a native CAN API V3 frame to a python-can message."""
    flags = frame.flags
    fd = bool(flags & FLAG_FD)
    remote = bool(flags & FLAG_REMOTE)
    error = bool(flags & FLAG_ERROR)
    if frame.dlc > 15:
        raise can.CanOperationError(f'MacCAN returned invalid DLC {frame.dlc}')
    # Classic CAN allows the DLC codes 9 to 15 too: they mean 8 bytes, and Hydra adapters pass them through
    length = LENGTHS[frame.dlc if fd else min(frame.dlc, 8)]
    return can.Message(
        timestamp=timestamp,
        # The identifier of an error frame has no documented meaning, but would be read as SocketCAN error classes
        arbitration_id=0 if error else frame.id,
        is_extended_id=bool(flags & FLAG_EXTENDED),
        is_remote_frame=remote,
        is_fd=fd,
        bitrate_switch=bool(flags & FLAG_BRS),
        error_state_indicator=bool(flags & FLAG_ESI),
        is_error_frame=error,
        dlc=length,
        data=bytes(frame.data[:length]) if not remote else b'',
        channel=channel,
    )


class KvaserMacBus(can.BusABC):
    """Kvaser USB CAN on macOS via the MacCAN user-space driver."""

    def __init__(
        self,
        channel: int | str = 0,
        bitrate: int = 500000,
        fd: bool = False,
        data_bitrate: Optional[int] = None,
        receive_own_messages: bool = False,
        listen_only: bool = False,
        can_filters: Optional[can.typechecking.CanFilters] = None,
        library: Any = None,
        **kwargs: Any,
    ):
        self._handle = None
        # Separate locks: a blocking read must not hold up a send. Every native call under them is bounded
        # (READ_SLICE_MS, non-blocking writes), and shutdown takes both before closing the channel
        self._rx_lock = threading.Lock()
        self._tx_lock = threading.Lock()
        self._echo = deque()
        self._timestamp_offset = None
        self._lost_frames = 0
        self._next_health_check = 0.0
        self._closed = False
        self._can_protocol = can.CanProtocol.CAN_FD if fd else can.CanProtocol.CAN_20
        self._listen_only = bool(listen_only)
        self._receive_own = bool(receive_own_messages)
        try:
            self.channel = int(channel)
            bitrate = int(bitrate)
            data_bitrate = int(2000000 if data_bitrate is None else data_bitrate)
        except (ValueError, TypeError) as exc:
            raise can.CanInitializationError('Channel and bitrates must be integers') from exc
        if self.channel not in CHANNELS or not 0 < bitrate <= 1000000 or (fd and not 0 < data_bitrate <= 8000000):
            raise can.CanInitializationError('Invalid channel or bitrate')
        self.channel_info = f'Kvaser Mac channel {self.channel}'
        self._lib = library if library is not None else load_driver()
        mode = MODE_ERROR_FRAMES | (MODE_FD | MODE_BRS if fd else 0) | (MODE_MONITOR if self._listen_only else 0)
        with _DRIVER_LOCK:
            self._handle = check(
                self._lib.can_init(self.channel, mode, None), 'open channel', can.CanInitializationError
            )
            try:
                timing = make_bitrate(self._lib, self._handle, bitrate, fd, data_bitrate)
                check(self._lib.can_start(self._handle, C.byref(timing)), 'start bus', can.CanInitializationError)
                super().__init__(channel=channel, can_filters=can_filters, **kwargs)
            except BaseException:
                self._lib.can_exit(self._handle)
                self._handle = None
                raise

    @staticmethod
    def _detect_available_configs() -> list[dict[str, Any]]:
        lib = load_driver()
        configs = []
        with _DRIVER_LOCK:
            for channel in CHANNELS:
                status = C.c_int(-2)
                rc = lib.can_test(channel, 0, None, C.byref(status))
                if rc in DRIVER_FAILURES:
                    check(rc, f'probe channel {channel}')
                if rc < 0:  # One channel that cannot be probed does not hide the others
                    logger.debug(f'MacCAN probe of channel {channel}: {ERROR_NAMES.get(rc, "driver error")} ({rc})')
                    continue
                if status.value == BOARD_PRESENT:
                    configs.append({'interface': INTERFACE, 'channel': channel})
                elif status.value == BOARD_OCCUPIED:  # Opened already, possibly by this application
                    configs.append({'interface': INTERFACE, 'channel': channel, 'description': 'in use'})
        return configs

    def send(self, msg: can.Message, timeout: Optional[float] = None) -> None:
        if self._listen_only:
            raise can.CanOperationError('Listen-only mode cannot transmit')
        if msg.is_fd and self._can_protocol != can.CanProtocol.CAN_FD:
            raise can.CanOperationError('CAN FD frame requires a CAN FD connection')
        frame = encode(msg)
        # python-can: None waits until the frame is queued (or the bus closes), 0 does not wait
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        retry = False
        while True:
            with self._tx_lock:
                if self._closed:
                    raise can.CanOperationError('Kvaser channel is closed')
                # The sleep or the lock can end late: never queue a retry after the deadline
                if retry and deadline is not None and time.monotonic() > deadline:
                    check(TX_BUSY, 'send', can.CanTimeoutError)
                rc = self._lib.can_write(self._handle, C.byref(frame), 0)
                if rc == 0:
                    if self._receive_own:
                        echo = decode(frame, time.time(), self.channel)
                        echo.is_rx = False
                        self._echo.append(echo)
                    return
            if rc != TX_BUSY:
                check(rc, 'send')
            # Never sleep past the deadline: the last attempt is made when it is reached
            remaining = SEND_RETRY_S if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                check(rc, 'send', can.CanTimeoutError)
            time.sleep(min(SEND_RETRY_S, remaining))
            retry = True

    def _recv_internal(self, timeout: Optional[float]) -> tuple[Optional[can.Message], bool]:
        deadline = None if timeout is None else time.monotonic() + max(0, timeout)
        while True:
            if deadline is None:
                wait = READ_SLICE_MS
            else:
                wait = min(READ_SLICE_MS, max(0, math.ceil((deadline - time.monotonic()) * 1000)))
            frame = Frame()
            with self._rx_lock:
                if self._closed:
                    # BusABC.recv(None) retries empty reads forever.
                    if timeout is None:
                        raise can.CanOperationError('Kvaser channel is closed')
                    return None, False
                if self._echo:
                    return self._echo.popleft(), False
                rc = self._lib.can_read(self._handle, C.byref(frame), wait)
                if time.monotonic() >= self._next_health_check:
                    self._check_health(rc)
                    self._next_health_check = time.monotonic() + HEALTH_CHECK_S
                if rc == 0:
                    message = self._received(frame)
                    if message is not None:
                        return message, False
            if rc in (QUEUE_OVERRUN, MESSAGE_LOST):
                # Frames were lost, but the channel still works: keep receiving
                logger.warning(f'MacCAN channel {self.channel}: {ERROR_NAMES.get(rc, "message lost")} ({rc})')
            elif rc not in (0, RX_EMPTY, TIMEOUT):
                check(rc, 'receive')
            if deadline is not None and time.monotonic() >= deadline:
                return None, False

    def _check_health(self, rc: int) -> None:
        """Log frames the driver dropped, and raise CanOperationError once an unplugged adapter's queue is empty."""
        count = C.c_uint64()
        if self._lib.can_property(self._handle, PROPERTY_RX_OVERFLOWS, C.byref(count), C.sizeof(count)) == 0:
            if count.value > self._lost_frames:
                lost = count.value - self._lost_frames
                logger.warning(f'MacCAN channel {self.channel}: receive queue overflow, {lost} frame(s) lost')
            self._lost_frames = count.value
        if rc != RX_EMPTY:
            return
        # The driver reports a channel this bus holds open as occupied. Anything else: the adapter was removed, or
        # removed and plugged in again, which does not revive the open channel
        status = C.c_int(BOARD_OCCUPIED)
        if self._lib.can_test(self.channel, 0, None, C.byref(status)) == 0 and status.value != BOARD_OCCUPIED:
            raise can.CanOperationError(f'Kvaser adapter on channel {self.channel} was disconnected')

    def _received(self, frame: Frame) -> Optional[can.Message]:
        """The python-can message of a received frame, or None (logged) for a frame that cannot be decoded."""
        stamp = frame.timestamp.sec + frame.timestamp.nsec / 1e9
        if self._timestamp_offset is None:
            self._timestamp_offset = time.time() - stamp
        try:
            return decode(frame, stamp + self._timestamp_offset, self.channel)
        except can.CanOperationError as exc:
            logger.warning(f'MacCAN channel {self.channel}: dropped a frame: {exc}')
            return None

    def shutdown(self) -> None:
        super().shutdown()
        self._closed = True  # Pending send retries and receive loops stop at their next turn
        with self._rx_lock, self._tx_lock, _DRIVER_LOCK:
            self._echo.clear()
            if self._handle is not None:
                handle, self._handle = self._handle, None
                rc = self._lib.can_exit(handle)
                if rc < 0:  # Typically an unplugged adapter: the channel is gone either way
                    logger.warning(f'MacCAN close channel {self.channel}: {ERROR_NAMES.get(rc, "driver error")} ({rc})')
