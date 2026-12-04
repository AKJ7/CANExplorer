"""TOSUN (同星) CAN, CAN FD and LIN interfaces (TC1011, TC1013, TC1016, TC1034, TC1026, … and the TSMaster-compatible
devices) through TOSUN's libTSCAN, as python-can buses: interface 'tosun' (class TosunBus, CAN and CAN FD) and
'tosun_lin' (class TosunLinBus, LIN in the sllin convention of core/interfaces/lin_adapter.py).

EXPERIMENTAL: written from TOSUN's own Python binding of libTSCAN, the PyPI package `tscan.lib` 1.5.9 (Apache-2.0,
import name libTSCANAPI: TSCommon.py for the function signatures, TSStructure.py for the frame structures,
TSEnumdefine.py for the constants) and TOSUN's libTSCANDemos (the C++ LIN demo), and tested against a simulated
library, not yet on a device. Only what those sources show is used:

- initialize_lib_tscan(enable FIFO, enable error frames, use hardware time) once per process;
  tscan_connect(serial or "", &handle), where 0 and 5 both mean connected (TOSUN's own wrapper accepts both);
  tscan_disconnect_by_handle; tscan_get_can_channel_count(handle, &count, &is_fd);
  tscan_scan_devices(&count) and tscan_get_device_info(index, &manufacturer, &product, &serial).
- CAN: tscan_config_can_by_baudrate(handle, channel, kbit/s, termination);
  CAN FD: tscan_config_canfd_by_baudrate(handle, channel, kbit/s, data kbit/s, controller type, controller mode,
  termination), controller type 0 classic CAN, 1 ISO CAN FD, 2 non-ISO CAN FD; mode 0 normal, 1 "ACK off".
- Frames: TLIBCAN / TLIBCANFD (packed). FProperties bit 0 TX, bit 1 remote, bit 2 extended, bit 7 error frame;
  FFDProperties bit 0 EDL (FD frame), bit 1 BRS, bit 2 ESI; FDLC is the DLC code (0-15); FTimeUs microseconds.
  tscan_transmit_can_async / tscan_transmit_canfd_async send; tsfifo_receive_canfd_msgs(handle, buffer, &count,
  channel, include TX) receives CAN and CAN FD frames of one channel (count: buffer size in, frames read out).
- LIN: tslin_set_node_functiontype (0 master, 1 slave, 2 monitor), tslin_config_baudrate(handle, channel, kbit/s,
  protocol), tslin_transmit_lin_async, tsfifo_receive_lin_msgs. A master publishes a frame with FProperties TX and
  its data; it sends a header only (for a slave to answer) as a frame with TX clear and FDLC the expected length,
  as TOSUN's LIN demo does.

What the sources do not document, and this backend therefore does not do:

- **Listen only**: libTSCAN has no listen-only mode. `listen_only` selects the controller mode the SDK calls "ACK
  off" (the device sends no acknowledgements) and refuses to send. Whether the controller then also stays silent on
  errors is not documented.
- **LIN slave responses**: no published TOSUN source shows how a slave sets its response, so a `@slave` channel
  only listens (TOSUN's monitor node); sending on it is refused.
- **LIN errors**: TLIBLIN.FErrStatus is non-zero on an error, with no published list of its values; such a frame
  is reported as an error frame with the code, not interpreted.

The library is found, in this order: `library_path` (a bus argument, e.g. in a python-can configuration), the variable CANEXPLORER_TOSUN (the path of
libTSCAN.dll or libTSCANApiOnLinux.so), the libraries inside an installed `tscan.lib` package (pip install
tscan.lib), then the system's library path. Windows (libTSCAN.dll) and Linux x86-64 (libTSCANApiOnLinux.so with
libTSH.so, and libTSDevBase.so when present, next to it; the system needs libusb-1.0 and libudev, and the USB
permissions of TOSUN's udev rule).

The channel is [SERIAL:]CHANNEL: "0" is the first CAN channel of the first device, "A1B2C3D4E5F6:1" the second
channel of the device with that serial number. Several buses may share one device (one per channel).
"""

