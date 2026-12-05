"""More freshness value managers for SecOC (see core/security/secoc_check.py for the FreshnessManager protocol),
and choosing one per secured PDU.

From the AUTOSAR SecOC specification (SWS SecureOnboardCommunication R23-11, Annex A — application hints, not
normative):

- **Multi FV management master method** (§11.4, figure 20, table 2): every sender ECU is the FV management master of
  the secured PDUs it sends and sends its own TripResetSyncMsg; a receiver keeps the trip and reset counters of each
  sender it listens to. `MultiMasterTripResetFreshness` keeps one `TripResetFreshness` (the single-master scheme,
  already built in) per synchronisation message, for the PDUs that master manages.
- **Complete freshness value** (§11.5, figure 30, tables 13-15, figure 31): trip counter | message counter, sent in
  full (SecOCFreshnessValueLength = SecOCFreshnessValueTruncLength), so no synchronisation message and no reset
  counter. `CompleteFreshness`: the sender's latest trip counter (initial 1; incremented at start, wake-up, reset,
  ignition on — `new_trip()`; back to the initial value after its maximum), the message counter per PDU (table 15,
  fixed at its maximum); the receiver accepts a value bigger than the previous one, skips the check across the trip
  counter's wrap within ClearAcceptanceWindow, and optionally accepts out-of-sequence values (§11.5.3.3:
  specification 1, a list of ReceivedFreshnessValueListSize values; specification 2, FreshnessValueToleranceWindow).
- `TripResetMaster`: the FV management master's side of §11.4.3 (trip counter at start-up, reset counter every
  ResetCycle), to send TripResetSyncMsg from CANExplorer (a bench acting as the master, or a sender in the
  multi-master method).

`PerPduFreshness` routes each PDU to its manager; `REGISTRY` holds the named managers the Security Manager offers
(built-ins, and those security add-ons supply through `freshness_managers()`).
"""

from dataclasses import dataclass, field, replace
from typing import Callable, Dict, Hashable, List, Mapping, Optional, Sequence, Tuple

from can_explorer.core.security.secoc_check import (
    CounterFreshness,
    FreshnessManager,
    SecOcConfig,
    SecOcError,
    TripResetConfig,
    TripResetFreshness,
)


def _key(config: SecOcConfig) -> Hashable:
    return config.data_id if config.data_id is not None else config.pdu


def _candidates(manager, config: SecOcConfig, truncated: int) -> List[Tuple[int, bool]]:
    if hasattr(manager, 'candidates'):
        return manager.candidates(config, truncated)
    return [manager.received(config, truncated)]


def describe_value(manager, config: SecOcConfig, value: int) -> str:
    """The manager's reading of a freshness value (e.g. its counters), '' when it has none."""
    describe = getattr(manager, 'describe', None)
    if not callable(describe):
        return ''
    try:
        return str(describe(config, value) or '')
    except Exception:  # noqa: BLE001 - a description must never break a check
        return ''


# --- §11.4, multi FV management master method ---


class MultiMasterTripResetFreshness:
    """Trip/reset freshness with several FV management masters: `masters` maps each master's synchronisation PDU
    (TripResetSyncMsg) to the secured PDUs it manages; each group keeps its own trip and reset counters."""

    def __init__(self, config: TripResetConfig, masters: Mapping[str, Sequence[str]]):
        if not masters:
            raise SecOcError('The multi-master method needs at least one synchronisation PDU with its PDUs')
        self.config = config
        self.masters: Dict[str, TripResetFreshness] = {}
        self._group: Dict[str, str] = {}
        for sync_pdu, pdus in masters.items():
            self.masters[sync_pdu] = TripResetFreshness(replace(config, sync_pdu=sync_pdu))
            for pdu in pdus:
                if pdu in self._group and self._group[pdu] != sync_pdu:
                    raise SecOcError(f'{pdu} is managed by two masters ({self._group[pdu]} and {sync_pdu})')
                self._group[pdu] = sync_pdu

    def manager(self, config: SecOcConfig) -> TripResetFreshness:
        if config.pdu in self.masters:
            return self.masters[config.pdu]
        sync_pdu = self._group.get(config.pdu)
        if sync_pdu is None:
            raise SecOcError(f'{config.pdu} is not assigned to an FV management master (synchronisation PDU)')
        return self.masters[sync_pdu]

    @property
    def synchronised(self) -> Dict[str, bool]:
        return {sync_pdu: manager.synchronised for sync_pdu, manager in self.masters.items()}

    def reset(self) -> None:
        for manager in self.masters.values():
            manager.reset()

    def candidates(self, config: SecOcConfig, truncated: int) -> List[Tuple[int, bool]]:
        return self.manager(config).candidates(config, truncated)

    def received(self, config: SecOcConfig, truncated: int) -> Tuple[int, bool]:
        return self.manager(config).received(config, truncated)

    def accepted(self, config: SecOcConfig, value: int) -> Optional[int]:
        return self.manager(config).accepted(config, value)

    def next_value(self, config: SecOcConfig) -> int:
        return self.manager(config).next_value(config)

    def describe(self, config: SecOcConfig, value: int) -> str:
        return describe_trip_reset(self.manager(config), config, value)


