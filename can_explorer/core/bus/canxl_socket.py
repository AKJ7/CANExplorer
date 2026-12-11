"""Receiving and sending CAN XL frames on a Linux SocketCAN interface.

python-can does not open sockets for CAN XL, so this opens its own raw socket with CAN_RAW_XL_FRAMES (Linux 6.2 and
later). A CAN XL interface also carries CAN CC and CAN FD frames: those come back as `can.Message`, decoded as the
SocketCAN reader decodes them (core/bus/socketcan_reader.py), the CAN XL frames as `CanXlFrame`.

An interface carries CAN XL when its MTU is CANXL_MTU (2060): a real controller once configured with
`ip link set can0 type can bitrate 500000 xbitrate 10000000 xl on`, a virtual one with
`ip link add vcan0 type vcan && ip link set vcan0 mtu 2060 up`.

The VCID options (CAN_RAW_XL_VCID_OPTS, `struct can_raw_vcid_options` of include/uapi/linux/can/raw.h, Linux 6.9
and later) set the VCID of sent frames and filter received frames by VCID. Without them the kernel delivers only
CAN XL frames with VCID 0 and clears the VCID of sent frames (checked on a vcan); a capture tool should see every
frame as it is, so the socket starts with all VCIDs received and each frame sent with its own VCID.
"""

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
import select
import socket
import struct
from dataclasses import replace
from pathlib import Path
from typing import Optional, Union

import can
import numpy as np

from can_explorer.core.bus import canxl
from can_explorer.core.bus.canxl import CanXlError, CanXlFrame
from can_explorer.sys.log_handler import get_logger
from can_explorer.core.bus.socketcan_reader import (
    _NO_TIMESTAMP,
    _TIMESPEC_SIZE,
    ANCILLARY_SIZE,
    CAN_MTU,
    CANFD_MTU,
    MSG_DONTROUTE,
    SO_TIMESTAMPNS,
    TIMESPEC,
    decode_frames,
)

logger = get_logger(__name__)

SOL_CAN_RAW = getattr(socket, 'SOL_CAN_RAW', 101)
CAN_RAW_RECV_OWN_MSGS = 4
CAN_RAW_FD_FRAMES = 5
CAN_RAW_XL_FRAMES = 7
CAN_RAW_XL_VCID_OPTS = 8
CAN_RAW_XL_VCID_TX_SET = 0x01  # Put tx_vcid into every sent frame
CAN_RAW_XL_VCID_TX_PASS = 0x02  # Send the VCID the frame carries
CAN_RAW_XL_VCID_RX_FILTER = 0x04  # Receive only frames whose VCID matches rx_vcid under rx_vcid_mask
_VCID_OPTIONS = struct.Struct('BBBB')  # flags, tx_vcid, rx_vcid, rx_vcid_mask
SIOCGIFMTU = 0x8921
IFNAMSIZ = 16

Received = Union[CanXlFrame, can.Message]


class CanXlSocketError(OSError):
    pass


def interface_mtu(channel: str) -> Optional[int]:
    """The MTU of a network interface, or None when there is no such interface. Asked with SIOCGIFMTU, which also
    sees interfaces of the current network namespace (sysfs may show another's); sysfs where ioctl is missing."""
    if fcntl is not None and len(channel.encode()) < IFNAMSIZ:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                request = struct.pack('16si12x', channel.encode(), 0)
                return struct.unpack_from('16si', fcntl.ioctl(sock.fileno(), SIOCGIFMTU, request))[1]
        except OSError:
            return None
    try:
        return int(Path('/sys/class/net', channel, 'mtu').read_text().strip())
    except (OSError, ValueError):
        return None


def supports_canxl(channel: str) -> bool:
    """Whether the interface is set up for CAN XL (its MTU is 2060)."""
    return interface_mtu(channel) == canxl.CANXL_MTU


def _vcid_options(tx_vcid: Optional[int] = None, rx_vcid: Optional[int] = None, rx_vcid_mask: int = 0xFF) -> bytes:
    flags = CAN_RAW_XL_VCID_TX_SET if tx_vcid is not None else CAN_RAW_XL_VCID_TX_PASS
    flags |= CAN_RAW_XL_VCID_RX_FILTER
    if rx_vcid is None:
        rx_vcid, rx_vcid_mask = 0, 0  # A mask of 0 matches every VCID
    return _VCID_OPTIONS.pack(flags, (tx_vcid or 0) & 0xFF, rx_vcid & 0xFF, rx_vcid_mask & 0xFF)


