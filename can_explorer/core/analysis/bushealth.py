"""Bus health over time: error frames, error counters, error states and the bus load, sampled once per second.

Error frames are decoded with the SocketCAN layout (linux/can/error.h, a public kernel header): the identifier holds
the error classes, data byte 0 the bit where arbitration was lost, byte 1 the controller state, byte 2 the protocol
error type (and whether it happened while transmitting), byte 3 where in the frame it happened, byte 4 the
transceiver status and bytes 6 and 7 the transmit and receive error counters. Interfaces reporting the bus state
directly (python-can's `BusABC.state`) are used as well.

Each error is also tied to the identifier of the last frame on the bus before it: on a real bus the node sending a
broken frame usually shows up as the identifier that most often precedes the errors.
"""

from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional, Tuple

import can
import numpy as np

from can_explorer.core.bus.frames import format_key
from can_explorer.core.bus.frame_batch import ERROR, EXTENDED, FrameBatch

HISTORY_SECONDS = 3600
MAX_EVENTS = 500

# Error classes (identifier bits)
ERR_TX_TIMEOUT, ERR_LOSTARB, ERR_CRTL, ERR_PROT, ERR_TRX, ERR_ACK, ERR_BUSOFF, ERR_BUSERROR, ERR_RESTARTED, ERR_CNT = (
    1 << bit for bit in range(10)
)
ERROR_CLASSES = {
    ERR_TX_TIMEOUT: 'TX timeout',
    ERR_LOSTARB: 'lost arbitration',
    ERR_CRTL: 'controller problem',
    ERR_PROT: 'protocol violation',
    ERR_TRX: 'transceiver status',
    ERR_ACK: 'no acknowledgement',
    ERR_BUSOFF: 'bus off',
    ERR_BUSERROR: 'bus error',
    ERR_RESTARTED: 'controller restarted',
}
# Controller problems (data byte 1)
CONTROLLER_PROBLEMS = {
    0x01: 'RX buffer overflow',
    0x02: 'TX buffer overflow',
    0x04: 'RX error warning',
    0x08: 'TX error warning',
    0x10: 'RX error passive',
    0x20: 'TX error passive',
    0x40: 'back to error active',
}
# Protocol violations (data byte 2)
PROTOCOL_ERRORS = {
    0x01: 'single bit error',
    0x02: 'frame format error',
    0x04: 'bit stuffing error',
    0x08: 'unable to send dominant bit',
    0x10: 'unable to send recessive bit',
    0x20: 'bus overload',
    0x40: 'active error announcement',
    0x80: 'error while transmitting',
}

# Where in the frame a protocol error happened (data byte 3)
LOCATIONS = {
    0x03: 'start of frame',
    0x02: 'ID bits 28-21',
    0x06: 'ID bits 20-18',
    0x04: 'SRR bit',
    0x05: 'IDE bit',
    0x07: 'ID bits 17-13',
    0x0F: 'ID bits 12-5',
    0x0E: 'ID bits 4-0',
    0x0C: 'RTR bit',
    0x0D: 'reserved bit 1',
    0x09: 'reserved bit 0',
    0x0B: 'DLC',
    0x0A: 'data field',
    0x08: 'CRC sequence',
    0x18: 'CRC delimiter',
    0x19: 'ACK slot',
    0x1B: 'ACK delimiter',
    0x1A: 'end of frame',
    0x12: 'intermission',
}
CRC_LOCATIONS = frozenset((0x08, 0x18))
ACK_LOCATIONS = frozenset((0x19, 0x1B))
# Transceiver status (data byte 4)
TRANSCEIVER_STATUS = {
    0x04: 'CAN_H wire missing',
    0x05: 'CAN_H shorted to battery',
    0x06: 'CAN_H shorted to VCC',
    0x07: 'CAN_H shorted to ground',
    0x40: 'CAN_L wire missing',
    0x50: 'CAN_L shorted to battery',
    0x60: 'CAN_L shorted to VCC',
    0x70: 'CAN_L shorted to ground',
    0x80: 'CAN_L shorted to CAN_H',
}
# The error types an error frame is counted under, in display order
ERROR_TYPES = (
    'bit',
    'stuff',
    'form',
    'crc',
    'ack',
    'overload',
    'arbitration',
    'controller',
    'transceiver',
    'bus-off',
    'timeout',
    'other',
    'unspecified',
)
ERROR_TYPE_NAMES = {
    'bit': 'Bit error',
    'stuff': 'Stuff error',
    'form': 'Form error',
    'crc': 'CRC error',
    'ack': 'ACK error',
    'overload': 'Overload',
    'arbitration': 'Lost arbitration',
    'controller': 'Controller problem',
    'transceiver': 'Transceiver',
    'bus-off': 'Bus off',
    'timeout': 'TX timeout',
    'other': 'Other bus error',
    'unspecified': 'Type not reported',  # Interfaces and log formats without the SocketCAN error classes
}

