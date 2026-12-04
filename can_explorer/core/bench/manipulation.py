"""Fault injection: manipulation rules that change the frames CANExplorer sends on a connection, to test how ECUs
react to a broken network.

A **ManipulationRule** selects frames by the display filter syntax (`100`, `100-1FF ext`) or a database message
name, optionally only every n-th matching frame or with a probability, and applies one action:

- `drop` — the frame is not sent;
- `delay` — sent `delay` seconds later (a random time up to `delay_max` when given);
- `min_cycle` — at most one frame per identifier every `cycle` seconds (a longer cycle time); the others are dropped;
- `burst` — sent `count` times, `gap` seconds apart;
- `duplicate` — sent `count` times at once;
- `reorder` — `window` frames are held and sent in reverse order;
- `set_signal`, `offset_signal`, `freeze_signal` — a signal set to `value`, offset by `value`, or frozen at the first
  value the rule saw (needs the database);
- `flip_bits` — the `bits` (bit 0 is the least significant bit of byte 0) are inverted;
- `set_dlc` — the frame is sent with `dlc` bytes (cut or padded with zeros; CAN FD lengths for FD frames).

Rules have **triggers**: they start `start_after` seconds after being added, or when a frame matches
`start_condition` (the trigger condition syntax of core/trace/conditions.py), and stop after `duration` seconds or
when a frame matches `stop_condition`. Each rule counts the frames it matched and changed.

A **Manipulator** holds the rules of a connection and is set on its `BusSession` (`session.set_manipulator`): every
frame the application sends on that connection — restbus, gateway, simulation nodes, transmit list, test scripts —
goes through it. Frames the hardware repeats by itself (hardware-timed periodic transmissions) do not: the restbus
times its frames in software while a manipulator is set. Randomness is seeded, so a failing run can be repeated, and
the manipulator keeps a log of what it changed (time, rule, action, identifier) to line up with the trace.

Qt-free.
"""

import random
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import can

from can_explorer.core.trace.conditions import ConditionError, condition_matcher
from can_explorer.core.trace.filters import MessageFilter

DROP, DELAY, MIN_CYCLE, BURST, DUPLICATE, REORDER = 'drop', 'delay', 'min_cycle', 'burst', 'duplicate', 'reorder'
SET_SIGNAL, OFFSET_SIGNAL, FREEZE_SIGNAL, FLIP_BITS, SET_DLC = (
    'set_signal',
    'offset_signal',
    'freeze_signal',
    'flip_bits',
    'set_dlc',
)
ACTIONS = (
    DROP,
    DELAY,
    MIN_CYCLE,
    BURST,
    DUPLICATE,
    REORDER,
    SET_SIGNAL,
    OFFSET_SIGNAL,
    FREEZE_SIGNAL,
    FLIP_BITS,
    SET_DLC,
)
SIGNAL_ACTIONS = (SET_SIGNAL, OFFSET_SIGNAL, FREEZE_SIGNAL)
CAN_FD_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
LOG_SIZE = 10_000

Scheduled = Tuple[float, can.Message]  # (seconds from now, frame)


class ManipulationError(ValueError):
    """A rule that cannot work: unknown action, bad parameters, unknown message or signal."""


def _copy(msg: can.Message, data: Optional[bytes] = None, dlc: Optional[int] = None) -> can.Message:
    payload = bytes(msg.data) if data is None else data
    return can.Message(
        arbitration_id=msg.arbitration_id,
        is_extended_id=msg.is_extended_id,
        is_fd=msg.is_fd,
        bitrate_switch=msg.bitrate_switch,
        is_remote_frame=msg.is_remote_frame,
        dlc=dlc if dlc is not None else (msg.dlc if msg.is_remote_frame else len(payload)),
        data=None if msg.is_remote_frame else payload,
        channel=msg.channel,
    )


