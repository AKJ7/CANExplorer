"""The widely sold "USB-CAN Analyzer" modules (a CH340 USB serial chip in front of a CAN controller, sold by Seeed
Studio and countless others) as python-can interface 'usbcan_analyzer' (class UsbCanAnalyzerBus). EXPERIMENTAL:
tested against a simulated module, not yet on hardware.

The module is a serial port (2 000 000 baud) with a small binary protocol. Every byte below is the same in the two
open-source implementations it was checked against: kobolt/usb-can (canusb.c, MIT) and python-can's seeedstudio
backend (LGPL), which drive the same modules.

- Settings, 20 bytes: AA 55 12, bit rate code, frame type (01 standard, 02 extended), filter ID (4 bytes), mask
  (4 bytes), mode (00 normal, 01 loopback, 02 silent, 03 loopback and silent), 01, four 00, then a checksum: the low
  byte of the sum of bytes 2 to 18. Filter and mask stay 0, as in both sources.
- Bit rate codes: 1 Mbit/s 01, 800k 02, 500k 03, 400k 04, 250k 05, 200k 06, 125k 07, 100k 08, 50k 09, 20k 0A,
  10k 0B, 5k 0C.
- Data frame: AA, an information byte (bits 7-6 set, bit 5 extended identifier, bit 4 remote frame, bits 3-0 the
  DLC), the identifier little endian (2 bytes standard, 4 bytes extended), the data, 55.
- Frames starting AA 55 are 20-byte command frames with the same checksum; the module's answers (e.g. its status)
  are checked and otherwise ignored, as their fields are not documented.

python-can's seeedstudio backend speaks the same protocol. This one reads the stream in blocks, resynchronises on the
next AA after garbage or a frame that cannot be valid (a DLC above 8, an identifier out of range, a missing 55 at the
end, a wrong checksum), lists the modules in Detect, and hands frames over in arrays (recv_batch).

Not done, because neither source shows how: sending remote frames (the module's expected layout for them is not
known), the identifier filter, the error counters of the status frame. Remote frames are received as python-can's
backend reads them (with DLC data bytes), which is not confirmed. Timestamps are taken on arrival at the computer.

The frame type setting (standard or extended) is sent as configured; what the module does with it besides the
(unused) filter is not documented, so it is an option (frame_type='extended') and standard by default, as in both
sources.
"""

import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional, Tuple

import can
import numpy as np

from can_explorer.core.bus.batch_reader import make_batch
from can_explorer.core.bus.frame_batch import FrameBatch

SERIAL_BAUDRATE = 2_000_000
BITRATES = {
    1_000_000: 0x01,
    800_000: 0x02,
    500_000: 0x03,
    400_000: 0x04,
    250_000: 0x05,
    200_000: 0x06,
    125_000: 0x07,
    100_000: 0x08,
    50_000: 0x09,
    20_000: 0x0A,
    10_000: 0x0B,
    5_000: 0x0C,
}
MODES = {'normal': 0x00, 'loopback': 0x01, 'silent': 0x02, 'loopback_silent': 0x03}
FRAME_TYPES = {'standard': 0x01, 'extended': 0x02}
START, END, COMMAND = 0xAA, 0x55, 0x55
COMMAND_LENGTH = 20
# The CH340 USB serial chip (also used by many unrelated devices)
CH340_IDS = {(0x1A86, 0x7523)}
READ_SIZE = 4096

Frame = Tuple[int, bool, bool, int, bytes]  # identifier, extended, remote, DLC, data


def checksum(body: bytes) -> int:
    return sum(body) & 0xFF


def settings_frame(bitrate: int, mode: str = 'normal', frame_type: str = 'standard') -> bytes:
    """The 20-byte settings command."""
    try:
        code = BITRATES[bitrate]
    except KeyError:
        raise ValueError(f'Bit rate {bitrate} not supported; use one of {", ".join(map(str, BITRATES))}') from None
    if mode not in MODES:
        raise ValueError(f'Mode {mode!r} not supported; use one of {", ".join(MODES)}')
    if frame_type not in FRAME_TYPES:
        raise ValueError(f'Frame type {frame_type!r} not supported; use standard or extended')
    body = bytes([0x12, code, FRAME_TYPES[frame_type]]) + bytes(8) + bytes([MODES[mode], 0x01]) + bytes(4)
    return bytes([START, COMMAND]) + body + bytes([checksum(body)])


