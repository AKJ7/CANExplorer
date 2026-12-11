import uuid
from types import SimpleNamespace

import can
import pytest

from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.databases.decoding import DbcDecoder
from can_explorer.core.hil.bindings import (
    Binding,
    BindingEngine,
    BindingError,
    Endpoint,
    binding_edges,
    bindings_from_list,
    check_bindings,
    fmu_writers,
)
from can_explorer.core.hil.io_manager import IoManager
from can_explorer.core.hil.variables import Declarations, VariableDeclaration, Variables
from can_explorer.scripting import FmuNode, ScriptRuntime
from tests.unit.waiting import wait_until


def test_endpoints():
    assert Endpoint.parse('var: Bench::KL15') == Endpoint('variable', 'Bench::KL15')
    assert Endpoint.parse('EngineData.EngineSpeed') == Endpoint('signal', 'EngineData.EngineSpeed')
    io = Endpoint.parse('io:daq/port0.line1')
    assert (io.kind, io.device, io.channel, io.key) == ('io', 'daq', 'port0.line1', 'io:daq/port0.line1')
    signal = Endpoint.parse('EngineData.EngineSpeed')
    assert (signal.message, signal.signal) == ('EngineData', 'EngineSpeed')
    for bad in ('var:', 'io:daq', 'io:/x', 'EngineData', ''):
        with pytest.raises(BindingError):
            Endpoint.parse(bad)


def test_conversion():
    assert Binding('var:a', 'var:b').convert('text') == 'text'  # Unconverted values pass through
    assert Binding('var:a', 'var:b', scale=2, offset=1).convert(3) == 7.0
    assert Binding('var:a', 'var:b', scale=2).convert(True) == 2.0
    table = Binding('var:a', 'var:b', table=[(10, 100), (0, 0), (20, 0)])
    assert table.table == [(0.0, 0.0), (10.0, 100.0), (20.0, 0.0)]
    assert [table.convert(x) for x in (-5, 0, 5, 10, 15, 25)] == [0, 0, 50, 100, 50, 0]
    assert table.convert_range(0, 20) == (0, 100)
    assert Binding('var:a', 'var:b', scale=-2).convert_range(0, 5) == (-10, 0)
    with pytest.raises(BindingError, match='not a number'):
        Binding('var:a', 'var:b', scale=2).convert('text')
    with pytest.raises(BindingError, match='feed itself'):
        Binding('var:a', 'var: a')
    with pytest.raises(BindingError, match='each x value once'):
        Binding('var:a', 'var:b', table=[(1, 1), (1, 2)])
    with pytest.raises(BindingError, match='two points'):
        Binding('var:a', 'var:b', table=[(1, 1)])


def test_round_trip():
    bindings = [
        Binding('EngineData.EngineSpeed', 'var:Plant::Rpm'),
        Binding('var:x', 'io:sim/ao0', 0.1, 1, name='scaled', enabled=False),
        Binding('io:sim/ai0', 'var:y', table=[(0, 0), (5, 100)]),
    ]
    loaded, problems = bindings_from_list([b.to_dict() for b in bindings] + [{'source': 'var:a'}, {'source': 'x'}])
    assert [b.to_dict() for b in loaded] == [b.to_dict() for b in bindings] and len(problems) == 2


class Recorder:
    def __init__(self):
        self.signals, self.io = [], []

    def signal(self, endpoint, value):
        self.signals.append((endpoint.name, value))

    def write_io(self, device, channel, value):
        self.io.append((f'{device}/{channel}', value))


def engine_with(*bindings, declarations=()):
    holder = []
    variables = Variables(lambda name, value: holder and holder[0].on_variable(name, value))
    for declaration in declarations:
        variables.declare(declaration)
    recorder, logs = Recorder(), []
    engine = BindingEngine(variables, recorder.signal, recorder.write_io, logs.append)
    holder.append(engine)
    engine.set_bindings(bindings)
    return engine, variables, recorder, logs


