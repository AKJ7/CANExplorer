"""Cycle-time checks against the signal database, node presence and database coverage.

A database states how often each cyclic message is sent (DBC ``GenMsgCycleTime``, the ARXML cyclic timing; cantools
reads both as ``Message.cycle_time``). Comparing that with the bus shows the commonest real-world fault, a message
that stops or comes late:

- ``missing``: not seen for longer than ``MISSING_FACTOR`` times its cycle (at least ``MIN_MISSING_AGE``), or never
  seen at all;
- ``late``: its latest interval was longer than ``LATE_FACTOR`` times its cycle;
- ``ok`` otherwise.

The nodes (ECUs) sending cyclic messages are ``absent`` when all their cyclic messages are missing, ``partial`` when
some are. LIN description files carry no cycle times (the schedule tables set the timing), so LIN frames are only
covered by the coverage figures.
"""

from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

OK, LATE, MISSING = 'ok', 'late', 'missing'
LATE_FACTOR = 1.5
MISSING_FACTOR = 3.0
MIN_MISSING_AGE = 0.5  # Seconds: the GUI's notion of "now" and the frame timestamps are a few refreshes apart
SILENT_FACTOR = 5.0  # An identifier is silent (greyed out) after this many of its cycles without a frame ...
MIN_SILENT_AGE = 1.0  # ... and at least this long
UNKNOWN_CYCLE_SILENT_AGE = 2.0  # Seconds, for identifiers seen only once

Key = Tuple[int, bool]  # (identifier, extended)


@dataclass(frozen=True)
class Expectation:
    """A cyclic message of the database."""

    frame_id: int
    extended: bool
    name: str
    cycle: float  # Seconds
    senders: Tuple[str, ...] = ()

    @property
    def key(self) -> Key:
        return self.frame_id, self.extended


def expectations(database) -> Dict[Key, Expectation]:
    """The cyclic messages of a signal database by (identifier, extended): those with a cycle time over 0."""
    if database is None or not hasattr(database, 'identifiers'):
        return {}
    result = {}
    for key, definition in database.identifiers().items():
        cycle = getattr(definition, 'cycle_time', None)  # Milliseconds
        if cycle:
            senders = tuple(getattr(definition, 'senders', None) or ())
            result[key] = Expectation(key[0], key[1], definition.name, cycle / 1000.0, senders)
    return result


def classify(cycle: float, age: Optional[float], last_interval: Optional[float]) -> str:
    """Status of a cyclic message with the expected `cycle` (seconds): `age` is the time since its last frame (None:
    never seen), `last_interval` the time between its last two frames (None with only one so far)."""
    if age is None or age > max(MISSING_FACTOR * cycle, MIN_MISSING_AGE):
        return MISSING
    if last_interval is not None and last_interval > LATE_FACTOR * cycle:
        return LATE
    return OK


def is_silent(age: Optional[float], cycle: Optional[float]) -> bool:
    """Whether an identifier has gone quiet: no frame for `SILENT_FACTOR` times its measured cycle (at least
    `MIN_SILENT_AGE`), or for `UNKNOWN_CYCLE_SILENT_AGE` when its cycle is unknown."""
    if age is None:
        return False
    if cycle is None or cycle <= 0:
        return age > UNKNOWN_CYCLE_SILENT_AGE
    return age > max(SILENT_FACTOR * cycle, MIN_SILENT_AGE)


def missing_keys(expected: Mapping[Key, Expectation], seen: Iterable[Key]) -> List[Key]:
    """The cyclic messages never seen, in identifier order."""
    seen = set(seen)
    return sorted((key for key in expected if key not in seen), key=lambda key: (key[1], key[0]))


@dataclass(frozen=True)
class NodeStatus:
    name: str
    state: str  # 'present', 'partial' or 'absent'
    messages: int  # Cyclic messages the node sends
    missing: Tuple[str, ...]  # Names of those missing

    @property
    def present(self) -> bool:
        return self.state == 'present'


def node_presence(
    expected: Mapping[Key, Expectation], last_times: Mapping[Key, float], now: Optional[float]
) -> List[NodeStatus]:
    """The presence of each node sending cyclic messages, from the time of each message's last frame. A node with
    all its cyclic messages missing is absent; absent nodes first, then by name."""
    by_node: Dict[str, List[Expectation]] = {}
    for expectation in expected.values():
        for sender in expectation.senders:
            by_node.setdefault(sender, []).append(expectation)
    result = []
    for name, messages in by_node.items():
        missing = []
        for expectation in messages:
            last = last_times.get(expectation.key)
            age = None if last is None or now is None else max(0.0, now - last)
            if classify(expectation.cycle, age, None) == MISSING:
                missing.append(expectation.name)
        state = 'absent' if len(missing) == len(messages) else 'partial' if missing else 'present'
        result.append(NodeStatus(name, state, len(messages), tuple(sorted(missing))))
    order = {'absent': 0, 'partial': 1, 'present': 2}
    return sorted(result, key=lambda status: (order[status.state], status.name))


@dataclass(frozen=True)
class Coverage:
    known_ids: int
    total_ids: int
    known_frames: int
    total_frames: int
    unknown: Tuple[Tuple[int, bool, int], ...]  # (identifier, extended, frames) the database does not know, most first

    @property
    def id_share(self) -> Optional[float]:
        return self.known_ids / self.total_ids if self.total_ids else None

    @property
    def traffic_share(self) -> Optional[float]:
        return self.known_frames / self.total_frames if self.total_frames else None


def coverage(ids: Sequence[int], extended: Sequence[bool], counts: Sequence[int], known: Iterable[Key]) -> Coverage:
    """How much of the traffic a database describes: identifiers seen (one entry per identifier and direction;
    both directions of an identifier count once) against the (identifier, extended) keys the database knows."""
    known = set(known)
    frames: Dict[Key, int] = {}
    for can_id, is_extended, count in zip(ids, extended, counts, strict=True):
        key = (int(can_id), bool(is_extended))
        frames[key] = frames.get(key, 0) + int(count)
    known_seen = [key for key in frames if key in known]
    unknown = sorted(
        ((key[0], key[1], count) for key, count in frames.items() if key not in known),
        key=lambda item: (-item[2], item[1], item[0]),
    )
    return Coverage(
        len(known_seen),
        len(frames),
        sum(frames[key] for key in known_seen),
        sum(frames.values()),
        tuple(unknown),
    )
