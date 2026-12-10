"""The API of test scripts: test modules, test cases and the test context `t` passed to them."""

import asyncio
import itertools
import math
import statistics
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Iterable, List, Optional, Union

import can

from can_explorer.core.security.secoc_check import SecOcError
from can_explorer.scripting.api import MessageBuffer, ReceivedMessage, ScriptError

if TYPE_CHECKING:
    from can_explorer.testing.runner import TestRunner

#: Selects frames: an identifier, a database message name, a function of the ReceivedMessage, or None for any.
Selector = Union[int, str, Callable[[ReceivedMessage], bool], None]

_order = itertools.count()


class Verdict:
    PASSED = 'passed'
    FAILED = 'failed'
    ERROR = 'error'
    SKIPPED = 'skipped'
    RUNNING = 'running'
    PENDING = 'pending'


class CheckFailed(Exception):
    """Raised by `t.require` and `t.fail`: ends the test case as failed."""


class TestSkipped(Exception):
    """Raised by `t.skip`: ends the test case as skipped."""

    __test__ = False


@dataclass
class Step:
    """One entry of a test case's log."""

    time: float  # Seconds since the test case started
    kind: str  # 'check', 'log', 'send', 'info' or 'error'
    text: str
    passed: Optional[bool] = None  # For checks


@dataclass
class CycleTimes:
    """Cycle time statistics of a message in milliseconds; NaN with fewer than two frames."""

    count: int
    mean: float = math.nan
    minimum: float = math.nan
    maximum: float = math.nan
    deviation: float = math.nan

    def __str__(self) -> str:
        if self.count < 2:
            return f'{self.count} frames'
        return (
            f'{self.count} frames, mean {self.mean:.1f} ms, min {self.minimum:.1f} ms, max {self.maximum:.1f} ms, '
            f'deviation {self.deviation:.1f} ms'
        )


def testcase(
    function: Optional[Callable] = None,
    *,
    title: Optional[str] = None,
    timeout: float = 30.0,
    params: Optional[Iterable[Any]] = None,
    ids: Optional[Iterable[str]] = None,
    requirements: Union[str, Iterable[str]] = (),
):
    """Mark a method of a TestModule as test case. Test cases run in the order they are defined.

    Examples:
        ```python
        @testcase
        async def engine_speed_is_sent(self, t): ...

        @testcase(title='Brake lights follow the pedal', timeout=10, requirements='REQ-BODY-012')
        async def brake_lights(self, t): ...

        @testcase(params=[800, 2000, 4000])                      # One test case per value
        async def idle_and_cruise(self, t, speed): ...

        @testcase(params=[{'gear': 1, 'limit': 50}, {'gear': 5, 'limit': 180}], ids=['first', 'fifth'])
        async def speed_limit(self, t, gear, limit): ...
        ```

    Args:
        title: Title in the results; defaults to the method name with spaces.
        timeout: The test case ends with an error when it runs longer (seconds).
        params: Run the test case once per item: a dict is passed as keyword arguments, a tuple as positional
            arguments, anything else as one argument after `t`. Each run is a test case of its own, named
            `method[id]`.
        ids: Names of the parameter sets in the results; by default the values, e.g. `gear=1,limit=50`.
        requirements: Requirement identifiers the test case verifies, e.g. 'REQ-ENG-001' or a list of them.
            The reports list the verdict per requirement.
    """
    params_list = list(params) if params is not None else None
    ids_list = list(ids) if ids is not None else None
    if params_list is not None and ids_list is not None and len(ids_list) != len(params_list):
        raise ValueError('ids needs one name per parameter set')
    requirement_list = (requirements,) if isinstance(requirements, str) else tuple(requirements)

    def mark(function: Callable) -> Callable:
        function._testcase = {
            'order': next(_order),
            'title': title,
            'timeout': timeout,
            'params': params_list,
            'ids': ids_list,
            'requirements': requirement_list,
        }
        return function

    return mark(function) if function is not None else mark


def parameter_id(value: Any) -> str:
    """The name of a parameter set in test case names, e.g. '800' or 'gear=1,limit=50'."""
    if isinstance(value, dict):
        return ','.join(f'{key}={parameter_id(item)}' for key, item in value.items())
    if isinstance(value, tuple):
        return ','.join(parameter_id(item) for item in value)
    if isinstance(value, float):
        return f'{value:g}'
    return str(value)


