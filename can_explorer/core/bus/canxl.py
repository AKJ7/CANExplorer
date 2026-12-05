"""CAN XL frames (ISO 11898-1:2024) in the layout Linux SocketCAN delivers them, with CANsec recognised but not expanded.

The layout is `struct canxl_frame` of the Linux UAPI header include/uapi/linux/can.h (public), in host byte order
as a raw socket with CAN_RAW_XL_FRAMES returns it:

    u32 prio    11-bit priority identifier, VCID (virtual CAN network id) in bits 16-23
    u8  flags   CANXL_XLF 0x80 (always set), CANXL_SEC 0x01, CANXL_RRS 0x02
    u8  sdt     SDU type: what the payload is (CiA 611-1)
    u16 len     payload length, 1-2048
    u32 af      acceptance field
    u8  data[len]

The SEC bit ("simple extended content") marks a payload that starts with an additional header, used by CANsec
(CiA 613-2: authentication and encryption at the data link layer) and by segmentation (CiA 613-3). Those CiA
specifications are not publicly available, so a frame with SEC set is labelled, not expanded or verified: the
honesty rule for paywalled layouts (see core/interfaces/rp1210.py and the J1939-22 decoder). None of the python-can
backends delivers CAN XL frames yet; this is the decoder they can hand them to.
"""

import struct
from dataclasses import dataclass
from typing import Optional

CANXL_XLF = 0x80
CANXL_SEC = 0x01
CANXL_RRS = 0x02
CANXL_MIN_DLEN, CANXL_MAX_DLEN = 1, 2048
_HEADER = struct.Struct('=IBBHI')  # Host byte order, as the socket delivers it
HEADER_SIZE = _HEADER.size  # 12


class CanXlError(ValueError):
    pass


@dataclass(frozen=True)
class CanXlFrame:
    priority: int  # 11-bit priority identifier (arbitration)
    vcid: int  # Virtual CAN network id, 0-255
    sdt: int  # SDU type
    acceptance_field: int
    data: bytes
    sec: bool = False  # Extended content: CANsec or segmentation header in front of the payload (not expanded)
    rrs: bool = False

    def describe(self) -> str:
        text = f'CAN XL prio 0x{self.priority:03X}'
        if self.vcid:
            text += f' VCID {self.vcid}'
        text += f' SDT 0x{self.sdt:02X} AF 0x{self.acceptance_field:08X} {len(self.data)} bytes'
        if self.sec:
            text += ' [SEC: CANsec (CiA 613-2) or segmentation (CiA 613-3) header, not expanded]'
        return text


def parse(frame: bytes, byteorder: str = '=') -> CanXlFrame:
    """A CAN XL frame from a SocketCAN `canxl_frame` (header and at least `len` payload bytes). `byteorder` '='
    for frames read from a local socket; '<' or '>' for frames recorded on another machine."""
    header = struct.Struct(byteorder + 'IBBHI')
    if len(frame) < header.size:
        raise CanXlError(f'A CAN XL frame has a {header.size}-byte header')
    prio, flags, sdt, length, af = header.unpack_from(frame)
    if not flags & CANXL_XLF:
        raise CanXlError('Not a CAN XL frame (the XLF flag is not set)')
    if not CANXL_MIN_DLEN <= length <= CANXL_MAX_DLEN:
        raise CanXlError(f'A CAN XL payload has 1 to 2048 bytes, not {length}')
    if len(frame) < header.size + length:
        raise CanXlError(f'The frame is shorter than its {length}-byte payload')
    return CanXlFrame(
        priority=prio & 0x7FF,
        vcid=(prio >> 16) & 0xFF,
        sdt=sdt,
        acceptance_field=af,
        data=bytes(frame[header.size : header.size + length]),
        sec=bool(flags & CANXL_SEC),
        rrs=bool(flags & CANXL_RRS),
    )


def build(frame: CanXlFrame, byteorder: str = '=') -> bytes:
    """The SocketCAN `canxl_frame` bytes of a frame (header and payload), e.g. to send it on a raw socket."""
    if not CANXL_MIN_DLEN <= len(frame.data) <= CANXL_MAX_DLEN:
        raise CanXlError(f'A CAN XL payload has 1 to 2048 bytes, not {len(frame.data)}')
    flags = CANXL_XLF | (CANXL_SEC if frame.sec else 0) | (CANXL_RRS if frame.rrs else 0)
    prio = (frame.priority & 0x7FF) | ((frame.vcid & 0xFF) << 16)
    return (
        struct.pack(byteorder + 'IBBHI', prio, flags, frame.sdt, len(frame.data), frame.acceptance_field) + frame.data
    )


def try_parse(frame: bytes, byteorder: str = '=') -> Optional[CanXlFrame]:
    """`parse`, or None when the bytes are not a CAN XL frame."""
    try:
        return parse(frame, byteorder)
    except CanXlError:
        return None
