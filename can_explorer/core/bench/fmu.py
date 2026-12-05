"""FMI 2.0 and 3.0 co-simulation: drive a bus from a plant or controller model (an FMU) on any platform, without
MATLAB.

An FMU (Functional Mock-up Unit, the free FMI standard of fmi-standard.org) is loaded through FMPy, the optional
`fmi` extra (`uv sync --extra fmi`). Only co-simulation FMUs are supported; model exchange FMUs need a solver and are
refused with a clear message.

- `FmuModel` loads an FMU, lists its variables (`FmuVariable`: causality, variability, type, unit, start, range),
  sets parameters before initialisation, sets inputs, steps and reads outputs.
- `FmuMapping` connects an FMU variable to a target, a database signal ('Message.Signal') or a simulation variable
  ('var:name'), in one direction (FMU input from the bus, FMU output to the bus), with `scale` and `offset`.
  `check_mappings` reports unknown variables, wrong causalities, unknown signals and unit mismatches against the
  model description and the database.
- `FmuCoSimulation` steps the model at a fixed step size on the event loop's clock: before each step it reads the
  inputs, after it hands the outputs on. A step that starts later than one step size after its time is an
  **overrun**; overruns are counted and the largest lateness kept, never hidden. When the model falls more than
  `max_catch_up` steps behind, the schedule is moved (a **resync**, also counted): model time then runs behind the
  wall clock. No extra threads: the steps run in the event loop (see docs/roadmaps/performance/phase-1).

Qt-free; the simulation's `FmuNode` (can_explorer.scripting) and test scripts use it.
"""

import asyncio
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from can_explorer.core.bench.generators import Target, _database_message
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

INPUT, OUTPUT = 'input', 'output'
DIRECTIONS = (INPUT, OUTPUT)
# Causalities a mapping may write (FMU inputs; tunable parameters) and read (outputs; locals where exposed)
WRITABLE = {'input', 'parameter'}
READABLE = {'output', 'local', 'parameter', 'calculatedParameter', 'input'}
# FMI 3 numeric types and the FMPy accessor suffix for each
FMI3_ACCESSORS = {
    'Float64': 'Float64',
    'Float32': 'Float32',
    'Int8': 'Int8',
    'UInt8': 'UInt8',
    'Int16': 'Int16',
    'UInt16': 'UInt16',
    'Int32': 'Int32',
    'UInt32': 'UInt32',
    'Int64': 'Int64',
    'UInt64': 'UInt64',
    'Enumeration': 'Int64',
    'Boolean': 'Boolean',
}
FMI2_ACCESSORS = {'Real': 'Real', 'Integer': 'Integer', 'Enumeration': 'Integer', 'Boolean': 'Boolean'}
INTEGER_TYPES = {'Integer', 'Enumeration', 'Int8', 'UInt8', 'Int16', 'UInt16', 'Int32', 'UInt32', 'Int64', 'UInt64'}
MISSING_EXTRA = 'FMU co-simulation needs FMPy: install CANExplorer with the "fmi" extra (uv sync --extra fmi)'


class FmuError(Exception):
    """An FMU that cannot be loaded, initialised or stepped, or a mapping that cannot work."""


def fmpy_available() -> bool:
    try:
        import fmpy  # noqa: F401
    except ImportError:
        return False
    return True


def _fmpy():
    try:
        import fmpy
    except ImportError as e:
        raise FmuError(MISSING_EXTRA) from e
    return fmpy


@dataclass(frozen=True)
class FmuVariable:
    name: str
    value_reference: int
    causality: str
    variability: str
    type: str
    unit: str = ''
    start: Any = None
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    description: str = ''

    @property
    def numeric(self) -> bool:
        return self.type in FMI2_ACCESSORS or self.type in FMI3_ACCESSORS


def _unit_of(variable) -> str:
    unit = getattr(variable, 'unit', None)
    if not unit and getattr(variable, 'declaredType', None) is not None:
        unit = getattr(variable.declaredType, 'unit', None)
    return str(unit or '')


def _number(value) -> Optional[float]:
    try:
        return float(value) if value not in (None, '') else None
    except (TypeError, ValueError):
        return None


