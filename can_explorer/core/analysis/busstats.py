from dataclasses import dataclass, replace
from typing import Optional, Tuple

import can
import numpy as np

from can_explorer.core.bus.canxl import XlMessage
from can_explorer.core.bus.frame_batch import BRS, ERROR, EXTENDED, FD, REMOTE, RX, XL, FrameBatch
from can_explorer.core.lin.lin import frame_duration as lin_frame_duration

# Bits of a classic frame excluding the data field and bit stuffing (SOF up to the interframe space)
_CLASSIC_OVERHEAD = {False: 47, True: 67}
# CAN FD: bits sent at the nominal rate (arbitration phase, CRC delimiter, ACK, EOF, IFS) ...
_FD_NOMINAL = {False: 30, True: 49}
# ... and bits of the data phase besides the data: ESI, DLC, stuff count and CRC (17 or 21 bits)
_FD_DATA_OVERHEAD_SHORT = 26
_FD_DATA_OVERHEAD_LONG = 30
# CAN XL (ISO 11898-1:2024), an estimate from the frame's fields: at the nominal rate the arbitration phase (SOF,
# priority, RRS, IDE, FDF, XLF, resXL, the switch to the data phase) and ACK, EOF and IFS; in the data phase SDT,
# SEC, DLC, stuff count, preface CRC, VCID, acceptance field, frame CRC, the format check pattern and the switch back.
# The fixed stuff bits of the data phase are not counted, like stuffing elsewhere. The data phase goes at the data
# bit rate of the connection (CAN XL's own is not configured), so the load of CAN XL frames is an upper bound.
_XL_NOMINAL = 34
_XL_DATA_OVERHEAD = 115


def frame_duration(msg: can.Message, bitrate: int, data_bitrate: Optional[int] = None) -> float:
    """Time a frame occupies the bus in seconds, excluding bit stuffing (adds up to ~20% on real buses)."""
    payload_bits = 0 if msg.is_remote_frame else 8 * len(msg.data)
    if isinstance(msg, XlMessage):
        return _XL_NOMINAL / bitrate + (_XL_DATA_OVERHEAD + payload_bits) / (data_bitrate or bitrate)
    if not msg.is_fd:
        return (_CLASSIC_OVERHEAD[msg.is_extended_id] + payload_bits) / bitrate
    data_overhead = _FD_DATA_OVERHEAD_SHORT if len(msg.data) <= 16 else _FD_DATA_OVERHEAD_LONG
    data_rate = data_bitrate if (msg.bitrate_switch and data_bitrate) else bitrate
    return _FD_NOMINAL[msg.is_extended_id] / bitrate + (data_overhead + payload_bits) / data_rate


def frame_bits(batch: FrameBatch) -> Tuple[np.ndarray, np.ndarray]:
    """Per frame of a batch: (bits sent at the nominal bitrate, bits sent at the data bitrate), without bit stuffing.

    Classic frames and CAN FD frames without bit rate switch send everything at the nominal rate; with BRS the data
    phase (ESI, DLC, stuff count, CRC and the data) goes at the data rate. Error frames count as 0 bits. The split
    does not depend on the bitrates, so it can be summed per identifier and turned into bus time later
    (`bits_duration`)."""
    flags = batch.flags
    frames = (flags & ERROR) == 0
    extended = (flags & EXTENDED) != 0
    payload = np.where((flags & REMOTE) != 0, 0, 8 * batch.length.astype(np.float64))
    fd = (flags & FD) != 0
    brs = fd & ((flags & BRS) != 0)
    classic = np.where(extended, _CLASSIC_OVERHEAD[True], _CLASSIC_OVERHEAD[False]) + payload
    fd_nominal = np.where(extended, _FD_NOMINAL[True], _FD_NOMINAL[False]).astype(np.float64)
    fd_data = np.where(batch.length <= 16, _FD_DATA_OVERHEAD_SHORT, _FD_DATA_OVERHEAD_LONG) + payload
    nominal = np.where(fd, np.where(brs, fd_nominal, fd_nominal + fd_data), classic)
    data = np.where(brs, fd_data, 0.0)
    xl = (flags & XL) != 0
    if xl.any():  # Arbitration at the nominal rate, the rest at the data rate (estimate, see _XL_NOMINAL)
        nominal = np.where(xl, float(_XL_NOMINAL), nominal)
        data = np.where(xl, _XL_DATA_OVERHEAD + payload, data)
    return np.where(frames, nominal, 0.0), np.where(frames, data, 0.0)


def bits_duration(nominal_bits, data_bits, bitrate: int, data_bitrate: Optional[int] = None):
    """Bus time in seconds of bits counted by `frame_bits` (scalars or arrays). Without a data bitrate the data phase
    counts at the nominal rate."""
    return nominal_bits / bitrate + data_bits / (data_bitrate or bitrate)


def batch_duration(batch: FrameBatch, bitrate: int, data_bitrate: Optional[int] = None) -> float:
    """`frame_duration` summed over the frames of a batch (error frames excluded)."""
    nominal, data = frame_bits(batch)
    return float(bits_duration(nominal.sum(), data.sum(), bitrate, data_bitrate))


@dataclass(frozen=True, slots=True)
class BusSnapshot:
    rx_rate: float
    tx_rate: float
    load: Optional[float]
    error_frames: int
    rx_total: int
    tx_total: int
    dropped: Optional[int] = None  # Frames lost before they were read (e.g. by the kernel), where reported
    data_load: Optional[float] = None  # CAN FD: share of the time spent in data phases at the data bitrate
    fd_frames: int = 0  # CAN FD frames so far ...
    brs_frames: int = 0  # ... and those of them with bit rate switch


