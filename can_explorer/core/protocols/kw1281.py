"""VW KW1281 (KWP1281): the K-Line diagnostic protocol of Volkswagen-group modules before KWP2000, roughly model
years 1995–2005 (and later for some clusters, radios and comfort modules). This module holds what the link
(`core/interfaces/kw1281_link.py`), the client (`core/diagnostics/kw1281.py`) and the trace decoder share: block
titles, the frame representation and the parsers of the answers whose layout is confirmed.

**Frames.** The `kline_raw` interface (`@kw1281`) runs the KW1281 link itself — wake-up, per-byte complements,
block counters, the idle ACK exchange — and presents each *block* as a python-can frame: the extended identifier
`0x12810000 | address` (0x100 is added for the blocks a module sends on its own right after the wake-up), the data
the block title followed by the block data. The tester's requests are frames of the same shape. Keep-alive ACKs are
not presented; an ACK or NAK that ends the answer to a request is.

**Sources.** No official specification is public. The layouts here are those on which independent open sources agree:
the kw1281test tool (Greg Menounos, MIT), the vwradio KWP1281 firmware (Mike Naberezny, BSD-3-Clause), AndrOBD
(GPL, read only) and Florian Schäffer's description at blafusel.de:

- block titles 0x05 clear faults, 0x06 end, 0x07 read faults, 0x09 ACK, 0x29 group reading, 0xE7 its answer,
  0xF6 ASCII data, 0xFC fault codes (all four); 0x00 read identification, 0x0A NAK, 0x2B login and the other titles
  named below (kw1281test and vwradio);
- identification: 0xF6 blocks until the module's ACK; bit 7 of the first data byte means "more identification on
  request (0x00)"; a 0xF6 block whose first data byte is 0x00 holds the coding and workshop code (kw1281test's
  formula, matching vwradio's logged example);
- fault codes: three bytes each — code high, low, a status byte — with `FF FF 88` meaning "no fault";
- group reading: three bytes per value — a formula byte and two data bytes, as KWP2000 measuring blocks;
- login: the login code (two bytes) and the workshop code (three bytes).

0x0A is NAK in kw1281test and vwradio; AndrOBD reads it as "no data" for a group: both are "refused / nothing" here.
The layouts of adaptation (0x21/0x22/0x2A → 0xE6), basic settings (0x28), recoding (0x10) and output tests
(0x04 → 0xF5) come from one source only, so they are named but not structured: send them as raw blocks.
"""

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import can

from can_explorer.core.bus.frames import format_hex

FRAME_ID_BASE = 0x12810000
FRAME_ID_MASK = 0x1FFFFE00
WAKEUP_FLAG = 0x100  # A block the module sent on its own after the wake-up
KEYWORD_VERSION = 1281  # From the keyword bytes 0x01 0x8A

READ_IDENT = 0x00
OUTPUT_TEST = 0x04
CLEAR_FAULTS = 0x05
END = 0x06
READ_FAULTS = 0x07
ACK = 0x09
NAK = 0x0A
RECODING = 0x10
ADAPTATION_READ = 0x21
ADAPTATION_TEST = 0x22
BASIC_SETTING = 0x28
GROUP_READ = 0x29
ADAPTATION_SAVE = 0x2A
LOGIN = 0x2B
ADAPTATION_RESPONSE = 0xE6
GROUP_RESPONSE = 0xE7
OUTPUT_TEST_RESPONSE = 0xF5
ASCII_DATA = 0xF6
FAULT_CODES = 0xFC

TITLES: Dict[int, str] = {
    READ_IDENT: 'ReadIdentification',
    0x01: 'ReadRam',
    0x02: 'GroupReadHeader',
    0x03: 'ReadRomEeprom',
    OUTPUT_TEST: 'OutputTest',
    CLEAR_FAULTS: 'ClearFaultCodes',
    END: 'End',
    READ_FAULTS: 'ReadFaultCodes',
    0x08: 'SingleReading',
    ACK: 'ACK',
    NAK: 'NAK',
    0x0C: 'WriteRomEeprom',
    RECODING: 'Recoding',
    0x12: 'RawDataRead',
    0x19: 'ReadEeprom',
    0x1A: 'WriteEeprom',
    0x1B: 'Custom',
    ADAPTATION_READ: 'AdaptationRead',
    ADAPTATION_TEST: 'AdaptationTest',
    BASIC_SETTING: 'BasicSetting',
    GROUP_READ: 'GroupRead',
    ADAPTATION_SAVE: 'AdaptationSave',
    LOGIN: 'Login',
    0x3D: 'SecurityAccessResponse',
    0xD7: 'SecurityAccess',
    ADAPTATION_RESPONSE: 'AdaptationResponse',
    GROUP_RESPONSE: 'GroupReadResponse',
    0xEF: 'ReadEepromResponse',
    0xF0: 'SafeCode',
    0xF4: 'RawDataReadResponse',
    OUTPUT_TEST_RESPONSE: 'OutputTestResponse',
    ASCII_DATA: 'AsciiData',
    0xF9: 'WriteEepromResponse',
    FAULT_CODES: 'FaultCodes',
    0xFD: 'ReadRomEepromResponse',
    0xFE: 'ReadRamResponse',
}

