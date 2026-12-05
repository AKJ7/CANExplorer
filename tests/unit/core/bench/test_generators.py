"""Signal generators: exact waveform values, clamping, reproducible random values, delays and repetitions, the
sinks and recorded signals as stimulus."""

import asyncio
import math
from pathlib import Path

import can
import cantools
import pytest

from can_explorer.core.bench import generators as g
from can_explorer.core.bench.generators import Generator, GeneratorBank, GeneratorError, Target, Waveform
from tests.unit.waiting import wait_until

DBC = Path(__file__).parents[3] / 'data' / 'example.dbc'


@pytest.fixture(scope='module')
def database():
    return cantools.database.load_file(str(DBC))


@pytest.mark.parametrize(
    'waveform, times, expected',
    [
        (Waveform(g.CONSTANT, offset=3), [0, 10], [3, 3]),
        (Waveform(g.STEPS, values=[1, 2, 3, 4], period=4), [0, 0.99, 1, 2.5, 3.5, 4.0], [1, 1, 2, 3, 4, 1]),
        (Waveform(g.RAMP, amplitude=10, offset=5, period=2), [0, 1, 2, 5], [5, 10, 15, 15]),
        (Waveform(g.SINE, amplitude=2, offset=1, period=4), [0, 1, 2, 3], [1, 3, 1, -1]),
        (Waveform(g.SINE, amplitude=1, period=4, phase=90), [0, 1], [1, 0]),
        (Waveform(g.SQUARE, amplitude=1, period=2, duty=0.25), [0, 0.49, 0.5, 1.9], [1, 1, -1, -1]),
        (Waveform(g.TRIANGLE, amplitude=1, period=4), [0, 1, 2, 3], [-1, 0, 1, 0]),
        (Waveform(g.SAWTOOTH, amplitude=1, offset=10, period=4), [0, 1, 2, 3.999], [9, 9.5, 10, 11]),
        (
            Waveform(g.TABLE, points=[(0, 0), (1, 10), (3, 0)]),
            [0, 0.5, 1, 2, 3, 3.5],
            [0, 5, 10, 5, 0, 5],
        ),
        (Waveform(g.TABLE, points=[(0, 0), (1, 10)], interpolation=g.STEP), [0, 0.99, 1.0], [0, 0, 0]),
    ],
)
def test_waveform_values(waveform, times, expected):
    assert [waveform.value_at(t) for t in times] == pytest.approx(expected, abs=1e-3)


def test_delay_and_repetitions():
    waveform = Waveform(g.SQUARE, amplitude=1, period=1, delay=2, repetitions=2)
    assert waveform.value_at(1.9) is None
    assert waveform.value_at(2.0) == 1
    assert waveform.duration == 4
    assert waveform.value_at(10) == 1  # Holds the value where the next period would begin
    ramp = Waveform(g.RAMP, amplitude=1, period=1)
    assert ramp.duration == 1 and ramp.value_at(7) == 1
    table = Waveform(g.TABLE, points=[(0, 1), (2, 5)], repetitions=1)
    assert table.value_at(9) == 5
    looping = Waveform(g.TABLE, points=[(0, 1), (2, 5)])
    assert looping.duration is None and looping.value_at(2.5) == pytest.approx(2)


def test_random_is_reproducible_and_bounded():
    first = Waveform(g.RANDOM_UNIFORM, amplitude=2, offset=10, period=0.1, seed=7)
    second = Waveform(g.RANDOM_UNIFORM, amplitude=2, offset=10, period=0.1, seed=7)
    times = [i * 0.1 for i in range(100)]
    values = [first.value_at(t) for t in times]
    assert values == [second.value_at(t) for t in times]
    assert all(8 <= value <= 12 for value in values) and len(set(values)) > 50
    assert first.value_at(0.05) == first.value_at(0.0)  # Held for one period
    other = Waveform(g.RANDOM_UNIFORM, amplitude=2, offset=10, period=0.1, seed=8)
    assert [other.value_at(t) for t in times] != values
    gauss = Waveform(g.RANDOM_GAUSSIAN, amplitude=1, offset=0, period=0.01, seed=1)
    samples = [gauss.value_at(i * 0.01) for i in range(2000)]
    mean = sum(samples) / len(samples)
    assert abs(mean) < 0.1 and 0.9 < math.sqrt(sum(s * s for s in samples) / len(samples)) < 1.1