@dataclass
class ManipulationRule:
    """One manipulation; see the module docstring for the actions and their parameters."""

    name: str
    action: str
    selector: str = ''  # Display filter terms or a database message name; '' matches every frame
    every: int = 0  # Only every n-th matching frame (0 or 1: each)
    probability: float = 1.0  # Of a matching frame being changed
    delay: float = 0.0
    delay_max: Optional[float] = None
    cycle: float = 0.0
    count: int = 2
    gap: float = 0.001
    window: int = 2
    signal: str = ''
    value: float = 0.0
    bits: List[int] = field(default_factory=list)
    dlc: int = 8
    start_after: float = 0.0
    duration: Optional[float] = None
    start_condition: str = ''
    stop_condition: str = ''
    enabled: bool = True
    matched: int = 0
    applied: int = 0

    def __post_init__(self) -> None:
        self.check()
        self._filter: Optional[MessageFilter] = None
        self._armed_at: Optional[float] = None
        self._started_at: Optional[float] = None  # When it became active (time or start condition)
        self._stopped = False
        self._seen = 0
        self._frozen: Dict[Tuple[int, bool], Any] = {}
        self._held: List[can.Message] = []
        self._last: Dict[Tuple[int, bool], float] = {}
        self._start_matcher: Optional[Callable[[can.Message], bool]] = None
        self._stop_matcher: Optional[Callable[[can.Message], bool]] = None

    def check(self) -> None:
        if self.action not in ACTIONS:
            raise ManipulationError(f'Unknown action {self.action!r}; one of {", ".join(ACTIONS)}')
        if not 0 <= self.probability <= 1:
            raise ManipulationError('The probability is between 0 and 1')
        if self.every < 0 or self.start_after < 0 or (self.duration is not None and self.duration < 0):
            raise ManipulationError('every, start_after and duration cannot be negative')
        if self.action == DELAY and (self.delay < 0 or (self.delay_max is not None and self.delay_max < self.delay)):
            raise ManipulationError('A delay is at least 0, and delay_max at least the delay')
        if self.action == MIN_CYCLE and not self.cycle > 0:
            raise ManipulationError('min_cycle needs a cycle time greater than 0')
        if self.action in (BURST, DUPLICATE) and self.count < 1:
            raise ManipulationError(f'{self.action} needs a count of at least 1')
        if self.action == REORDER and self.window < 2:
            raise ManipulationError('reorder needs a window of at least 2 frames')
        if self.action in SIGNAL_ACTIONS and not self.signal:
            raise ManipulationError(f'{self.action} needs a signal name')
        if self.action == FLIP_BITS and (not self.bits or any(bit < 0 or bit >= 512 for bit in self.bits)):
            raise ManipulationError('flip_bits needs bit positions from 0 to 511')
        if self.action == SET_DLC and not 0 <= self.dlc <= 64:
            raise ManipulationError('set_dlc takes 0 to 64 bytes')

    # Selection

    def _message_definition(self, database):
        if database is None:
            return None
        messages = database.messages() if callable(getattr(database, 'messages', None)) else database.messages
        return next((message for message in messages if message.name == self.selector), None)

    def selects(self, msg: can.Message, database) -> bool:
        if not self.selector:
            return True
        definition = self._message_definition(database) if self.selector[:1].isalpha() else None
        if definition is not None:
            return (msg.arbitration_id, msg.is_extended_id) == (definition.frame_id, definition.is_extended_frame)
        if self._filter is None:
            try:
                self._filter = MessageFilter.parse(self.selector)
            except ValueError as e:
                raise ManipulationError(f'{self.name}: {self.selector!r} is neither a message nor a filter: {e}') from e
        return self._filter.matches(msg)

    # Triggers

    def arm(self, now: float, database: Callable[[], Any]) -> None:
        self._armed_at = now
        self._started_at = None if self.start_condition else now + self.start_after
        self._stopped = False
        try:
            self._start_matcher = condition_matcher(self.start_condition, database) if self.start_condition else None
            self._stop_matcher = condition_matcher(self.stop_condition, database) if self.stop_condition else None
        except ConditionError as e:
            raise ManipulationError(f'{self.name}: {e}') from e

    def observe(self, msg: can.Message, now: float) -> None:
        """Check the start and stop conditions against a frame on the bus."""
        if self._stopped:
            return
        try:
            if self._started_at is None and self._start_matcher is not None and self._start_matcher(msg):
                self._started_at = now + self.start_after
            if self._stop_matcher is not None and self._stop_matcher(msg) and self.active(now):
                self._stopped = True
        except Exception:  # noqa: BLE001 - a condition that cannot be evaluated on this frame is false
            pass

    def active(self, now: float) -> bool:
        if not self.enabled or self._stopped or self._started_at is None or now < self._started_at:
            return False
        if self.duration is not None and now >= self._started_at + self.duration:
            self._stopped = True
            return False
        return True

    @property
    def state(self) -> str:
        if not self.enabled:
            return 'disabled'
        if self._stopped:
            return 'stopped'
        if self._started_at is None:
            return 'waiting for its start condition'
        return 'armed'

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data.pop('matched')
        data.pop('applied')
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'ManipulationRule':
        known = set(cls.__dataclass_fields__) - {'matched', 'applied'}
        return cls(**{key: value for key, value in data.items() if key in known})


