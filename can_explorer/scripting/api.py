"""The API available to simulation scripts: Node, message buffers, timers and handler decorators."""

import asyncio
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional, Tuple

import can

if TYPE_CHECKING:
    from can_explorer.scripting.runtime import ScriptRuntime

Handler = Callable[..., Any]
MessageSelector = int | str


class ScriptError(Exception):
    """Errors caused by a script, e.g. sending an unknown message."""


# Handler decorators. They only mark the functions; the runtime collects them when a node is created.


def _mark(function: Handler, kind: str, value: Any = None) -> Handler:
    marks = getattr(function, '_can_explorer_handlers', [])
    marks.append((kind, value))
    function._can_explorer_handlers = marks
    return function


def on_start(function: Handler) -> Handler:
    """Called when the simulation starts."""
    return _mark(function, 'start')


def on_stop(function: Handler) -> Handler:
    """Called when the simulation stops."""
    return _mark(function, 'stop')


def on_message(*selectors: MessageSelector, bus: Optional[str] = None) -> Callable[[Handler], Handler]:
    """Called with a ReceivedMessage for frames with the given identifiers or database message names.

    Without selectors the handler receives every frame. A node does not receive the frames it sends itself.
    `bus` is the name of another connection to receive its frames (decoded with its database); by default the
    frames of the simulation's own connection.
    """

    def decorate(function: Handler) -> Handler:
        return _mark(function, 'message', (tuple(selectors), bus))

    return decorate


def on_signal(message: str, signal: str, bus: Optional[str] = None) -> Callable[[Handler], Handler]:
    """Called with (value, message) when the decoded value of a signal changes (and when first received).

    `bus` is the name of another connection, as for on_message.
    """

    def decorate(function: Handler) -> Handler:
        return _mark(function, 'signal', (message, signal, bus))

    return decorate


def on_variable(name: str) -> Callable[[Handler], Handler]:
    """Called with the new value when a shared variable changes (set by a node or a panel)."""

    def decorate(function: Handler) -> Handler:
        return _mark(function, 'variable', name)

    return decorate


class ReceivedMessage:
    """A frame delivered to a node. `signals` decodes it with the signal database on first access."""

    def __init__(self, msg: can.Message, runtime: 'ScriptRuntime', bus: Optional[str] = None):
        self.raw = msg
        self.bus = bus  # Connection name, None for the simulation's own connection
        self._runtime = runtime
        self._definition = runtime.definition_for(msg, bus)
        self._signals: Optional[Dict[str, Any]] = None

    @property
    def id(self) -> int:
        return self.raw.arbitration_id

    @property
    def data(self) -> bytes:
        return bytes(self.raw.data)

    @property
    def dlc(self) -> int:
        return self.raw.dlc

    @property
    def is_extended(self) -> bool:
        return self.raw.is_extended_id

    @property
    def is_fd(self) -> bool:
        return self.raw.is_fd

    @property
    def is_remote(self) -> bool:
        return self.raw.is_remote_frame

    @property
    def timestamp(self) -> float:
        return self.raw.timestamp

    @property
    def name(self) -> Optional[str]:
        """Message name from the signal database, None when unknown."""
        return self._definition.name if self._definition is not None else None

    @property
    def signals(self) -> Dict[str, Any]:
        """Physical signal values (numbers; use `labels` for the text of value tables)."""
        if self._signals is None:
            self._signals = self._runtime.decode(self.raw, numeric=True, bus=self.bus) or {}
        return self._signals

    @property
    def labels(self) -> Dict[str, Any]:
        """Signal values with value table texts where defined."""
        return self._runtime.decode(self.raw, numeric=False, bus=self.bus) or {}

    def __repr__(self) -> str:
        return f'<ReceivedMessage {self.name or hex(self.id)} {self.data.hex(" ")}>'