# Named but not structured: their data layouts are known from one source only
UNSTRUCTURED = (RECODING, ADAPTATION_READ, ADAPTATION_TEST, ADAPTATION_SAVE, BASIC_SETTING, OUTPUT_TEST)
NO_FAULT = (0xFFFF, 0x88)


class Kw1281Error(Exception):
    pass


def title_name(title: int) -> str:
    return TITLES.get(title, f'title 0x{title:02X}')


def odd_parity(address: int) -> int:
    """The 5-baud address byte: seven address bits and bit 7 set when needed for an odd number of 1 bits."""
    if not 0 <= address <= 0x7F:
        raise Kw1281Error(f'A KW1281 address is 00-7F, got 0x{address:X}')
    return address | (0x80 if bin(address).count('1') % 2 == 0 else 0)


def keyword_version(low: int, high: int) -> int:
    """The protocol number from the two keyword bytes (parity bits removed): 1281 from 0x01 0x8A."""
    return ((high & 0x7F) << 7) | (low & 0x7F)


def frame_id(address: int, wakeup: bool = False) -> int:
    return FRAME_ID_BASE | (WAKEUP_FLAG if wakeup else 0) | (address & 0xFF)


def is_kw1281_frame(msg: can.Message) -> bool:
    return msg.is_extended_id and (msg.arbitration_id & FRAME_ID_MASK) == FRAME_ID_BASE and len(msg.data) >= 1


def frame_address(msg: can.Message) -> int:
    return msg.arbitration_id & 0xFF


def is_wakeup_frame(msg: can.Message) -> bool:
    return bool(msg.arbitration_id & WAKEUP_FLAG)


@dataclass(frozen=True, slots=True)
class FaultCode:
    code: int
    status: int

    def as_dict(self) -> Dict[str, object]:
        return {'code': f'{self.code:05d}', 'status': f'{self.status:02X}'}

    def describe(self) -> str:
        return f'{self.code:05d} (status 0x{self.status:02X})'


def parse_fault_codes(data: bytes) -> Tuple[List[FaultCode], bytes]:
    """The fault codes of a 0xFC block — three bytes each — without the "no fault" entry; and any bytes after the last
    whole entry."""
    whole = len(data) - len(data) % 3
    codes = []
    for start in range(0, whole, 3):
        code, status = (data[start] << 8) | data[start + 1], data[start + 2]
        if (code, status) != NO_FAULT:
            codes.append(FaultCode(code, status))
    return codes, bytes(data[whole:])


def ascii_text(data: bytes) -> str:
    """The text of an identification block: bit 7 of each byte removed, kept printable."""
    return ''.join(chr(b & 0x7F) if 0x20 <= (b & 0x7F) < 0x7F else ' ' for b in data).rstrip()


def more_identification(data: bytes) -> bool:
    """Whether the first block of an identification says more can be read with ReadIdentification (0x00)."""
    return bool(data) and bool(data[0] & 0x80)


def is_coding_block(data: bytes) -> bool:
    return len(data) >= 5 and data[0] == 0x00


def parse_coding_block(data: bytes) -> Tuple[int, int]:
    """(soft coding, workshop code) of a 0xF6 block whose first data byte is 0x00: the coding is the next two bytes
    divided by two, the workshop code the following two bytes, plus 65536 when the coding's lowest bit is set."""
    if not is_coding_block(data):
        raise Kw1281Error('Not a coding block (an ASCII block whose first data byte is 0x00)')
    coding = ((data[1] << 8) | data[2]) >> 1
    workshop = ((data[2] & 0x01) << 16) | (data[3] << 8) | data[4]
    return coding, workshop


