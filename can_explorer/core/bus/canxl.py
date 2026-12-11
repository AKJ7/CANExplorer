"""CAN XL frames (ISO 11898-1:2024): the frame, its SDU types, and its three public encodings, with CANsec recognised
but not expanded.

The encodings:

- **SocketCAN** (`parse`/`build`): `struct canxl_frame` of the Linux UAPI header include/uapi/linux/can.h, in host
  byte order as a raw socket with CAN_RAW_XL_FRAMES returns it:

      u32 prio    11-bit priority identifier, VCID (virtual CAN network id) in bits 16-23
      u8  flags   CANXL_XLF 0x80 (always set), CANXL_SEC 0x01, CANXL_RRS 0x02
      u8  sdt     SDU type: what the payload is (CiA 611-1)
      u16 len     payload length, 1-2048
      u32 af      acceptance field
      u8  data[len]

- **pcap** (`parse_pcap`/`build_pcap`): the same fields in a LINKTYPE_CAN_SOCKETCAN (227) record, where the
  priority/VCID word is big-endian but the length and the acceptance field are little-endian (tcpdump.org's
  LINKTYPE_CAN_SOCKETCAN page; Wireshark's packet-socketcan.c reads them the same way).
- **candump** (`parse_candump`/`format_candump`): the can-utils ASCII frame `<vcid><prio>#<flags>:<sdt>:<af>#<data>`,
  e.g. `45123#81:00:12345678#11223344` (can-utils lib.h/lib.c), as in `candump -l` logs.

The SEC bit ("simple extended content") marks a payload that starts with an additional header, used by CANsec
(CiA 613-2: authentication and encryption at the data link layer) and by segmentation (CiA 613-3). Those CiA
specifications are not publicly available, so a frame with SEC set is labelled, not expanded or verified: the
honesty rule for paywalled layouts (see core/interfaces/rp1210.py and the J1939-22 decoder). The SDU type names are
those Wireshark publishes from CiA 611-1; a payload is named by its SDU type, not expanded, for the same reason
(the layouts of tunnelled CAN and Ethernet frames are in CiA 611-1 itself).
"""

import struct
from dataclasses import dataclass, replace
from typing import Optional

import can

CANXL_XLF = 0x80
CANXL_SEC = 0x01
CANXL_RRS = 0x02
CANXL_MIN_DLEN, CANXL_MAX_DLEN = 1, 2048
CANXL_VCID_OFFSET = 16
_HEADER = struct.Struct('=IBBHI')  # Host byte order, as the socket delivers it
HEADER_SIZE = _HEADER.size  # 12
CANXL_MTU = HEADER_SIZE + CANXL_MAX_DLEN  # 2060, sizeof(struct canxl_frame): the MTU of a CAN XL interface
_PCAP_PRIO = struct.Struct('>I')  # LINKTYPE_CAN_SOCKETCAN: priority/VCID big-endian ...
_PCAP_REST = struct.Struct('<BBHI')  # ... flags, SDT, then length and acceptance field little-endian

# SDU types (CiA 611-1) as Wireshark names them (epan/dissectors/packet-socketcan.h)
SDT_NAMES = {
    0x00: 'Reserved',
    0x01: 'Content-based addressing',
    0x02: 'Reserved',
    0x03: 'CAN CC/CAN FD tunnelling',
    0x04: 'IEEE 802.3 (MAC frame)',
    0x05: 'IEEE 802.3 (MAC frame) extended',
    0x06: 'CAN CC tunnelling',
    0x07: 'CAN FD tunnelling',
    0x08: 'CiA 611-2 (multi-PDU)',
    0x09: 'AUTOSAR multi-PDU',
    0x0A: 'CiA 613-2 (CANsec key agreement)',
    0xFF: 'Reserved',
}


def sdt_name(sdt: int) -> str:
    return SDT_NAMES.get(sdt, f'SDU type 0x{sdt:02X}')