class MessageBuffer:
    """Signal values of a database message, sent with Node.send(). Missing values start at their initial value.

    Signals are accessed as items (buffer['EngineSpeed']) or attributes (buffer.EngineSpeed).
    """

    def __init__(self, definition, frame_id: int, extended: bool, fd: bool, bitrate_switch: Optional[bool] = None):
        object.__setattr__(self, '_definition', definition)
        object.__setattr__(self, 'id', frame_id)
        object.__setattr__(self, 'is_extended', extended)
        object.__setattr__(self, 'is_fd', fd)
        # CAN FD bit rate switch: the database's CANFD_BRS attribute (see message_buffer), else on for FD
        object.__setattr__(self, 'bitrate_switch', fd if bitrate_switch is None else fd and bitrate_switch)
        object.__setattr__(self, 'name', definition.name)
        object.__setattr__(self, '_values', dict(_initial_values(definition)))

    @property
    def signal_names(self) -> List[str]:
        return list(self._values)

    def __getitem__(self, signal: str):
        try:
            return self._values[signal]
        except KeyError:
            raise ScriptError(f'Message {self.name!r} has no signal {signal!r}') from None

    def __setitem__(self, signal: str, value) -> None:
        if signal not in self._values:
            raise ScriptError(f'Message {self.name!r} has no signal {signal!r}')
        self._values[signal] = value

    def __getattr__(self, signal: str):
        if signal.startswith('_'):
            raise AttributeError(signal)
        return self[signal]

    def __setattr__(self, signal: str, value) -> None:
        self[signal] = value

    def update(self, values: Dict[str, Any] = None, **signals) -> 'MessageBuffer':
        for signal, value in {**(values or {}), **signals}.items():
            self[signal] = value
        return self

    def encode(self) -> bytes:
        try:
            if hasattr(self._definition, 'signals') and hasattr(self._definition, 'frame_id'):
                return self._definition.encode(self._values, strict=False)  # cantools message
            return bytes(self._definition.encode(self._values))  # LDF frame
        except Exception as e:
            raise ScriptError(f'Cannot encode {self.name!r}: {e}') from e

    def __repr__(self) -> str:
        return f'<MessageBuffer {self.name} {self._values}>'


def _initial_values(definition) -> Iterable[Tuple[str, Any]]:
    if hasattr(definition, 'signals') and hasattr(definition, 'frame_id'):  # cantools
        for signal in definition.signals:
            initial = signal.initial
            if initial is None:
                initial = signal.minimum if signal.minimum is not None and signal.minimum > 0 else 0
            yield signal.name, initial
    else:  # LDF frame
        ldf = definition._ldf
        for name in definition.signal_names:
            yield name, ldf.get_signal(name).init_value


class Timer:
    """A one-shot or periodic timer created with Node.after() or Node.every()."""

    def __init__(self, node: 'Node', period: float, callback: Handler, args: tuple, repeat: bool):
        if period <= 0:
            raise ScriptError(f'Timer period must be positive, got {period}')
        self.period = period
        self._node = node
        self._callback = callback
        self._args = args
        self._repeat = repeat
        self._task = asyncio.get_running_loop().create_task(self._run(), name=f'{node.name} timer')

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time()
        while True:
            deadline += self.period
            await asyncio.sleep(max(0.0, deadline - loop.time()))
            self._node._runtime.call(self._node, self._callback, *self._args)
            if not self._repeat:
                return

    @property
    def running(self) -> bool:
        return not self._task.done()

    def cancel(self) -> None:
        self._task.cancel()


