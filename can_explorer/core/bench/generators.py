"""Signal generators: waveforms that drive database signals or simulation variables without writing code.

A **Waveform** gives a value for every time since it started (`value_at`): constant, a step sequence, a ramp, sine,
square, triangle, sawtooth, random (uniform or Gaussian, reproducible with a seed) and a table of (time, value)
points with linear or step interpolation. Each has an amplitude, offset, period, phase (degrees), start delay and a
repetition count (0: forever); after its last repetition a waveform holds its final value.

A **Generator** sends a waveform to a **target**: a database signal (`'EngineData.EngineSpeed'`, sent by the restbus
or a `SignalSender`) or a simulation variable (`'var:target_speed'`). Values outside the signal's range are clamped,
and the clamping is counted and reported, never hidden.

A **GeneratorBank** runs generators on the asyncio event loop at a sample period (10 ms by default), handing each
new value to a sink (`RestbusSink`, `VariablesSink`, `SignalSender`). Recorded signals become table waveforms with
`recorded_waveforms`, so a logged drive can drive the restbus as a stimulus
(`recording_stimulus` reads them from a log file).

Qt-free.
"""

import asyncio
import hashlib
import math
import random
import struct
from bisect import bisect_right
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from can_explorer.core.databases.fd_attributes import bitrate_switch_of
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

CONSTANT, STEPS, RAMP, SINE, SQUARE, TRIANGLE, SAWTOOTH = (
    'constant',
    'steps',
    'ramp',
    'sine',
    'square',
    'triangle',
    'sawtooth',
)
RANDOM_UNIFORM, RANDOM_GAUSSIAN, TABLE = 'random_uniform', 'random_gaussian', 'table'
KINDS = (CONSTANT, STEPS, RAMP, SINE, SQUARE, TRIANGLE, SAWTOOTH, RANDOM_UNIFORM, RANDOM_GAUSSIAN, TABLE)
LINEAR, STEP = 'linear', 'step'
VARIABLE_PREFIX = 'var:'
DEFAULT_SAMPLE_PERIOD = 0.01


class GeneratorError(ValueError):
    """A waveform or target that cannot work, e.g. an unknown kind or an empty table."""