class BusStatistics:
    """Frame rates, estimated bus load and error frame count, sampled periodically; session totals (frames, bytes,
    peak frame rate) and the CAN FD bit rate switch share."""

    def __init__(self, bitrates: Optional[Tuple[int, Optional[int]]] = None, lin_baudrate: Optional[int] = None):
        self._bitrates = bitrates
        self._lin_baudrate = lin_baudrate
        self.rx_total = 0
        self.tx_total = 0
        self.error_frames = 0
        self.total_bytes = 0  # Payload bytes of all frames (error frames excluded)
        self.fd_frames = 0
        self.brs_frames = 0
        self.peak_rate = 0.0  # The highest frame rate (received + transmitted) of a sample
        self._rx = self._tx = 0
        self._busy_time = 0.0
        self._data_time = 0.0  # Of `_busy_time`: data phases sent at the data bitrate (CAN FD with BRS)
        self._last_sample: Optional[float] = None
        self.dropped: Optional[int] = None
        self.last = BusSnapshot(0.0, 0.0, None if self._timing_unknown else 0.0, 0, 0, 0)

    @property
    def _timing_unknown(self) -> bool:
        return self._bitrates is None and self._lin_baudrate is None

    @property
    def brs_share(self) -> Optional[float]:
        """Of the CAN FD frames so far, the share sent with bit rate switch (None before the first FD frame)."""
        return self.brs_frames / self.fd_frames if self.fd_frames else None

    def update(self, msg: can.Message) -> None:
        if msg.is_error_frame:
            self.error_frames += 1
            return
        if msg.is_rx:
            self._rx += 1
        else:
            self._tx += 1
        if not msg.is_remote_frame:
            self.total_bytes += len(msg.data)
        if msg.is_fd:
            self.fd_frames += 1
            self.brs_frames += bool(msg.bitrate_switch)
        if self._lin_baudrate is not None:
            self._busy_time += lin_frame_duration(msg, self._lin_baudrate)
        elif self._bitrates is not None:
            duration = frame_duration(msg, *self._bitrates)
            self._busy_time += duration
            if isinstance(msg, XlMessage) and self._bitrates[1]:
                self._data_time += duration - _XL_NOMINAL / self._bitrates[0]
            elif msg.is_fd and msg.bitrate_switch and self._bitrates[1]:
                nominal = _FD_NOMINAL[msg.is_extended_id] / self._bitrates[0]
                self._data_time += duration - nominal

    def update_batch(self, batch: FrameBatch) -> None:
        """`update` with each frame of a batch."""
        if len(batch) <= 32 or self._lin_baudrate is not None:
            for msg in batch.messages:
                self.update(msg)
            return
        flags = batch.flags
        error = (flags & ERROR) != 0
        errors = int(np.count_nonzero(error))
        rx = int(np.count_nonzero((flags & (RX | ERROR)) == RX))
        self.error_frames += errors
        self._rx += rx
        self._tx += len(batch) - errors - rx
        carries_data = ~error & ((flags & REMOTE) == 0)
        self.total_bytes += int(batch.length[carries_data].sum())
        fd = ~error & ((flags & FD) != 0)
        self.fd_frames += int(np.count_nonzero(fd))
        self.brs_frames += int(np.count_nonzero(fd & ((flags & BRS) != 0)))
        if self._bitrates is not None:
            nominal, data = frame_bits(batch)
            bitrate, data_bitrate = self._bitrates
            self._busy_time += float(bits_duration(nominal.sum(), data.sum(), bitrate, data_bitrate))
            if data_bitrate:
                self._data_time += float(data.sum()) / data_bitrate

    def sample(self, now: float, dropped: Optional[int] = None) -> BusSnapshot:
        """Rates over the time since the previous sample. `now` is a time in seconds from a precise monotonic clock
        (time.perf_counter: time.monotonic only ticks every 15.6 ms on Windows). `dropped` is the number of frames
        lost so far before they were read, where the source reports it.

        Without measurable time since the previous sample the rates stay as they were; the totals are always current.
        """
        if dropped is not None:
            self.dropped = dropped
        rx_total, tx_total = self.rx_total + self._rx, self.tx_total + self._tx
        elapsed = None if self._last_sample is None else now - self._last_sample
        totals = {
            'error_frames': self.error_frames,
            'rx_total': rx_total,
            'tx_total': tx_total,
            'dropped': self.dropped,
            'fd_frames': self.fd_frames,
            'brs_frames': self.brs_frames,
        }
        if elapsed is not None and elapsed <= 0:
            self.last = replace(self.last, **totals)
            return self.last  # The frames since the previous sample still count towards the next rates
        self.rx_total, self.tx_total = rx_total, tx_total
        if elapsed:
            load = None if self._timing_unknown else min(1.0, self._busy_time / elapsed)
            data_load = None
            if self._bitrates is not None and self._bitrates[1]:
                data_load = min(1.0, self._data_time / elapsed)
            self.last = BusSnapshot(self._rx / elapsed, self._tx / elapsed, load, data_load=data_load, **totals)
            self.peak_rate = max(self.peak_rate, self.last.rx_rate + self.last.tx_rate)
        else:
            self.last = replace(self.last, **totals)
        self._rx = self._tx = 0
        self._busy_time = 0.0
        self._data_time = 0.0
        self._last_sample = now
        return self.last

    def reset(self) -> None:
        self.__init__(self._bitrates, self._lin_baudrate)
