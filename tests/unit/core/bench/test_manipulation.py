"""Manipulation rules on known frame streams, triggers and counters, the session hook, and protection faults."""

import asyncio
import uuid
from pathlib import Path

import can
import cantools
import pytest

from can_explorer.core.bench import manipulation as m
from can_explorer.core.bench.manipulation import ManipulationError, ManipulationRule, Manipulator
from can_explorer.core.bench.protection_faults import ProtectionFault, ProtectionFaultError, e2e_frame
from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.security.e2e_check import E2eConfig

DBC = Path(__file__).parents[3] / 'data' / 'example.dbc'


@pytest.fixture(scope='module')
def database():
    return cantools.database.load_file(str(DBC))


def frame(identifier=0x100, data=b'\x00' * 8, fd=False):
    return can.Message(arbitration_id=identifier, is_extended_id=False, is_fd=fd, data=data)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def make(database=None, seed=1):
    clock = Clock()
    return Manipulator(lambda: database, seed=seed, clock=clock), clock


def test_drop_every_nth_and_window():
    manipulator, clock = make()
    rule = manipulator.add(ManipulationRule('drop', m.DROP, '100', every=3, start_after=1, duration=2))
    sent = []
    for step in range(40):
        clock.now = step * 0.1
        sent.append(len(manipulator.process(frame())))
    assert sent[:10] == [1] * 10  # Before start_after
    assert sent[10:30].count(0) == 6  # Every third frame for two seconds
    assert sent[30:] == [1] * 10 and rule.state == 'stopped'
    assert manipulator.process(frame(0x200)) and rule.applied == 6


def test_probability_is_seeded():
    def run(seed):
        manipulator, _ = make(seed=seed)
        manipulator.add(ManipulationRule('p', m.DROP, probability=0.5))
        return [len(manipulator.process(frame())) for _ in range(200)]

    assert run(4) == run(4) and run(4) != run(5) and 70 < run(4).count(0) < 130


def test_delay_burst_duplicate_reorder():
    manipulator, _ = make()
    manipulator.add(ManipulationRule('d', m.DELAY, '100', delay=0.05, delay_max=0.1))
    ((delay, _),) = manipulator.process(frame())
    assert 0.05 <= delay <= 0.1
    manipulator, _ = make()
    manipulator.add(ManipulationRule('b', m.BURST, count=3, gap=0.01))
    assert [delay for delay, _ in manipulator.process(frame())] == pytest.approx([0, 0.01, 0.02])
    manipulator, _ = make()
    manipulator.add(ManipulationRule('x', m.DUPLICATE, count=2))
    assert len(manipulator.process(frame())) == 2
    manipulator, _ = make()
    manipulator.add(ManipulationRule('r', m.REORDER, window=3))
    out = [manipulator.process(frame(data=bytes([i]))) for i in range(3)]
    assert out[0] == out[1] == [] and [bytes(f.data) for _, f in out[2]] == [b'\x02', b'\x01', b'\x00']
    manipulator.process(frame(data=b'\x09'))
    assert [bytes(f.data) for f in manipulator.remove('r')] == [b'\x09']


def test_min_cycle():
    manipulator, clock = make()
    manipulator.add(ManipulationRule('c', m.MIN_CYCLE, cycle=0.1))
    sent = []
    for step in range(10):
        clock.now = step * 0.04
        sent.append(len(manipulator.process(frame())))
    assert sent == [1, 0, 0, 1, 0, 0, 1, 0, 0, 1]