class TestModule:
    """Base class of test modules. Subclass it in a test script and mark its test methods with `@testcase`.

    The docstring describes the module in the results. `setup` runs before the first test case of the module and
    `teardown` after the last one; a failing setup marks all test cases of the module as errors.

    Attributes:
        requirements: Requirement identifiers all test cases of the module verify (besides their own).
        uds_request_id: CAN identifier of the UDS requests (`t.uds`), e.g. 0x7E0.
        uds_response_id: CAN identifier of the UDS responses, e.g. 0x7E8.
        uds_extended: Whether the UDS identifiers are extended (29 bit).
    """

    __test__ = False  # Not a pytest test class
    requirements: Union[str, Iterable[str]] = ()
    uds_request_id: Optional[int] = None
    uds_response_id: Optional[int] = None
    uds_extended: bool = False

    async def setup(self, t: 'TestContext') -> None:
        """Runs before the first test case of the module."""

    async def teardown(self, t: 'TestContext') -> None:
        """Runs after the last test case of the module, also when test cases failed."""


def _describe_selector(selector: Selector) -> str:
    if selector is None:
        return 'any frame'
    if isinstance(selector, int):
        return f'0x{selector:X}'
    if isinstance(selector, str):
        return selector
    return getattr(selector, '__name__', 'matching frame')


def _matcher(selector: Selector, condition: Optional[Callable[[ReceivedMessage], bool]]):
    def matches(msg: ReceivedMessage) -> bool:
        if isinstance(selector, int) and msg.id != selector:
            return False
        if isinstance(selector, str) and msg.name != selector:
            return False
        if callable(selector) and not selector(msg):
            return False
        return condition is None or bool(condition(msg))

    return matches