@dataclass
class Waveform:
    """A waveform; `value_at(t)` is its value `t` seconds after the generator started (None before its delay).

    - constant: `offset`.
    - steps: the `values` one after the other, each held `period / len(values)` seconds.
    - ramp: from `offset` to `offset + amplitude` over `period`, repeated `repetitions` times (0: once, then held).
    - sine: `offset + amplitude * sin(2π t / period + phase)`.
    - square: `offset + amplitude` for the first `duty` of each period, `offset - amplitude` for the rest.
    - triangle, sawtooth: between `offset - amplitude` and `offset + amplitude`, starting at the minimum.
    - random_uniform: a new value in `offset ± amplitude` every `period`; random_gaussian: mean `offset`, standard
      deviation `amplitude`. The same `seed` gives the same values.
    - table: the `points` (time, value), times from 0, interpolated `linear` or `step`; one repetition lasts until
      the last point.
    """

    kind: str = SINE
    amplitude: float = 1.0
    offset: float = 0.0
    period: float = 1.0
    phase: float = 0.0  # Degrees
    delay: float = 0.0  # Seconds before the first value
    repetitions: int = 0  # Periods to run; 0: forever (once for a ramp)
    duty: float = 0.5  # Square wave: the high fraction of a period
    values: List[float] = field(default_factory=list)  # Step sequence
    points: List[Tuple[float, float]] = field(default_factory=list)  # Table
    interpolation: str = LINEAR
    seed: Optional[int] = None

    def __post_init__(self) -> None:
        self.check()

    def check(self) -> None:
        if self.kind not in KINDS:
            raise GeneratorError(f'Unknown waveform {self.kind!r}; one of {", ".join(KINDS)}')
        if self.kind == TABLE:
            if not self.points:
                raise GeneratorError('A table waveform needs at least one (time, value) point')
            self.points = sorted((float(time), float(value)) for time, value in self.points)
            if self.points[0][0] < 0:
                raise GeneratorError('Table times start at 0')
            if self.interpolation not in (LINEAR, STEP):
                raise GeneratorError(f'Interpolation is {LINEAR} or {STEP}, not {self.interpolation!r}')
        elif self.kind == STEPS:
            if not self.values:
                raise GeneratorError('A step sequence needs at least one value')
            self.values = [float(value) for value in self.values]
        if self.kind not in (CONSTANT, TABLE) and not self.period > 0:
            raise GeneratorError('The period must be greater than 0')
        if not 0 <= self.duty <= 1:
            raise GeneratorError('The duty cycle is between 0 and 1')
        if self.delay < 0 or self.repetitions < 0:
            raise GeneratorError('The delay and the repetition count cannot be negative')

    @property
    def cycle(self) -> float:
        """Seconds of one repetition."""
        if self.kind == TABLE:
            return self.points[-1][0]
        return self.period

    @property
    def duration(self) -> Optional[float]:
        """Seconds from start until the final value (with the delay), or None when it runs forever."""
        if self.kind == CONSTANT:
            return self.delay
        repetitions = self.repetitions or (1 if self.kind == RAMP else 0)
        if not repetitions:
            return None
        return self.delay + repetitions * self.cycle

    def value_at(self, t: float) -> Optional[float]:
        """The value `t` seconds after the start; None before the delay has passed."""
        local = t - self.delay
        if local < 0:
            return None
        if self.kind == CONSTANT:
            return float(self.offset)
        cycle = self.cycle
        duration = self.duration
        if duration is not None and t >= duration:
            if cycle <= 0:
                return self._at(0.0, 0)
            return self._final()
        if cycle <= 0:  # A table with one point
            return self._at(0.0, 0)
        index = int(local // cycle)
        return self._at(local - index * cycle, index)

    def _final(self) -> float:
        """The value at the end of the last repetition."""
        if self.kind == RAMP:
            return float(self.offset + self.amplitude)
        if self.kind == TABLE:
            return self.points[-1][1]
        if self.kind == STEPS:
            return self.values[-1]
        if self.kind in (RANDOM_UNIFORM, RANDOM_GAUSSIAN):
            return self._random(self.repetitions - 1)
        # Periodic waveforms end where the next period would begin
        return self._at(0.0, 0)

    def _phase_fraction(self, local: float) -> float:
        return (local / self.period + self.phase / 360.0) % 1.0

    def _at(self, local: float, index: int) -> float:
        kind, amplitude, offset = self.kind, self.amplitude, self.offset
        if kind == STEPS:
            position = min(int(local / self.period * len(self.values)), len(self.values) - 1)
            return self.values[position]
        if kind == RAMP:
            return offset + amplitude * min(1.0, local / self.period)
        if kind == SINE:
            return offset + amplitude * math.sin(2 * math.pi * local / self.period + math.radians(self.phase))
        if kind == SQUARE:
            return offset + (amplitude if self._phase_fraction(local) < self.duty else -amplitude)
        if kind == TRIANGLE:
            fraction = self._phase_fraction(local)
            return offset + amplitude * (1 - 4 * abs(fraction - 0.5))
        if kind == SAWTOOTH:
            return offset + amplitude * (2 * self._phase_fraction(local) - 1)
        if kind in (RANDOM_UNIFORM, RANDOM_GAUSSIAN):
            return self._random(index)  # One sample per period
        return self._table(local)

    def _random(self, sample: int) -> float:
        """The random value of sample number `sample`: reproducible from the seed, independent of when asked."""
        digest = hashlib.blake2b(struct.pack('<qq', self.seed or 0, sample), digest_size=8).digest()
        generator = random.Random(int.from_bytes(digest, 'little'))
        if self.kind == RANDOM_UNIFORM:
            return self.offset + self.amplitude * (2 * generator.random() - 1)
        return generator.gauss(self.offset, self.amplitude)

    def _table(self, local: float) -> float:
        times = [time for time, _ in self.points]
        position = bisect_right(times, local) - 1
        if position < 0:
            return self.points[0][1]
        if position >= len(self.points) - 1 or self.interpolation == STEP:
            return self.points[position][1]
        (t0, v0), (t1, v1) = self.points[position], self.points[position + 1]
        if t1 == t0:
            return v1
        return v0 + (v1 - v0) * (local - t0) / (t1 - t0)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data['points'] = [list(point) for point in self.points]
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Waveform':
        known = {name for name in cls.__dataclass_fields__}
        values = {key: value for key, value in data.items() if key in known}
        values['points'] = [tuple(point) for point in values.get('points', [])]
        return cls(**values)


@dataclass(frozen=True)
class Target:
    """What a generator drives: a database signal (message and signal name) or a simulation variable."""

    message: str = ''
    signal: str = ''
    variable: str = ''

    @classmethod
    def parse(cls, text: str) -> 'Target':
        """'Message.Signal' or 'var:name'."""
        text = str(text).strip()
        if text.startswith(VARIABLE_PREFIX):
            name = text[len(VARIABLE_PREFIX) :].strip()
            if not name:
                raise GeneratorError('A variable target is var:NAME')
            return cls(variable=name)
        message, separator, signal = text.partition('.')
        if not separator or not message or not signal:
            raise GeneratorError(f'A target is Message.Signal or var:NAME, not {text!r}')
        return cls(message=message.strip(), signal=signal.strip())

    @property
    def is_variable(self) -> bool:
        return bool(self.variable)

    def __str__(self) -> str:
        return f'{VARIABLE_PREFIX}{self.variable}' if self.variable else f'{self.message}.{self.signal}'


def signal_limits(signal) -> Tuple[Optional[float], Optional[float]]:
    """The physical range of a cantools signal: its minimum and maximum, else what its raw bits can hold."""
    minimum, maximum = signal.minimum, signal.maximum
    if minimum is not None and maximum is not None and minimum != maximum:
        return float(minimum), float(maximum)
    try:
        if signal.is_float:
            return None, None
        length = signal.length
        low, high = (-(1 << (length - 1)), (1 << (length - 1)) - 1) if signal.is_signed else (0, (1 << length) - 1)
        ends = sorted(float(signal.conversion.raw_to_scaled(raw, decode_choices=False)) for raw in (low, high))
        return ends[0], ends[1]
    except (AttributeError, TypeError, ValueError, ArithmeticError):
        return None, None


@dataclass
class Generator:
    """A waveform driving one target, with its live state."""

    target: Target
    waveform: Waveform
    name: str = ''
    enabled: bool = True
    limits: Tuple[Optional[float], Optional[float]] = (None, None)
    clamped: int = 0  # Values outside the limits, set to the nearest limit
    samples: int = 0
    last_value: Optional[float] = None
    finished: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.target, str):
            self.target = Target.parse(self.target)
        if not self.name:
            self.name = str(self.target)

    def value(self, t: float) -> Optional[float]:
        """The waveform's value at t, clamped to the limits (counted)."""
        value = self.waveform.value_at(t)
        if value is None:
            return None
        low, high = self.limits
        if low is not None and value < low:
            value, self.clamped = low, self.clamped + 1
        elif high is not None and value > high:
            value, self.clamped = high, self.clamped + 1
        return value

    @property
    def report(self) -> str:
        """A line about the generator's state, with any clamping."""
        state = 'finished' if self.finished else ('running' if self.enabled else 'stopped')
        text = f'{self.name}: {self.waveform.kind}, {state}, {self.samples} values'
        if self.clamped:
            low, high = self.limits
            text += f', {self.clamped} clamped to {low:g}…{high:g}'
        return text

    def to_dict(self) -> Dict[str, Any]:
        return {'target': str(self.target), 'name': self.name, 'enabled': self.enabled, **self.waveform.to_dict()}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Generator':
        waveform = Waveform.from_dict(data)
        return cls(Target.parse(data['target']), waveform, data.get('name', ''), bool(data.get('enabled', True)))


