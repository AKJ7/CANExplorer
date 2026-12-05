"""VW BAP (Bedien- und Anzeigeprotokoll): the function protocol between the instrument cluster, infotainment, climate
and comfort units on the comfort and infotainment CAN of Volkswagen-group cars (PQ with 11-bit identifiers, MQB
with 29-bit ones). A passive decoder: it reassembles BAP messages and shows each one's logical control unit (LSG),
function and opcode, named from a label file you supply.

**Frame layout**, as four independent open implementations agree (norly/revag-bap, tmbinc/kisim, the
phnahes/can-bus-analyzer decoder, and MIGINC/BAP_RE's protocol notes):

- a 16-bit header — opcode (3 bits), LSG (6 bits), function (6 bits) — `0 OOO LLLL | LL FFFFFF`;
- a **single frame** has bit 7 of byte 0 clear: the header, then up to six payload bytes;
- a **long message** starts with `10CC NNNN NNNNNNNN` — a 2-bit channel (four messages in flight per identifier) and
  a 12-bit payload length — then the header and the first four payload bytes; **continuation frames** are
  `11CC SSSS` and up to seven more payload bytes. The header is not repeated.

**Only one source** (BAP_RE) says the low nibble of a continuation is a sequence counter from 0; the others ignore
it. It is checked here and a mismatch is *shown*, not used to drop the message. Opcode, LSG and function **names**
are not built in either: the only source naming opcodes (BAP_RE) disagrees with another (phnahes), and LSG and
function numbers are per car and per unit — so names come from the label file (see `BapLabels`).

**Which identifiers carry BAP** is per car too, and BAP frames have no signature of their own: with no `ids`, every
frame is decoded as BAP (choose this protocol for a BAP bus, or filter the trace); with `ids`, only those.

Not covered: what the payloads mean (per unit and function), and the LSG on MQB identifiers above 0x3F (the header
holds six bits; no source explains how larger LSG values are carried).
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

import can

from can_explorer.core.bus.frames import format_hex

LONG_FLAG = 0x80
CONTINUATION_FLAG = 0x40
MAX_SINGLE_PAYLOAD = 6
START_PAYLOAD = 4
MESSAGE_TIMEOUT = 2.0  # Between the frames of one long message (phnahes uses 2 s; BAP_RE 0.5 s, untested)
LABEL_FORMAT_VERSION = 1


class BapError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class BapHeader:
    opcode: int
    lsg: int
    function: int

    @classmethod
    def parse(cls, high: int, low: int) -> 'BapHeader':
        header = (high << 8) | low
        return cls((header >> 12) & 0x7, (header >> 6) & 0x3F, header & 0x3F)

    def encode(self) -> bytes:
        return (((self.opcode & 0x7) << 12) | ((self.lsg & 0x3F) << 6) | (self.function & 0x3F)).to_bytes(2, 'big')


@dataclass(frozen=True, slots=True)
class BapMessage:
    can_id: int
    extended: bool
    header: BapHeader
    payload: bytes
    channel: Optional[int] = None  # Long messages only
    frames: int = 1
    sequence_errors: int = 0
    timestamp: float = 0.0


@dataclass
class _Partial:
    header: BapHeader
    length: int
    payload: bytearray
    next_sequence: int = 0
    frames: int = 1
    sequence_errors: int = 0
    last: float = 0.0


def _hex_key(value: Any, what: str, limit: int) -> int:
    text = str(value).strip().lower().removeprefix('0x')
    try:
        number = int(text, 16)
    except ValueError:
        raise BapError(f'Invalid {what} {value!r}; use hex') from None
    if not 0 <= number <= limit:
        raise BapError(f'{what.capitalize()} {value!r} is out of range')
    return number


@dataclass
class BapLabels:
    """Names for BAP, from a JSON file you write (none are built in):

        {
          "version": 1,
          "ids": ["6DD", "17330710"],
          "opcodes": {"4": "Status"},
          "lsg": {"07": {"name": "Tyre pressure", "functions": {"14": "Pressures"}}}
        }

    `ids` (hex) are the identifiers that carry BAP; `opcodes` keys are 0-7; `lsg` and `functions` keys are hex."""

    ids: Set[int] = field(default_factory=set)
    opcodes: Dict[int, str] = field(default_factory=dict)
    lsg_names: Dict[int, str] = field(default_factory=dict)
    functions: Dict[Tuple[int, int], str] = field(default_factory=dict)
    path: Optional[Path] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> 'BapLabels':
        if not isinstance(data, Mapping):
            raise BapError('A BAP label file is a JSON object')
        version = data.get('version', LABEL_FORMAT_VERSION)
        if isinstance(version, bool) or not isinstance(version, int) or not 1 <= version <= LABEL_FORMAT_VERSION:
            raise BapError(f'Unsupported BAP label file version {version!r}; this CANExplorer reads version 1')
        labels = cls()
        labels.ids = {_hex_key(value, 'identifier', 0x1FFFFFFF) for value in data.get('ids') or []}
        for key, name in dict(data.get('opcodes') or {}).items():
            try:
                opcode = int(str(key), 10)
            except ValueError:
                raise BapError(f'Opcode keys are 0-7, got {key!r}') from None
            if not 0 <= opcode <= 7:
                raise BapError(f'Opcode keys are 0-7, got {key!r}')
            labels.opcodes[opcode] = str(name)
        for key, entry in dict(data.get('lsg') or {}).items():
            lsg = _hex_key(key, 'LSG', 0x3F)
            if not isinstance(entry, Mapping):
                raise BapError(f'LSG {key!r} must be an object with a "name" and "functions"')
            if entry.get('name'):
                labels.lsg_names[lsg] = str(entry['name'])
            for function_key, name in dict(entry.get('functions') or {}).items():
                labels.functions[(lsg, _hex_key(function_key, 'function', 0x3F))] = str(name)
        return labels

    @classmethod
    def load(cls, path: str | Path) -> 'BapLabels':
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as e:
            raise BapError(f'Cannot read the BAP label file {path.name}: {e}') from None
        labels = cls.from_dict(data)
        labels.path = path
        return labels

    def describe(self, header: BapHeader) -> str:
        lsg = f'LSG 0x{header.lsg:02X}'
        if header.lsg in self.lsg_names:
            lsg = f'{self.lsg_names[header.lsg]} ({lsg})'
        function = f'fn 0x{header.function:02X}'
        name = self.functions.get((header.lsg, header.function))
        if name:
            function = f'{name} ({function})'
        opcode = f'op {header.opcode}'
        if header.opcode in self.opcodes:
            opcode = f'{self.opcodes[header.opcode]} ({opcode})'
        return f'{lsg} · {function} · {opcode}'


NO_LABELS = BapLabels()


class BapReassembler:
    """Turns frames into BAP messages: single frames at once, long messages when their last continuation arrives.
    `feed` returns (description of the frame, the message completed by it or None)."""

    def __init__(self, labels: BapLabels = NO_LABELS, timeout: float = MESSAGE_TIMEOUT):
        self.labels, self.timeout = labels, timeout
        self._partials: Dict[Tuple[int, bool, int], _Partial] = {}

    def reset(self) -> None:
        self._partials.clear()

    def _complete(self, msg: can.Message, key, partial: _Partial) -> BapMessage:
        del self._partials[key]
        return BapMessage(
            msg.arbitration_id,
            msg.is_extended_id,
            partial.header,
            bytes(partial.payload[: partial.length]),
            key[2],
            partial.frames,
            partial.sequence_errors,
            msg.timestamp,
        )

    def _text(self, message: BapMessage) -> str:
        text = f'BAP {self.labels.describe(message.header)}'
        if message.channel is not None:
            text += f' [{len(message.payload)} B in {message.frames} frames, ch {message.channel}]'
        text += f': {format_hex(message.payload)}' if message.payload else ': (no data)'
        if message.sequence_errors:
            text += f' | {message.sequence_errors} sequence mismatch(es)'
        return text

    def feed(self, msg: can.Message) -> Tuple[Optional[str], Optional[BapMessage]]:
        data = bytes(msg.data)
        if msg.is_error_frame or msg.is_remote_frame or not data:
            return None, None
        first = data[0]
        if not first & LONG_FLAG:
            if len(data) < 2:
                return 'BAP: frame too short for a header', None
            message = BapMessage(
                msg.arbitration_id,
                msg.is_extended_id,
                BapHeader.parse(data[0], data[1]),
                data[2:],
                timestamp=msg.timestamp,
            )
            return self._text(message), message
        channel = (first >> 4) & 0x3
        key = (msg.arbitration_id, msg.is_extended_id, channel)
        if not first & CONTINUATION_FLAG:
            if len(data) < 4:
                return f'BAP start ch {channel}: frame too short', None
            length = ((first & 0x0F) << 8) | data[1]
            partial = _Partial(BapHeader.parse(data[2], data[3]), length, bytearray(data[4:]), last=msg.timestamp)
            replaced = ' (the unfinished message on this channel was dropped)' if key in self._partials else ''
            self._partials[key] = partial
            if len(partial.payload) >= length:
                message = self._complete(msg, key, partial)
                return self._text(message) + replaced, message
            return (
                f'BAP start ch {channel}: {self.labels.describe(partial.header)}, {length} B, '
                f'{len(partial.payload)} so far{replaced}'
            ), None
        partial = self._partials.get(key)
        sequence = first & 0x0F
        if partial is None:
            return f'BAP continuation ch {channel} #{sequence} without a start', None
        if msg.timestamp and partial.last and msg.timestamp - partial.last > self.timeout:
            del self._partials[key]
            return f'BAP continuation ch {channel} #{sequence}: the message timed out and was dropped', None
        note = ''
        if sequence != partial.next_sequence:
            partial.sequence_errors += 1
            note = f' (sequence {sequence}, expected {partial.next_sequence})'
        partial.next_sequence = (sequence + 1) & 0x0F
        partial.payload.extend(data[1:])
        partial.frames += 1
        partial.last = msg.timestamp
        if len(partial.payload) >= partial.length:
            message = self._complete(msg, key, partial)
            return self._text(message) + note, message
        return f'BAP continuation ch {channel} #{sequence}: {len(partial.payload)} of {partial.length} B{note}', None


class BapDecoder:
    """Passive BAP decoder; `ids` restricts it to the identifiers that carry BAP (default: every frame)."""

    name = 'VW BAP'

    def __init__(self, ids: Optional[Iterable[int]] = None, labels: Optional[BapLabels] = None):
        self.labels = labels or NO_LABELS
        chosen = set(ids) if ids is not None else set(self.labels.ids)
        self.ids: Optional[Set[int]] = chosen or None
        self._reassembler = BapReassembler(self.labels)

    def reset(self) -> None:
        self._reassembler.reset()

    def describe(self, msg: can.Message) -> Optional[str]:
        if self.ids is not None and msg.arbitration_id not in self.ids:
            return None
        return self._reassembler.feed(msg)[0]


def messages(frames: Iterable[can.Message], ids: Optional[Iterable[int]] = None, labels: BapLabels = NO_LABELS):
    """The BAP messages reassembled from frames (on `ids`, or every frame)."""
    wanted = set(ids) if ids else None
    reassembler = BapReassembler(labels)
    for frame in frames:
        if wanted is not None and frame.arbitration_id not in wanted:
            continue
        message = reassembler.feed(frame)[1]
        if message is not None:
            yield message


def summarize(found: Iterable[BapMessage], labels: BapLabels = NO_LABELS) -> List[Dict[str, Any]]:
    """One row per LSG and function seen: names (from the labels), message count, opcodes, identifiers, the last
    payload — for finding out what a car's units do."""
    rows: Dict[Tuple[int, int], Dict[str, Any]] = {}
    for message in found:
        key = (message.header.lsg, message.header.function)
        row = rows.setdefault(
            key,
            {
                'lsg': f'{key[0]:02X}',
                'function': f'{key[1]:02X}',
                'name': labels.describe(message.header).rsplit(' · ', 1)[0],
                'count': 0,
                'opcodes': set(),
                'ids': set(),
                'longest': 0,
            },
        )
        row['count'] += 1
        row['opcodes'].add(message.header.opcode)
        row['ids'].add(f'{message.can_id:08X}' if message.extended else f'{message.can_id:03X}')
        row['longest'] = max(row['longest'], len(message.payload))
        row['last_payload'] = format_hex(message.payload)
    result = []
    for key in sorted(rows):
        row = rows[key]
        row['opcodes'] = sorted(row['opcodes'])
        row['ids'] = sorted(row['ids'])
        result.append(row)
    return result


def label_skeleton(rows: List[Dict[str, Any]], labels: BapLabels = NO_LABELS) -> Dict[str, Any]:
    """A label file listing the identifiers, LSGs and functions of a summary, with the names known so far and ""
    for the rest — to fill in and load back."""
    ids = sorted({identifier for row in rows for identifier in row['ids']})
    lsgs: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        lsg, function = int(row['lsg'], 16), int(row['function'], 16)
        entry = lsgs.setdefault(row['lsg'], {'name': labels.lsg_names.get(lsg, ''), 'functions': {}})
        entry['functions'][row['function']] = labels.functions.get((lsg, function), '')
    opcodes = {str(opcode): name for opcode, name in sorted(labels.opcodes.items())}
    return {'version': LABEL_FORMAT_VERSION, 'ids': ids, 'opcodes': opcodes, 'lsg': lsgs}