class Node:
    """Base class of simulated bus nodes. Subclass it in a simulation script.

    Attributes available in handlers: `name`, `variables` (shared with other nodes and panels) and
    `time` (seconds since the simulation started).
    """

    name: str = ''

    def __init__(self):
        if not self.name:
            self.name = type(self).__name__
        self._runtime: Optional['ScriptRuntime'] = None
        self._timers: List[Timer] = []

    # Wiring by the runtime

    def _attach(self, runtime: 'ScriptRuntime') -> None:
        self._runtime = runtime

    def _handlers(self, kind: str) -> List[Tuple[Handler, Any]]:
        handlers = []
        for attribute in dir(type(self)):
            function = getattr(type(self), attribute, None)
            for marked_kind, value in getattr(function, '_can_explorer_handlers', ()):
                if marked_kind == kind:
                    handlers.append((getattr(self, attribute), value))
        return handlers

    def _cancel_timers(self) -> None:
        for timer in self._timers:
            timer.cancel()
        self._timers.clear()
        bank = self.__dict__.pop('_generator_bank', None)
        if bank is not None:
            bank.stop()
        sender = self.__dict__.pop('_signal_sender', None)
        if sender is not None:
            sender.stop()

    def _require_runtime(self) -> 'ScriptRuntime':
        if self._runtime is None or not self._runtime.running:
            raise ScriptError('The simulation is not running')
        return self._runtime

    # API

    @property
    def variables(self):
        """Shared variables (`Variables`) of the simulation, also visible to the other nodes and to panels."""
        return self._runtime.variables

    @property
    def time(self) -> float:
        """Seconds since the simulation started."""
        return self._require_runtime().elapsed

    def message(self, name: str, bus: Optional[str] = None) -> MessageBuffer:
        """Create a buffer with the signals of a database message, to fill and send.

        Args:
            name: Message (or LIN frame) name in the loaded signal database.
            bus: Name of another connection whose database defines the message.

        Raises:
            ScriptError: No database is loaded, or it has no such message.
        """
        return self._require_runtime().message(name, bus)

    def send(
        self,
        message: MessageBuffer | str | int,
        data: bytes | Iterable[int] | None = None,
        *,
        extended: Optional[bool] = None,
        fd: bool = False,
        brs: Optional[bool] = None,
        esi: bool = False,
        remote: bool = False,
        bus: Optional[str] = None,
        **signals: Any,
    ) -> None:
        """Send a frame.

        Examples:
            ```python
            self.send(buffer)                          # A MessageBuffer from message()
            self.send('EngineData', EngineSpeed=1000)  # Other signals use their initial value
            self.send(0x123, b'\\x01\\x02')              # Raw data
            self.send(0x123, bytes(16), fd=True, brs=False)  # CAN FD, data phase at the nominal bit rate
            self.send(0x10, remote=True)               # Remote frame (a header on LIN)
            ```

        Args:
            message: A MessageBuffer, a database message name or a frame identifier.
            data: Raw data bytes when `message` is an identifier.
            extended: Extended identifier; defaults to identifiers above 0x7FF.
            fd: Send a CAN FD frame (database messages: as the database defines them).
            brs: CAN FD bit rate switch; by default on, or for a database message its CANFD_BRS attribute.
            esi: CAN FD error state indicator (sent as by an error passive node), for fault injection.
            remote: Send a remote frame.
            bus: Name of another connection to send on (e.g. the other side of a gateway); by default the
                simulation's own connection. Message names are looked up in that connection's database.
            **signals: Signal values when `message` is a database message name.

        Raises:
            ScriptError: The simulation is not running, the message is unknown or cannot be encoded, or the
                frame cannot be sent.
        """
        runtime = self._require_runtime()
        if isinstance(message, str):
            message = runtime.message(message, bus).update(signals)
        elif signals:
            raise ScriptError('Signal values can only be given with a database message name')
        if isinstance(message, MessageBuffer):
            msg = can.Message(
                arbitration_id=message.id,
                is_extended_id=message.is_extended,
                is_fd=message.is_fd,
                bitrate_switch=message.bitrate_switch if brs is None else message.is_fd and brs,
                error_state_indicator=message.is_fd and esi,
                data=message.encode(),
            )
        else:
            payload = bytes(data or b'')
            msg = can.Message(
                arbitration_id=int(message),
                is_extended_id=int(message) > 0x7FF if extended is None else extended,
                is_fd=fd,
                bitrate_switch=fd and (True if brs is None else brs),
                error_state_indicator=fd and esi,
                is_remote_frame=remote,
                dlc=8 if remote and not payload else None,
                data=payload,
            )
        runtime.send(self, msg, bus)

    def every(self, period: float, callback: Handler, *args: Any) -> Timer:
        """Call `callback(*args)` periodically until the simulation stops or the timer is cancelled.

        Args:
            period: Period in seconds. The schedule does not drift.
            callback: Function or method to call.
            *args: Arguments passed to the callback.
        """
        self._require_runtime()
        timer = Timer(self, period, callback, args, repeat=True)
        self._timers.append(timer)
        return timer

    def after(self, delay: float, callback: Handler, *args: Any) -> Timer:
        """Call `callback(*args)` once.

        Args:
            delay: Delay in seconds.
            callback: Function or method to call.
            *args: Arguments passed to the callback.
        """
        self._require_runtime()
        timer = Timer(self, delay, callback, args, repeat=False)
        self._timers.append(timer)
        return timer

    def generate(self, target: str, waveform: str = 'sine', **parameters: Any):
        """Drive a database signal or a shared variable with a waveform until the simulation stops.

        Examples:
            ```python
            self.generate('EngineData.EngineSpeed', 'sine', amplitude=1000, offset=2000, period=5)
            self.generate('var:ignition', 'square', amplitude=0.5, offset=0.5, period=10)
            self.generate('EngineData.CoolantTemp', 'table', points=[(0, 20), (60, 90)])
            ```

        Args:
            target: 'Message.Signal' (the message is sent every cycle time of the database, else every 100 ms, with
                the initial values of its other signals) or 'var:name' for a shared variable.
            waveform: constant, steps, ramp, sine, square, triangle, sawtooth, random_uniform, random_gaussian or
                table (see core/bench/generators.py for the parameters: amplitude, offset, period, phase, delay,
                repetitions, duty, values, points, interpolation, seed).

        Returns:
            The `Generator`, with its live state (e.g. `clamped`: values limited to the signal's range).
        """
        from can_explorer.core.bench.generators import (
            Generator,
            GeneratorBank,
            GeneratorError,
            SignalSender,
            Waveform,
            database_limits,
        )

        runtime = self._require_runtime()
        bank = self.__dict__.get('_generator_bank')
        if bank is None:
            sender = SignalSender(
                runtime.database,
                lambda frame: runtime.send(self, frame),
                variables=runtime.variables,
            )
            bank = GeneratorBank(sender, database_limits(runtime.database))
            self.__dict__['_generator_bank'], self.__dict__['_signal_sender'] = bank, sender
        try:
            generator = Generator(target, Waveform(kind=waveform, **parameters))
        except (GeneratorError, TypeError) as e:
            raise ScriptError(str(e)) from e
        for old in bank.find(str(generator.target)):
            bank.remove(old)
        bank.add(generator)
        if not bank.running:
            bank.start()
        else:
            bank.start_generator(generator)
        return generator

    def stop_generator(self, target: str) -> None:
        """Stop the waveform of a target started with `generate` (the last value stays)."""
        bank = self.__dict__.get('_generator_bank')
        for generator in bank.find(target) if bank is not None else []:
            bank.remove(generator)

    def log(self, *values) -> None:
        """Write the values, separated by spaces, to the simulation console."""
        if self._runtime is not None:
            self._runtime.log(self.name, ' '.join(str(value) for value in values))

    def __repr__(self) -> str:
        return f'<Node {self.name}>'


