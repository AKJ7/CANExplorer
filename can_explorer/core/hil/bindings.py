"""Bindings: one place that says what feeds what between variables, bus signals and I/O channels.

A **Binding** copies a value from a source to a target whenever the source changes:

- `var:Name` — a simulation variable (declared or not; see core/hil/variables.py);
- `Message.Signal` — a database signal: received frames as a source, sent frames as a target (through the restbus
  when it sends the message, else cyclically on its own, as signal generators do);
- `io:Device/Channel` — an I/O channel (core/hil/io.py): inputs as sources, outputs as targets.

On the way the value is converted: `value * scale + offset`, or through a lookup `table` of (x, y) points with
linear interpolation, holding the end values outside the table. Booleans count as 0/1; texts and arrays pass through
only unconverted. Values written to `int`, `enum` and `bool` variables are rounded to the nearest integer first;
values outside a declared range are refused by the variable, never clamped (the binding counts the error).

A change spreads along chains (a signal sets a variable that drives an output) but each endpoint is written at most
once per change, so two bindings in opposite directions cannot loop.

**BindingEngine** runs the bindings of one simulation (`can_explorer.scripting.runtime.ScriptRuntime` owns one).
`check_bindings` reports unknown variables, signals and channels, channels used against their direction, two writers
on one target (including FMU outputs and signal generators, given as `other_writers`), units that differ without a
conversion and ranges that do not fit. `binding_edges` lists every value flow of a simulation (bindings, FMU node
mappings, generators) for the views.

Qt-free.
"""

import bisect
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

VARIABLE_PREFIX = 'var:'
IO_PREFIX = 'io:'
KINDS = ('variable', 'signal', 'io')
INTEGER_TYPES = ('int', 'enum', 'bool')


class BindingError(ValueError):
    pass


@dataclass(frozen=True)
class Endpoint:
    """One end of a binding. `key` is its text form, as written in bindings and workspaces."""

    kind: str  # variable, signal, io
    name: str  # Variable name, 'Message.Signal', or 'Device/Channel'

    @classmethod
    def parse(cls, text: str) -> 'Endpoint':
        text = str(text).strip()
        if text.startswith(VARIABLE_PREFIX):
            name = text[len(VARIABLE_PREFIX) :].strip()
            if not name:
                raise BindingError('A variable is written var:NAME')
            return cls('variable', name)
        if text.startswith(IO_PREFIX):
            device, separator, channel = text[len(IO_PREFIX) :].strip().partition('/')
            if not separator or not device.strip() or not channel.strip():
                raise BindingError(f'An I/O channel is written io:DEVICE/CHANNEL, not {text!r}')
            return cls('io', f'{device.strip()}/{channel.strip()}')
        message, separator, signal = text.partition('.')
        if not separator or not message.strip() or not signal.strip():
            raise BindingError(f'An endpoint is var:NAME, io:DEVICE/CHANNEL or Message.Signal, not {text!r}')
        return cls('signal', f'{message.strip()}.{signal.strip()}')

    @property
    def key(self) -> str:
        if self.kind == 'variable':
            return VARIABLE_PREFIX + self.name
        if self.kind == 'io':
            return IO_PREFIX + self.name
        return self.name

    @property
    def message(self) -> str:
        return self.name.partition('.')[0] if self.kind == 'signal' else ''

    @property
    def signal(self) -> str:
        return self.name.partition('.')[2] if self.kind == 'signal' else ''

    @property
    def device(self) -> str:
        return self.name.partition('/')[0] if self.kind == 'io' else ''

    @property
    def channel(self) -> str:
        return self.name.partition('/')[2] if self.kind == 'io' else ''

    def __str__(self) -> str:
        return self.key


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    return None