def describe_trip_reset(manager: TripResetFreshness, config: SecOcConfig, value: int) -> str:
    return manager.describe(config, value)


class TripResetMaster:
    """The FV management master (§11.4.3): the trip counter (kept by the caller in non-volatile memory: `trip`,
    incremented by `start()`; back to the initial value after its maximum) and the reset counter (initial value at
    start, incremented by `tick()` every ResetCycle). `sync_value()` is the full freshness value of the next
    TripResetSyncMsg (trip counter | reset counter)."""

    def __init__(self, config: TripResetConfig, trip: int = 0):
        self.config = config
        self.trip = trip
        self.reset_counter = 0

    def start(self) -> int:
        """Start-up, wake-up or reset: a new trip (stored by the caller), the reset counter back to its initial
        value. Returns the new trip counter."""
        c = self.config
        self.trip = c.trip_initial if self.trip >= (1 << c.trip_bits) - 1 else max(self.trip + 1, c.trip_initial)
        self.reset_counter = 0
        return self.trip

    def tick(self) -> int:
        """ResetCycle elapsed: the next reset counter (it stays at its maximum)."""
        self.reset_counter = min(self.reset_counter + 1, (1 << self.config.reset_bits) - 1)
        return self.reset_counter

    def sync_value(self) -> int:
        return (self.trip << self.config.reset_bits) | self.reset_counter


# --- §11.5, complete freshness value ---


SPECIFICATIONS = ('', 'list', 'window')  # In-sequence only; §11.5.3.3 specification 1 (list) or 2 (window)


@dataclass(frozen=True)
class CompleteFreshnessConfig:
    trip_bits: int = 24
    message_bits: int = 40
    clear_acceptance_window: int = 0
    trip_initial: int = 1  # The sender's initial trip counter (the receiver starts from 0)
    out_of_sequence: str = ''  # '' (in sequence), 'list' (specification 1) or 'window' (specification 2)
    list_size: int = 16  # ReceivedFreshnessValueListSize, 1-255 ('list')
    tolerance_window: int = 16  # FreshnessValueToleranceWindow, 0-255 ('window')

    def __post_init__(self):
        if not 0 < self.trip_bits <= 24 or not 0 < self.message_bits <= 48:
            raise SecOcError('The trip counter has 1 to 24 bits and the message counter 1 to 48')
        if self.full_bits > 64:
            raise SecOcError('The freshness value (trip + message counter) has at most 64 bits')
        if self.out_of_sequence not in SPECIFICATIONS:
            raise SecOcError("Out-of-sequence acceptance is '', 'list' or 'window'")
        if not 1 <= self.list_size <= 255 or not 0 <= self.tolerance_window <= 255:
            raise SecOcError('ReceivedFreshnessValueListSize is 1-255 and FreshnessValueToleranceWindow 0-255')

    @property
    def full_bits(self) -> int:
        return self.trip_bits + self.message_bits


@dataclass
class _Received:
    previous: Optional[int] = None  # The previously received value (in-sequence mode: the reference)
    values: List[int] = field(default_factory=list)  # The list of previously-received values (out of sequence)