Sink = Callable[[Target, float], None]


class GeneratorBank:
    """Runs generators on the asyncio event loop, handing each new value to `sink(target, value)`.

    `limits(target)` gives the range of a target's signal (None, None for variables and unknown signals). Values are
    only handed on when they change, except that every enabled generator's first value is always handed on."""

    def __init__(
        self,
        sink: Sink,
        limits: Optional[Callable[[Target], Tuple[Optional[float], Optional[float]]]] = None,
        sample_period: float = DEFAULT_SAMPLE_PERIOD,
        clock: Optional[Callable[[], float]] = None,
    ):
        if not sample_period > 0:
            raise GeneratorError('The sample period must be greater than 0')
        self.sink = sink
        self.limits = limits or (lambda target: (None, None))
        self.sample_period = sample_period
        self._clock = clock
        self.generators: List[Generator] = []
        self._started: Dict[int, float] = {}
        self._task: Optional[asyncio.Task] = None
        self.errors: List[str] = []

    def _now(self) -> float:
        if self._clock is not None:
            return self._clock()
        return asyncio.get_running_loop().time()

    def add(self, generator: Generator) -> Generator:
        if generator.limits == (None, None) and not generator.target.is_variable:
            generator.limits = self.limits(generator.target)
        self.generators.append(generator)
        if self.running and generator.enabled:
            self._started[id(generator)] = self._now()
        return generator

    def remove(self, generator: Generator) -> None:
        if generator in self.generators:
            self.generators.remove(generator)
        self._started.pop(id(generator), None)

    def find(self, target: str | Target) -> List[Generator]:
        """The generators with this name or target ('Message.Signal', 'var:name')."""
        key = str(target).strip()
        return [generator for generator in self.generators if str(generator.target) == key or generator.name == key]

    def start_generator(self, generator: Generator) -> None:
        """(Re)start one generator from its beginning."""
        generator.enabled, generator.finished = True, False
        generator.last_value = None
        self._started[id(generator)] = self._now()

    def stop_generator(self, generator: Generator) -> None:
        generator.enabled = False
        self._started.pop(id(generator), None)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start the enabled generators from their beginning, on the running event loop."""
        if self.running:
            return
        now = self._now()
        for generator in self.generators:
            if generator.enabled:
                generator.finished, generator.last_value = False, None
                self._started[id(generator)] = now
        self._task = asyncio.get_running_loop().create_task(self._run(), name='Signal generators')

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        self._task = None
        self._started.clear()

    def tick(self, now: Optional[float] = None) -> int:
        """Compute and hand on every running generator's value at `now`; returns how many values were handed on."""
        now = self._now() if now is None else now
        sent = 0
        for generator in list(self.generators):
            started = self._started.get(id(generator))
            if not generator.enabled or started is None or generator.finished:
                continue
            elapsed = now - started
            value = generator.value(elapsed)
            if value is None:
                continue
            duration = generator.waveform.duration
            if duration is not None and elapsed >= duration:
                generator.finished = True
            if value == generator.last_value:
                continue
            generator.last_value = value
            generator.samples += 1
            try:
                self.sink(generator.target, value)
                sent += 1
            except Exception as error:  # noqa: BLE001 - one bad target must not stop the others
                message = f'{generator.name}: {error}'
                if message not in self.errors:
                    self.errors.append(message)
                    logger.warning(f'Signal generator {message}')
        return sent

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        next_time = loop.time()
        while True:
            self.tick(loop.time())
            next_time += self.sample_period
            await asyncio.sleep(max(0.0, next_time - loop.time()))

    def to_dict(self) -> Dict[str, Any]:
        return {'sample_period': self.sample_period, 'generators': [g.to_dict() for g in self.generators]}

    def apply(self, config: Dict[str, Any]) -> List[str]:
        """Replace the generators with those of a saved configuration; returns the problems (entries skipped)."""
        problems = []
        self.generators.clear()
        self._started.clear()
        period = config.get('sample_period')
        if isinstance(period, (int, float)) and period > 0:
            self.sample_period = float(period)
        for entry in config.get('generators', []):
            try:
                self.add(Generator.from_dict(entry))
            except (GeneratorError, KeyError, TypeError) as error:
                problems.append(f'Generator {entry.get("name") or entry.get("target")}: {error}')
        return problems