class FmuModel:
    """A co-simulation FMU: `open(parameters)`, then `set`, `step`, `get`; `close` when done."""

    def __init__(self, path: str | Path, instance_name: str = 'canexplorer'):
        fmpy = _fmpy()
        self.path = Path(path)
        if not self.path.is_file():
            raise FmuError(f'No FMU at {self.path}')
        try:
            self.description = fmpy.read_model_description(str(self.path))
        except Exception as e:  # noqa: BLE001 - FMPy raises various errors for broken archives
            raise FmuError(f'{self.path.name} is not a readable FMU: {e}') from e
        self.fmi_version = str(self.description.fmiVersion)
        if self.fmi_version.split('.')[0] not in ('2', '3'):
            raise FmuError(f'{self.path.name} is an FMI {self.fmi_version} FMU; FMI 2.0 and 3.0 are supported')
        if self.description.coSimulation is None:
            raise FmuError(
                f'{self.path.name} is a model exchange FMU only; co-simulation FMUs are supported (export the model '
                'for co-simulation)'
            )
        platforms = fmpy.supported_platforms(str(self.path))
        if fmpy.platform not in platforms:
            raise FmuError(
                f'{self.path.name} has no binary for this platform ({fmpy.platform}); it has: {", ".join(platforms)}'
            )
        self.instance_name = instance_name
        self.variables: Dict[str, FmuVariable] = {}
        for variable in self.description.modelVariables:
            self.variables[variable.name] = FmuVariable(
                name=variable.name,
                value_reference=int(variable.valueReference),
                causality=str(variable.causality or 'local'),
                variability=str(variable.variability or ''),
                type=str(variable.type),
                unit=_unit_of(variable),
                start=variable.start,
                minimum=_number(variable.min),
                maximum=_number(variable.max),
                description=str(variable.description or ''),
            )
        experiment = self.description.defaultExperiment
        self.default_step = _number(experiment.stepSize) if experiment is not None else None
        self._slave = None
        self._folder: Optional[str] = None
        self.time = 0.0

    @property
    def is_fmi3(self) -> bool:
        return self.fmi_version.startswith('3')

    @property
    def inputs(self) -> List[FmuVariable]:
        return [v for v in self.variables.values() if v.causality == 'input']

    @property
    def outputs(self) -> List[FmuVariable]:
        return [v for v in self.variables.values() if v.causality == 'output']

    @property
    def parameters(self) -> List[FmuVariable]:
        return [v for v in self.variables.values() if v.causality == 'parameter']

    @property
    def is_open(self) -> bool:
        return self._slave is not None

    def variable(self, name: str) -> FmuVariable:
        try:
            return self.variables[name]
        except KeyError:
            raise FmuError(f'{self.path.name} has no variable {name!r}') from None

    def open(self, parameters: Optional[Dict[str, Any]] = None, start_time: float = 0.0) -> None:
        """Instantiate and initialise the FMU; `parameters` (by name) are set before initialisation."""
        if self._slave is not None:
            return
        fmpy = _fmpy()
        from fmpy.fmi2 import FMU2Slave
        from fmpy.fmi3 import FMU3Slave

        for name in parameters or {}:
            variable = self.variable(name)
            if variable.causality not in ('parameter', 'input'):
                raise FmuError(f'{name} is a {variable.causality}, not a parameter')
        self._folder = fmpy.extract(str(self.path))
        identifier = self.description.coSimulation.modelIdentifier
        try:
            if self.is_fmi3:
                slave = FMU3Slave(
                    guid=self.description.instantiationToken,
                    unzipDirectory=self._folder,
                    modelIdentifier=identifier,
                    instanceName=self.instance_name,
                )
                slave.instantiate()
            else:
                slave = FMU2Slave(
                    guid=self.description.guid,
                    unzipDirectory=self._folder,
                    modelIdentifier=identifier,
                    instanceName=self.instance_name,
                )
                slave.instantiate()
            self._slave = slave
            for name, value in (parameters or {}).items():
                self.set(name, value)
            if self.is_fmi3:
                slave.enterInitializationMode(startTime=start_time)
            else:
                slave.setupExperiment(startTime=start_time)
                slave.enterInitializationMode()
            slave.exitInitializationMode()
        except FmuError:
            self.close()
            raise
        except Exception as e:  # noqa: BLE001 - FMPy raises its own exceptions for FMI errors
            self.close()
            raise FmuError(f'{self.path.name} could not be initialised: {e}') from e
        self.time = start_time

    def _accessor(self, variable: FmuVariable, prefix: str):
        table = FMI3_ACCESSORS if self.is_fmi3 else FMI2_ACCESSORS
        suffix = table.get(variable.type)
        if suffix is None:
            raise FmuError(f'{variable.name} is a {variable.type}; only numeric and Boolean variables can be mapped')
        if self._slave is None:
            raise FmuError(f'{self.path.name} is not open')
        return getattr(self._slave, prefix + suffix)

    def set(self, name: str, value: Any) -> None:
        variable = self.variable(name)
        setter = self._accessor(variable, 'set')
        if variable.type == 'Boolean':
            value = bool(value)
        elif variable.type in INTEGER_TYPES:
            value = int(round(float(value)))
        else:
            value = float(value)
        try:
            setter([variable.value_reference], [value])
        except Exception as e:  # noqa: BLE001
            raise FmuError(f'Setting {name} failed: {e}') from e

    def get(self, name: str) -> Any:
        variable = self.variable(name)
        try:
            value = self._accessor(variable, 'get')([variable.value_reference])[0]
        except FmuError:
            raise
        except Exception as e:  # noqa: BLE001
            raise FmuError(f'Reading {name} failed: {e}') from e
        return bool(value) if variable.type == 'Boolean' else value

    def step(self, step_size: float) -> None:
        """Advance the model by `step_size` seconds from its current time."""
        if self._slave is None:
            raise FmuError(f'{self.path.name} is not open')
        try:
            result = self._slave.doStep(currentCommunicationPoint=self.time, communicationStepSize=step_size)
        except Exception as e:  # noqa: BLE001 - FMI error status
            raise FmuError(f'{self.path.name}: step at t={self.time:g} s failed: {e}') from e
        if self.is_fmi3 and result is not None and result[1]:  # terminateSimulation
            raise FmuError(f'{self.path.name} ended the simulation at t={self.time:g} s')
        self.time += step_size

    def close(self) -> None:
        slave, self._slave = self._slave, None
        if slave is not None:
            for call in ('terminate', 'freeInstance'):
                try:
                    getattr(slave, call)()
                except Exception as e:  # noqa: BLE001 - closing must not raise
                    logger.debug(f'{self.path.name}: {call} failed: {e}')
        if self._folder:
            shutil.rmtree(self._folder, ignore_errors=True)
            self._folder = None

    def __enter__(self) -> 'FmuModel':
        return self

    def __exit__(self, *exc) -> None:
        self.close()