@dataclass
class Binding:
    source: str
    target: str
    scale: float = 1.0
    offset: float = 0.0
    table: List[Tuple[float, float]] = field(default_factory=list)
    name: str = ''
    enabled: bool = True

    def __post_init__(self) -> None:
        self.source_ref = Endpoint.parse(self.source)
        self.target_ref = Endpoint.parse(self.target)
        self.source, self.target = self.source_ref.key, self.target_ref.key
        if self.source_ref == self.target_ref:
            raise BindingError(f'{self.source} cannot feed itself')
        try:
            self.scale, self.offset = float(self.scale), float(self.offset)
            self.table = sorted((float(x), float(y)) for x, y in self.table)
        except (TypeError, ValueError):
            raise BindingError(f'{self.label}: scale, offset and table points are numbers') from None
        if not (math.isfinite(self.scale) and math.isfinite(self.offset)):
            raise BindingError(f'{self.label}: scale and offset must be finite')
        xs = [x for x, _ in self.table]
        if len(set(xs)) != len(xs):
            raise BindingError(f'{self.label}: a table has each x value once')
        if len(self.table) == 1:
            raise BindingError(f'{self.label}: a table needs at least two points')

    @property
    def label(self) -> str:
        return self.name or f'{self.source} → {self.target}'

    @property
    def converts(self) -> bool:
        return bool(self.table) or self.scale != 1.0 or self.offset != 0.0

    def convert(self, value: Any) -> Any:
        """The target value for a source value."""
        if not self.converts:
            return value
        number = _number(value)
        if number is None:
            raise BindingError(f'{self.label}: {value!r} is not a number and cannot be converted')
        if self.table:
            return _interpolate(self.table, number)
        return number * self.scale + self.offset

    def convert_range(self, low: float, high: float) -> Tuple[float, float]:
        """The target range a source range maps to."""
        if self.table:
            ys = [_interpolate(self.table, low), _interpolate(self.table, high)]
            ys += [y for x, y in self.table if low <= x <= high]
            return min(ys), max(ys)
        ends = sorted((low * self.scale + self.offset, high * self.scale + self.offset))
        return ends[0], ends[1]

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {'source': self.source, 'target': self.target}
        if self.scale != 1.0:
            data['scale'] = self.scale
        if self.offset != 0.0:
            data['offset'] = self.offset
        if self.table:
            data['table'] = [[x, y] for x, y in self.table]
        if self.name:
            data['name'] = self.name
        if not self.enabled:
            data['enabled'] = False
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Binding':
        if not isinstance(data, dict) or 'source' not in data or 'target' not in data:
            raise BindingError(f'Not a binding: {data!r}')
        try:
            table = [(point[0], point[1]) for point in data.get('table') or []]
        except (TypeError, IndexError, KeyError):
            raise BindingError(f'{data.get("source")} → {data.get("target")}: a table is a list of [x, y]') from None
        return cls(
            str(data['source']),
            str(data['target']),
            data.get('scale', 1.0),
            data.get('offset', 0.0),
            table,
            str(data.get('name', '')),
            bool(data.get('enabled', True)),
        )


def _interpolate(table: Sequence[Tuple[float, float]], x: float) -> float:
    xs = [point[0] for point in table]
    if x <= xs[0]:
        return table[0][1]
    if x >= xs[-1]:
        return table[-1][1]
    index = bisect.bisect_right(xs, x)
    (x0, y0), (x1, y1) = table[index - 1], table[index]
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0)


def bindings_from_list(entries: Iterable[Dict[str, Any]]) -> Tuple[List[Binding], List[str]]:
    bindings, problems = [], []
    for entry in entries or []:
        try:
            bindings.append(Binding.from_dict(entry))
        except BindingError as e:
            problems.append(str(e))
    return bindings, problems


@dataclass
class BindingStatus:
    writes: int = 0
    errors: int = 0
    last_value: Any = None
    last_error: str = ''

    def to_dict(self) -> Dict[str, Any]:
        return {'writes': self.writes, 'errors': self.errors, 'last_value': self.last_value, 'error': self.last_error}


SignalWriter = Callable[[Endpoint, Any], None]  # Sends a signal value (endpoint kind 'signal')
IoWriter = Callable[[str, str, Any], None]  # (device, channel, value)