# Sinks


def _database_message(database, name: str):
    """The cantools message called `name` in a database (a DbcDecoder, FrameDecoder or cantools database)."""
    messages = database.messages() if callable(getattr(database, 'messages', None)) else database.messages
    for message in messages:
        if message.name == name:
            return message
    raise GeneratorError(f'Unknown message {name!r} in the database')


def database_limits(database) -> Callable[[Target], Tuple[Optional[float], Optional[float]]]:
    """A `limits` function reading signal ranges from a database."""

    def limits(target: Target) -> Tuple[Optional[float], Optional[float]]:
        if target.is_variable or database is None:
            return None, None
        try:
            return signal_limits(_database_message(database, target.message).get_signal_by_name(target.signal))
        except (GeneratorError, KeyError):
            return None, None

    return limits


class VariablesSink:
    """Writes variable targets into simulation variables (anything with `set(name, value)`)."""

    def __init__(self, variables):
        self.variables = variables

    def __call__(self, target: Target, value: float) -> None:
        if not target.is_variable:
            raise GeneratorError(f'{target} is a signal; this generator only drives variables')
        self.variables.set(target.variable, value)


class RestbusSink:
    """Sets signal targets as restbus values (sent by the restbus with its timing), variables through `variables`."""

    def __init__(self, restbus, variables=None):
        self.restbus, self.variables = restbus, variables

    def __call__(self, target: Target, value: float) -> None:
        if target.is_variable:
            if self.variables is None:
                raise GeneratorError(f'No simulation variables for {target}')
            self.variables.set(target.variable, value)
            return
        entry = self.restbus.by_name(target.message)
        if entry is None:
            raise GeneratorError(f'The restbus has no message {target.message!r}')
        self.restbus.set_value(entry.key, target.signal, value)


