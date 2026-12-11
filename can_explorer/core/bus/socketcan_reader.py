"""Receiving from a SocketCAN socket straight into numpy columns, without a `can.Message` per frame.

python-can's SocketCAN backend waits with `select` and builds a `can.Message` for every frame, about 3.5 µs of
CPU per frame. This reader takes the socket python-can opened (so sending, filters, error frames and own-message
settings stay python-can's), waits once, then drains everything queued with non-blocking `recvmsg` calls and decodes
the raw `can_frame`/`canfd_frame` structures of the whole batch at once with numpy: about half the CPU per frame.
The frames are interpreted exactly as python-can does (see `capture_message` in python-can's socketcan module): the
same identifier masks, DLC rules, CAN FD flags, kernel timestamps and the same `is_rx` (false for frames created on
this host, `MSG_DONTROUTE`).

On an interface set up for CAN XL (MTU 2060) the socket also receives CAN XL frames (`xl`): they become XlMessages
(core/bus/canxl.py) in the batch, between the CAN CC/FD frames decoded with numpy.
"""

import select
import socket
import threading
from typing import Callable, Optional

import numpy as np

from can_explorer.core.bus import canxl
from can_explorer.core.bus.frame_batch import BRS, ERROR, ESI, EXTENDED, FD, REMOTE, RX, FrameBatch
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

CAN_MTU, CANFD_MTU = 16, 72  # sizeof(struct can_frame), sizeof(struct canfd_frame)
CAN_EFF_FLAG, CAN_RTR_FLAG, CAN_ERR_FLAG = 0x80000000, 0x40000000, 0x20000000
CANFD_BRS, CANFD_ESI = 0x01, 0x02
CAN_MAX_DLEN, CAN_MAX_RAW_DLC = 8, 15
MSG_DONTROUTE = getattr(socket, 'MSG_DONTROUTE', 0x4)  # Set on frames created on this host
MSG_DONTWAIT = getattr(socket, 'MSG_DONTWAIT', 0x40)
SO_TIMESTAMPNS = 35

READ_FRAMES = 4096  # Frames read before they are handed on as one batch
WAIT = 0.1  # Seconds to wait for frames before checking whether to stop
# After a read of few frames the reader waits this long before the next: under continuous traffic it then reads
# batches of a millisecond instead of waking for every frame, which costs more than the frames themselves (the
# kernel's socket buffer holds the frames meanwhile). The first frame after a quiet moment is read at once.
PACE = 0.001
PACED_FRAMES = 256

# struct can_frame / canfd_frame: identifier with flags, length, CAN FD flags (padding in can_frame), reserved,
# len8_dlc (classic CAN only), data
_HEADER = [('can_id', '=u4'), ('len', 'u1'), ('flags', 'u1'), ('res0', 'u1'), ('len8_dlc', 'u1')]
CLASSIC_FRAME = np.dtype(_HEADER + [('data', 'u1', (8,))])
FD_FRAME = np.dtype(_HEADER + [('data', 'u1', (64,))])
assert CLASSIC_FRAME.itemsize == CAN_MTU and FD_FRAME.itemsize == CANFD_MTU
TIMESPEC = np.dtype([('seconds', np.dtype('l')), ('nanoseconds', np.dtype('l'))])  # struct timespec (C longs)
_TIMESPEC_SIZE = TIMESPEC.itemsize
_NO_TIMESTAMP = bytes(_TIMESPEC_SIZE)
ANCILLARY_SIZE = socket.CMSG_SPACE(_TIMESPEC_SIZE) if hasattr(socket, 'CMSG_SPACE') else 0

# A length the kernel reports that is not a valid CAN FD length counts as the next valid one (as python-can does)
_VALID_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
ROUNDED_LENGTH = np.array([min(v for v in _VALID_LENGTHS if v >= n) for n in range(65)] + [64] * 191, np.uint8)


def decode_frames(frames: list, timestamps: list, message_flags: list, channel, xl: bool = False) -> FrameBatch:
    """A FrameBatch of raw frames as `recvmsg` returned them (bytes of 16 or 72, and CAN XL frames with `xl`), their
    SO_TIMESTAMPNS data and their message flags."""
    if xl:
        is_xl = [frame[4] & canxl.CANXL_XLF != 0 for frame in frames]  # CAN CC/FD have their length there (<= 64)
        if any(is_xl):
            return _decode_mixed(frames, timestamps, message_flags, channel, is_xl)
    return _decode_can_frames(frames, timestamps, message_flags, channel)