def test_bits_dlc_and_signals(database):
    manipulator, _ = make()
    manipulator.add(ManipulationRule('f', m.FLIP_BITS, bits=[0, 15]))
    ((_, out),) = manipulator.process(frame())
    assert bytes(out.data)[:2] == b'\x01\x80'
    manipulator, _ = make()
    manipulator.add(ManipulationRule('l', m.SET_DLC, dlc=3))
    assert len(manipulator.process(frame())[0][1].data) == 3
    manipulator, _ = make()
    manipulator.add(ManipulationRule('l', m.SET_DLC, dlc=10))
    assert len(manipulator.process(frame(data=bytes(8), fd=True))[0][1].data) == 12
    message = database.get_message_by_name('EngineData')

    def engine(speed):
        return frame(256, message.encode({'EngineSpeed': speed, 'CoolantTemp': 20, 'GearPosition': 1}))

    def speed_of(scheduled):
        return message.decode(bytes(scheduled[0][1].data))['EngineSpeed']

    manipulator, _ = make(database)
    manipulator.add(ManipulationRule('s', m.SET_SIGNAL, 'EngineData', signal='EngineSpeed', value=5000))
    assert speed_of(manipulator.process(engine(100))) == 5000
    manipulator, _ = make(database)
    manipulator.add(ManipulationRule('o', m.OFFSET_SIGNAL, 'EngineData', signal='EngineSpeed', value=10))
    assert speed_of(manipulator.process(engine(100))) == 110
    manipulator, _ = make(database)
    manipulator.add(ManipulationRule('z', m.FREEZE_SIGNAL, 'EngineData', signal='EngineSpeed'))
    assert [speed_of(manipulator.process(engine(s))) for s in (100, 200, 300)] == [100, 100, 100]
    with pytest.raises(ManipulationError, match='no signal'):
        make(database)[0].add(ManipulationRule('z', m.SET_SIGNAL, 'EngineData', signal='Nope'))
    with pytest.raises(ManipulationError, match='database message'):
        make(database)[0].add(ManipulationRule('z', m.SET_SIGNAL, '100', signal='EngineSpeed'))


def test_conditions_start_and_stop():
    manipulator, _ = make()
    rule = manipulator.add(ManipulationRule('c', m.DROP, '100', start_condition='7DF', stop_condition='7E8'))
    assert rule.state == 'waiting for its start condition' and manipulator.process(frame())
    manipulator.observe(frame(0x7DF))
    assert manipulator.process(frame()) == []
    manipulator.observe(frame(0x7E8))
    assert manipulator.process(frame()) and rule.state == 'stopped'


@pytest.mark.parametrize(
    'arguments',
    [
        {'action': 'explode'},
        {'action': m.DROP, 'probability': 2},
        {'action': m.MIN_CYCLE},
        {'action': m.REORDER, 'window': 1},
        {'action': m.FLIP_BITS},
        {'action': m.SET_SIGNAL},
        {'action': m.DELAY, 'delay': 0.2, 'delay_max': 0.1},
    ],
)
def test_invalid_rules(arguments):
    with pytest.raises(ManipulationError):
        ManipulationRule('bad', **arguments)


def test_bad_filter_and_saving():
    manipulator, _ = make()
    with pytest.raises(ManipulationError):
        manipulator.add(ManipulationRule('x', m.DROP, '1G0'))
    manipulator.add(ManipulationRule('a', m.DROP, '100', every=2))
    config = manipulator.to_dict()
    other, _ = make()
    assert other.apply(config) == [] and other.to_dict() == config
    assert other.report()[0]['state'] == 'armed'


async def test_session_sends_through_the_manipulator():
    channel = f'manip-{uuid.uuid4().hex}'
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    session.start()
    peer = can.Bus(interface='virtual', channel=channel)
    try:
        manipulator = Manipulator(seed=1)
        manipulator.add(ManipulationRule('drop', m.DROP, '100'))
        manipulator.add(ManipulationRule('late', m.DELAY, '200', delay=0.05))
        changes = []
        session.add_manipulator_listener(lambda s: changes.append(s.manipulator is not None))
        session.set_manipulator(manipulator)
        session.send(frame(0x100))
        session.send(frame(0x200))
        session.send(frame(0x300))
        await asyncio.sleep(0.01)
        received = [msg.arbitration_id for msg in iter(lambda: peer.recv(timeout=0), None)]
        assert received == [0x300]
        await asyncio.sleep(0.08)
        assert [msg.arbitration_id for msg in iter(lambda: peer.recv(timeout=0), None)] == [0x200]
        session.set_manipulator(None)
        session.send(frame(0x100))
        await asyncio.sleep(0.01)
        assert peer.recv(timeout=0.2).arbitration_id == 0x100
        assert changes == [True, False] and len(manipulator.log) == 2
    finally:
        peer.shutdown()
        session.stop()


# Protection faults

P05 = E2eConfig('PROFILE_05', (0x1234,))