@pytest.mark.parametrize(
    'arguments',
    [
        {'kind': 'saw'},
        {'kind': g.TABLE},
        {'kind': g.STEPS},
        {'kind': g.SINE, 'period': 0},
        {'kind': g.SQUARE, 'duty': 2},
        {'kind': g.SINE, 'delay': -1},
        {'kind': g.TABLE, 'points': [(-1, 0)]},
    ],
)
def test_invalid_waveforms(arguments):
    with pytest.raises(GeneratorError):
        Waveform(**arguments)


def test_targets():
    assert Target.parse('EngineData.EngineSpeed') == Target('EngineData', 'EngineSpeed')
    assert Target.parse('var:target') == Target(variable='target')
    assert str(Target.parse('var:x')) == 'var:x' and Target.parse('var:x').is_variable
    for bad in ('EngineData', 'var:', '.x'):
        with pytest.raises(GeneratorError):
            Target.parse(bad)


def test_clamping_is_counted(database):
    limits = g.database_limits(database)
    assert limits(Target('EngineData', 'CoolantTemp')) == (-40, 215)
    assert limits(Target('EngineData', 'Nope')) == (None, None)
    generator = Generator('EngineData.CoolantTemp', Waveform(g.SINE, amplitude=500, period=4))
    generator.limits = limits(generator.target)
    assert generator.value(1) == 215 and generator.value(3) == -40 and generator.value(0) == 0
    assert generator.clamped == 2 and '2 clamped to -40…215' in generator.report


def test_signal_limits_from_the_bits():
    dbc = 'VERSION ""\nBS_:\nBU_: A\nBO_ 1 M: 1 A\n SG_ X : 0|4@1+ (2,1) [0|0] "" A\n'
    signal = cantools.database.load_string(dbc, 'dbc').get_message_by_name('M').get_signal_by_name('X')
    assert g.signal_limits(signal) == (1, 31)


def test_bank_ticks_into_the_sink(database):
    received = []
    now = [0.0]
    bank = GeneratorBank(
        lambda target, value: received.append((str(target), value)), g.database_limits(database), clock=lambda: now[0]
    )
    bank.add(Generator('EngineData.EngineSpeed', Waveform(g.RAMP, amplitude=100, period=1)))
    bank.add(Generator('var:mode', Waveform(g.STEPS, values=[1, 2], period=2, delay=0.5)))
    bank._started = {id(generator): 0.0 for generator in bank.generators}  # As start() does, without a loop
    for step in range(0, 31):
        now[0] = step * 0.1
        bank.tick()
    speed = [value for target, value in received if target == 'EngineData.EngineSpeed']
    assert speed[0] == 0 and speed[-1] == 100 and len(speed) == 11  # Unchanged values are not repeated
    assert [value for target, value in received if target == 'var:mode'] == [1, 2, 1]  # The sequence repeats
    assert bank.generators[0].finished and not bank.generators[1].finished


def test_sink_errors_are_reported_once():
    def sink(target, value):
        raise GeneratorError('no such message')

    bank = GeneratorBank(sink, clock=lambda: 0.0)
    generator = bank.add(Generator('A.B', Waveform(g.SINE, period=1)))
    bank._started[id(generator)] = -0.25
    bank.tick()
    bank.tick(0.5)
    assert bank.errors == ['A.B: no such message']


def test_bank_runs_on_the_event_loop():
    async def run():
        received = []
        bank = GeneratorBank(lambda target, value: received.append(value), sample_period=0.005)
        # A ramp runs once: long enough for several samples where sleeps last ~15 ms (Windows)
        bank.add(Generator('var:x', Waveform(g.RAMP, amplitude=1, period=0.2)))
        bank.start()
        assert bank.running
        assert await wait_until(lambda: received and received[-1] == 1)
        bank.stop()
        return received

    received = asyncio.run(run())
    assert received[0] == pytest.approx(0, abs=0.2) and received[-1] == 1 and len(received) >= 5


