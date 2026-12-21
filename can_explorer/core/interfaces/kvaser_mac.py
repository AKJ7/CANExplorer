"""Kvaser USB CAN and CAN FD on macOS through the MacCAN CAN API V3 driver.

The optional libUVCANKVL.dylib (MacCAN 0.3.4) is loaded only when opening or detecting a bus.
The ctypes layouts and constants follow CANAPI_Types.h and can_api.h in MacCAN-KvaserCAN
(UV Software, BSD-2-Clause, https://github.com/mac-can/KvaserCAN-Library).
Tested with a Leaf v3 (USB detection, initialization and listen-only bus start/stop in CAN and CAN FD).
"""

import ctypes as C
import math
import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

import can

INTERFACE = 'kvaser_mac'
CHANNELS = range(8)  # MacCAN 0.3.4 exposes channel indices 0–7.
MODE_MONITOR, MODE_ERROR_FRAMES, MODE_FD, MODE_BRS = 0x01, 0x02, 0x80, 0x40
FLAG_EXTENDED, FLAG_REMOTE, FLAG_FD, FLAG_BRS, FLAG_ESI, FLAG_ERROR = 1, 2, 4, 8, 16, 128
PROPERTY_CAN_CLOCK = 23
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


def load_driver() -> Any:
    """Load the optional MacCAN driver from an explicit path or its standard installation directories."""
    global _DRIVER
    if sys.platform != 'darwin':
        raise can.CanInterfaceNotImplementedError('Kvaser Mac requires macOS')
    with _DRIVER_LOCK:
        if _DRIVER is None:
            configured = os.environ.get('CANEXPLORER_KVASER_MAC_LIBRARY')
            candidates = (
                [Path(configured).expanduser().resolve()]
                if configured
                else [
                    Path('/usr/local/lib/libUVCANKVL.dylib'),
                    Path('/opt/homebrew/lib/libUVCANKVL.dylib'),
                ]
            )
            path = next((candidate for candidate in candidates if candidate.is_file()), candidates[0])
            try:
                lib = C.CDLL(str(path))
                signatures = {
                    'can_test': [C.c_int32, C.c_uint8, C.c_void_p, C.POINTER(C.c_int)],
                    'can_init': [C.c_int32, C.c_uint8, C.c_void_p],
                    'can_start': [C.c_int, C.POINTER(Bitrate)],
                    'can_read': [C.c_int, C.POINTER(Frame), C.c_uint16],
                    'can_write': [C.c_int, C.POINTER(Frame), C.c_uint16],
                    'can_exit': [C.c_int],
                    'can_property': [C.c_int, C.c_uint16, C.c_void_p, C.c_uint32],
                }
                for name, args in signatures.items():
                    fn = getattr(lib, name)
                    fn.argtypes = args
                    fn.restype = C.c_int
            except (OSError, AttributeError) as exc:
                raise can.CanInterfaceNotImplementedError(
                    f'Cannot load MacCAN driver {path}: {exc}. Install libUVCANKVL.dylib or set '
                    'CANEXPLORER_KVASER_MAC_LIBRARY to its absolute path.'
                ) from exc
            _DRIVER = lib
        return _DRIVER


def check(rc: int, operation: str, exception: type[can.CanError] = can.CanOperationError) -> int:
    if rc < 0:
        raise exception(f'MacCAN {operation}: {ERROR_NAMES.get(rc, "driver error")} ({rc})', error_code=rc)
    return rc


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
            timing = can.BitTiming.from_sample_point(clock.value, bitrate, 80.0)
            result.btr = Timing(clock.value, Nominal(timing.brp, timing.tseg1, timing.tseg2, timing.sjw, 0), Data())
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
    if frame.dlc > (15 if fd else 8):
        raise can.CanOperationError(f'MacCAN returned invalid DLC {frame.dlc}')
    length = LENGTHS[frame.dlc]
    return can.Message(
        timestamp=timestamp,
        arbitration_id=frame.id,
        is_extended_id=bool(flags & FLAG_EXTENDED),
        is_remote_frame=remote,
        is_fd=fd,
        bitrate_switch=bool(flags & FLAG_BRS),
        error_state_indicator=bool(flags & FLAG_ESI),
        is_error_frame=bool(flags & FLAG_ERROR),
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
        self._lock = threading.RLock()
        self._echo = deque()
        self._timestamp_offset = None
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
                check(rc, f'probe channel {channel}')
                if status.value == 0:
                    configs.append({'interface': INTERFACE, 'channel': channel})
        return configs

    def send(self, msg: can.Message, timeout: Optional[float] = None) -> None:
        if self._listen_only:
            raise can.CanOperationError('Listen-only mode cannot transmit')
        if msg.is_fd and self._can_protocol != can.CanProtocol.CAN_FD:
            raise can.CanOperationError('CAN FD frame requires a CAN FD connection')
        frame = encode(msg)
        wait = 0 if timeout is None else min(65534, max(0, math.ceil(timeout * 1000)))
        with self._lock:
            if self._closed:
                raise can.CanOperationError('Kvaser channel is closed')
            rc = self._lib.can_write(self._handle, C.byref(frame), wait)
            check(rc, 'send', can.CanTimeoutError if rc in (-20, -50) else can.CanOperationError)
            if self._receive_own:
                echo = decode(frame, time.time(), self.channel)
                echo.is_rx = False
                self._echo.append(echo)

    def _recv_internal(self, timeout: Optional[float]) -> tuple[Optional[can.Message], bool]:
        deadline = None if timeout is None else time.monotonic() + max(0, timeout)
        while True:
            wait = 10 if deadline is None else min(10, max(0, math.ceil((deadline - time.monotonic()) * 1000)))
            frame = Frame()
            with self._lock:
                if self._closed:
                    return None, False
                if self._echo:
                    return self._echo.popleft(), False
                rc = self._lib.can_read(self._handle, C.byref(frame), wait)
                if rc == 0:
                    stamp = frame.timestamp.sec + frame.timestamp.nsec / 1e9
                    if self._timestamp_offset is None:
                        self._timestamp_offset = time.time() - stamp
                    return decode(frame, stamp + self._timestamp_offset, self.channel), False
                if rc not in (-30, -50):
                    check(rc, 'receive')
            if deadline is not None and time.monotonic() >= deadline:
                return None, False
            # Yield between native calls so a sender or shutdown can acquire the lock.
            time.sleep(0)

    def shutdown(self) -> None:
        super().shutdown()
        with self._lock, _DRIVER_LOCK:
            self._closed = True
            self._echo.clear()
            if self._handle is not None:
                handle, self._handle = self._handle, None
                check(self._lib.can_exit(handle), 'close channel')