@dataclass
class FmuMapping:
    """One FMU variable connected to a target ('Message.Signal' or 'var:name').

    input: the FMU variable gets `target value * scale + offset` before each step;
    output: the target gets `FMU value * scale + offset` after each step."""

    fmu: str
    target: str
    direction: str = INPUT
    scale: float = 1.0
    offset: float = 0.0

    def __post_init__(self) -> None:
        if self.direction not in DIRECTIONS:
            raise FmuError(f'A mapping direction is input or output, not {self.direction!r}')
        self.target_ref = Target.parse(self.target)

    def convert(self, value: Any) -> float:
        return float(value) * self.scale + self.offset

    def to_dict(self) -> Dict[str, Any]:
        return {'fmu': self.fmu, 'target': self.target, 'direction': self.direction, 'scale': self.scale,
                'offset': self.offset}  # fmt: skip

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'FmuMapping':
        return cls(
            str(data['fmu']),
            str(data['target']),
            str(data.get('direction', INPUT)),
            float(data.get('scale', 1.0)),
            float(data.get('offset', 0.0)),
        )


def _same_unit(a: str, b: str) -> bool:
    return a.strip().lower().replace(' ', '') == b.strip().lower().replace(' ', '')


def check_mappings(model: FmuModel, mappings: List[FmuMapping], database=None) -> List[str]:
    """Problems of a mapping table against the FMU and the database: unknown or unsuitable variables, unknown signals,
    units that differ while the mapping does not convert (scale 1, offset 0). Empty when everything fits."""
    problems = []
    seen_inputs: Dict[str, str] = {}
    for mapping in mappings:
        variable = model.variables.get(mapping.fmu)
        if variable is None:
            problems.append(f'{mapping.fmu}: no such FMU variable')
            continue
        if not variable.numeric:
            problems.append(f'{mapping.fmu}: a {variable.type} cannot be mapped (numbers and Booleans only)')
        if mapping.direction == INPUT:
            if variable.causality not in WRITABLE or (
                variable.causality == 'parameter' and variable.variability != 'tunable'
            ):
                problems.append(f'{mapping.fmu}: a {variable.variability} {variable.causality} cannot be an input')
            if mapping.fmu in seen_inputs:
                problems.append(f'{mapping.fmu}: fed by both {seen_inputs[mapping.fmu]} and {mapping.target}')
            seen_inputs[mapping.fmu] = mapping.target
        elif variable.causality not in READABLE:
            problems.append(f'{mapping.fmu}: a {variable.causality} cannot be read as an output')
        target = mapping.target_ref
        if target.is_variable or database is None:
            continue
        try:
            signal = _database_message(database, target.message).get_signal_by_name(target.signal)
        except Exception:  # noqa: BLE001 - GeneratorError or KeyError
            problems.append(f'{mapping.fmu}: no signal {target} in the database')
            continue
        signal_unit = str(signal.unit or '')
        if (
            variable.unit
            and signal_unit
            and not _same_unit(variable.unit, signal_unit)
            and mapping.scale == 1.0
            and mapping.offset == 0.0
        ):
            problems.append(
                f'{mapping.fmu} is in {variable.unit}, {target} in {signal_unit}: set a scale and offset to convert'
            )
    return problems