class Manipulator:
    """The manipulation rules of one connection; `process` turns a frame to send into the frames actually sent."""

    def __init__(
        self,
        database: Callable[[], Any] = lambda: None,
        seed: Optional[int] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.database = database
        self.seed = seed
        self.random = random.Random(seed)
        self.clock = clock
        self.rules: List[ManipulationRule] = []
        self.log: Deque[Tuple[float, str, str, int]] = deque(maxlen=LOG_SIZE)  # (Unix time, rule, action, id)
        self.on_event: Optional[Callable[[Tuple[float, str, str, int]], None]] = None  # Each log entry, as added

    @property
    def active(self) -> bool:
        """Whether any rule may change frames (the GUI shows its warning while this is true)."""
        return any(rule.enabled and rule.state != 'stopped' for rule in self.rules)

    def add(self, rule: ManipulationRule) -> ManipulationRule:
        if rule.action in SIGNAL_ACTIONS:
            definition = rule._message_definition(self.database())
            if definition is None:
                raise ManipulationError(f'{rule.name}: signal actions need a database message name as selector')
            try:
                definition.get_signal_by_name(rule.signal)
            except KeyError:
                raise ManipulationError(f'{rule.name}: {rule.selector} has no signal {rule.signal!r}') from None
        if rule.selector and not rule.selector[:1].isalpha():
            rule.selects(can.Message(), None)  # Raises for a bad filter now, not on the first frame
        rule.arm(self.clock(), self.database)
        self.rules.append(rule)
        return rule

    def remove(self, name: str) -> List[can.Message]:
        """Remove a rule; returns the frames it was holding (reorder), to be sent now."""
        held = []
        for rule in [rule for rule in self.rules if rule.name == name]:
            held += rule._held
            rule._held = []
            self.rules.remove(rule)
        return held

    def clear(self) -> List[can.Message]:
        held = [msg for rule in self.rules for msg in rule._held]
        self.rules.clear()
        return held

    def reseed(self, seed: Optional[int]) -> None:
        self.seed = seed
        self.random = random.Random(seed)

    def observe(self, msg: can.Message) -> None:
        now = self.clock()
        for rule in self.rules:
            if rule.start_condition or rule.stop_condition:
                rule.observe(msg, now)

    def process(self, msg: can.Message) -> List[Scheduled]:
        """The frames to send instead of `msg`, each with a delay in seconds (empty: dropped)."""
        now = self.clock()
        frames: List[Scheduled] = [(0.0, msg)]
        database = self.database()
        for rule in self.rules:
            if not rule.active(now):
                continue
            result: List[Scheduled] = []
            for delay, frame in frames:
                if not rule.selects(frame, database):
                    result.append((delay, frame))
                    continue
                rule.matched += 1
                rule._seen += 1
                if (rule.every > 1 and rule._seen % rule.every) or (
                    rule.probability < 1 and self.random.random() >= rule.probability
                ):
                    result.append((delay, frame))
                    continue
                changed = self._apply(rule, delay, frame, now, database)
                if changed is not None:
                    rule.applied += 1
                    event = (time.time(), rule.name, rule.action, frame.arbitration_id)
                    self.log.append(event)
                    if self.on_event is not None:
                        self.on_event(event)
                    result.extend(changed)
                else:
                    result.append((delay, frame))
            frames = result
        return frames

    def _apply(self, rule, delay: float, msg: can.Message, now: float, database) -> Optional[List[Scheduled]]:
        """The frames replacing `msg` (None: rule not applicable to this frame, sent unchanged)."""
        action = rule.action
        if action == DROP:
            return []
        if action == DELAY:
            extra = rule.delay if rule.delay_max is None else self.random.uniform(rule.delay, rule.delay_max)
            return [(delay + extra, msg)]
        if action == MIN_CYCLE:
            key = (msg.arbitration_id, msg.is_extended_id)
            last = rule._last.get(key)
            if last is not None and now - last < rule.cycle:
                return []
            rule._last[key] = now
            return None if last is None else [(delay, msg)]
        if action == BURST:
            return [(delay + index * rule.gap, _copy(msg)) for index in range(rule.count)]
        if action == DUPLICATE:
            return [(delay, _copy(msg)) for _ in range(rule.count)]
        if action == REORDER:
            rule._held.append(msg)
            if len(rule._held) < rule.window:
                return []
            held, rule._held = rule._held, []
            return [(delay, frame) for frame in reversed(held)]
        if action == FLIP_BITS:
            data = bytearray(msg.data)
            for bit in rule.bits:
                if bit // 8 < len(data):
                    data[bit // 8] ^= 1 << (bit % 8)
            return [(delay, _copy(msg, bytes(data)))]
        if action == SET_DLC:
            if msg.is_fd:
                length = next((size for size in CAN_FD_LENGTHS if size >= rule.dlc), 64)
            else:
                length = min(rule.dlc, 8)
            data = bytes(msg.data)[:length].ljust(length, b'\x00')
            return [(delay, _copy(msg, data))]
        return self._signal(rule, delay, msg, database)

    def _signal(self, rule, delay: float, msg: can.Message, database) -> Optional[List[Scheduled]]:
        definition = rule._message_definition(database)
        if definition is None:
            return None
        try:
            values = definition.decode(bytes(msg.data), decode_choices=False, allow_truncated=True)
        except Exception:  # noqa: BLE001 - a frame that does not decode is sent as it is
            return None
        key = (msg.arbitration_id, msg.is_extended_id)
        if rule.action == SET_SIGNAL:
            values[rule.signal] = rule.value
        elif rule.action == OFFSET_SIGNAL:
            values[rule.signal] = values[rule.signal] + rule.value
        else:
            values[rule.signal] = rule._frozen.setdefault(key, values[rule.signal])
        try:
            data = definition.encode(values, strict=False)
        except Exception:  # noqa: BLE001 - e.g. a value outside the signal's bits
            return None
        if len(data) < len(msg.data):
            data = data + bytes(msg.data)[len(data) :]
        return [(delay, _copy(msg, data))]

    def to_dict(self) -> Dict[str, Any]:
        return {'seed': self.seed, 'rules': [rule.to_dict() for rule in self.rules]}

    def apply(self, config: Dict[str, Any]) -> List[str]:
        """Replace the rules with a saved configuration; returns the problems (rules skipped)."""
        problems = []
        self.clear()
        self.reseed(config.get('seed'))
        for entry in config.get('rules', []):
            try:
                self.add(ManipulationRule.from_dict(entry))
            except (ManipulationError, TypeError) as e:
                problems.append(f'Rule {entry.get("name")}: {e}')
        return problems

    def report(self) -> List[Dict[str, Any]]:
        return [
            {
                'name': rule.name,
                'action': rule.action,
                'selector': rule.selector,
                'state': rule.state,
                'enabled': rule.enabled,
                'matched': rule.matched,
                'applied': rule.applied,
            }  # fmt: skip
            for rule in self.rules
        ]