# In the trace, a CAN XL frame is identified by its priority and VCID in a number with bit 31 set: CAN identifiers
# have at most 29 bits, so nothing keyed by CAN identifier (databases, protocol decoders, statistics) can confuse a
# CAN XL frame with a CAN frame, while the keys stay 32-bit numbers.
XL_ID = 1 << 31
_XL_VCID_SHIFT = 11
XL_ID_MASK = XL_ID | (0xFF << _XL_VCID_SHIFT) | 0x7FF  # The bits of a CAN XL identifier


def xl_identifier(priority: int, vcid: int = 0) -> int:
    return XL_ID | ((vcid & 0xFF) << _XL_VCID_SHIFT) | (priority & 0x7FF)


def is_xl_identifier(identifier: int) -> bool:
    return bool(identifier & XL_ID)


def xl_priority(identifier: int) -> int:
    return identifier & 0x7FF


def xl_vcid(identifier: int) -> int:
    return (identifier >> _XL_VCID_SHIFT) & 0xFF


def format_xl_identifier(identifier: int) -> str:
    """'123', or '123 VCID 7' for a frame of a virtual network."""
    vcid = xl_vcid(identifier)
    return f'{xl_priority(identifier):03X}' + (f' VCID {vcid}' if vcid else '')


class XlMessage(can.Message):
    """A CAN XL frame as a python-can message, so it travels through everything that handles messages. Its
    `arbitration_id` is the CAN XL identifier (`xl_identifier`), `dlc` its payload length; the SDU type, the
    acceptance field and the SEC and RRS flags are attributes of their own."""

    __slots__ = ('sdt', 'acceptance_field', 'sec', 'rrs')

    def __init__(
        self,
        timestamp: float = 0.0,
        priority: int = 0,
        vcid: int = 0,
        sdt: int = 0,
        acceptance_field: int = 0,
        data: bytes = b'\0',
        sec: bool = False,
        rrs: bool = False,
        is_rx: bool = True,
        channel=None,
    ):
        super().__init__(
            timestamp=timestamp,
            arbitration_id=xl_identifier(priority, vcid),
            is_extended_id=False,
            data=data,
            dlc=len(data),
            is_rx=is_rx,
            channel=channel,
            check=False,
        )
        self.sdt = sdt
        self.acceptance_field = acceptance_field
        self.sec = sec
        self.rrs = rrs

    @property
    def priority(self) -> int:
        return xl_priority(self.arbitration_id)

    @property
    def vcid(self) -> int:
        return xl_vcid(self.arbitration_id)

    @property
    def xl_flags(self) -> int:
        return CANXL_XLF | (CANXL_SEC if self.sec else 0) | (CANXL_RRS if self.rrs else 0)

    def to_frame(self) -> 'CanXlFrame':
        return CanXlFrame(
            priority=self.priority,
            vcid=self.vcid,
            sdt=self.sdt,
            acceptance_field=self.acceptance_field,
            data=bytes(self.data),
            sec=self.sec,
            rrs=self.rrs,
            timestamp=self.timestamp,
            channel='' if self.channel is None else str(self.channel),
            is_rx=self.is_rx,
        )

    def describe(self) -> str:
        """The trace's description: SDU type, acceptance field and flags."""
        text = f'SDT {self.sdt:02X} {sdt_name(self.sdt)} · AF {self.acceptance_field:08X}'
        if self.rrs:
            text += ' · RRS'
        if self.sec:
            text += ' · SEC: CANsec or segmentation header, not expanded'
        return text

    def __copy__(self) -> 'XlMessage':
        return self._copy()

    def __deepcopy__(self, memo) -> 'XlMessage':
        return self._copy()

    def _copy(self) -> 'XlMessage':
        copy = XlMessage(
            self.timestamp,
            self.priority,
            self.vcid,
            self.sdt,
            self.acceptance_field,
            bytes(self.data),
            self.sec,
            self.rrs,
            self.is_rx,
            self.channel,
        )
        return copy

    def __repr__(self) -> str:
        return (
            f'XlMessage(timestamp={self.timestamp}, priority=0x{self.priority:03X}, vcid={self.vcid}, '
            f'sdt=0x{self.sdt:02X}, acceptance_field=0x{self.acceptance_field:08X}, {len(self.data)} bytes)'
        )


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
    timestamp: float = 0.0  # Seconds (kernel or log time); 0 when unknown
    channel: str = ''
    is_rx: bool = True  # False for frames sent from this host

    @property
    def flags(self) -> int:
        return CANXL_XLF | (CANXL_SEC if self.sec else 0) | (CANXL_RRS if self.rrs else 0)

    @property
    def sdt_name(self) -> str:
        return sdt_name(self.sdt)

    def describe(self) -> str:
        text = f'CAN XL prio 0x{self.priority:03X}'
        if self.vcid:
            text += f' VCID {self.vcid}'
        text += f' SDT 0x{self.sdt:02X} ({self.sdt_name}) AF 0x{self.acceptance_field:08X} {len(self.data)} bytes'
        if self.rrs:
            text += ' RRS'
        if self.sec:
            text += ' [SEC: CANsec (CiA 613-2) or segmentation (CiA 613-3) header, not expanded]'
        return text

    def to_message(self) -> XlMessage:
        """The frame as a python-can message, for the trace and everything that handles messages."""
        return XlMessage(
            self.timestamp,
            self.priority,
            self.vcid,
            self.sdt,
            self.acceptance_field,
            self.data,
            self.sec,
            self.rrs,
            self.is_rx,
            self.channel or None,
        )

    def to_dict(self, data_limit: Optional[int] = 64) -> dict:
        """The frame as JSON-friendly values; the payload hex is cut to `data_limit` bytes (None: all)."""
        shown = self.data if data_limit is None else self.data[:data_limit]
        return {
            'timestamp': round(self.timestamp, 6),
            'channel': self.channel,
            'direction': 'rx' if self.is_rx else 'tx',
            'type': 'CAN XL',
            'priority': f'{self.priority:03X}',
            'vcid': self.vcid,
            'sdt': f'{self.sdt:02X}',
            'sdt_name': self.sdt_name,
            'acceptance_field': f'{self.acceptance_field:08X}',
            'sec': self.sec,
            'rrs': self.rrs,
            'length': len(self.data),
            'data': shown.hex(' ').upper() + (' …' if len(shown) < len(self.data) else ''),
        }