def test_changes_spread_along_chains():
    engine, variables, recorder, logs = engine_with(
        Binding('EngineData.EngineSpeed', 'var:rpm', scale=0.001),
        Binding('var:rpm', 'io:sim/ao0'),
        Binding('var:rpm', 'VehicleSpeed.WheelSpeed', scale=10),
        Binding('io:sim/ai0', 'var:measured'),
    )
    engine.on_signals('EngineData', {'EngineSpeed': 3000.0})
    assert variables.get('rpm') is None  # Not running yet
    engine.start()
    engine.on_signals('EngineData', {'EngineSpeed': 3000.0, 'CoolantTemp': 90})
    assert variables['rpm'] == 3.0
    assert recorder.io == [('sim/ao0', 3.0)] and recorder.signals == [('VehicleSpeed.WheelSpeed', 30.0)]
    engine.on_io('sim', 'ai0', 2.5)
    assert variables['measured'] == 2.5
    assert [status['writes'] for status in engine.status_list()] == [1, 1, 1, 1]
    engine.stop()
    engine.on_io('sim', 'ai0', 1.0)
    assert variables['measured'] == 2.5 and logs == []


def test_opposite_bindings_do_not_loop():
    engine, variables, recorder, logs = engine_with(Binding('var:a', 'var:b', offset=1), Binding('var:b', 'var:a'))
    engine.start()
    variables['a'] = 1
    assert variables['b'] == 2.0 and variables['a'] == 1
    variables['b'] = 10
    assert variables['a'] == 10


def test_start_pushes_current_variable_values():
    engine, variables, recorder, logs = engine_with(Binding('var:ignition', 'io:sim/do0'))
    variables['ignition'] = True
    engine.start()
    assert recorder.io == [('sim/do0', True)]


def test_errors_are_counted_and_reported_once_without_stopping_other_bindings():
    engine, variables, recorder, logs = engine_with(
        Binding('var:x', 'var:limited'),
        Binding('var:x', 'io:sim/ao0'),
        declarations=[VariableDeclaration('limited', 'int', maximum=10)],
    )
    engine.start()
    variables['x'] = 4.6
    assert variables['limited'] == 5  # Rounded for an int variable
    variables['x'] = 20
    variables['x'] = 30
    assert variables['limited'] == 5 and recorder.io[-1] == ('sim/ao0', 30)
    status = engine.status_list()[0]
    assert status['errors'] == 2 and 'above the maximum 10' in status['error']
    assert len(logs) == 2  # One message per distinct error text
    engine.write_io = None
    variables['x'] = 1
    assert 'no I/O devices are open' in engine.status_list()[1]['error']


class FakeSignal:
    def __init__(self, unit='', minimum=None, maximum=None):
        self.unit, self.minimum, self.maximum = unit, minimum, maximum
        self.is_float, self.length, self.is_signed = True, 16, False


class FakeMessage:
    def __init__(self, name, signals):
        self.name, self._signals = name, signals

    def get_signal_by_name(self, name):
        return self._signals[name]


class FakeDatabase:
    def __init__(self):
        self._messages = [FakeMessage('Engine', {'Speed': FakeSignal('rpm', 0, 8000), 'Temp': FakeSignal('degC')})]

    def messages(self):
        return self._messages


def test_check_bindings():
    declarations = Declarations(
        [
            VariableDeclaration('rpm', 'float', 'rpm', 0, 5000),
            VariableDeclaration('volts', 'float', 'V', 0, 10),
        ]
    )
    channels = {
        'sim/ao0': SimpleNamespace(output=True, unit='V', minimum=0.0, maximum=5.0),
        'sim/ai0': SimpleNamespace(output=False, unit='V', minimum=0.0, maximum=10.0),
    }
    bindings = [
        Binding('Engine.Speed', 'var:rpm'),  # 0..8000 rpm into 0..5000
        Binding('Engine.Temp', 'var:volts'),  # degC into V without conversion
        Binding('var:volts', 'io:sim/ao0'),  # 0..10 V into 0..5 V
        Binding('io:sim/ao0', 'var:volts'),  # Output used as a source; volts written twice
        Binding('var:undeclared', 'io:sim/ai0'),  # Undeclared; an input as a target
        Binding('Engine.Missing', 'io:sim/nothing'),
        Binding('var:rpm', 'io:sim/ao0', scale=0.001, name='ok'),
        Binding('var:rpm', 'var:volts', enabled=False),
    ]
    problems = check_bindings(bindings, declarations, FakeDatabase(), channels, [('var:rpm', 'FMU Plant.rpm')])
    expected = [
        'values from 0 to 8000 can reach var:rpm, which takes 0 to 5000',
        'Engine.Temp is in degC, var:volts in V',
        'values from 0 to 10 can reach io:sim/ao0, which takes 0 to 5',
        'sim/ao0 is an output and cannot be a source',
        'variable undeclared is not declared',
        'sim/ai0 is an input and cannot be written',
        'no signal Engine.Missing in the database',
        'no I/O channel sim/nothing',
        'var:rpm is written by 2 sources: FMU Plant.rpm, Engine.Speed → var:rpm',
        'var:volts is written by 2 sources',
        'io:sim/ao0 is written by 2 sources',
    ]
    for text in expected:
        assert any(text in problem for problem in problems), (text, problems)
    assert len(problems) == len(expected)
    # Without declarations, database and channels, only what can be known is checked
    assert check_bindings([Binding('var:a', 'var:b')]) == []