class TestContext:
    """The `t` of a test case: checks, sending, waiting for frames and signals, timing and diagnostics.

    Checks record a step and continue the test case; `require` and `fail` end it. Waits see the frames that arrive
    after they start, and, for the first wait after `send`, also those that arrived since the send (responses can
    come before the wait starts). Frames the test sent itself are never seen.
    """

    __test__ = False

    def __init__(self, runner: 'TestRunner', module: TestModule):
        self._runner = runner
        self._module = module
        self.steps: List[Step] = []
        self._started = time.monotonic()
        self.failed_checks = 0
        self._cleanups: List[Callable[[], None]] = []  # Run when the test case (or module, for setup) ends
        self._generators = None  # GeneratorBank of t.generate, created on first use

    def _close(self) -> None:
        """End what the context started (generators, manipulations), last first; called by the runner."""
        while self._cleanups:
            cleanup = self._cleanups.pop()
            try:
                cleanup()
            except Exception as e:  # noqa: BLE001 - every cleanup runs
                self._step('error', f'Cleanup failed: {e}', False)

    # Logging and checks

    @property
    def elapsed(self) -> float:
        """Seconds since the test case (or setup/teardown) started."""
        return time.monotonic() - self._started

    def _step(self, kind: str, text: str, passed: Optional[bool] = None) -> None:
        self.steps.append(Step(round(self.elapsed, 4), kind, text, passed))
        self._runner._changed()

    def log(self, *values: Any) -> None:
        """Add a line to the test case's log."""
        self._step('log', ' '.join(str(value) for value in values))

    def check(self, condition: Any, description: str) -> bool:
        """Record a check. A failed check fails the test case but lets it continue. Returns the result."""
        passed = bool(condition)
        if not passed:
            self.failed_checks += 1
        self._step('check', description, passed)
        return passed

    def check_equal(self, actual: Any, expected: Any, description: str = '', tolerance: float = 0.0) -> bool:
        """Check that `actual` equals `expected` (numbers within `tolerance`)."""
        if tolerance and isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
            passed = abs(actual - expected) <= tolerance
            detail = f'{actual!r} = {expected!r} ± {tolerance:g}'
        else:
            passed = actual == expected
            detail = f'{actual!r} == {expected!r}'
        return self.check(passed, f'{description}: {detail}' if description else detail)

    def check_range(self, value: Any, minimum: float, maximum: float, description: str = '') -> bool:
        """Check that `minimum <= value <= maximum`."""
        passed = value is not None and minimum <= value <= maximum
        detail = f'{minimum:g} ≤ {value!r} ≤ {maximum:g}'
        return self.check(passed, f'{description}: {detail}' if description else detail)

    def require(self, condition: Any, description: str) -> None:
        """Like `check`, but a failure ends the test case."""
        if not self.check(condition, description):
            raise CheckFailed(description)

    def fail(self, description: str) -> None:
        """End the test case as failed."""
        self.check(False, description)
        raise CheckFailed(description)

    def skip(self, reason: str) -> None:
        """End the test case as skipped, e.g. when the device under test lacks a feature."""
        self._step('info', f'Skipped: {reason}')
        raise TestSkipped(reason)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    # Shared variables of the simulation

    @property
    def variables(self):
        """Shared variables of the simulation of the connection (e.g. `t.variables['ignition'] = True`)."""
        return self._runner.variables

    # Stimulus

    def _generator_bank(self):
        from can_explorer.core.bench.generators import GeneratorBank, SignalSender, database_limits

        if self._generators is None:
            database = self._runner.runtime.database
            sender = SignalSender(database, self._runner._send, variables=self.variables)
            self._generators = GeneratorBank(sender, database_limits(database))
            self._cleanups.append(sender.stop)
            self._cleanups.append(self._generators.stop)
        return self._generators

    def generate(self, target: str, waveform: str = 'sine', **parameters: Any):
        """Drive a database signal or a shared variable with a waveform until the test case ends.

        `t.generate('EngineData.EngineSpeed', 'ramp', amplitude=3000, period=10)` sends EngineData every cycle time
        of the database (else every 100 ms) with the ramp in EngineSpeed; `t.generate('var:ignition', 'constant',
        offset=1)` sets a shared variable. Waveforms: constant, steps, ramp, sine, square, triangle, sawtooth,
        random_uniform, random_gaussian, table (see the user guide). Values outside the signal's range are clamped;
        the returned Generator counts them (`clamped`)."""
        from can_explorer.core.bench.generators import Generator, GeneratorError, Waveform

        bank = self._generator_bank()
        try:
            generator = Generator(target, Waveform(kind=waveform, **parameters))
        except (GeneratorError, TypeError) as e:
            raise ScriptError(str(e)) from e
        for old in bank.find(str(generator.target)):
            bank.remove(old)
        bank.add(generator)
        if bank.running:
            bank.start_generator(generator)
        else:
            bank.start()
        self._step('info', f'Generator {generator.target}: {waveform}')
        return generator

    def stop_generator(self, target: str) -> None:
        """Stop the waveform of a target (the last value stays)."""
        if self._generators is not None:
            for generator in self._generators.find(target):
                self._generators.remove(generator)
                if generator.clamped:
                    self._step('info', generator.report)

    def replay_signals(
        self,
        path: str,
        signals: List[str],
        start: Optional[float] = None,
        end: Optional[float] = None,
        speed: float = 1.0,
        loop: bool = False,
    ) -> List[Any]:
        """Replay recorded signals ('Message.Signal') of a log file as stimulus: the values change at their recorded
        times (divided by `speed`), in messages sent like `generate` does; `start`/`end` select a window (seconds
        from the first frame), `loop` repeats it. Returns the generators (signals missing from the log are left
        out)."""
        from can_explorer.core.bench.generators import GeneratorError, recording_stimulus

        bank = self._generator_bank()
        try:
            generators = recording_stimulus(path, self._runner.runtime.database, signals, start, end, speed, loop)
        except (GeneratorError, OSError, ValueError) as e:
            raise ScriptError(str(e)) from e
        for generator in generators:
            bank.add(generator)
            if bank.running:
                bank.start_generator(generator)
            else:
                bank.start()
        names = ', '.join(str(generator.target) for generator in generators) or 'no signals'
        self._step('info', f'Replaying {names} from {path}')
        return generators

    # Fault injection and network management

    def manipulate(self, name: str, action: str, selector: str = '', **parameters: Any):
        """Add a fault injection rule to the frames sent on the connection, as a context manager that removes it again,
        also when the test case fails (rules not used with `with` end with the test case):

        ```python
        with t.manipulate('frozen counter', 'freeze_signal', 'EngineData', signal='AliveCounter'):
            await t.expect_signal('EngineStatus.CounterError', 1, timeout=2)
        t.manipulate('lose 10 %', 'drop', '100-1FF', probability=0.1, seed=7)
        ```

        Actions: drop, delay, min_cycle, burst, duplicate, reorder, set_signal, offset_signal, freeze_signal,
        flip_bits, set_dlc (see the user guide). `seed` makes random choices repeatable. Rules apply to every frame
        the application sends on the connection (also the restbus and the simulation). Returns a handle whose `rule`
        has the live counters."""
        from can_explorer.core.bench.manipulation import ManipulationError, ManipulationRule, Manipulator

        session = self._runner.session
        seed = parameters.pop('seed', None)
        manipulator = session.manipulator
        if manipulator is None:
            manipulator = Manipulator(lambda: self._runner.runtime.database, seed=seed)
        elif seed is not None:
            manipulator.reseed(seed)
        try:
            rule = manipulator.add(ManipulationRule(name, action, selector, **parameters))
        except (ManipulationError, TypeError) as e:
            raise ScriptError(str(e)) from e
        if session.manipulator is None:
            session.set_manipulator(manipulator)
        self._step('info', f'Manipulation {name}: {action} {selector}'.rstrip())
        context = self

        class Handle:
            def __init__(self):
                self.rule = rule
                self.removed = False

            def remove(self) -> None:
                if self.removed:
                    return
                self.removed = True
                for frame in manipulator.remove(name):  # Frames held by a reorder rule go out now
                    session._send_now(frame)
                if not manipulator.rules and session.manipulator is manipulator:
                    session.set_manipulator(None)
                context._step('info', f'Manipulation {name} removed: {rule.applied} of {rule.matched} frames changed')

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> None:
                self.remove()

        handle = Handle()
        self._cleanups.append(handle.remove)
        return handle

    def nm_node(self, node_id: int, nm_id: int, **parameters: Any):
        """Start an AUTOSAR CanNm node (core/bench/nm_node.py) on the connection until the test case ends; returns its
        runner: `request()`, `release()`, `repeat_message()`, and `node.state` (bus_sleep, repeat_message,
        normal_operation, ready_sleep, prepare_bus_sleep)."""
        from can_explorer.core.bench.nm_node import NmConfig, NmError, NmNode, NmRunner

        try:
            runner = NmRunner(self._runner.session, NmNode(NmConfig(node_id, nm_id, **parameters)))
        except (NmError, TypeError) as e:
            raise ScriptError(str(e)) from e
        runner.start()
        self._cleanups.append(runner.stop)
        self._step('info', f'NM node 0x{node_id:02X} on 0x{nm_id:X}')
        return runner

    # Sending

    def message(self, name: str) -> MessageBuffer:
        """A buffer with the signals of a database message, to fill and send."""
        return self._runner.runtime.message(name)

    def send(
        self,
        message: Union[MessageBuffer, str, int],
        data: Union[bytes, Iterable[int], None] = None,
        *,
        extended: Optional[bool] = None,
        fd: bool = False,
        brs: Optional[bool] = None,
        esi: bool = False,
        remote: bool = False,
        secure: Optional[bool] = None,
        **signals: Any,
    ) -> None:
        """Send a frame: `t.send('BrakeCommand', Pressure=50)`, `t.send(buffer)` or `t.send(0x123, b'\\x01')`.

        A database message that is an AUTOSAR SecOC secured PDU is secured (new freshness value and MAC, with the
        key store's key) unless `secure=False`; frames given as an identifier and bytes are sent as given unless
        `secure=True`. `brs` (CAN FD bit rate switch) defaults to on, or for a database message to its CANFD_BRS
        attribute; `esi` sends the CAN FD error state indicator."""
        if isinstance(message, str):
            message = self.message(message).update(signals)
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
            name = message.name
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
            name = f'0x{msg.arbitration_id:X}'
        decoder = self._runner.session.decoder
        secured = decoder.is_secured(msg.arbitration_id, msg.is_extended_id)
        if secure if secure is not None else (secured and isinstance(message, MessageBuffer)):
            if not secured:
                raise ScriptError(f'{name} is not a SecOC secured PDU of the database')
            try:
                msg = decoder.secure(msg)
            except SecOcError as e:
                raise ScriptError(str(e)) from e
            name += ' (SecOC)'
        self._runner._send(msg)
        self._step('send', f'{name} [{bytes(msg.data).hex(" ").upper()}]')

    # SecOC

    def _secured(self, message: Union[str, MessageBuffer]):
        buffer = self.message(message) if isinstance(message, str) else message
        config = self._runner.session.decoder.secured_config(buffer.id, buffer.is_extended)
        verifier = self._runner.session.decoder.secoc
        if config is None:
            raise ScriptError(f'{buffer.name} is not a SecOC secured PDU of the database')
        if verifier is None:
            raise ScriptError('No security manager: SecOC frames cannot be checked or secured')
        return buffer, config, verifier

    def secoc_status(self, message: str) -> dict:
        """The SecOC checks of a secured PDU so far: counts of frames `ok`, `mac_errors`, `freshness_errors`,
        `not_checked` and `sent` (secured), and the `last` result as text."""
        _buffer, config, verifier = self._secured(message)
        statistics = verifier.statistics.get(config.pdu)
        empty = {'ok': 0, 'mac_errors': 0, 'freshness_errors': 0, 'not_checked': 0, 'sent': 0, 'last': ''}
        return statistics.as_dict() if statistics is not None else empty

    async def expect_secoc_ok(self, message: str, timeout: float = 1.0, description: str = '') -> bool:
        """Wait for the next frame of a SecOC secured PDU and check that its MAC and freshness value verify."""
        buffer, _config, _verifier = self._secured(message)
        msg = await self.wait_for_message(buffer.name, timeout)
        text = description or f'{buffer.name} passes SecOC verification within {timeout:g} s'
        if msg is None:
            return self.check(False, f'{text} (no frame)')
        result = self._runner.session.decoder.secoc_result(msg.raw)
        if result is None:
            return self.check(False, f'{text} (the frame was not checked)')
        return self.check(result.ok, f'{text} ({result.describe()})')

    def send_secoc_attack(self, message: Union[str, MessageBuffer], attack: str, **signals: Any) -> bytes:
        """Send a manipulated frame of a SecOC secured PDU that the receiving ECU must reject, for security tests
        on a bench you are authorised to test. `attack` is one of `can_explorer.core.security.secoc_check.ATTACKS`:
        'replay' (a frame sent before, again), 'stale_freshness' (a valid MAC over a used freshness value),
        'wrong_mac' or 'payload_bitflip'. Replay and stale freshness need a secured frame of the PDU sent first.
        Returns the data sent; check the ECU's reaction yourself, e.g. with `expect_no_message`."""
        buffer, config, verifier = self._secured(message)
        if signals:
            buffer.update(signals)
        try:
            data = verifier.manipulate(config, buffer.encode(), attack)
        except SecOcError as e:
            raise ScriptError(str(e)) from e
        msg = can.Message(
            arbitration_id=buffer.id,
            is_extended_id=buffer.is_extended,
            is_fd=buffer.is_fd,
            bitrate_switch=buffer.bitrate_switch,
            data=data,
        )
        self._runner._send(msg)
        self._step('send', f'{buffer.name} (SecOC {attack.replace("_", " ")}) [{data.hex(" ").upper()}]')
        return data

    # Waiting

    async def wait_for_message(
        self,
        selector: Selector = None,
        timeout: float = 1.0,
        condition: Optional[Callable[[ReceivedMessage], bool]] = None,
    ) -> Optional[ReceivedMessage]:
        """The next frame matching `selector` (and `condition`), or None after `timeout` seconds.

        Examples:
            ```python
            msg = await t.wait_for_message('EngineData')
            msg = await t.wait_for_message(0x7E8, timeout=0.5)
            msg = await t.wait_for_message('EngineData', condition=lambda m: m.signals['EngineSpeed'] > 2000)
            ```
        """
        return await self._runner._wait(_matcher(selector, condition), timeout)

    async def expect_message(
        self,
        selector: Selector,
        timeout: float = 1.0,
        condition: Optional[Callable[[ReceivedMessage], bool]] = None,
        description: str = '',
    ) -> Optional[ReceivedMessage]:
        """Wait for a frame and record whether it came in time."""
        msg = await self.wait_for_message(selector, timeout, condition)
        text = description or f'{_describe_selector(selector)} received within {timeout:g} s'
        self.check(msg is not None, text)
        return msg

    async def expect_no_message(self, selector: Selector, duration: float = 1.0, description: str = '') -> bool:
        """Check that no matching frame arrives for `duration` seconds."""
        msg = await self.wait_for_message(selector, duration)
        text = description or f'no {_describe_selector(selector)} for {duration:g} s'
        return self.check(msg is None, text if msg is None else f'{text} (got {msg!r})')

    @staticmethod
    def _split_key(key: str) -> tuple:
        message, _, signal = key.partition('.')
        if not signal:
            raise ScriptError(f'Signals are given as "Message.Signal", not {key!r}')
        return message, signal

    async def wait_for_signal(self, key: str, expected: Any = None, timeout: float = 1.0) -> Any:
        """Wait until signal `key` ("Message.Signal") has a value: any value, `expected`, or one for which the
        function `expected` returns True. Returns the value, or None after `timeout` seconds.

        Value table texts can be compared too: `await t.wait_for_signal('EngineData.GearPosition', 'First')`.
        """
        message, signal = self._split_key(key)

        def accepted(msg: ReceivedMessage) -> bool:
            if signal not in msg.signals:
                return False
            if expected is None:
                return True
            if callable(expected):
                return bool(expected(msg.signals[signal]))
            return msg.signals[signal] == expected or msg.labels.get(signal) == expected

        msg = await self.wait_for_message(message, timeout, accepted)
        if msg is None:
            return None
        value = msg.signals[signal]
        return msg.labels.get(signal, value) if isinstance(expected, str) else value

    async def expect_signal(self, key: str, expected: Any = None, timeout: float = 1.0, description: str = '') -> Any:
        """Wait for a signal value (see `wait_for_signal`) and record whether it came in time."""
        value = await self.wait_for_signal(key, expected, timeout)
        if description:
            text = description
        elif expected is None:
            text = f'{key} received within {timeout:g} s'
        elif callable(expected):
            name = getattr(expected, '__name__', '<lambda>')
            text = f'{key} meets {"the condition" if name == "<lambda>" else name} within {timeout:g} s'
        else:
            text = f'{key} = {expected!r} within {timeout:g} s'
        self.check(value is not None, f'{text}' + (f' (value {value!r})' if value is not None else ''))
        return value

    async def collect(self, selector: Selector = None, duration: float = 1.0) -> List[ReceivedMessage]:
        """All matching frames that arrive within `duration` seconds."""
        return await self._runner._collect(_matcher(selector, None), duration)

    async def measure_cycle_time(self, selector: Selector, duration: float = 1.0) -> CycleTimes:
        """Measure the cycle time of a message for `duration` seconds."""
        frames = await self.collect(selector, duration)
        times = [frame.timestamp for frame in frames]
        intervals = [(later - earlier) * 1000 for earlier, later in zip(times, times[1:], strict=False)]
        if not intervals:
            return CycleTimes(len(frames))
        return CycleTimes(
            len(frames),
            statistics.fmean(intervals),
            min(intervals),
            max(intervals),
            statistics.pstdev(intervals) if len(intervals) > 1 else 0.0,
        )

    async def expect_cycle_time(
        self, selector: Selector, expected_ms: float, tolerance: float = 0.1, duration: float = 1.0
    ) -> CycleTimes:
        """Check that the mean cycle time is within `tolerance` (a fraction, 0.1 = ±10 %) of `expected_ms`."""
        times = await self.measure_cycle_time(selector, duration)
        name = _describe_selector(selector)
        passed = times.count >= 2 and abs(times.mean - expected_ms) <= expected_ms * tolerance
        self.check(passed, f'cycle time of {name} {expected_ms:g} ms ± {tolerance * 100:g} %: {times}')
        return times

    # Diagnostics

    @property
    def uds(self):
        """UDS client (`can_explorer.core.diagnostics.uds.UdsClient`) on the module's `uds_request_id`/`uds_response_id`.

        Examples:
            ```python
            vin = await t.uds.read_data_by_identifier(0xF190)
            await t.uds.diagnostic_session_control(3)
            result = await t.uds.request(bytes([0x22, 0xF1, 0x90]))   # Negative responses as result
            ```
        """
        return self._runner._uds(self._module)