class BindingEngine:
    """Runs bindings: `on_variable`, `on_signals` and `on_io` are called when a source changes; targets are written
    through the variables, `write_signal` and `write_io`."""

    def __init__(
        self,
        variables,
        write_signal: Optional[SignalWriter] = None,
        write_io: Optional[IoWriter] = None,
        log: Optional[Callable[[str], None]] = None,
    ):
        self.variables = variables
        self.write_signal = write_signal
        self.write_io = write_io
        self._log = log
        self.bindings: List[Binding] = []
        self.status: Dict[int, BindingStatus] = {}
        self.running = False
        self._by_source: Dict[str, List[Binding]] = {}
        self._spreading: Set[str] = set()  # Sources whose bindings ran for the change being spread
        self._written: Set[str] = set()  # Endpoints written (or started from) by that change

    # Configuration

    def set_bindings(self, bindings: Iterable[Binding]) -> None:
        self.bindings = list(bindings)
        self._index()

    def add(self, binding: Binding) -> None:
        self.bindings.append(binding)
        self._index()

    def remove(self, index: int) -> None:
        if 0 <= index < len(self.bindings):
            del self.bindings[index]
            self._index()

    def _index(self) -> None:
        self._by_source = {}
        for binding in self.bindings:
            self._by_source.setdefault(binding.source, []).append(binding)
        self.status = {id(binding): self.status.get(id(binding), BindingStatus()) for binding in self.bindings}

    def source_messages(self) -> List[str]:
        """Names of the messages whose received signals feed enabled bindings."""
        names = [b.source_ref.message for b in self.bindings if b.enabled and b.source_ref.kind == 'signal']
        return list(dict.fromkeys(names))

    def io_sources(self) -> List[Tuple[str, str]]:
        """(device, channel) of the I/O inputs that feed enabled bindings."""
        found = [
            (b.source_ref.device, b.source_ref.channel)
            for b in self.bindings
            if b.enabled and b.source_ref.kind == 'io'
        ]
        return list(dict.fromkeys(found))

    def binding_status(self, binding: Binding) -> BindingStatus:
        return self.status.setdefault(id(binding), BindingStatus())

    # Running

    def start(self) -> None:
        """Start spreading changes, and push the current value of every variable source to its targets."""
        self.running = True
        for binding in self.bindings:
            if binding.enabled and binding.source_ref.kind == 'variable' and binding.source_ref.name in self.variables:
                self._spread_one(binding, self.variables.get(binding.source_ref.name))

    def stop(self) -> None:
        self.running = False

    def _spread_one(self, binding: Binding, value: Any) -> None:
        self._spreading.add(binding.source)
        self._written.add(binding.source)
        try:
            self._apply(binding, value)
        finally:
            self._spreading.clear()
            self._written.clear()

    # Sources

    def on_variable(self, name: str, value: Any) -> None:
        if self.running:
            self._spread(VARIABLE_PREFIX + name, value)

    def on_signals(self, message: str, signals: Dict[str, Any]) -> None:
        if not self.running:
            return
        for signal, value in signals.items():
            key = f'{message}.{signal}'
            if key in self._by_source:
                self._spread(key, value)

    def on_io(self, device: str, channel: str, value: Any) -> None:
        if self.running:
            self._spread(f'{IO_PREFIX}{device}/{channel}', value)

    def _spread(self, source: str, value: Any) -> None:
        if source in self._spreading:
            return  # Its bindings already ran for this change
        outermost = not self._spreading
        self._spreading.add(source)
        self._written.add(source)  # Nothing writes back into the endpoint a change came from
        try:
            for binding in self._by_source.get(source, ()):
                if binding.enabled:
                    self._apply(binding, value)
        finally:
            if outermost:
                self._spreading.clear()
                self._written.clear()

    def _apply(self, binding: Binding, value: Any) -> None:
        status = self.binding_status(binding)
        target = binding.target_ref
        if target.key in self._written:
            return
        try:
            converted = binding.convert(value)
            self._written.add(target.key)
            self._write(target, converted)
        except Exception as e:  # noqa: BLE001 - a binding error must not stop the other bindings
            status.errors += 1
            text = str(e) if str(e).startswith(binding.label) else f'{binding.label}: {e}'
            if text != status.last_error:
                status.last_error = text
                if self._log is not None:
                    self._log(text)
            return
        status.writes += 1
        status.last_value = converted
        status.last_error = ''

    def _write(self, target: Endpoint, value: Any) -> None:
        if target.kind == 'variable':
            declaration = self.variables.declaration(target.name)
            if declaration is not None and declaration.type in INTEGER_TYPES:
                number = _number(value)
                if number is not None and math.isfinite(number):
                    value = int(round(number))
            self.variables.set(target.name, value)  # Its listeners (on_variable) spread the change further
        elif target.kind == 'signal':
            if self.write_signal is None:
                raise BindingError('signals cannot be sent here (no bus to send on)')
            self.write_signal(target, value)
        else:
            if self.write_io is None:
                raise BindingError('no I/O devices are open')
            self.write_io(target.device, target.channel, value)

    def status_list(self) -> List[Dict[str, Any]]:
        return [{**binding.to_dict(), **self.binding_status(binding).to_dict()} for binding in self.bindings]


# Checks


def _signal(database, endpoint: Endpoint):
    """The cantools signal of an endpoint, or None (unknown message or signal)."""
    if database is None:
        return None
    messages = database.messages() if callable(getattr(database, 'messages', None)) else database.messages
    for message in messages:
        if message.name == endpoint.message:
            try:
                return message.get_signal_by_name(endpoint.signal)
            except KeyError:
                return None
    return None


def _same_unit(a: str, b: str) -> bool:
    return a.strip().lower().replace(' ', '') == b.strip().lower().replace(' ', '')