@dataclass
class CoSimulationStatus:
    steps: int = 0
    overruns: int = 0  # Steps that started more than one step size late
    resyncs: int = 0  # Times the schedule was moved because the model fell too far behind
    max_lateness: float = 0.0  # Seconds
    model_time: float = 0.0
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'steps': self.steps,
            'overruns': self.overruns,
            'resyncs': self.resyncs,
            'max_lateness_ms': round(self.max_lateness * 1000, 3),
            'model_time': round(self.model_time, 6),
            'errors': list(self.errors),
        }


class FmuCoSimulation:
    """Steps an FmuModel at a fixed step size, reading inputs from `read_input(target)` (None: keep the last value)
    and handing outputs to `write_output(target, value)`."""

    def __init__(
        self,
        model: FmuModel,
        mappings: List[FmuMapping],
        step_size: Optional[float] = None,
        read_input: Callable[[Target], Optional[float]] = lambda target: None,
        write_output: Callable[[Target, float], None] = lambda target, value: None,
        parameters: Optional[Dict[str, Any]] = None,
        max_catch_up: int = 10,
    ):
        self.model = model
        self.mappings = list(mappings)
        self.step_size = float(step_size or model.default_step or 0.001)
        if not self.step_size > 0:
            raise FmuError('The step size must be greater than 0')
        self.read_input = read_input
        self.write_output = write_output
        self.parameters = dict(parameters or {})
        self.max_catch_up = max(1, int(max_catch_up))
        self.status = CoSimulationStatus()
        self._task: Optional[asyncio.Task] = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def open(self) -> None:
        problems = [problem for problem in check_mappings(self.model, self.mappings) if 'no such' in problem]
        if problems:
            raise FmuError('; '.join(problems))
        self.model.open(self.parameters)

    def _error(self, text: str) -> None:
        if text not in self.status.errors:
            self.status.errors.append(text)
            logger.warning(f'FMU {self.model.path.name}: {text}')

    def step_once(self) -> None:
        """Inputs → one model step → outputs."""
        for mapping in self.mappings:
            if mapping.direction != INPUT:
                continue
            try:
                value = self.read_input(mapping.target_ref)
                if value is not None:
                    self.model.set(mapping.fmu, mapping.convert(value))
            except Exception as e:  # noqa: BLE001 - one bad input must not stop the model
                self._error(f'input {mapping.fmu} from {mapping.target}: {e}')
        self.model.step(self.step_size)
        self.status.steps += 1
        self.status.model_time = self.model.time
        for mapping in self.mappings:
            if mapping.direction != OUTPUT:
                continue
            try:
                self.write_output(mapping.target_ref, mapping.convert(self.model.get(mapping.fmu)))
            except Exception as e:  # noqa: BLE001
                self._error(f'output {mapping.fmu} to {mapping.target}: {e}')

    def start(self) -> None:
        """Open the model and step it in real time on the running event loop."""
        if self.running:
            return
        if not self.model.is_open:
            self.open()
        self._task = asyncio.get_running_loop().create_task(self._run(), name=f'FMU {self.model.path.name}')

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        due = loop.time()
        try:
            while True:
                now = loop.time()
                lateness = now - due
                if lateness > self.step_size:
                    self.status.overruns += 1
                    self.status.max_lateness = max(self.status.max_lateness, lateness)
                    if lateness > self.max_catch_up * self.step_size:
                        self.status.resyncs += 1
                        due = now  # Model time now runs behind the wall clock
                self.step_once()
                due += self.step_size
                await asyncio.sleep(max(0.0, due - loop.time()))
        except asyncio.CancelledError:
            raise
        except FmuError as e:
            self._error(str(e))

    def run_for(self, seconds: float) -> None:
        """Step as fast as possible (no real time) for `seconds` of model time: for tests and offline runs."""
        if not self.model.is_open:
            self.open()
        steps = int(round(seconds / self.step_size))
        for _ in range(steps):
            self.step_once()

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        self._task = None
        self.model.close()

    def to_dict(self) -> Dict[str, Any]:
        return {
            'fmu': str(self.model.path),
            'step_size': self.step_size,
            'parameters': dict(self.parameters),
            'mappings': [mapping.to_dict() for mapping in self.mappings],
        }


def wall_clock_benchmark(simulation: FmuCoSimulation, seconds: float) -> Dict[str, Any]:
    """Run a co-simulation in real time for `seconds` (its own event loop) and return its status: the gate check of
    the roadmap (overruns at a 1 ms step on this machine)."""

    async def run() -> None:
        simulation.start()
        await asyncio.sleep(seconds)
        simulation.stop()

    started = time.monotonic()
    asyncio.run(run())
    return {**simulation.status.to_dict(), 'wall_time': round(time.monotonic() - started, 3)}