class Gateway(Node):
    """Forwards frames received on one bus to another, like a gateway ECU between two networks.

    Subclass it and set the class attributes:

    ```python
    class BodyGateway(Gateway):
        source = 'Powertrain'        # Connection names; '' is the simulation's own connection
        target = 'Body'
        ids = [0x100, 'VehicleSpeed']  # Identifiers or database names of the source bus; None: all frames
        both_directions = False      # Also forward frames of `ids` from the target to the source
    ```

    Only received frames are forwarded, so frames sent by the gateway itself (or any other node) never loop.
    Override `transform(msg, to_bus)` to change frames on the way (e.g. another identifier) or to drop them
    (return None).
    """

    source: str = ''
    target: str = ''
    ids: Optional[Iterable[MessageSelector]] = None
    both_directions: bool = False

    def __init__(self):
        super().__init__()
        self.forwarded = 0

    @property
    def buses(self) -> Tuple[str, str]:
        return self.source, self.target

    def _handlers(self, kind: str) -> List[Tuple[Handler, Any]]:
        handlers = super()._handlers(kind)
        if kind == 'message':
            selectors = tuple(self.ids) if self.ids is not None else ()
            handlers.append((lambda msg: self._forward(msg, self.target), (selectors, self.source or None)))
            if self.both_directions:
                handlers.append((lambda msg: self._forward(msg, self.source), (selectors, self.target or None)))
        return handlers

    def transform(self, msg: ReceivedMessage, to_bus: str) -> Optional[can.Message]:
        """The frame to send on `to_bus`; by default an unchanged copy of the received frame."""
        raw = msg.raw
        return can.Message(
            arbitration_id=raw.arbitration_id,
            is_extended_id=raw.is_extended_id,
            is_fd=raw.is_fd,
            bitrate_switch=raw.bitrate_switch,
            is_remote_frame=raw.is_remote_frame,
            dlc=raw.dlc,
            data=bytes(raw.data),
        )

    def _forward(self, msg: ReceivedMessage, to_bus: str) -> None:
        if not msg.raw.is_rx:
            return  # Sent from this side (possibly by the gateway): forwarding it back would loop
        frame = self.transform(msg, to_bus)
        if frame is None:
            return
        self._require_runtime().send(self, frame, to_bus or None)
        self.forwarded += 1