def _check_length(length: int) -> None:
    if not CANXL_MIN_DLEN <= length <= CANXL_MAX_DLEN:
        raise CanXlError(f'A CAN XL payload has 1 to 2048 bytes, not {length}')


def _frame(prio: int, flags: int, sdt: int, af: int, data: bytes) -> CanXlFrame:
    return CanXlFrame(
        priority=prio & 0x7FF,
        vcid=(prio >> CANXL_VCID_OFFSET) & 0xFF,
        sdt=sdt,
        acceptance_field=af,
        data=data,
        sec=bool(flags & CANXL_SEC),
        rrs=bool(flags & CANXL_RRS),
    )


def _prio_word(frame: CanXlFrame) -> int:
    return (frame.priority & 0x7FF) | ((frame.vcid & 0xFF) << CANXL_VCID_OFFSET)


def is_canxl(frame: bytes) -> bool:
    """Whether raw SocketCAN or pcap bytes are a CAN XL frame: the XLF bit sits in the fifth byte in both, where
    CAN CC and CAN FD frames have their length (at most 64, so never with bit 7 set)."""
    return len(frame) > 4 and bool(frame[4] & CANXL_XLF)


def parse(frame: bytes, byteorder: str = '=') -> CanXlFrame:
    """A CAN XL frame from a SocketCAN `canxl_frame` (header and at least `len` payload bytes). `byteorder` '='
    for frames read from a local socket; '<' or '>' for frames recorded on another machine."""
    header = struct.Struct(byteorder + 'IBBHI')
    if len(frame) < header.size:
        raise CanXlError(f'A CAN XL frame has a {header.size}-byte header')
    prio, flags, sdt, length, af = header.unpack_from(frame)
    if not flags & CANXL_XLF:
        raise CanXlError('Not a CAN XL frame (the XLF flag is not set)')
    _check_length(length)
    if len(frame) < header.size + length:
        raise CanXlError(f'The frame is shorter than its {length}-byte payload')
    return _frame(prio, flags, sdt, af, bytes(frame[header.size : header.size + length]))


