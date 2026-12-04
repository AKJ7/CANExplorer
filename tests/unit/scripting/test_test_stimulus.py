"""t.generate and t.replay_signals in test scripts: frames go out while the test case runs and stop when it ends,
also when it fails."""

import asyncio
import uuid
from pathlib import Path

import can
import cantools

from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.databases.decoding import DbcDecoder
from can_explorer.testing import TestRunner, Verdict

DATA = Path(__file__).resolve().parents[2] / 'data'

SCRIPT = """
from can_explorer.testing import TestModule, testcase


class Stimulus(TestModule):
    @testcase
    async def ramp(self, t):
        generator = t.generate('EngineData.EngineSpeed', 'ramp', amplitude=2000, period=0.2)
        t.generate('var:mode', 'constant', offset=3)
        await t.sleep(0.4)
        t.check_equal(t.variables.get('mode'), 3, 'variable')
        t.check_equal(generator.clamped, 0, 'no clamping')

    @testcase
    async def failing_case_stops_its_generator(self, t):
        generator = t.generate('EngineData.CoolantTemp', 'constant', offset=1000)
        await t.sleep(0.2)
        t.check(generator.clamped > 0, 'clamped to the signal range')
        t.fail('on purpose')

    @testcase
    async def replay(self, t):
        (generator,) = t.replay_signals(LOG, ['EngineData.EngineSpeed'], speed=4)
        await t.sleep(0.5)

    @testcase
    async def bad_waveform(self, t):
        t.generate('EngineData.EngineSpeed', 'zigzag')
"""


async def collect(bus, frames):
    while True:
        frame = bus.recv(timeout=0)
        if frame is None:
            await asyncio.sleep(0.002)
        else:
            frames.append(frame)


async def test_generators_in_test_scripts(tmp_path):
    database = cantools.database.load_file(str(DATA / 'example.dbc'))
    message = database.get_message_by_name('EngineData')
    log = tmp_path / 'drive.asc'
    with can.Logger(str(log)) as writer:
        for index in range(10):
            data = message.encode({'EngineSpeed': 100 * index, 'CoolantTemp': 20, 'GearPosition': 1})
            writer(can.Message(timestamp=10 + index * 0.1, arbitration_id=256, is_extended_id=False, data=data))
    script = tmp_path / 'stimulus.py'
    script.write_text(SCRIPT.replace('LOG,', f'{str(log)!r},'))
    channel = f'tests-{uuid.uuid4().hex}'
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    session.start()
    peer = can.Bus(interface='virtual', channel=channel)
    frames = []
    task = asyncio.ensure_future(collect(peer, frames))
    try:
        decoder = DbcDecoder(DATA / 'example.dbc')
        runner = TestRunner(session, lambda: decoder)
        runner.load(script)
        report = await runner.run()
        await asyncio.sleep(0.05)
        count = len(frames)
        await asyncio.sleep(0.3)
        after = len(frames) - count
    finally:
        task.cancel()
        peer.shutdown()
        session.stop()
    verdicts = {result.key: result.verdict for result in report.results}
    results = {result.key: result for result in report.results}
    assert verdicts == {
        'Stimulus.ramp': Verdict.PASSED,
        'Stimulus.failing_case_stops_its_generator': Verdict.FAILED,
        'Stimulus.replay': Verdict.PASSED,
        'Stimulus.bad_waveform': Verdict.ERROR,
    }
    assert 'Unknown waveform' in results['Stimulus.bad_waveform'].error
    assert results['Stimulus.ramp'].steps[0].text == 'Generator EngineData.EngineSpeed: ramp'
    assert results['Stimulus.replay'].steps[0].text.startswith('Replaying EngineData.EngineSpeed from ')
    decoded = [database.decode_message(256, frame.data) for frame in frames if frame.arbitration_id == 256]
    assert max(values['EngineSpeed'] for values in decoded) == 2000
    assert 215 in [values['CoolantTemp'] for values in decoded]  # 1000 clamped to the signal's maximum
    assert 900 in [values['EngineSpeed'] for values in decoded]  # The last recorded value, replayed
    assert after == 0  # Every generator stopped with its test case


FAULT_SCRIPT = """
from can_explorer.testing import TestModule, testcase


class Faults(TestModule):
    @testcase
    async def dropped_inside_with(self, t):
        with t.manipulate('drop 100', 'drop', '100') as handle:
            t.send(0x100, b'\\x01')
            t.send(0x200, b'\\x02')
        t.send(0x100, b'\\x03')
        t.check_equal(handle.rule.applied, 1, 'one frame dropped')

    @testcase
    async def removed_when_failing(self, t):
        t.manipulate('drop all', 'drop')
        t.fail('on purpose')

    @testcase
    async def after_failure(self, t):
        t.send(0x300, b'\\x04')

    @testcase
    async def bad_rule(self, t):
        t.manipulate('x', 'explode')

    @testcase
    async def nm(self, t):
        node = t.nm_node(0x10, 0x510, cycle_time=0.02, timeout=0.1, repeat_message_time=0.05, wait_bus_sleep_time=0.05)
        node.request()
        await t.sleep(0.1)
        t.check_equal(node.node.state, 'normal_operation', 'awake')
"""


async def test_manipulation_and_nm_in_test_scripts(tmp_path):
    script = tmp_path / 'faults.py'
    script.write_text(FAULT_SCRIPT)
    channel = f'tests-{uuid.uuid4().hex}'
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    session.start()
    peer = can.Bus(interface='virtual', channel=channel)
    frames = []
    task = asyncio.ensure_future(collect(peer, frames))
    try:
        runner = TestRunner(session, lambda: None)
        runner.load(script)
        report = await runner.run()
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
        peer.shutdown()
        session.stop()
    verdicts = {result.key: result.verdict for result in report.results}
    assert verdicts == {
        'Faults.dropped_inside_with': Verdict.PASSED,
        'Faults.removed_when_failing': Verdict.FAILED,
        'Faults.after_failure': Verdict.PASSED,
        'Faults.bad_rule': Verdict.ERROR,
        'Faults.nm': Verdict.PASSED,
    }
    payloads = [bytes(frame.data) for frame in frames if frame.arbitration_id in (0x100, 0x200, 0x300)]
    assert payloads == [b'\x02', b'\x03', b'\x04']  # 0x100 dropped only inside the with; nothing after the failure
    assert any(frame.arbitration_id == 0x510 for frame in frames)
    assert session.manipulator is None