class FmuNode(Node):
    """Runs an FMU (FMI 2.0/3.0 co-simulation) as a bus node: the model steps at a fixed step size, its inputs come
    from received signals or shared variables, its outputs go to signals (sent cyclically) or shared variables.
    Needs the `fmi` extra.

    Subclass it and set the class attributes:

    ```python
    class Plant(FmuNode):
        fmu = 'models/vehicle.fmu'            # Relative to the script file
        step = 0.001                          # Seconds; default: the FMU's default experiment, else 1 ms
        inputs = {'throttle': 'EngineControl.Throttle', 'grade': 'var:road_grade'}
        outputs = {'speed': 'VehicleSpeed.WheelSpeed', 'rpm': 'var:engine_rpm'}
        parameters = {'mass': 1500}           # Set before initialisation
        scaling = {'speed': (3.6, 0)}         # FMU variable → (scale, offset): m/s → km/h
        send_period = 0.1                     # Output messages without a cycle time in the database
    ```

    `status` holds the step count, overruns (steps that started more than one step late), resyncs and errors;
    the mapping is checked against the model description and the database when the simulation starts, and the
    problems are logged.
    """

    fmu: str = ''
    step: Optional[float] = None
    inputs: Dict[str, str] = {}
    outputs: Dict[str, str] = {}
    parameters: Dict[str, Any] = {}
    scaling: Dict[str, Tuple[float, float]] = {}
    send_period: float = 0.1

    def __init__(self):
        super().__init__()
        self.simulation = None
        self._input_values: Dict[str, float] = {}
        self._buffers: Dict[str, MessageBuffer] = {}

    @property
    def status(self) -> Dict[str, Any]:
        return self.simulation.status.to_dict() if self.simulation is not None else {}

    def _fmu_path(self):
        import inspect
        from pathlib import Path

        path = Path(self.fmu)
        if not path.is_absolute():
            try:
                path = Path(inspect.getfile(type(self))).parent / path
            except (TypeError, OSError):
                pass
        return path

    def _mappings(self):
        from can_explorer.core.bench.fmu import FmuMapping

        mappings = []
        for direction, table in (('input', self.inputs), ('output', self.outputs)):
            for name, target in table.items():
                scale, offset = self.scaling.get(name, (1.0, 0.0))
                mappings.append(FmuMapping(name, target, direction, scale, offset))
        return mappings

    def _input_messages(self) -> Tuple[str, ...]:
        names = []
        for target in self.inputs.values():
            if not target.startswith('var:'):
                names.append(target.partition('.')[0])
        return tuple(dict.fromkeys(names))

    def _handlers(self, kind: str) -> List[Tuple[Handler, Any]]:
        handlers = super()._handlers(kind)
        if kind == 'start':
            handlers.insert(0, (self._start_fmu, None))
        elif kind == 'stop':
            handlers.append((self._stop_fmu, None))
        elif kind == 'message' and self._input_messages():
            handlers.append((self._receive_inputs, (self._input_messages(), None)))
        return handlers

    def _receive_inputs(self, msg: ReceivedMessage) -> None:
        for name, value in (msg.signals or {}).items():
            if isinstance(value, (int, float)):
                self._input_values[f'{msg.name}.{name}'] = float(value)

    def _read_input(self, target) -> Optional[float]:
        if target.is_variable:
            value = self.variables.get(target.variable)
            return float(value) if isinstance(value, (int, float, bool)) else None
        return self._input_values.get(str(target))

    def _write_output(self, target, value: float) -> None:
        if target.is_variable:
            self.variables.set(target.variable, value)
            return
        buffer = self._buffers.get(target.message)
        if buffer is None:
            buffer = self._buffers[target.message] = self.message(target.message)
            definition = buffer._definition
            cycle = getattr(definition, 'cycle_time', None)
            self.every((cycle / 1000.0) if cycle else self.send_period, self.send, buffer)
        buffer[target.signal] = value

    def _start_fmu(self) -> None:
        from can_explorer.core.bench.fmu import FmuCoSimulation, FmuModel, check_mappings

        runtime = self._require_runtime()
        model = FmuModel(self._fmu_path(), instance_name=self.name)
        mappings = self._mappings()
        for problem in check_mappings(model, mappings, runtime.database):
            self.log(f'FMU mapping: {problem}')
        self.simulation = FmuCoSimulation(
            model,
            mappings,
            self.step,
            read_input=self._read_input,
            write_output=self._write_output,
            parameters=self.parameters,
        )
        self.simulation.start()
        self.log(f'FMU {model.path.name} (FMI {model.fmi_version}) running at {self.simulation.step_size * 1000:g} ms')

    def _stop_fmu(self) -> None:
        if self.simulation is not None:
            status = self.simulation.status
            self.simulation.stop()
            self.log(f'FMU stopped after {status.steps} steps, {status.overruns} overruns, {status.resyncs} resyncs')
        self._buffers.clear()