@dataclass
class Identification:
    """A module's identification: its ASCII blocks in order, and the coding block's values when present."""

    texts: List[str]
    coding: Optional[int] = None
    workshop_code: Optional[int] = None

    @property
    def part_number(self) -> str:
        return self.texts[0].strip() if self.texts else ''

    @property
    def component(self) -> str:
        return ' '.join(text.strip() for text in self.texts[1:3] if text.strip())

    def describe(self) -> str:
        parts = [part for part in (self.part_number, self.component) if part]
        if self.coding is not None:
            parts.append(f'coding {self.coding:05d}, workshop code {self.workshop_code:05d}')
        parts.extend(text.strip() for text in self.texts[3:] if text.strip())
        return ' | '.join(parts)

    def as_dict(self) -> Dict[str, object]:
        result: Dict[str, object] = {'part_number': self.part_number, 'component': self.component, 'texts': self.texts}
        if self.coding is not None:
            result['coding'] = f'{self.coding:05d}'
            result['workshop_code'] = f'{self.workshop_code:05d}'
        return result


def parse_identification(blocks: List[Tuple[int, bytes]]) -> Identification:
    """An identification from its (title, data) blocks; blocks other than ASCII data are ignored."""
    ident = Identification([])
    for title, data in blocks:
        if title != ASCII_DATA:
            continue
        if is_coding_block(data):
            ident.coding, ident.workshop_code = parse_coding_block(data)
        else:
            ident.texts.append(ascii_text(data))
    return ident


def login_data(code: int, workshop_code: int) -> bytes:
    """The data of a Login (0x2B) block: the login code (two bytes) and the workshop code (three bytes)."""
    if not 0 <= code <= 0xFFFF:
        raise Kw1281Error(f'The login code is 0-65535, got {code}')
    if not 0 <= workshop_code <= 0xFFFFFF:
        raise Kw1281Error(f'The workshop code is 0-16777215, got {workshop_code}')
    return code.to_bytes(2, 'big') + workshop_code.to_bytes(3, 'big')


def describe_block(title: int, data: bytes) -> str:
    """One line for a block: its title and, where the layout is confirmed, its contents."""
    name = title_name(title)
    if title == ASCII_DATA:
        if is_coding_block(data):
            coding, workshop = parse_coding_block(data)
            return f'{name}: coding {coding:05d}, workshop code {workshop:05d}'
        more = ' (more on request)' if more_identification(data) else ''
        return f'{name}: "{ascii_text(data)}"{more}'
    if title == FAULT_CODES:
        codes, rest = parse_fault_codes(data)
        text = ', '.join(code.describe() for code in codes) or 'no fault codes'
        return f'{name}: {text}' + (f' | unparsed {format_hex(rest)}' if rest else '')
    if title == GROUP_RESPONSE:
        whole = len(data) - len(data) % 3
        cells = [f'formula 0x{data[i]:02X} a={data[i + 1]} b={data[i + 2]}' for i in range(0, whole, 3)]
        rest = data[whole:]
        return f'{name}: ' + '; '.join(cells) + (f' | unparsed {format_hex(rest)}' if rest else '')
    if title in (GROUP_READ, BASIC_SETTING) and len(data) == 1:
        return f'{name} group {data[0]}'
    if title == LOGIN and len(data) == 5:
        return f'{name}: code {int.from_bytes(data[:2], "big")}, workshop code {int.from_bytes(data[2:], "big"):05d}'
    if title == ACK and not data:
        return name
    return f'{name}' + (f': {format_hex(data)}' if data else '')


class Kw1281Decoder:
    """Passive decoder of KW1281 blocks as the `kline_raw` interface (`@kw1281`) presents them: tester requests and
    module blocks, with the identification text, fault codes and group values spelled out. Frames of other shapes
    are not described."""

    name = 'VW KW1281'

    def reset(self) -> None:
        pass

    def describe(self, msg: can.Message) -> Optional[str]:
        if not is_kw1281_frame(msg):
            return None
        data = bytes(msg.data)
        who = f'module 0x{frame_address(msg):02X}'
        direction = f'{who} →' if msg.is_rx else f'tester → {who}'
        wakeup = ' (after wake-up)' if is_wakeup_frame(msg) else ''
        return f'KW1281 {direction}{wakeup} {describe_block(data[0], data[1:])}'