def encode_frame(arbitration_id: int, extended: bool, data: bytes) -> bytes:
    """A data frame as the module takes it."""
    data = bytes(data)
    if len(data) > 8:
        raise ValueError('At most 8 data bytes')
    if extended:
        if not 0 <= arbitration_id <= 0x1FFFFFFF:
            raise ValueError('Extended identifiers are 29 bits')
        identifier = arbitration_id.to_bytes(4, 'little')
    else:
        if not 0 <= arbitration_id <= 0x7FF:
            raise ValueError('Standard identifiers are 11 bits')
        identifier = arbitration_id.to_bytes(2, 'little')
    info = 0xC0 | (0x20 if extended else 0) | len(data)
    return bytes([START, info]) + identifier + data + bytes([END])


class StreamParser:
    """Splits the module's byte stream into frames, resynchronising on the next AA after anything invalid."""

    def __init__(self):
        self._buffer = bytearray()
        self.skipped = 0  # Bytes dropped while resynchronising
        self.commands: List[bytes] = []  # Valid command frames (answers of the module), the last few
        self.bad_checksums = 0

    def feed(self, data: bytes) -> List[Frame]:
        buffer = self._buffer
        buffer.extend(data)
        frames: List[Frame] = []
        at = 0
        size = len(buffer)
        while True:
            start = buffer.find(START, at)
            if start < 0:
                self.skipped += size - at
                at = size
                break
            self.skipped += start - at
            at = start
            if size - at < 2:
                break
            info = buffer[at + 1]
            if info == COMMAND:
                if size - at < COMMAND_LENGTH:
                    break
                frame = bytes(buffer[at : at + COMMAND_LENGTH])
                if checksum(frame[2:19]) == frame[19]:
                    self.commands.append(frame)
                    del self.commands[:-8]
                    at += COMMAND_LENGTH
                else:
                    self.bad_checksums += 1
                    self.skipped += 1
                    at += 1
                continue
            dlc = info & 0x0F
            if info & 0xC0 != 0xC0 or dlc > 8:
                self.skipped += 1
                at += 1
                continue
            extended, remote = bool(info & 0x20), bool(info & 0x10)
            id_length = 4 if extended else 2
            length = 2 + id_length + dlc + 1
            if size - at < length:
                break
            identifier = int.from_bytes(buffer[at + 2 : at + 2 + id_length], 'little')
            if buffer[at + length - 1] != END or identifier > (0x1FFFFFFF if extended else 0x7FF):
                self.skipped += 1
                at += 1
                continue
            data_start = at + 2 + id_length
            frames.append((identifier, extended, remote, dlc, bytes(buffer[data_start : data_start + dlc])))
            at += length
        del buffer[:at]
        return frames