class SignalSender:
    """Sends database messages with generated signal values where there is no restbus (test scripts, MCP): each
    message whose signal a generator drives is sent every `period` seconds (its cycle time from the database, else
    `default_period`), with the database's initial values for its other signals.

    `send(can.Message)` transmits; `variables` (optional) takes variable targets."""

    def __init__(self, database, send: Callable[[Any], None], default_period: float = 0.1, variables=None):
        self.database = database
        self._send = send
        self.default_period = default_period
        self.variables = variables
        self.values: Dict[str, Dict[str, Any]] = {}
        self._tasks: Dict[str, asyncio.Task] = {}
        self.sent = 0
        self.errors: List[str] = []

    def __call__(self, target: Target, value: float) -> None:
        if target.is_variable:
            if self.variables is None:
                raise GeneratorError(f'No simulation variables for {target}')
            self.variables.set(target.variable, value)
            return
        message = _database_message(self.database, target.message)
        message.get_signal_by_name(target.signal)  # KeyError for an unknown signal
        values = self.values.get(message.name)
        if values is None:
            values = self.values[message.name] = initial_values(message)
            self._start(message)
        values[target.signal] = value

    def frame(self, name: str):
        """The frame of a message with its current values."""
        import can

        message = _database_message(self.database, name)
        data = message.encode(self.values.get(name) or initial_values(message), strict=False)
        return can.Message(
            arbitration_id=message.frame_id,
            is_extended_id=message.is_extended_frame,
            is_fd=bool(message.is_fd),
            bitrate_switch=bitrate_switch_of(message, self.database),
            data=data,
        )

    def _start(self, message) -> None:
        period = (message.cycle_time / 1000.0) if message.cycle_time else self.default_period
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # No loop (tests calling directly): frames are taken with frame()
        self._tasks[message.name] = loop.create_task(self._cycle(message.name, period), name=f'Send {message.name}')

    async def _cycle(self, name: str, period: float) -> None:
        loop = asyncio.get_running_loop()
        next_time = loop.time()
        while True:
            try:
                self._send(self.frame(name))
                self.sent += 1
            except Exception as error:  # noqa: BLE001 - reported, the cycle goes on
                text = f'{name}: {error}'
                if text not in self.errors:
                    self.errors.append(text)
            next_time += period
            await asyncio.sleep(max(0.0, next_time - loop.time()))

    def stop(self, name: Optional[str] = None) -> None:
        for key in [name] if name else list(self._tasks):
            task = self._tasks.pop(key, None)
            if task is not None:
                task.cancel()
            self.values.pop(key, None)