class Plant(FmuNode):
    fmu = 'plant.fmu'
    inputs = {'throttle': 'EngineData.EngineSpeed'}
    outputs = {'speed': 'var:vehicle_speed'}


def test_edges_include_fmu_nodes_and_generators():
    plant = Plant()
    edges = binding_edges([Binding('var:a', 'io:sim/ao0', name='drive')], [plant, object()], [('ramp', 'var:a')])
    assert [(e.source, e.target, e.via) for e in edges] == [
        ('var:a', 'io:sim/ao0', 'binding'),
        ('EngineData.EngineSpeed', 'fmu:Plant.throttle', 'fmu'),
        ('fmu:Plant.speed', 'var:vehicle_speed', 'fmu'),
        ('generator:ramp', 'var:a', 'generator'),
    ]
    assert fmu_writers([plant]) == [('var:vehicle_speed', 'FMU Plant.speed')]


@pytest.fixture
async def runtime(data_dir):
    channel = f'bind-{uuid.uuid4().hex}'
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    session.start()
    database = DbcDecoder(data_dir / 'example.dbc')
    logs = []
    runtime = ScriptRuntime(session, lambda: database, lambda level, source, text: logs.append((level, source, text)))
    peer = can.Bus(interface='virtual', channel=channel)
    yield runtime, peer, logs
    runtime.stop()
    peer.shutdown()
    session.stop()


async def test_runtime_runs_bindings_between_bus_variables_and_io(runtime):
    runtime, peer, logs = runtime
    io = IoManager()
    io.open('sim', 'simulated')
    runtime.io = io
    runtime.bindings.set_bindings(
        [
            Binding('EngineData.EngineSpeed', 'var:rpm'),
            Binding('var:rpm', 'io:sim/ao0', scale=0.001),
            Binding('io:sim/ai0', 'var:ai0'),
            Binding('var:target', 'VehicleSpeed.WheelSpeed'),
        ]
    )
    runtime.variables['target'] = 42.0
    runtime.start()
    # Received frames are decoded only for the bound messages
    peer.send(can.Message(arbitration_id=0x100, is_extended_id=False, data=bytes([0x40, 0x1F, 0, 0, 0, 0, 0, 0])))
    assert await wait_until(lambda: runtime.variables.get('rpm') == 2000.0)
    assert await wait_until(lambda: io.devices['sim'].written.get('ao0') == 2.0)
    io.devices['sim'].executor.submit(lambda: None).result()  # The queued write reached the device
    io.poll_sync()
    assert runtime.variables['ai0'] == 2.0  # Through the simulated wiring ao0 → ai0
    # A variable bound to a signal is sent cyclically by the runtime's own sender
    received = []

    def collect():
        msg = peer.recv(timeout=0)
        while msg is not None:
            received.append(msg)
            msg = peer.recv(timeout=0)
        return [msg for msg in received if msg.arbitration_id == 2566844926 & 0x1FFFFFFF]

    assert await wait_until(lambda: collect())
    frame = collect()[0]
    assert frame is not None
    assert int.from_bytes(frame.data[1:3], 'little') * 0.00390625 == 42.0
    runtime.stop()
    assert runtime._binding_listener is None and runtime._binding_sender is None
    io.close_all()