class UsbCanAnalyzerBus(can.BusABC):
    """A USB-CAN Analyzer module on a serial port (see the module notes)."""

    def __init__(
        self,
        channel: str,
        bitrate: int = 500_000,
        receive_own_messages: bool = False,
        listen_only: bool = False,
        fd: bool = False,
        mode: Optional[str] = None,
        frame_type: str = 'standard',
        serial_baudrate: int = SERIAL_BAUDRATE,
        **kwargs: Any,
    ):
        import serial  # pyserial, installed with python-can[serial]

        if fd:
            raise can.CanInterfaceNotImplementedError('USB-CAN Analyzer modules are classic CAN only; turn off CAN FD')
        mode = mode or ('silent' if listen_only else 'normal')
        try:
            setup = settings_frame(int(bitrate), mode, frame_type)
        except ValueError as e:
            raise can.CanInitializationError(str(e)) from e
        self.listen_only = mode in ('silent', 'loopback_silent')
        self.receive_own_messages = receive_own_messages
        self.parser = StreamParser()
        self._pending: List[Frame] = []
        self._echoes: deque = deque()  # Own frames to hand back (receive_own_messages), appended by send
        self._lock = threading.Lock()  # Serial reads and the pending frames
        try:
            self._serial = serial.serial_for_url(
                channel, baudrate=serial_baudrate, timeout=0.01, stopbits=serial.STOPBITS_TWO
            )
        except (serial.SerialException, ValueError, OSError) as e:
            raise can.CanInitializationError(f'Could not open {channel}: {e}') from e
        try:
            self._serial.write(setup)
        except Exception as e:
            self._serial.close()
            raise can.CanInitializationError(f'Could not configure the module on {channel}: {e}') from e
        self.channel_info = f'USB-CAN Analyzer on {channel} at {bitrate} bit/s'
        self._can_protocol = can.CanProtocol.CAN_20
        super().__init__(channel=channel, **kwargs)

    # Receiving

    def _read(self, timeout: Optional[float]) -> List[Frame]:
        """Frames parsed from what arrives within `timeout` (None: until there is one)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            while True:
                while self._echoes:
                    self._pending.append(self._echoes.popleft())
                if self._pending:
                    frames, self._pending = self._pending, []
                    return frames
                waiting = self._serial.in_waiting
                chunk = self._serial.read(min(max(waiting, 1), READ_SIZE))
                if chunk:
                    self._pending = self.parser.feed(chunk)
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    return []

    def _recv_internal(self, timeout: Optional[float]):
        with self._lock:
            if self._pending:
                frame = self._pending.pop(0)
                return self._message(frame), False
        frames = self._read(timeout)
        if not frames:
            return None, False
        with self._lock:
            self._pending = frames[1:] + self._pending
        return self._message(frames[0]), False

    def _message(self, frame) -> can.Message:
        identifier, extended, remote, dlc, data = frame[:5]
        return can.Message(
            timestamp=time.time(),
            is_rx=len(frame) < 6,  # Echoes of own frames carry a sixth element
            arbitration_id=identifier,
            is_extended_id=extended,
            is_remote_frame=remote,
            dlc=dlc,
            data=b'' if remote else data,
            channel=self.channel_info,
        )

    def recv_batch(self, timeout: float) -> Optional[FrameBatch]:
        """The frames that arrived meanwhile as one FrameBatch, waiting up to `timeout` for the first."""
        frames = self._read(timeout)
        if not frames:
            return None
        count = len(frames)
        data = np.zeros((count, 8), np.uint8)
        for row, frame in enumerate(frames):
            if not frame[2]:
                data[row, : frame[3]] = np.frombuffer(frame[4], np.uint8)
        remote = np.fromiter((frame[2] for frame in frames), bool, count)
        dlc = np.fromiter((frame[3] for frame in frames), np.uint8, count)
        return make_batch(
            np.full(count, time.time()),
            np.fromiter((frame[0] for frame in frames), np.uint32, count),
            data,
            np.where(remote, 0, dlc).astype(np.uint8),
            self.channel_info,
            extended=np.fromiter((frame[1] for frame in frames), bool, count),
            rx=np.fromiter((len(frame) < 6 for frame in frames), bool, count),
            remote=remote,
            dlc=dlc,
        )

    # Sending

    def send(self, msg: can.Message, timeout: Optional[float] = None) -> None:
        if self.listen_only:
            raise can.CanOperationError('The module is in silent mode')
        if msg.is_remote_frame or msg.is_fd or msg.is_error_frame:
            raise can.CanOperationError('USB-CAN Analyzer modules send classic data frames only here')
        try:
            frame = encode_frame(msg.arbitration_id, msg.is_extended_id, bytes(msg.data[: msg.dlc]))
        except ValueError as e:
            raise can.CanOperationError(str(e)) from e
        try:
            self._serial.write(frame)
        except Exception as e:
            raise can.CanOperationError(f'Sending failed: {e}') from e
        if self.receive_own_messages:  # The module does not echo sent frames
            self._echoes.append((msg.arbitration_id, msg.is_extended_id, False, msg.dlc, bytes(msg.data), 'tx'))

    def shutdown(self) -> None:
        super().shutdown()
        try:
            self._serial.close()
        except Exception:  # noqa: BLE001 - unplugged
            pass

    @staticmethod
    def _detect_available_configs() -> List[Dict[str, Any]]:
        """Serial ports of a CH340 chip (USB 1A86:7523). The same chip is in many other devices (Arduino clones,
        programmers): a port listed here is not necessarily a USB-CAN Analyzer."""
        try:
            from serial.tools import list_ports
        except ImportError:
            return []
        return [
            {'interface': 'usbcan_analyzer', 'channel': port.device}
            for port in sorted(list_ports.comports(), key=lambda port: port.device)
            if (port.vid, port.pid) in CH340_IDS
        ]