STATES = ('active', 'warning', 'passive', 'bus-off')
STATE_RANK = {state: rank for rank, state in enumerate(STATES)}
WARNING_LIMIT, PASSIVE_LIMIT, BUS_OFF_LIMIT = 96, 128, 256


@dataclass(frozen=True)
class ErrorInfo:
    texts: Tuple[str, ...]
    state: Optional[str] = None  # State the frame reports, if any
    tec: Optional[int] = None
    rec: Optional[int] = None
    kinds: Tuple[str, ...] = ()  # Of ERROR_TYPES
    transmitting: Optional[bool] = None  # True: the error happened while this node transmitted; None: not reported
    location: Optional[str] = None  # Where in the frame (protocol errors), e.g. 'CRC sequence'
    arbitration_bit: Optional[int] = None  # Bit where arbitration was lost, when reported

    def describe(self) -> str:
        text = ', '.join(self.texts) or 'error frame'
        details = []
        if self.transmitting is not None:
            details.append('TX' if self.transmitting else 'RX')
        if self.location:
            details.append(f'at {self.location}')
        if self.arbitration_bit is not None:
            details.append(f'bit {self.arbitration_bit}')
        if details:
            text += f' [{", ".join(details)}]'
        if self.tec is not None:
            text += f' (TEC {self.tec}, REC {self.rec})'
        return text


def state_from_counters(tec: int, rec: int) -> str:
    worst = max(tec, rec)
    if tec >= BUS_OFF_LIMIT:
        return 'bus-off'
    if worst >= PASSIVE_LIMIT:
        return 'passive'
    if worst >= WARNING_LIMIT:
        return 'warning'
    return 'active'


def _protocol_kinds(kind_bits: int, location: int) -> List[str]:
    kinds = []
    if kind_bits & 0x19:  # Single bit error, unable to send a dominant or a recessive bit
        kinds.append('bit')
    if kind_bits & 0x04:
        kinds.append('stuff')
    if kind_bits & 0x02:
        kinds.append('form')
    if kind_bits & 0x20:
        kinds.append('overload')
    if location == 0x08 or (location in CRC_LOCATIONS and not kinds):
        kinds.append('crc')  # A wrong CRC is reported by its location; a form error at the delimiter stays a form error
    if location in ACK_LOCATIONS and not kinds:
        kinds.append('ack')
    return kinds or ['other']


def decode_error_frame(msg: can.Message) -> ErrorInfo:
    """What an error frame reports, in the SocketCAN layout."""
    classes = msg.arbitration_id
    data = bytes(msg.data).ljust(8, b'\x00')
    texts: List[str] = []
    kinds: List[str] = []
    state = None
    transmitting: Optional[bool] = None
    location: Optional[str] = None
    arbitration_bit: Optional[int] = None
    for bit, name in ERROR_CLASSES.items():
        if not classes & bit:
            continue
        if bit == ERR_LOSTARB:
            texts.append(name)
            kinds.append('arbitration')
            arbitration_bit = data[0] or None  # 0: unspecified
        elif bit == ERR_PROT:
            # Whether it happened while transmitting is shown as TX/RX, not as one of the texts
            texts += [text for flag, text in PROTOCOL_ERRORS.items() if data[2] & flag & 0x7F] or [name]
            kinds += _protocol_kinds(data[2], data[3])
            transmitting = bool(data[2] & 0x80)
            location = LOCATIONS.get(data[3])
            if data[3] in CRC_LOCATIONS and 'crc' in kinds and not data[2] & 0x3F:
                texts = [text for text in texts if text != name] + ['CRC error']
        elif bit == ERR_TRX:
            status = TRANSCEIVER_STATUS.get(data[4])
            texts.append(status or name)
            kinds.append('transceiver')
        elif bit == ERR_ACK:
            texts.append(name)
            kinds.append('ack')
            transmitting = True  # Only a transmitter waits for the acknowledgement
        elif bit == ERR_TX_TIMEOUT:
            texts.append(name)
            kinds.append('timeout')
            transmitting = True
        elif bit == ERR_BUSOFF:
            texts.append(name)
            kinds.append('bus-off')
        elif bit == ERR_CRTL:
            problems = [text for flag, text in CONTROLLER_PROBLEMS.items() if data[1] & flag]
            texts += problems or [name]
            if data[1] & 0x03:  # Buffer overflows; the warning/passive/active notices are state changes
                kinds.append('controller')
            if data[1] & 0x30:
                state = 'passive'
            elif data[1] & 0x0C:
                state = 'warning'
            elif data[1] & 0x40:
                state = 'active'
        else:
            texts.append(name)
    if classes & ERR_BUSERROR and not kinds:
        kinds.append('other')
    if not classes:  # An error frame without the SocketCAN classes (e.g. from an ASC log or a Vector interface)
        kinds.append('unspecified')
    if classes & ERR_BUSOFF:
        state = 'bus-off'
    elif classes & ERR_RESTARTED and state is None:
        state = 'active'
    tec = rec = None
    if classes & ERR_CNT:
        tec, rec = data[6], data[7]
        if state is None:
            state = state_from_counters(tec, rec)
    return ErrorInfo(
        tuple(texts),
        state,
        tec,
        rec,
        tuple(dict.fromkeys(kinds)),
        transmitting,
        location,
        arbitration_bit,
    )