def enable_canxl(sock: socket.socket) -> bool:
    """Let a raw CAN socket (e.g. python-can's) receive CAN FD and CAN XL frames of every VCID. False when the
    kernel does not offer CAN XL; frames of other VCIDs than 0 then stay away on kernels before 6.9."""
    try:
        sock.setsockopt(SOL_CAN_RAW, CAN_RAW_FD_FRAMES, 1)
        sock.setsockopt(SOL_CAN_RAW, CAN_RAW_XL_FRAMES, 1)
    except OSError as e:
        logger.info(f'No CAN XL frames: {e}')
        return False
    try:
        sock.setsockopt(SOL_CAN_RAW, CAN_RAW_XL_VCID_OPTS, _vcid_options())
    except OSError as e:
        logger.info(f'No CAN XL VCID options ({e}): only CAN XL frames with VCID 0 are received')
    return True


class CanXlSocket:
    """A raw CAN socket with CAN FD and CAN XL frames enabled, bound to one interface. Use as a context manager or
    call `close`."""

    def __init__(self, channel: str, receive_own_messages: bool = False):
        if not hasattr(socket, 'AF_CAN'):
            raise CanXlSocketError(f'{channel}: CAN XL needs Linux SocketCAN')
        mtu = interface_mtu(channel)
        if mtu is None:
            raise CanXlSocketError(f'No network interface {channel!r}')
        if mtu != canxl.CANXL_MTU:
            raise CanXlSocketError(
                f'{channel} is not set up for CAN XL (MTU {mtu}, CAN XL needs {canxl.CANXL_MTU}): configure it with '
                f'"ip link set {channel} type can ... xl on" (a vcan with "ip link set {channel} mtu 2060")'
            )
        self.channel = channel
        self._socket = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        try:
            self._socket.setsockopt(SOL_CAN_RAW, CAN_RAW_FD_FRAMES, 1)
            self._socket.setsockopt(SOL_CAN_RAW, CAN_RAW_XL_FRAMES, 1)
            if receive_own_messages:
                self._socket.setsockopt(SOL_CAN_RAW, CAN_RAW_RECV_OWN_MSGS, 1)
            self._socket.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
            self._socket.bind((channel,))
        except OSError as e:
            self._socket.close()
            raise CanXlSocketError(f'Cannot open {channel} for CAN XL: {e}') from e
        self.vcid_options = True  # False on kernels without CAN_RAW_XL_VCID_OPTS: only VCID 0 then
        try:
            self.set_vcid_options()
        except CanXlSocketError as e:
            self.vcid_options = False
            logger.info(f'{channel}: {e}; only CAN XL frames with VCID 0 are received')

    def __enter__(self) -> 'CanXlSocket':
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._socket.close()

    def fileno(self) -> int:
        return self._socket.fileno()

    def set_vcid_options(
        self, tx_vcid: Optional[int] = None, rx_vcid: Optional[int] = None, rx_vcid_mask: int = 0xFF
    ) -> None:
        """`tx_vcid`: the VCID put into every sent frame (None: each frame is sent with its own VCID);
        `rx_vcid`/`rx_vcid_mask`: receive only CAN XL frames whose VCID matches under the mask (None: all VCIDs).
        With a filter, CAN XL frames without a VCID (0) are received only when they match it too."""
        options = _vcid_options(tx_vcid, rx_vcid, rx_vcid_mask)
        try:
            self._socket.setsockopt(SOL_CAN_RAW, CAN_RAW_XL_VCID_OPTS, options)
        except OSError as e:
            raise CanXlSocketError(f'The kernel refused the VCID options: {e}') from e

    def send(self, frame: CanXlFrame) -> None:
        try:
            self._socket.send(canxl.build(frame))
        except OSError as e:
            raise CanXlSocketError(f'Failed to send on {self.channel}: {e}') from e

    def recv(self, timeout: Optional[float] = None) -> Optional[Received]:
        """The next frame, or None after `timeout` seconds (None: wait until one arrives)."""
        ready, _, _ = select.select([self._socket], [], [], timeout)
        if not ready:
            return None
        data, ancillary, flags, _ = self._socket.recvmsg(canxl.CANXL_MTU, ANCILLARY_SIZE)
        stamp = ancillary[0][2][:_TIMESPEC_SIZE] if ancillary else _NO_TIMESTAMP
        return decode_received(data, stamp, flags, self.channel)


def decode_received(data: bytes, timestamp: bytes, message_flags: int, channel: str) -> Received:
    """One frame as `recvmsg` returned it from a CAN XL socket: a CanXlFrame, or a can.Message for CAN CC/FD."""
    if canxl.is_canxl(data):
        stamp = np.frombuffer(timestamp, TIMESPEC)[0]
        return replace(
            canxl.parse(data),
            timestamp=float(stamp['seconds'] + stamp['nanoseconds'] * 1e-9),
            channel=channel,
            is_rx=not message_flags & MSG_DONTROUTE,
        )
    if len(data) not in (CAN_MTU, CANFD_MTU):
        raise CanXlError(f'Unexpected frame of {len(data)} bytes')
    return decode_frames([data], [timestamp], [message_flags], channel).message(0)