import ctypes
import importlib.util
import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

import can
import numpy as np

from can_explorer.core.bus.batch_reader import make_batch
from can_explorer.core.bus.frame_batch import FrameBatch
from can_explorer.core.interfaces.lin_adapter import DeviceClock, LinAdapterBus, LinEvent
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

LIBRARY_VARIABLE = 'CANEXPLORER_TOSUN'
PACKAGE = 'libTSCANAPI'  # The import name of TOSUN's PyPI package tscan.lib
WINDOWS_LIBRARY = 'libTSCAN.dll'
LINUX_LIBRARY = 'libTSCANApiOnLinux.so'
LINUX_DEPENDENCIES = ('libTSH.so', 'libTSDevBase.so')  # Loaded first, globally, as TOSUN's loader does

# TSEnumdefine.py / TSCommon.py
OK = 0
CONNECTED_CODES = (0, 5)  # tscan_connect: 0 or 5 is "connect success" (TSCommon.py examples)
CONTROLLER_CAN, CONTROLLER_ISO_CANFD, CONTROLLER_NON_ISO_CANFD = 0, 1, 2
MODE_NORMAL, MODE_ACK_OFF = 0, 1
READ_RX_ONLY, READ_TX_RX = 0, 1
LIN_MASTER, LIN_SLAVE, LIN_MONITOR = 0, 1, 2
LIN_PROTOCOL_13, LIN_PROTOCOL_20, LIN_PROTOCOL_21 = 0, 1, 2

# FProperties / FFDProperties bits (TSStructure.py)
PROP_TX, PROP_REMOTE, PROP_EXTENDED, PROP_ERROR = 0x01, 0x02, 0x04, 0x80
FD_EDL, FD_BRS, FD_ESI = 0x01, 0x02, 0x04
DLC_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
LENGTH_TABLE = np.array(DLC_LENGTHS, dtype=np.int64)

READ_BATCH = 512
POLL_SLEEP = 0.002


class TLIBCAN(ctypes.Structure):  # noqa: N801 - the names of TOSUN's headers
    _pack_ = 1
    _fields_ = [
        ('FIdxChn', ctypes.c_uint8),
        ('FProperties', ctypes.c_uint8),
        ('FDLC', ctypes.c_uint8),
        ('FReserved', ctypes.c_uint8),
        ('FIdentifier', ctypes.c_int32),
        ('FTimeUs', ctypes.c_int64),
        ('FData', ctypes.c_uint8 * 8),
    ]


class TLIBCANFD(ctypes.Structure):  # noqa: N801
    _pack_ = 1
    _fields_ = [
        ('FIdxChn', ctypes.c_uint8),
        ('FProperties', ctypes.c_uint8),
        ('FDLC', ctypes.c_uint8),
        ('FFDProperties', ctypes.c_uint8),
        ('FIdentifier', ctypes.c_int32),
        ('FTimeUs', ctypes.c_uint64),
        ('FData', ctypes.c_uint8 * 64),
    ]


class TLIBLIN(ctypes.Structure):  # noqa: N801
    _pack_ = 1
    _fields_ = [
        ('FIdxChn', ctypes.c_uint8),
        ('FErrStatus', ctypes.c_uint8),
        ('FProperties', ctypes.c_uint8),
        ('FDLC', ctypes.c_uint8),
        ('FIdentifier', ctypes.c_uint8),
        ('FChecksum', ctypes.c_uint8),
        ('FStatus', ctypes.c_uint8),
        ('FTimeUs', ctypes.c_int64),
        ('FData', ctypes.c_uint8 * 8),
    ]


def dlc_code(length: int) -> int:
    """The DLC code (0-15) of a data length; lengths between the CAN FD steps round up."""
    for code, size in enumerate(DLC_LENGTHS):
        if size >= length:
            return code
    raise can.CanOperationError(f'CAN FD frames have up to 64 bytes, got {length}')