def _decode_mixed(frames: list, timestamps: list, message_flags: list, channel, is_xl: list) -> FrameBatch:
    """Frames with CAN XL ones among them: runs of CAN CC/FD frames with numpy, CAN XL frames one by one, in order."""
    parts = []
    start = 0
    for end in range(1, len(frames) + 1):
        if end < len(frames) and is_xl[end] == is_xl[start]:
            continue
        if is_xl[start]:
            messages = []
            for frame, stamp, flags in zip(
                frames[start:end], timestamps[start:end], message_flags[start:end], strict=True
            ):
                parsed = canxl.try_parse(frame)
                if parsed is None:
                    continue  # Not a valid CAN XL frame: the kernel does not deliver those
                spec = np.frombuffer(stamp, TIMESPEC)[0]
                message = parsed.to_message()
                message.timestamp = float(spec['seconds'] + spec['nanoseconds'] * 1e-9)
                message.is_rx = not flags & MSG_DONTROUTE
                message.channel = channel
                messages.append(message)
            if messages:
                parts.append(FrameBatch.from_messages(messages))
        else:
            parts.append(
                _decode_can_frames(frames[start:end], timestamps[start:end], message_flags[start:end], channel)
            )
        start = end
    return FrameBatch.concatenate(parts) if len(parts) > 1 else parts[0]


def _decode_can_frames(frames: list, timestamps: list, message_flags: list, channel) -> FrameBatch:
    count = len(frames)
    sizes = np.fromiter(map(len, frames), np.int16, count)
    fd = sizes == CANFD_MTU
    if fd.any():
        raw = np.frombuffer(b''.join(frame.ljust(CANFD_MTU, b'\0') for frame in frames), FD_FRAME)
    else:
        raw = np.frombuffer(b''.join(frames), CLASSIC_FRAME)
    can_id = raw['can_id']
    extended = (can_id & CAN_EFF_FLAG) != 0
    ids = np.where(extended, can_id & 0x1FFFFFFF, can_id & 0x7FF).astype(np.uint32)
    lengths = ROUNDED_LENGTH[raw['len']]
    dlc = lengths.copy()
    classic_long = (
        ~fd & (lengths == CAN_MAX_DLEN) & (raw['len8_dlc'] > CAN_MAX_DLEN) & (raw['len8_dlc'] <= CAN_MAX_RAW_DLC)
    )
    dlc[classic_long] = raw['len8_dlc'][classic_long]
    fd_flags = np.where(fd, raw['flags'], 0)
    local = (np.fromiter(message_flags, np.int64, count) & MSG_DONTROUTE) != 0
    flags = (
        np.where(extended, EXTENDED, 0)
        | np.where(local, 0, RX)
        | np.where(fd, FD, 0)
        | np.where(fd_flags & CANFD_BRS, BRS, 0)
        | np.where(fd_flags & CANFD_ESI, ESI, 0)
        | np.where(can_id & CAN_RTR_FLAG, REMOTE, 0)
        | np.where(can_id & CAN_ERR_FLAG, ERROR, 0)
    ).astype(np.uint8)
    stamps = np.frombuffer(b''.join(timestamps), TIMESPEC)
    seconds = stamps['seconds'] + stamps['nanoseconds'] * 1e-9
    return FrameBatch(seconds, ids, flags, dlc, lengths, np.ascontiguousarray(raw['data']), channel)


class SocketCanReader:
    """Reads a SocketCAN socket on its own thread and hands each batch of frames to `put` (a FrameBatch), and an
    exception if reading fails. The socket stays the caller's: `stop` before closing it."""

    def __init__(self, sock: socket.socket, channel: str, put: Callable[[object], None], xl: bool = False):
        self._socket = sock
        self._channel = channel
        self._put = put
        self._xl = xl  # The socket receives CAN XL frames (see core/bus/canxl_socket.py enable_canxl)
        self._stopped = threading.Event()
        self._thread: Optional[threading.Thread] = None
        try:  # python-can asks for kernel timestamps already; make sure
            sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
        except OSError:
            pass

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f'SocketCAN-{self._channel}', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2 * WAIT + 1.0)

    def _run(self) -> None:
        sock, stopped = self._socket, self._stopped
        receive = sock.recvmsg
        xl = self._xl
        size = canxl.CANXL_MTU if xl else CANFD_MTU
        try:
            while not stopped.is_set():
                ready, _, _ = select.select([sock], [], [], WAIT)
                if not ready or stopped.is_set():
                    continue
                frames, timestamps, message_flags = [], [], []
                for _ in range(READ_FRAMES):
                    try:
                        frame, ancillary, flags, _ = receive(size, ANCILLARY_SIZE, MSG_DONTWAIT)
                    except (BlockingIOError, InterruptedError):
                        break
                    frames.append(frame)
                    timestamps.append(ancillary[0][2][:_TIMESPEC_SIZE] if ancillary else _NO_TIMESTAMP)
                    message_flags.append(flags)
                if frames:
                    self._put(decode_frames(frames, timestamps, message_flags, self._channel, xl))
                if len(frames) < PACED_FRAMES:
                    stopped.wait(PACE)
        except (OSError, ValueError) as e:  # ValueError: the socket was closed meanwhile
            if not stopped.is_set():
                logger.error(f'Receiving on {self._channel} failed: {e}')
                self._put(OSError(f'Failed to receive: {e}'))