def build(frame: CanXlFrame, byteorder: str = '=') -> bytes:
    """The SocketCAN `canxl_frame` bytes of a frame (header and payload), e.g. to send it on a raw socket."""
    _check_length(len(frame.data))
    return (
        struct.pack(
            byteorder + 'IBBHI', _prio_word(frame), frame.flags, frame.sdt, len(frame.data), frame.acceptance_field
        )
        + frame.data
    )


def try_parse(frame: bytes, byteorder: str = '=') -> Optional[CanXlFrame]:
    """`parse`, or None when the bytes are not a CAN XL frame."""
    try:
        return parse(frame, byteorder)
    except CanXlError:
        return None


def parse_pcap(record: bytes, timestamp: float = 0.0, channel: str = '') -> CanXlFrame:
    """A CAN XL frame from a LINKTYPE_CAN_SOCKETCAN pcap record (big-endian priority/VCID, little-endian length and
    acceptance field)."""
    if len(record) < HEADER_SIZE + CANXL_MIN_DLEN:
        raise CanXlError(f'A CAN XL record has at least {HEADER_SIZE + CANXL_MIN_DLEN} bytes')
    (prio,) = _PCAP_PRIO.unpack_from(record)
    flags, sdt, length, af = _PCAP_REST.unpack_from(record, 4)
    if not flags & CANXL_XLF:
        raise CanXlError('Not a CAN XL frame (the XLF flag is not set)')
    _check_length(length)
    if len(record) < HEADER_SIZE + length:
        raise CanXlError(f'The record is shorter than its {length}-byte payload')
    frame = _frame(prio, flags, sdt, af, bytes(record[HEADER_SIZE : HEADER_SIZE + length]))
    return replace(frame, timestamp=timestamp, channel=channel)


def build_pcap(frame: CanXlFrame) -> bytes:
    """The LINKTYPE_CAN_SOCKETCAN record of a frame."""
    _check_length(len(frame.data))
    return (
        _PCAP_PRIO.pack(_prio_word(frame))
        + _PCAP_REST.pack(frame.flags, frame.sdt, len(frame.data), frame.acceptance_field)
        + frame.data
    )


def is_candump_frame(text: str) -> bool:
    """Whether a can-utils ASCII frame is a CAN XL frame: 5 hex digits (VCID and priority), '#', the header and a
    second '#' at position 20, as can-utils' parse_canframe tells them apart."""
    return len(text) >= 21 and text[5] == '#' and text[20] == '#'


def parse_candump(text: str) -> CanXlFrame:
    """A CAN XL frame from its can-utils ASCII form `<vcid><prio>#<flags>:<sdt>:<af>#<data>`; data bytes may be
    separated by '.'. The XLF flag is implied, as in can-utils."""
    text = text.strip()
    if not is_candump_frame(text) or text[8] != ':' or text[11] != ':':
        raise CanXlError(f'Not a CAN XL frame in can-utils format: {text!r}')
    try:
        vcid_prio = int(text[0:5], 16)
        flags = int(text[6:8], 16)
        sdt = int(text[9:11], 16)
        af = int(text[12:20], 16)
        data = bytes.fromhex(text[21:].replace('.', ''))
    except ValueError:
        raise CanXlError(f'Invalid hex in CAN XL frame: {text!r}') from None
    _check_length(len(data))  # The priority digits are masked to 11 bits, as can-utils does
    return _frame(((vcid_prio >> 12) << CANXL_VCID_OFFSET) | (vcid_prio & 0x7FF), flags, sdt, af, data)


def format_candump(frame: CanXlFrame, separator: bool = False) -> str:
    """The can-utils ASCII form of a frame, as `candump -l` writes it (`separator`: '.' between data bytes)."""
    _check_length(len(frame.data))
    data = ('.' if separator else '').join(f'{byte:02X}' for byte in frame.data)
    return (
        f'{frame.vcid & 0xFF:02X}{frame.priority & 0x7FF:03X}#{frame.flags:02X}:{frame.sdt:02X}:'
        f'{frame.acceptance_field & 0xFFFFFFFF:08X}#{data}'
    )
