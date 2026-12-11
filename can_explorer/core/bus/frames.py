from dataclasses import dataclass
from typing import Optional, Tuple

import can

from can_explorer.core.bus.canxl import XlMessage, format_xl_identifier, is_xl_identifier, xl_identifier

SHOWN_BYTES = 64  # Data bytes a table cell shows of a longer (CAN XL) payload; the rest is marked with '…'


@dataclass(slots=True)
class Frame:
    """A received or transmitted CAN message.

    `info` is the protocol description, computed on arrival because protocol decoders are stateful.
    `details` caches the signal database description, which is only computed when the frame is shown.
    """

    message: can.Message
    info: str = ''
    details: Optional[Tuple[int, str]] = None


def format_hex(data: bytes | bytearray, limit: Optional[int] = None) -> str:
    shown = data if limit is None else data[:limit]
    text = ' '.join(f'{byte:02X}' for byte in shown)
    if limit is not None and len(data) > limit:
        text += ' …'
    return text


def parse_hex_bytes(text: str) -> bytes:
    """Parse '01 02 AA', '0102AA' or '01,02,AA' into bytes."""
    cleaned = text.replace(',', ' ').strip()
    if not cleaned:
        return b''
    tokens = cleaned.split()
    if len(tokens) == 1 and len(tokens[0]) > 2:
        token = tokens[0].removeprefix('0x').removeprefix('0X')
        if len(token) % 2:
            raise ValueError(f'Odd number of hex digits: {text!r}')
        tokens = [token[i : i + 2] for i in range(0, len(token), 2)]
    try:
        values = [int(token, 16) for token in tokens]
    except ValueError:
        raise ValueError(f'Invalid hex data: {text!r}') from None
    if any(not 0 <= value <= 0xFF for value in values):
        raise ValueError(f'Byte out of range in: {text!r}')
    return bytes(values)


def parse_can_id(text: str, extended: bool) -> int:
    try:
        can_id = int(text.strip(), 16)
    except ValueError:
        raise ValueError(f'Invalid hex identifier: {text!r}') from None
    limit = 0x1FFFFFFF if extended else 0x7FF
    if not 0 <= can_id <= limit:
        raise ValueError(f'Identifier {can_id:#x} out of range (max {limit:#x})')
    return can_id


FD_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)  # The data lengths a CAN FD DLC can give


def pad_fd_payload(payload: bytes, padding: int = 0x00) -> bytes:
    """A CAN FD payload padded to the next length a DLC can give (e.g. 13 bytes to 16), with `padding` bytes."""
    if len(payload) > FD_LENGTHS[-1]:
        raise ValueError(f'At most {FD_LENGTHS[-1]} data bytes allowed')
    length = next(valid for valid in FD_LENGTHS if valid >= len(payload))
    return bytes(payload) + bytes([padding]) * (length - len(payload))


def format_identifier(msg: can.Message) -> str:
    """The identifier as the tables show it: 3 hex digits for standard, 8 for extended frames, the priority (and
    VCID) for CAN XL frames."""
    if isinstance(msg, XlMessage):
        return format_xl_identifier(msg.arbitration_id)
    return f'{msg.arbitration_id:08X}' if msg.is_extended_id else f'{msg.arbitration_id:03X}'


def format_key(can_id: int, extended: bool) -> str:
    """An identifier key (identifier, extended) as text where no type column says what it is: CAN XL identifiers
    as 'XL 123' or 'XL 123 VCID 7'. `parse_key` reads it back."""
    if is_xl_identifier(can_id):
        return f'XL {format_xl_identifier(can_id)}'
    return f'{can_id:08X}' if extended else f'{can_id:03X}'


def parse_key(text: str) -> Tuple[int, bool]:
    """(identifier, extended) of `format_key` text: hex (more than 3 digits: extended), or a CAN XL identifier."""
    parts = text.split()
    if parts and parts[0].upper() == 'XL':
        if len(parts) not in (2, 4) or (len(parts) == 4 and parts[2].upper() != 'VCID'):
            raise ValueError(f'Not a CAN XL identifier: {text!r}')
        priority, vcid = int(parts[1], 16), int(parts[3]) if len(parts) == 4 else 0
        if not 0 <= priority <= 0x7FF or not 0 <= vcid <= 0xFF:
            raise ValueError(f'CAN XL priority 000-7FF, VCID 0-255: {text!r}')
        return xl_identifier(priority, vcid), False
    return int(text, 16), len(text.strip()) > 3


def format_data(msg: can.Message) -> str:
    """A frame's data for a table cell: all bytes, at most SHOWN_BYTES of a CAN XL payload."""
    return format_hex(msg.data, SHOWN_BYTES if len(msg.data) > SHOWN_BYTES else None)


def frame_type(msg: can.Message) -> str:
    """'Std'/'Ext', then FD, and for CAN FD frames BRS (data phase at the data bit rate) and ESI (sender error
    passive), RTR and ERR; 'XL' for CAN XL frames, with SEC and RRS."""
    if isinstance(msg, XlMessage):
        return ' '.join(['XL'] + (['SEC'] if msg.sec else []) + (['RRS'] if msg.rrs else []))
    parts = ['Ext' if msg.is_extended_id else 'Std']
    if msg.is_fd:
        parts.append('FD')
        if msg.bitrate_switch:
            parts.append('BRS')
        if msg.error_state_indicator:
            parts.append('ESI')
    if msg.is_remote_frame:
        parts.append('RTR')
    if msg.is_error_frame:
        parts.append('ERR')
    return ' '.join(parts)


def clone_message(msg: can.Message) -> can.Message:
    if isinstance(msg, XlMessage):
        clone = msg._copy()
        clone.timestamp, clone.is_rx = 0.0, True
        return clone
    return can.Message(
        arbitration_id=msg.arbitration_id,
        is_extended_id=msg.is_extended_id,
        is_remote_frame=msg.is_remote_frame,
        is_fd=msg.is_fd,
        bitrate_switch=msg.bitrate_switch,
        error_state_indicator=msg.error_state_indicator,
        data=bytes(msg.data),
        dlc=msg.dlc,
        channel=msg.channel,
    )