class CompleteFreshness:
    """§11.5: trip counter | message counter, transmitted in full."""

    def __init__(self, config: CompleteFreshnessConfig, trip: Optional[int] = None):
        self.config = config
        self.trip = config.trip_initial if trip is None else trip  # The sender's latest trip counter
        self._sent: Dict[Hashable, Tuple[int, int]] = {}
        self._received: Dict[Hashable, _Received] = {}

    def reset(self) -> None:
        """Receiver initialisation (§11.5.3.1): all previously received values back to their initial value."""
        self._sent.clear()
        self._received.clear()

    def new_trip(self) -> int:
        """The sender's trip counter increment (start-up, wake-up, reset, ignition on); after its maximum it returns
        to the initial value (§11.5.1.2). Store it in non-volatile memory."""
        maximum = (1 << self.config.trip_bits) - 1
        self.trip = self.config.trip_initial if self.trip >= maximum else self.trip + 1
        return self.trip

    def compose(self, trip: int, message: int) -> int:
        return (trip << self.config.message_bits) | message

    def decompose(self, value: int) -> Tuple[int, int]:
        return value >> self.config.message_bits, value & ((1 << self.config.message_bits) - 1)

    def _check(self, config: SecOcConfig) -> None:
        full = self.config.full_bits
        if (config.freshness_bits or 0) != full:
            raise SecOcError(
                f'{config.pdu} has a {config.freshness_bits}-bit freshness value; trip + message counter make {full}'
            )
        if (config.freshness_tx_bits or 0) != full:
            raise SecOcError(f'{config.pdu} truncates its freshness value; this scheme sends it complete')

    # FreshnessManager

    def received(self, config: SecOcConfig, truncated: int) -> Tuple[int, bool]:
        self._check(config)
        return truncated, True  # Sent in full

    def accepted(self, config: SecOcConfig, value: int) -> Optional[int]:
        """Freshness verification (§11.5.3.2): None when accepted (and remembered), else the reference value the
        received one is not newer than (the verifier reports it)."""
        c = self.config
        state = self._received.setdefault(_key(config), _Received())
        trip, message = self.decompose(value)
        reference = max(state.values) if state.values else state.previous
        if reference is None:
            self._remember(state, value)
            return None
        reference_trip, _ = self.decompose(reference)
        trip_max, message_max = (1 << c.trip_bits) - 1, (1 << c.message_bits) - 1
        wrapped = (
            trip_max - c.clear_acceptance_window <= reference_trip <= trip_max
            and c.trip_initial <= trip <= c.trip_initial + c.clear_acceptance_window
        )
        if wrapped:  # §11.5.1.2, receiver: skip the freshness check across the trip counter's wrap
            state.previous, state.values = None, []
            self._remember(state, value)
            return None
        if value > reference or (value == reference and message == message_max):
            self._remember(state, value)  # At the maximum message counter the same value repeats (§11.5.1.2)
            return None
        if c.out_of_sequence:
            tolerance = (
                min(state.values) if c.out_of_sequence == 'list' and state.values else reference - c.tolerance_window
            )
            if tolerance <= value <= reference and value not in state.values:
                self._remember(state, value)
                return None
        return reference

    def _remember(self, state: _Received, value: int) -> None:
        c = self.config
        state.previous = value if state.previous is None else max(state.previous, value)
        if not c.out_of_sequence:
            return
        values = sorted(set(state.values) | {value}, reverse=True)
        if c.out_of_sequence == 'list':
            state.values = values[: c.list_size]  # Specification 1: the largest ReceivedFreshnessValueListSize
        else:
            reference = values[0]
            state.values = [v for v in values if v >= reference - c.tolerance_window]  # Specification 2

    def next_value(self, config: SecOcConfig) -> int:
        """Table 15: the message counter continues while the trip counter is unchanged, else starts at 1; it stays at
        its maximum."""
        self._check(config)
        key = _key(config)
        previous = self._sent.get(key)
        if previous is not None and previous[0] == self.trip:
            trip, message = self.trip, previous[1] + 1
        else:
            trip, message = self.trip, 1
        message = min(message, (1 << self.config.message_bits) - 1)
        self._sent[key] = (trip, message)
        return self.compose(trip, message)

    def describe(self, config: SecOcConfig, value: int) -> str:
        trip, message = self.decompose(value)
        return f'trip {trip} msg {message}'


# --- One manager per PDU ---


class PerPduFreshness:
    """Routes each secured PDU to its own manager (`assignments`: PDU name → manager), the others to `default`."""

    def __init__(self, default: FreshnessManager, assignments: Optional[Mapping[str, FreshnessManager]] = None):
        self.default = default
        self.assignments: Dict[str, FreshnessManager] = dict(assignments or {})

    def manager(self, config: SecOcConfig) -> FreshnessManager:
        return self.assignments.get(config.pdu, self.default)

    def reset(self) -> None:
        for manager in {id(m): m for m in [self.default, *self.assignments.values()]}.values():
            manager.reset()

    def candidates(self, config: SecOcConfig, truncated: int) -> List[Tuple[int, bool]]:
        return _candidates(self.manager(config), config, truncated)

    def received(self, config: SecOcConfig, truncated: int) -> Tuple[int, bool]:
        return self.manager(config).received(config, truncated)

    def accepted(self, config: SecOcConfig, value: int) -> Optional[int]:
        return self.manager(config).accepted(config, value)

    def next_value(self, config: SecOcConfig) -> int:
        return self.manager(config).next_value(config)

    def describe(self, config: SecOcConfig, value: int) -> str:
        manager = self.manager(config)
        if isinstance(manager, TripResetFreshness):
            return describe_trip_reset(manager, config, value)
        return describe_value(manager, config, value)


# --- Named managers ---


Factory = Callable[[], FreshnessManager]


class FreshnessRegistry:
    """Named freshness managers to choose per PDU: the built-in counter, and those of security add-ons."""

    def __init__(self) -> None:
        self._factories: Dict[str, Tuple[Factory, str]] = {}
        self.add('counter', CounterFreshness, 'built in')

    def add(self, name: str, factory: Factory, source: str = '') -> None:
        if not name or not callable(factory):
            raise SecOcError('A freshness manager needs a name and a factory')
        self._factories[name] = (factory, source)

    def remove_source(self, source: str) -> None:
        self._factories = {n: v for n, v in self._factories.items() if v[1] != source}

    def names(self) -> List[str]:
        return list(self._factories)

    def listing(self) -> List[Dict[str, str]]:
        return [{'name': name, 'source': source} for name, (_factory, source) in self._factories.items()]

    def create(self, name: str) -> FreshnessManager:
        if name not in self._factories:
            raise SecOcError(f'No freshness manager named {name!r}; one of {", ".join(self._factories)}')
        manager = self._factories[name][0]()
        for method in ('received', 'accepted', 'next_value', 'reset'):
            if not callable(getattr(manager, method, None)):
                raise SecOcError(f'The freshness manager {name!r} has no {method}()')
        return manager


REGISTRY = FreshnessRegistry()