def check_bindings(
    bindings: Iterable[Binding],
    declarations=None,
    database=None,
    io_channels: Optional[Dict[str, Any]] = None,
    other_writers: Iterable[Tuple[str, str]] = (),
) -> List[str]:
    """Problems of a set of bindings; empty when everything fits.

    `declarations`: the declared variables (with none, any variable name is fine). `database`: the signal database
    (None: signals are not checked). `io_channels`: the open I/O channels by 'Device/Channel' (objects with `output`,
    `unit`, `minimum` and `maximum`; None: channels are not checked). `other_writers`: (target key, writer) pairs of
    what else writes targets, e.g. ('var:speed', 'FMU Plant.speed')."""
    from can_explorer.core.bench.generators import signal_limits

    problems: List[str] = []
    writers: Dict[str, List[str]] = {}
    for target, writer in other_writers:
        writers.setdefault(Endpoint.parse(target).key, []).append(writer)

    def describe(endpoint: Endpoint, role: str, label: str):
        """(unit, (low, high) or None) of an endpoint; reports what is unknown."""
        if endpoint.kind == 'variable':
            declaration = declarations.get(endpoint.name) if declarations else None
            if declarations and declaration is None:
                problems.append(f'{label}: variable {endpoint.name} is not declared')
            if declaration is None:
                return '', None
            if role == 'target' and declaration.type in ('string', 'array'):
                return declaration.unit, None
            if declaration.minimum is not None and declaration.maximum is not None:
                return declaration.unit, (declaration.minimum, declaration.maximum)
            return declaration.unit, None
        if endpoint.kind == 'signal':
            if database is None:
                return '', None
            signal = _signal(database, endpoint)
            if signal is None:
                problems.append(f'{label}: no signal {endpoint.name} in the database')
                return '', None
            low, high = signal_limits(signal)
            return str(signal.unit or ''), (low, high) if low is not None and high is not None else None
        if io_channels is None:
            return '', None
        channel = io_channels.get(endpoint.name)
        if channel is None:
            problems.append(f'{label}: no I/O channel {endpoint.name}')
            return '', None
        if role == 'source' and channel.output:
            problems.append(f'{label}: {endpoint.name} is an output and cannot be a source')
        if role == 'target' and not channel.output:
            problems.append(f'{label}: {endpoint.name} is an input and cannot be written')
        span = (
            (channel.minimum, channel.maximum) if channel.minimum is not None and channel.maximum is not None else None
        )
        return channel.unit, span

    for binding in bindings:
        if not binding.enabled:
            continue
        label = binding.label
        writers.setdefault(binding.target, []).append(label)
        source_unit, source_range = describe(binding.source_ref, 'source', label)
        target_unit, target_range = describe(binding.target_ref, 'target', label)
        if source_unit and target_unit and not _same_unit(source_unit, target_unit) and not binding.converts:
            problems.append(
                f'{label}: {binding.source} is in {source_unit}, {binding.target} in {target_unit}: '
                'set a scale and offset (or a table) to convert'
            )
        if source_range is not None and target_range is not None:
            low, high = binding.convert_range(*source_range)
            if low < target_range[0] - 1e-9 or high > target_range[1] + 1e-9:
                problems.append(
                    f'{label}: values from {low:g} to {high:g} can reach {binding.target}, '
                    f'which takes {target_range[0]:g} to {target_range[1]:g}'
                )
    for target, names in writers.items():
        if len(names) > 1:
            problems.append(f'{target} is written by {len(names)} sources: {", ".join(names)}')
    return problems


@dataclass(frozen=True)
class Edge:
    """One value flow of a simulation, for the views."""

    source: str
    target: str
    via: str  # binding, fmu, generator
    label: str = ''
    active: bool = True


def binding_edges(
    bindings: Iterable[Binding],
    nodes: Iterable[Any] = (),
    generators: Iterable[Tuple[str, str]] = (),
) -> List[Edge]:
    """Every value flow: bindings, the inputs and outputs of FMU nodes (`FmuNode` instances among `nodes`), and
    generators given as (name, target) pairs."""
    edges = [Edge(b.source, b.target, 'binding', b.name, b.enabled) for b in bindings]
    for node in nodes:
        if not hasattr(node, 'fmu') or not isinstance(getattr(node, 'inputs', None), dict):
            continue
        name = getattr(node, 'name', type(node).__name__)
        for variable, target in node.inputs.items():
            edges.append(Edge(_flow_key(target), f'fmu:{name}.{variable}', 'fmu', name))
        for variable, target in node.outputs.items():
            edges.append(Edge(f'fmu:{name}.{variable}', _flow_key(target), 'fmu', name))
    for name, target in generators:
        edges.append(Edge(f'generator:{name}', _flow_key(target), 'generator', name))
    return edges


def _flow_key(text: str) -> str:
    try:
        return Endpoint.parse(text).key
    except BindingError:
        return str(text)


def fmu_writers(nodes: Iterable[Any]) -> List[Tuple[str, str]]:
    """(target key, writer) of the outputs of FMU nodes, for `check_bindings(other_writers=...)`."""
    return [
        (edge.target, f'FMU {edge.source[4:]}')
        for edge in binding_edges((), nodes)
        if edge.via == 'fmu' and edge.source.startswith('fmu:')
    ]