def initial_values(message) -> Dict[str, Any]:
    """The initial value of each signal of a cantools message (its initial value, else 0 within its range)."""
    values = {}
    for signal in message.signals:
        initial = signal.initial
        if initial is None:
            initial = signal.minimum if signal.minimum is not None and signal.minimum > 0 else 0
        values[signal.name] = initial
    return values


# Recordings as stimulus


def recorded_waveforms(
    messages,
    database,
    signals: Sequence[str],
    start: Optional[float] = None,
    end: Optional[float] = None,
    speed: float = 1.0,
    loop: bool = False,
) -> Dict[Target, Waveform]:
    """Table waveforms of recorded signal values: `messages` are the frames of a recording (can.Message, in time
    order), `signals` the 'Message.Signal' names to take, `start`/`end` a time window (seconds from the first frame).
    The values change at their recorded times (step interpolation), divided by `speed`; `loop` repeats them.
    Signals that never appear in the window are left out."""
    if not speed > 0:
        raise GeneratorError('The speed must be greater than 0')
    targets = [Target.parse(name) for name in signals]
    wanted: Dict[str, List[Target]] = {}
    for target in targets:
        if target.is_variable:
            raise GeneratorError(f'{target}: recordings hold signals, not variables')
        wanted.setdefault(target.message, []).append(target)
    by_key = {}
    for name in wanted:
        message = _database_message(database, name)
        by_key[(message.frame_id, message.is_extended_frame)] = message
    points: Dict[Target, List[Tuple[float, float]]] = {target: [] for target in targets}
    first: Optional[float] = None
    for msg in messages:
        if msg.is_error_frame or msg.is_remote_frame:
            continue
        if first is None:
            first = msg.timestamp
        time = msg.timestamp - first
        if start is not None and time < start:
            continue
        if end is not None and time > end:
            break
        message = by_key.get((msg.arbitration_id, msg.is_extended_id))
        if message is None:
            continue
        try:
            decoded = message.decode(bytes(msg.data), decode_choices=False, allow_truncated=True)
        except Exception:  # noqa: BLE001 - frames that do not decode are skipped
            continue
        for target in wanted[message.name]:
            value = decoded.get(target.signal)
            if isinstance(value, (int, float)):
                points[target].append((time - (start or 0.0), float(value)))
    waveforms = {}
    for target, series in points.items():
        if not series:
            continue
        origin = series[0][0] if start is None else 0.0
        table = [((time - origin) / speed, value) for time, value in series]
        if table[0][0] > 0:
            table.insert(0, (0.0, table[0][1]))
        waveforms[target] = Waveform(kind=TABLE, points=table, interpolation=STEP, repetitions=0 if loop else 1)
    return waveforms


def recording_stimulus(
    path,
    database,
    signals: Sequence[str],
    start: Optional[float] = None,
    end: Optional[float] = None,
    speed: float = 1.0,
    loop: bool = False,
) -> List[Generator]:
    """Generators replaying recorded signals of a log file (any format python-can reads; see `recorded_waveforms`).
    Reads the file; run it in a worker thread for large logs."""
    from can_explorer.core.logs.canxl_logs import open_log_reader

    with open_log_reader(str(path)) as reader:
        waveforms = recorded_waveforms(reader, database, signals, start, end, speed, loop)
    missing = [name for name in signals if Target.parse(name) not in waveforms]
    if missing:
        logger.info(f'Recording stimulus: {", ".join(missing)} not in {path}')
    return [Generator(target, waveform, f'{target} (recorded)') for target, waveform in waveforms.items()]