@dataclass
class HealthSample:
    time: float  # Wall clock (seconds since the epoch)
    rx_rate: float
    tx_rate: float
    load: Optional[float]  # 0..1, None when the bitrate is unknown
    errors: int  # Error frames since the previous sample
    tec: Optional[int]
    rec: Optional[int]
    state: Optional[str]


@dataclass
class HealthEvent:
    time: float
    text: str
    state: Optional[str] = None
    kinds: Tuple[str, ...] = ()
    previous_id: str = ''  # The identifier of the last frame on the bus before the error ('' when unknown)


def format_identifier(can_id: int, extended: bool) -> str:
    return format_key(can_id, extended)


@dataclass
class BusHealth:
    samples: Deque[HealthSample] = field(default_factory=lambda: deque(maxlen=HISTORY_SECONDS))
    events: Deque[HealthEvent] = field(default_factory=lambda: deque(maxlen=MAX_EVENTS))
    error_frames: int = 0
    tec: Optional[int] = None
    rec: Optional[int] = None
    state: Optional[str] = None  # Current state; None while unknown
    transitions: Dict[str, int] = field(default_factory=dict)  # Times each state was entered
    error_types: Dict[str, int] = field(default_factory=dict)  # Error frames per type (ERROR_TYPES)
    error_directions: Dict[str, int] = field(default_factory=dict)  # 'tx' / 'rx': protocol errors by direction
    error_locations: Dict[str, int] = field(default_factory=dict)  # Protocol errors by location in the frame
    preceding_ids: Dict[str, int] = field(default_factory=dict)  # Errors by the identifier on the bus just before
    state_seconds: Dict[str, float] = field(default_factory=dict)  # Time spent in each state since the reset
    _errors_since_sample: int = 0
    _state_from_frames: bool = False  # The state comes from error frames, not from the interface
    _last_id: Optional[str] = None  # Identifier of the last frame that was not an error frame
    _last_sample_time: Optional[float] = None

    def on_message(self, msg: can.Message) -> None:
        """One frame; error frames are counted, the others only remembered as the frame before the next error."""
        if not msg.is_error_frame:
            self._last_id = format_identifier(msg.arbitration_id, msg.is_extended_id)
            return
        self._on_error(msg, self._last_id)

    def on_batch(self, batch: FrameBatch) -> None:
        """`on_message` with each frame of a batch, looking at the error frames only."""
        count = len(batch)
        if not count:
            return
        flags = batch.flags
        error = (flags & ERROR) != 0
        if error.any():
            # For each row, the latest row at or before it that is not an error frame (-1: none in this batch)
            positions = np.where(error, -1, np.arange(count))
            latest = np.maximum.accumulate(positions)
            ids, extended = batch.id, (flags & EXTENDED) != 0
            for row in np.flatnonzero(error).tolist():
                before = int(latest[row])
                previous = format_identifier(int(ids[before]), bool(extended[before])) if before >= 0 else self._last_id
                self._on_error(batch.message(row), previous)
        clean = np.flatnonzero(~error)
        if clean.size:
            row = int(clean[-1])
            self._last_id = format_identifier(int(batch.id[row]), bool(flags[row] & EXTENDED))

    def _on_error(self, msg: can.Message, previous_id: Optional[str]) -> None:
        info = decode_error_frame(msg)
        self.error_frames += 1
        self._errors_since_sample += 1
        if info.tec is not None:
            self.tec, self.rec = info.tec, info.rec
        for kind in info.kinds:
            self.error_types[kind] = self.error_types.get(kind, 0) + 1
        if info.transmitting is not None:
            direction = 'tx' if info.transmitting else 'rx'
            self.error_directions[direction] = self.error_directions.get(direction, 0) + 1
        if info.location:
            self.error_locations[info.location] = self.error_locations.get(info.location, 0) + 1
        if previous_id and info.kinds:  # State notices and counter reports are not errors of a frame
            self.preceding_ids[previous_id] = self.preceding_ids.get(previous_id, 0) + 1
        self.events.append(HealthEvent(msg.timestamp, info.describe(), info.state, info.kinds, previous_id or ''))
        if info.state is not None:
            self._set_state(info.state)
            self._state_from_frames = True

    def top_preceding_ids(self, count: int = 5) -> List[Tuple[str, int]]:
        """The identifiers most often on the bus just before an error, most first."""
        return sorted(self.preceding_ids.items(), key=lambda item: (-item[1], item[0]))[:count]

    def state_durations(self, seconds: Optional[int] = None) -> Dict[str, float]:
        """Seconds spent in each state: over the last `seconds` of samples, or since the reset without."""
        if seconds is None:
            return dict(self.state_seconds)
        samples = self.window(seconds)
        result: Dict[str, float] = {}
        for previous, sample in zip(samples, samples[1:], strict=False):
            state = previous.state or 'unknown'
            result[state] = result.get(state, 0.0) + max(0.0, sample.time - previous.time)
        return result

    def _set_state(self, state: Optional[str]) -> None:
        if state is not None and state != self.state:
            self.transitions[state] = self.transitions.get(state, 0) + 1
        self.state = state

    def sample(
        self, time: float, rx_rate: float, tx_rate: float, load: Optional[float], interface_state: Optional[str]
    ) -> HealthSample:
        """Record one second with the state the interface reports ('active', 'passive', 'error' for bus off).

        python-can reports 'active' for interfaces that do not know their state, so 'active' does not override a
        state reported by error frames; the error frames announce the return to error active themselves.
        """
        if interface_state == 'active' and self._state_from_frames:
            interface_state = None
        if interface_state is not None:
            self._state_from_frames = False
            state = {'error': 'bus-off'}.get(interface_state, interface_state)
            if state != self.state and self.state is not None:
                self.events.append(HealthEvent(time, f'Interface reports {state}', state))
            self._set_state(state)
        elif self.state is None and (self.samples or rx_rate or tx_rate):
            self._set_state('active')  # Frames flow without errors reported
        if self._last_sample_time is not None and self.state is not None:
            elapsed = max(0.0, time - self._last_sample_time)
            self.state_seconds[self.state] = self.state_seconds.get(self.state, 0.0) + elapsed
        self._last_sample_time = time
        sample = HealthSample(time, rx_rate, tx_rate, load, self._errors_since_sample, self.tec, self.rec, self.state)
        self._errors_since_sample = 0
        self.samples.append(sample)
        return sample

    def window(self, seconds: int) -> List[HealthSample]:
        if not self.samples:
            return []
        start = self.samples[-1].time - seconds
        return [sample for sample in self.samples if sample.time > start]

    def timeline(self, seconds: int) -> List[Dict[str, object]]:
        """Segments of equal state over the last `seconds`, as fractions of the window (0 = oldest)."""
        samples = self.window(seconds)
        if not samples:
            return []
        end = samples[-1].time
        start = end - seconds
        segments: List[Dict[str, object]] = []
        for sample in samples:
            state = sample.state or 'unknown'
            position = (sample.time - 1 - start) / seconds
            if segments and segments[-1]['state'] == state:
                segments[-1]['end'] = (sample.time - start) / seconds
            else:
                segments.append({'state': state, 'start': max(0.0, position), 'end': (sample.time - start) / seconds})
        return segments

    def reset(self) -> None:
        self.__init__()


def buckets(values: List[Optional[float]], size: int, combine=max) -> List[float]:
    """Values combined in groups of `size`, aligned to the newest value (max keeps error peaks visible).

    Missing values (None) are skipped; groups without any value are left out.
    """
    result: List[float] = []
    size = max(1, size)
    end = len(values)
    while end > 0:
        group = [value for value in values[max(0, end - size) : end] if value is not None]
        if group:
            result.append(combine(group))
        end -= size
    return result[::-1]