class NmNode(Node):
    """An AUTOSAR CanNm node (core/bench/nm_node.py) in the simulation: it wakes the network, keeps it awake and goes
    to bus sleep with the other nodes. A panel or another node requests and releases the network through a shared
    variable.

    ```python
    class BodyNm(NmNode):
        node_id = 0x21
        nm_id = 0x521                  # Its NM PDU; the network's NM PDUs are rx_base … rx_base + rx_count - 1
        request_variable = 'body_awake'  # 1: network requested, 0: released
        cycle_time, timeout = 0.5, 2.0
    ```

    `nm` is the running state machine (`nm.state`, `nm.events`); `request()`, `release()` and `repeat_message()`
    work from handlers too.
    """

    node_id: int = 0x01
    nm_id: int = 0x501
    rx_base: int = 0x500
    rx_count: int = 0x100
    extended: bool = False
    length: int = 8
    cycle_time: float = 0.5
    timeout: float = 2.0
    repeat_message_time: float = 1.5
    wait_bus_sleep_time: float = 1.5
    passive_wakeup: bool = True
    user_data: bytes = b''
    pn_requests: Tuple[int, ...] = ()
    request_variable: str = 'nm_request'

    def __init__(self):
        super().__init__()
        self.nm = None
        self._runner = None

    def _handlers(self, kind: str) -> List[Tuple[Handler, Any]]:
        handlers = super()._handlers(kind)
        if kind == 'start':
            handlers.insert(0, (self._start_nm, None))
        elif kind == 'stop':
            handlers.append((self._stop_nm, None))
        elif kind == 'variable' and self.request_variable:
            handlers.append((self._requested, self.request_variable))
        return handlers

    def _start_nm(self) -> None:
        from can_explorer.core.bench.nm_node import NmConfig, NmNode as Machine, NmRunner

        runtime = self._require_runtime()
        config = NmConfig(
            self.node_id,
            self.nm_id,
            self.rx_base,
            self.rx_count,
            self.extended,
            self.length,
            self.cycle_time,
            self.timeout,
            self.repeat_message_time,
            self.wait_bus_sleep_time,
            self.passive_wakeup,
            self.user_data,
            tuple(self.pn_requests),
        )
        self.nm = Machine(config)
        self._runner = NmRunner(runtime.session, self.nm)
        self._runner.start()
        if self.request_variable and self.variables.get(self.request_variable):
            self.request()

    def _stop_nm(self) -> None:
        if self._runner is not None:
            self._runner.stop()
            self._runner = None

    def _requested(self, value) -> None:
        if value:
            self.request()
        else:
            self.release()

    def request(self) -> None:
        if self._runner is not None:
            self._runner.request()

    def release(self) -> None:
        if self._runner is not None:
            self._runner.release()

    def repeat_message(self) -> None:
        if self._runner is not None:
            self._runner.repeat_message()