def parse_channel(channel: Any) -> Tuple[str, int]:
    """(serial number or '' for the first device, channel index) of "[SERIAL:]CHANNEL"."""
    text = str(channel if channel is not None else '').strip()
    serial, separator, index = text.rpartition(':')
    if not separator:
        if text.isdigit() and len(text) <= 2:
            serial, index = '', text
        else:
            serial, index = text, '0'
    try:
        number = int(index or '0')
    except ValueError:
        raise can.CanInitializationError(f'A TOSUN channel is [SERIAL:]CHANNEL, not {text!r}') from None
    if number < 0:
        raise can.CanInitializationError(f'TOSUN channel numbers start at 0, got {number}')
    return serial.strip(), number


def _package_folder() -> Optional[Path]:
    """The folder of an installed tscan.lib package, found without importing it (its import loads the library)."""
    try:
        spec = importlib.util.find_spec(PACKAGE)
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    return Path(next(iter(spec.submodule_search_locations)))


def library_candidates(path: str = '') -> List[str]:
    """Where the library is looked for, in order (see the module docstring)."""
    name = WINDOWS_LIBRARY if sys.platform == 'win32' else LINUX_LIBRARY
    candidates = [candidate for candidate in (path, os.environ.get(LIBRARY_VARIABLE, '')) if candidate]
    folder = _package_folder()
    if folder is not None:
        if sys.platform == 'win32':
            architecture = 'x64' if ctypes.sizeof(ctypes.c_void_p) == 8 else 'x86'
            candidates.append(str(folder / 'windows' / architecture / name))
        else:
            candidates.append(str(folder / 'linux' / name))
    candidates.append(name)
    return candidates


def load_library(path: str = ''):
    """libTSCAN with its function signatures declared."""
    if sys.platform not in ('win32',) and not sys.platform.startswith('linux'):
        raise can.CanInterfaceNotImplementedError("TOSUN's libTSCAN is for Windows and Linux only")
    errors = []
    for candidate in library_candidates(path):
        try:
            return declare(_open_library(candidate))
        except OSError as e:
            errors.append(f'{candidate}: {e}')
    raise can.CanInitializationError(
        "Cannot load TOSUN's libTSCAN: install it (pip install tscan.lib, or TOSUN's libTSCAN API) or set "
        f'{LIBRARY_VARIABLE} to libTSCAN.dll / libTSCANApiOnLinux.so. Tried: ' + '; '.join(errors)
    )


def _open_library(path: str):
    if sys.platform == 'win32':
        folder = os.path.dirname(path)
        if folder and hasattr(os, 'add_dll_directory'):
            os.add_dll_directory(folder)  # Its libTSH.dll and libusb next to it
        return ctypes.WinDLL(path)  # TOSUN's loader uses windll (__stdcall)
    mode = getattr(ctypes, 'RTLD_GLOBAL', 0)
    folder = os.path.dirname(path)
    if folder:
        for dependency in LINUX_DEPENDENCIES:
            dependency_path = os.path.join(folder, dependency)
            if os.path.isfile(dependency_path):
                ctypes.CDLL(dependency_path, mode=mode)
    return ctypes.CDLL(path, mode=mode)


