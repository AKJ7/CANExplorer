"""Receive buffer size and drop count of SocketCAN sockets.

The kernel queues received frames in the socket's receive buffer until the application reads them. The default
(`net.core.rmem_default`, usually 212 992 bytes) holds only about 300 CAN frames, because each queued frame costs
far more than its 16 bytes. A short stall of the reading thread (a garbage collection, the GUI painting) then
overflows it and the kernel drops frames. A larger buffer absorbs such stalls; without root the kernel caps it at
`net.core.rmem_max`.

`SO_MEMINFO` reports how many frames the kernel dropped on a socket because its buffer was full. python-can's
receive path accepts only one ancillary field (the timestamp), so the drop count is polled instead of read from
`SO_RXQ_OVFL` ancillary data.
"""

import socket
import struct
from typing import Optional

from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

RECEIVE_BUFFER = 8 << 20  # Bytes requested for a SocketCAN socket; the kernel caps it at net.core.rmem_max

# Linux socket options (asm-generic/socket.h); Python's socket module does not define all of them
SO_RCVBUFFORCE = 33  # Like SO_RCVBUF, but ignores rmem_max; needs CAP_NET_ADMIN
SO_MEMINFO = 55
SK_MEMINFO_DROPS = 8  # Index of the drop counter in the SO_MEMINFO array (linux/sock_diag.h)
SK_MEMINFO_VARS = 9


def enlarge_receive_buffer(sock: socket.socket, size: int = RECEIVE_BUFFER) -> Optional[int]:
    """Ask for a receive buffer of `size` bytes and return the size the kernel granted (None if unknown).

    The kernel reports twice the requested size, because it counts its own bookkeeping; the value returned is
    the reported one. Without CAP_NET_ADMIN the request is capped at net.core.rmem_max.
    """
    if size <= 0:
        return _receive_buffer(sock)
    try:
        sock.setsockopt(socket.SOL_SOCKET, SO_RCVBUFFORCE, size)
    except OSError:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, size)
        except OSError as e:
            logger.debug(f'Could not set the receive buffer to {size} bytes: {e}')
    return _receive_buffer(sock)


def _receive_buffer(sock: socket.socket) -> Optional[int]:
    try:
        return sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
    except OSError:
        return None


def socket_drops(sock: socket.socket) -> Optional[int]:
    """Frames the kernel dropped on this socket because its receive buffer was full (None where not reported)."""
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, SO_MEMINFO, 4 * SK_MEMINFO_VARS)
    except OSError:
        return None
    if len(raw) < 4 * (SK_MEMINFO_DROPS + 1):
        return None
    return struct.unpack_from('I', raw, 4 * SK_MEMINFO_DROPS)[0]