def counters(frames):
    return [data[2] for data in frames]


def run_e2e(fault, count=5, config=P05):
    frames, counter = [], 0
    for _ in range(count):
        data, counter = e2e_frame(config, bytes(8), counter, fault)
        frames.append(data)
    return frames


def test_e2e_faults_break_exactly_one_thing():
    frozen = run_e2e(ProtectionFault('freeze_counter'))
    assert counters(frozen) == [0] * 5 and all(P05.check(data).ok for data in frozen)
    skipped = run_e2e(ProtectionFault('skip_counter', skip=2))
    assert counters(skipped) == [0, 3, 6, 9, 12] and all(P05.check(data).ok for data in skipped)
    wrong = run_e2e(ProtectionFault('wrong_crc'))
    assert counters(wrong) == [0, 1, 2, 3, 4] and not any(P05.check(data).ok for data in wrong)
    data_id = run_e2e(ProtectionFault('wrong_data_id'))
    assert counters(data_id) == [0, 1, 2, 3, 4] and not any(P05.check(data).ok for data in data_id)
    some = run_e2e(ProtectionFault('wrong_crc', every=2), count=4)
    assert [P05.check(data).ok for data in some] == [True, False, True, False]


def test_e2e_profile_2_counter_wraps_and_fault_errors():
    config = E2eConfig('PROFILE_02', tuple(range(16)))
    frames = run_e2e(ProtectionFault('skip_counter', skip=5), count=4, config=config)
    assert [data[1] & 0x0F for data in frames] == [0, 6, 12, 2]
    with pytest.raises(ProtectionFaultError):
        ProtectionFault('melt')
    with pytest.raises(ProtectionFaultError):
        e2e_frame(P05, bytes(8), 0, ProtectionFault('corrupt_mac'))


class Freshness:
    def __init__(self):
        self.value = 0

    def next_value(self, config):
        self.value += 1
        return self.value


class Verifier:
    """secure(): payload | freshness byte | MAC byte (the MAC is the XOR of the payload and the freshness)."""

    def __init__(self):
        self.freshness = Freshness()

    def secure(self, config, payload, freshness=None):
        value = self.freshness.next_value(config) if freshness is None else freshness
        mac = 0
        for byte in payload + bytes([value]):
            mac ^= byte
        return bytes(payload) + bytes([value, mac])


class Config:
    payload_length, freshness_tx_bits, auth_tx_bits = 2, 8, 8


def test_secoc_faults():
    from can_explorer.core.bench.protection_faults import secoc_frame

    verifier = Verifier()
    fault = ProtectionFault('repeat_freshness')
    repeated = [secoc_frame(verifier, Config, b'\x01\x02', fault) for _ in range(3)]
    assert len({data[2] for data in repeated}) == 1 and repeated[0] == repeated[2]
    corrupted = secoc_frame(verifier, Config, b'\x01\x02', ProtectionFault('corrupt_mac'))
    correct = Verifier().secure(Config, b'\x01\x02', corrupted[2])
    assert corrupted[:3] == correct[:3] and corrupted[3] == correct[3] ^ 0xFF
    assert len(secoc_frame(verifier, Config, b'\x01\x02', ProtectionFault('truncate_mac'))) == 3
    with pytest.raises(ProtectionFaultError):
        secoc_frame(verifier, Config, b'', ProtectionFault('wrong_crc'))


async def test_recordings_get_a_list_of_manipulated_frames(tmp_path):
    channel = f'manip-{uuid.uuid4().hex}'
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    session.start()
    try:
        manipulator = Manipulator()
        manipulator.add(ManipulationRule('flip, "first" bit', m.FLIP_BITS, '100', bits=[0]))
        session.set_manipulator(manipulator)
        session.start_recording(tmp_path / 'run.asc')
        session.send(frame(0x100))
        session.send(frame(0x200))
        await asyncio.sleep(0.05)
        session.stop_recording()
    finally:
        session.stop()
    lines = (tmp_path / 'run.asc.manipulations.csv').read_text().splitlines()
    assert lines[0] == 'time,rule,action,identifier'
    assert lines[1].endswith(',"flip, ""first"" bit",flip_bits,100') and len(lines) == 2