def declare(library):
    """Declare the signatures of TSCommon.py on the functions this backend uses."""
    size_t, s32, u8, double = ctypes.c_size_t, ctypes.c_int32, ctypes.c_uint8, ctypes.c_double
    charpp = ctypes.POINTER(ctypes.c_char_p)
    signatures = {
        'initialize_lib_tscan': (None, [ctypes.c_bool, ctypes.c_bool, ctypes.c_bool]),
        'tscan_get_error_description': (s32, [s32, charpp]),
        'tscan_connect': (s32, [ctypes.c_char_p, ctypes.POINTER(size_t)]),
        'tscan_disconnect_by_handle': (s32, [size_t]),
        'tscan_scan_devices': (s32, [ctypes.POINTER(s32)]),
        'tscan_get_device_info': (s32, [size_t, charpp, charpp, charpp]),
        'tscan_get_can_channel_count': (s32, [size_t, ctypes.POINTER(s32), ctypes.POINTER(ctypes.c_bool)]),
        'tscan_get_lin_channel_count': (s32, [size_t, ctypes.POINTER(s32)]),
        'tscan_config_can_by_baudrate': (s32, [size_t, s32, double, ctypes.c_bool]),
        'tscan_config_canfd_by_baudrate': (s32, [size_t, s32, double, double, s32, s32, ctypes.c_bool]),
        'tscan_transmit_can_async': (s32, [size_t, ctypes.POINTER(TLIBCAN)]),
        'tscan_transmit_canfd_async': (s32, [size_t, ctypes.POINTER(TLIBCANFD)]),
        'tsfifo_receive_canfd_msgs': (s32, [size_t, ctypes.POINTER(TLIBCANFD), ctypes.POINTER(s32), s32, s32]),
        'tslin_config_baudrate': (s32, [size_t, s32, double, s32]),
        'tslin_set_node_functiontype': (s32, [size_t, s32, u8]),
        'tslin_transmit_lin_async': (s32, [size_t, ctypes.POINTER(TLIBLIN)]),
        'tsfifo_receive_lin_msgs': (s32, [size_t, ctypes.POINTER(TLIBLIN), ctypes.POINTER(s32), s32, s32]),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(library, name, None)
        if function is None and name == 'tslin_set_node_functiontype':
            # TOSUN's C++ demo header spells it without the "c"
            function = getattr(library, 'tslin_set_node_funtiontype', None)
            if function is not None:
                library.tslin_set_node_functiontype = function
        if function is None:
            continue  # An older library without LIN: the LIN bus reports it when opened
        function.restype, function.argtypes = result, arguments
    return library


def error_text(library, code: int) -> str:
    """The library's description of an error code, or the number."""
    text = ctypes.c_char_p()
    try:
        if library.tscan_get_error_description(code, ctypes.byref(text)) == OK and text.value:
            return f'{text.value.decode("utf-8", "replace")} ({code})'
    except Exception:  # noqa: BLE001 - only for the message
        pass
    return f'error {code}'


class _Device:
    """One connected TOSUN device, shared by the buses on its channels."""

    def __init__(self, library, handle: int, serial: str):
        self.library, self.handle, self.serial = library, handle, serial
        self.users = 0
        self.lock = threading.Lock()


class _Devices:
    """The process's connected devices by serial number ('' is "the first device"), with reference counts, so that
    two channels of one device share its handle and the last bus to close disconnects it."""

    def __init__(self):
        self._lock = threading.Lock()
        self._devices: Dict[Tuple[int, str], _Device] = {}
        self._initialised: set = set()

    def acquire(self, library, serial: str) -> _Device:
        key = (id(library), serial)
        with self._lock:
            if id(library) not in self._initialised:
                library.initialize_lib_tscan(True, True, True)  # FIFO, error frames, hardware time
                self._initialised.add(id(library))
            device = self._devices.get(key)
            if device is None:
                handle = ctypes.c_size_t(0)
                code = library.tscan_connect(serial.encode('ascii'), ctypes.byref(handle))
                if code not in CONNECTED_CODES or not handle.value:
                    what = f'the TOSUN device {serial}' if serial else 'a TOSUN device'
                    hint = " (on Linux: install TOSUN's udev rule for USB access)" if code == 2 else ''
                    raise can.CanInitializationError(
                        f'Cannot connect to {what}: {error_text(library, code)}{hint}. Is it plugged in?'
                    )
                device = self._devices[key] = _Device(library, handle.value, serial)
            device.users += 1
            return device

    def release(self, device: _Device) -> None:
        with self._lock:
            device.users -= 1
            if device.users > 0:
                return
            self._devices.pop((id(device.library), device.serial), None)
        try:
            device.library.tscan_disconnect_by_handle(device.handle)
        except Exception as e:  # noqa: BLE001 - closing must not raise
            logger.warning(f'Disconnecting the TOSUN device {device.serial} failed: {e}')


DEVICES = _Devices()


class TosunBus(can.BusABC):
    """One CAN or CAN FD channel of a TOSUN device. `library` replaces libTSCAN (tests); `library_path` is the
    library to load."""

    def __init__(
        self,
        channel: Any = None,
        bitrate: Optional[int] = None,
        data_bitrate: Optional[int] = None,
        fd: bool = False,
        fd_non_iso: bool = False,
        receive_own_messages: bool = False,
        listen_only: bool = False,
        termination: bool = True,
        library: Any = None,
        library_path: str = '',
        **kwargs: Any,
    ):
        self.serial, self.channel_index = parse_channel(channel)
        self.bitrate = int(bitrate or 500000)
        self.data_bitrate = int(data_bitrate or 2000000)
        self.fd = fd
        self.listen_only = listen_only
        self._receive_own = receive_own_messages
        self._lib = library if library is not None else load_library(library_path)
        self._device: Optional[_Device] = None
        self._received: Deque[can.Message] = deque()
        self._offset: Optional[float] = None
        self._device = DEVICES.acquire(self._lib, self.serial)
        try:
            self._configure(termination, fd_non_iso)
        except BaseException:
            DEVICES.release(self._device)
            self._device = None
            raise
        name = self.serial or 'first device'
        self.channel_info = f'TOSUN {name}, CAN channel {self.channel_index}'
        super().__init__(channel=channel, **kwargs)

    def _check(self, code: int, call: str, error=can.CanInitializationError) -> None:
        if code != OK:
            raise error(f'TOSUN {call} failed: {error_text(self._lib, code)}')

    def _configure(self, termination: bool, fd_non_iso: bool) -> None:
        handle = self._device.handle
        count, is_fd = ctypes.c_int32(0), ctypes.c_bool(False)
        if self._lib.tscan_get_can_channel_count(handle, ctypes.byref(count), ctypes.byref(is_fd)) == OK:
            if count.value and self.channel_index >= count.value:
                raise can.CanInitializationError(
                    f'The TOSUN device has {count.value} CAN channel(s) (0-{count.value - 1}), not {self.channel_index}'
                )
            if self.fd and not is_fd.value:
                raise can.CanInterfaceNotImplementedError('This TOSUN device has no CAN FD; turn off CAN FD')
        kbit, data_kbit = self.bitrate / 1000, self.data_bitrate / 1000
        if self.fd or self.listen_only:
            controller = CONTROLLER_CAN
            if self.fd:
                controller = CONTROLLER_NON_ISO_CANFD if fd_non_iso else CONTROLLER_ISO_CANFD
            mode = MODE_ACK_OFF if self.listen_only else MODE_NORMAL
            code = self._lib.tscan_config_canfd_by_baudrate(
                handle, self.channel_index, kbit, data_kbit if self.fd else kbit, controller, mode, termination
            )
            self._check(code, 'tscan_config_canfd_by_baudrate')
        else:
            code = self._lib.tscan_config_can_by_baudrate(handle, self.channel_index, kbit, termination)
            self._check(code, 'tscan_config_can_by_baudrate')
        logger.info(f'TOSUN {self.serial or "device"} channel {self.channel_index} at {self.bitrate} bit/s')

    def _timestamp_base(self, microseconds: float) -> float:
        if self._offset is None:
            self._offset = time.time() - microseconds / 1e6
        return self._offset

    def _read_batch(self) -> Optional[FrameBatch]:
        device = self._device
        if device is None:
            raise can.CanOperationError('The TOSUN bus is closed')
        buffer = (TLIBCANFD * READ_BATCH)()
        count = ctypes.c_int32(READ_BATCH)
        include = READ_TX_RX if self._receive_own else READ_RX_ONLY
        with device.lock:
            code = self._lib.tsfifo_receive_canfd_msgs(
                device.handle, buffer, ctypes.byref(count), self.channel_index, include
            )
        if code != OK:
            raise can.CanOperationError(f'TOSUN tsfifo_receive_canfd_msgs failed: {error_text(self._lib, code)}')
        got = max(0, min(int(count.value), READ_BATCH))
        return self._decode(buffer, got) if got else None

    def _decode(self, buffer, got: int) -> Optional[FrameBatch]:
        """The frames of a receive buffer as columns, with numpy."""
        items = np.ctypeslib.as_array(buffer)[:got]
        properties = items['FProperties'].astype(np.uint8)
        fd_properties = items['FFDProperties'].astype(np.uint8)
        transmitted = (properties & PROP_TX) != 0
        keep = ~transmitted | self._receive_own
        if not keep.any():
            return None
        microseconds = items['FTimeUs'].astype(np.float64)
        base = self._timestamp_base(float(microseconds[np.argmax(keep)]))
        codes = np.minimum(items['FDLC'].astype(np.int64), 15)
        fd = (fd_properties & FD_EDL) != 0
        lengths = np.where(fd, LENGTH_TABLE[codes], np.minimum(codes, 8))
        batch = make_batch(
            base + microseconds / 1e6,
            items['FIdentifier'].astype(np.int64) & 0x1FFFFFFF,
            items['FData'],
            lengths,
            self.channel_index,
            extended=(properties & PROP_EXTENDED) != 0,
            remote=(properties & PROP_REMOTE) != 0,
            error=(properties & PROP_ERROR) != 0,
            rx=~transmitted,
            fd=fd,
            brs=fd & ((fd_properties & FD_BRS) != 0),
            esi=fd & ((fd_properties & FD_ESI) != 0),
            dlc=lengths,
            keep=keep,
        )
        return batch if len(batch) else None

    def recv_batch(self, timeout: float) -> Optional[FrameBatch]:
        """The frames received meanwhile as one FrameBatch, waiting up to `timeout` seconds for the first; None if
        there are none (see core/bus/batch_reader.py)."""
        deadline = time.monotonic() + timeout
        while True:
            batches = []
            if self._received:
                batches.append(FrameBatch.from_messages(list(self._received)))
                self._received.clear()
            batch = self._read_batch()
            if batch is not None:
                batches.append(batch)
            if batches:
                return FrameBatch.concatenate(batches)
            if time.monotonic() >= deadline:
                return None
            time.sleep(POLL_SLEEP)

    def _recv_internal(self, timeout: Optional[float]) -> Tuple[Optional[can.Message], bool]:
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self._received:
            batch = self._read_batch()
            if batch is not None:
                self._received.extend(batch.messages)
                break
            if deadline is not None and time.monotonic() >= deadline:
                return None, False
            time.sleep(POLL_SLEEP)
        return self._received.popleft(), False

    def send(self, msg: can.Message, timeout: Optional[float] = None) -> None:
        device = self._device
        if device is None:
            raise can.CanOperationError('The TOSUN bus is closed')
        if self.listen_only:
            raise can.CanOperationError('The TOSUN channel is listen only (ACK off)')
        if msg.is_error_frame:
            raise can.CanOperationError('libTSCAN documents no way to send error frames')
        properties = PROP_TX | (PROP_REMOTE if msg.is_remote_frame else 0)
        properties |= PROP_EXTENDED if msg.is_extended_id else 0
        data = bytes(msg.data or b'')
        if msg.is_fd:
            if not self.fd:
                raise can.CanOperationError('Open the TOSUN channel with CAN FD to send CAN FD frames')
            frame = TLIBCANFD(FIdxChn=self.channel_index, FProperties=properties, FIdentifier=msg.arbitration_id)
            frame.FDLC = dlc_code(len(data))
            frame.FFDProperties = FD_EDL | (FD_BRS if msg.bitrate_switch else 0)
            ctypes.memmove(frame.FData, data, len(data))
            transmit, call = self._lib.tscan_transmit_canfd_async, 'tscan_transmit_canfd_async'
        else:
            if len(data) > 8:
                raise can.CanOperationError(f'Classic CAN frames have up to 8 bytes, got {len(data)}')
            frame = TLIBCAN(FIdxChn=self.channel_index, FProperties=properties, FIdentifier=msg.arbitration_id)
            frame.FDLC = msg.dlc if msg.is_remote_frame else len(data)
            ctypes.memmove(frame.FData, data, len(data))
            transmit, call = self._lib.tscan_transmit_can_async, 'tscan_transmit_can_async'
        with device.lock:
            code = transmit(device.handle, ctypes.byref(frame))
        self._check(code, call, can.CanOperationError)

    def shutdown(self) -> None:
        device, self._device = self._device, None
        if device is not None:
            DEVICES.release(device)
        super().shutdown()

    @staticmethod
    def _detect_available_configs() -> List[Dict[str, Any]]:
        try:
            library = load_library()
        except Exception:  # noqa: BLE001 - no library: nothing to offer
            return []
        return detect_devices(library)


def detect_devices(library, lin: bool = False) -> List[Dict[str, Any]]:
    """The channels of the connected TOSUN devices for the connection dialog: each device is connected briefly to
    read its channel count (unless a bus already uses it)."""
    configs: List[Dict[str, Any]] = []
    count = ctypes.c_int32(0)
    try:
        if library.tscan_scan_devices(ctypes.byref(count)) != OK:
            return []
    except Exception:  # noqa: BLE001
        return []
    for index in range(max(0, count.value)):
        manufacturer, product, serial = ctypes.c_char_p(), ctypes.c_char_p(), ctypes.c_char_p()
        if library.tscan_get_device_info(
            index, ctypes.byref(manufacturer), ctypes.byref(product), ctypes.byref(serial)
        ):
            continue
        serial_text = (serial.value or b'').decode('ascii', 'replace').strip()
        product_text = (product.value or b'').decode('utf-8', 'replace').strip() or 'TOSUN device'
        channels, has_fd = 1, False
        try:
            device = DEVICES.acquire(library, serial_text)
        except can.CanError:
            device = None
        if device is not None:
            try:
                number, is_fd = ctypes.c_int32(0), ctypes.c_bool(False)
                if lin:
                    if library.tscan_get_lin_channel_count(device.handle, ctypes.byref(number)) == OK:
                        channels = number.value
                elif (
                    library.tscan_get_can_channel_count(device.handle, ctypes.byref(number), ctypes.byref(is_fd)) == OK
                ):
                    channels, has_fd = number.value, bool(is_fd.value)
            finally:
                DEVICES.release(device)
        for channel in range(channels):
            config: Dict[str, Any] = {
                'interface': 'tosun_lin' if lin else 'tosun',
                'channel': f'{serial_text}:{channel}',
                'description': f'{product_text} {serial_text}, {"LIN" if lin else "CAN"} {channel + 1}',
            }
            if not lin:
                config['fd'] = has_fd
            configs.append(config)
    return configs


class TosunLinBus(LinAdapterBus):
    """One LIN channel of a TOSUN device, as master (default) or listener (`@slave`; see the module docstring).
    `library` replaces libTSCAN (tests)."""

    interface_name = 'TOSUN LIN'

    def __init__(
        self,
        channel: Any = None,
        bitrate: Optional[int] = None,
        library: Any = None,
        library_path: str = '',
        **kwargs: Any,
    ):
        self._library = library
        self._library_path = library_path
        self._device: Optional[_Device] = None
        super().__init__(channel, bitrate=bitrate, **kwargs)

    def _open(self) -> None:
        self.serial, self.channel_index = parse_channel(self.device)
        self._lib = self._library if self._library is not None else load_library(self._library_path)
        if getattr(self._lib, 'tslin_transmit_lin_async', None) is None:
            raise can.CanInterfaceNotImplementedError('This libTSCAN has no LIN functions')
        self._clock = DeviceClock(1e-6)
        self._device = DEVICES.acquire(self._lib, self.serial)
        try:
            handle = self._device.handle
            count = ctypes.c_int32(0)
            if self._lib.tscan_get_lin_channel_count(handle, ctypes.byref(count)) == OK:
                if self.channel_index >= count.value:
                    raise can.CanInitializationError(
                        f'The TOSUN device has {count.value} LIN channel(s), not channel {self.channel_index}'
                    )
            function = LIN_MASTER if self.mode == 'master' else LIN_MONITOR
            # Node type first, then the baud rate, in the order of TOSUN's LIN demo
            self._check(self._lib.tslin_set_node_functiontype(handle, self.channel_index, function), 'set node type')
            protocol = LIN_PROTOCOL_13 if self.checksum == 'classic' else LIN_PROTOCOL_21
            code = self._lib.tslin_config_baudrate(handle, self.channel_index, self.baudrate / 1000, protocol)
            self._check(code, 'tslin_config_baudrate')
        except BaseException:
            DEVICES.release(self._device)
            self._device = None
            raise

    def _check(self, code: int, call: str, error=can.CanInitializationError) -> None:
        if code != OK:
            raise error(f'TOSUN {call} failed: {error_text(self._lib, code)}')

    def _transmit(self, frame_id: int, data: bytes, length: int, transmit: bool) -> None:
        if self._device is None:
            raise can.CanOperationError('The TOSUN LIN bus is closed')
        frame = TLIBLIN(FIdxChn=self.channel_index, FIdentifier=frame_id, FDLC=length)
        frame.FProperties = PROP_TX if transmit else 0
        ctypes.memmove(frame.FData, data, len(data))
        with self._device.lock:
            code = self._lib.tslin_transmit_lin_async(self._device.handle, ctypes.byref(frame))
        self._check(code, 'tslin_transmit_lin_async', can.CanOperationError)

    def _publish(self, frame_id: int, data: bytes, classic: bool) -> None:
        self._transmit(frame_id, data, len(data), True)

    def _request(self, frame_id: int, length: int, classic: bool) -> None:
        # A header for a slave to answer: TX clear, FDLC the expected length (TOSUN's LIN demo)
        self._transmit(frame_id, b'', length or 8, False)

    def _respond(self, frame_id: int, data: bytes, classic: bool) -> None:
        raise can.CanOperationError(
            "TOSUN's published sources do not document how a LIN slave sets its response, so a TOSUN @slave channel "
            'only listens'
        )

    def _poll(self, timeout: float) -> List[LinEvent]:
        deadline = time.monotonic() + timeout
        while True:
            events = self._read()
            if events or time.monotonic() >= deadline or self._device is None:
                return events
            time.sleep(POLL_SLEEP)

    def _read(self) -> List[LinEvent]:
        device = self._device
        if device is None:
            return []
        buffer = (TLIBLIN * 64)()
        count = ctypes.c_int32(64)
        with device.lock:
            code = self._lib.tsfifo_receive_lin_msgs(device.handle, buffer, ctypes.byref(count), self.channel_index, 1)
        self._check(code, 'tsfifo_receive_lin_msgs', can.CanOperationError)
        events = []
        for frame in buffer[: max(0, min(count.value, 64))]:
            length = min(frame.FDLC, 8)
            events.append(
                LinEvent(
                    frame_id=frame.FIdentifier & 0x3F,
                    data=bytes(frame.FData[:length]),
                    timestamp=self._clock(frame.FTimeUs),
                    transmitted=bool(frame.FProperties & PROP_TX),
                    error=f'TOSUN LIN error status {frame.FErrStatus}' if frame.FErrStatus else '',
                )
            )
        return events

    def _close(self) -> None:
        device, self._device = self._device, None
        if device is not None:
            DEVICES.release(device)

    @staticmethod
    def _detect_available_configs() -> List[Dict[str, Any]]:
        try:
            library = load_library()
        except Exception:  # noqa: BLE001
            return []
        return detect_devices(library, lin=True)