def test_saving_and_applying(database):
    bank = GeneratorBank(lambda *_: None, g.database_limits(database))
    bank.add(Generator('EngineData.EngineSpeed', Waveform(g.TABLE, points=[(0, 1), (1, 2)]), name='speed'))
    bank.add(Generator('var:x', Waveform(g.RANDOM_GAUSSIAN, seed=3), enabled=False))
    config = bank.to_dict()
    other = GeneratorBank(lambda *_: None, g.database_limits(database))
    problems = other.apply({**config, 'generators': config['generators'] + [{'target': 'bad', 'kind': 'sine'}]})
    assert len(problems) == 1
    assert [generator.to_dict() for generator in other.generators] == config['generators']
    assert other.generators[0].limits == (0, 16383.75)
    assert other.find('speed') == [other.generators[0]] and other.find('var:x') == [other.generators[1]]


def test_restbus_and_variable_sinks():
    class Restbus:
        def __init__(self):
            self.values = []

        def by_name(self, name):
            return type('Entry', (), {'key': (0x100, False)})() if name == 'EngineData' else None

        def set_value(self, key, signal, value):
            self.values.append((key, signal, value))

    class Variables(dict):
        def set(self, name, value):
            self[name] = value

    restbus, variables = Restbus(), Variables()
    sink = g.RestbusSink(restbus, variables)
    sink(Target('EngineData', 'EngineSpeed'), 1000)
    sink(Target(variable='x'), 2)
    assert restbus.values == [((0x100, False), 'EngineSpeed', 1000)] and variables == {'x': 2}
    with pytest.raises(GeneratorError):
        sink(Target('Other', 'X'), 1)
    with pytest.raises(GeneratorError):
        g.VariablesSink(variables)(Target('EngineData', 'EngineSpeed'), 1)


def test_signal_sender_sends_cyclically(database):
    async def run():
        sent = []
        sender = g.SignalSender(database, sent.append, default_period=0.01)
        sender(Target('EngineData', 'EngineSpeed'), 1000)
        await asyncio.sleep(0.055)
        sender(Target('EngineData', 'CoolantTemp'), 90)
        await asyncio.sleep(0.03)
        sender.stop()
        return sent

    sent = asyncio.run(run())
    assert len(sent) >= 5
    decoded = [database.decode_message(frame.arbitration_id, frame.data) for frame in sent]
    assert decoded[0]['EngineSpeed'] == 1000 and decoded[-1]['CoolantTemp'] == 90
    assert all(frame.arbitration_id == 256 and not frame.is_extended_id for frame in sent)


def _recording(database):
    message = database.get_message_by_name('EngineData')
    frames = []
    for index in range(10):
        data = message.encode({'EngineSpeed': 100 * index, 'CoolantTemp': 20, 'GearPosition': 1})
        frames.append(can.Message(timestamp=1000 + index * 0.1, arbitration_id=256, is_extended_id=False, data=data))
    frames.insert(3, can.Message(timestamp=1000.25, arbitration_id=0x7FF, is_extended_id=False, data=b'\x01'))
    return frames


def test_recorded_waveforms_replay_values_at_recorded_times(database):
    waveforms = g.recorded_waveforms(_recording(database), database, ['EngineData.EngineSpeed', 'EngineData.Nope'])
    (target, waveform) = next(iter(waveforms.items()))
    assert list(waveforms) == [Target('EngineData', 'EngineSpeed')]
    assert waveform.interpolation == g.STEP and waveform.repetitions == 1
    assert waveform.value_at(0) == 0 and waveform.value_at(0.15) == 100 and waveform.value_at(0.95) == 900
    fast = g.recorded_waveforms(_recording(database), database, ['EngineData.EngineSpeed'], speed=2, loop=True)
    fast_waveform = fast[target]
    assert fast_waveform.value_at(0.06) == 100 and fast_waveform.duration is None
    window = g.recorded_waveforms(_recording(database), database, ['EngineData.EngineSpeed'], start=0.45, end=0.75)
    assert [point[1] for point in window[target].points] == [500, 500, 600, 700]  # Held from the window start
    with pytest.raises(GeneratorError):
        g.recorded_waveforms([], database, ['var:x'])


def test_recording_stimulus_from_a_log_file(database, tmp_path):
    path = tmp_path / 'drive.asc'
    with can.Logger(str(path)) as logger:
        for frame in _recording(database):
            logger(frame)
    (generator,) = g.recording_stimulus(path, database, ['EngineData.EngineSpeed', 'VehicleSpeed.WheelSpeed'])
    assert generator.name == 'EngineData.EngineSpeed (recorded)'
    assert generator.waveform.value_at(0.95) == 900
