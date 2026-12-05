"""Generators and FMU nodes in simulation scripts, on a virtual bus. The FMU's binary is simulated (see
tests/unit/core/bench/test_fmu.py)."""

import asyncio
import uuid
import zipfile

import can
import pytest

from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.databases.decoding import DbcDecoder
from can_explorer.scripting import ScriptRuntime

from test_scripting import receive, wait_until, write

fmpy = pytest.importorskip('fmpy')

FMI2 = """<?xml version="1.0" encoding="UTF-8"?>
<fmiModelDescription fmiVersion="2.0" modelName="Gain" guid="{1234}">
  <CoSimulation modelIdentifier="Gain"/>
  <UnitDefinitions><Unit name="rpm"/></UnitDefinitions>
  <ModelVariables>
    <ScalarVariable name="time" valueReference="0" causality="independent" variability="continuous"><Real/></ScalarVariable>
    <ScalarVariable name="u" valueReference="1" causality="input" variability="continuous"><Real start="0" unit="rpm"/></ScalarVariable>
    <ScalarVariable name="y" valueReference="2" causality="output" variability="continuous" initial="calculated"><Real/></ScalarVariable>
    <ScalarVariable name="gain" valueReference="3" causality="parameter" variability="tunable"><Real start="2"/></ScalarVariable>
  </ModelVariables>
  <ModelStructure><Outputs><Unknown index="3"/></Outputs><InitialUnknowns><Unknown index="3"/></InitialUnknowns></ModelStructure>
</fmiModelDescription>
"""


class GainSlave:
    def __init__(self, guid, unzipDirectory, modelIdentifier, instanceName):  # noqa: N803
        self.values = {1: 0.0, 3: 2.0}

    def setReal(self, references, values):  # noqa: N802
        self.values.update(zip(references, values, strict=True))

    def getReal(self, references):  # noqa: N802
        self.values[2] = self.values[1] * self.values[3]
        return [self.values[reference] for reference in references]

    def doStep(self, currentCommunicationPoint, communicationStepSize):  # noqa: N802, N803
        return None

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


@pytest.fixture
async def simulation(data_dir, tmp_path):
    channel = f'sim-{uuid.uuid4().hex}'
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    session.start()
    database = DbcDecoder(data_dir / 'example.dbc')
    logs = []
    runtime = ScriptRuntime(session, lambda: database, lambda level, source, text: logs.append((level, source, text)))
    peer = can.Bus(interface='virtual', channel=channel)
    yield runtime, peer, logs, tmp_path, database
    runtime.stop()
    peer.shutdown()
    session.stop()


GENERATOR_SCRIPT = """
from can_explorer.scripting import Node, on_start


class Stimulus(Node):
    @on_start
    def start(self):
        self.speed = self.generate('EngineData.EngineSpeed', 'ramp', amplitude=4000, period=0.2)
        self.mode = self.generate('var:mode', 'steps', values=[1, 2], period=0.1)
        self.hot = self.generate('EngineData.CoolantTemp', 'constant', offset=900)
"""


async def test_generators_in_a_script(simulation):
    runtime, peer, logs, tmp_path, database = simulation
    script = runtime.load(write(tmp_path, 'stimulus.py', GENERATOR_SCRIPT))
    assert script.error == ''
    runtime.start()
    (node,) = script.nodes
    frames = []

    def collect(msg):
        frames.append(database.decode(msg))
        return frames[-1]['EngineSpeed'] >= 4000

    await receive(peer, collect, timeout=3)
    assert frames[0]['EngineSpeed'] < 4000  # The ramp rises …
    assert all(frame['CoolantTemp'] == 215 for frame in frames)  # … and 900 °C is clamped to the signal's range
    assert node.hot.clamped >= 1
    await wait_until(lambda: runtime.variables.get('mode') == 2)
    node.stop_generator('var:mode')
    runtime.stop()
    await asyncio.sleep(0.15)
    while peer.recv(timeout=0) is not None:
        pass
    await asyncio.sleep(0.15)
    assert peer.recv(timeout=0) is None  # Stopped with the simulation


async def test_generate_rejects_bad_waveforms(simulation):
    runtime, peer, logs, tmp_path, database = simulation
    script = runtime.load(write(tmp_path, 'bad.py', GENERATOR_SCRIPT.replace("'ramp'", "'zigzag'")))
    runtime.start()
    await asyncio.sleep(0.05)
    assert any('Unknown waveform' in text for level, source, text in logs if level == 'error')
    assert script.error == ''


FMU_SCRIPT = """
from can_explorer.scripting import FmuNode


class Plant(FmuNode):
    fmu = 'gain.fmu'
    step = 0.005
    inputs = {'u': 'EngineData.EngineSpeed'}
    outputs = {'y': 'var:doubled'}
    parameters = {'gain': 3.0}
"""


async def test_fmu_node_closes_the_loop(simulation, monkeypatch):
    runtime, peer, logs, tmp_path, database = simulation
    monkeypatch.setattr('fmpy.fmi2.FMU2Slave', GainSlave)
    with zipfile.ZipFile(tmp_path / 'gain.fmu', 'w') as archive:
        archive.writestr('modelDescription.xml', FMI2)
        archive.writestr(f'binaries/{fmpy.platform}/Gain{fmpy.sharedLibraryExtension}', b'simulated')
    script = runtime.load(write(tmp_path, 'plant.py', FMU_SCRIPT))
    assert script.error == ''
    runtime.start()
    (plant,) = script.nodes
    message = database.database.get_message_by_name('EngineData')
    data = message.encode({'EngineSpeed': 1000, 'CoolantTemp': 20, 'GearPosition': 1})
    peer.send(can.Message(arbitration_id=256, is_extended_id=False, data=data))
    await wait_until(lambda: runtime.variables.get('doubled') == 3000)
    assert plant.status['steps'] > 0 and plant.status['errors'] == []
    runtime.stop()
    assert any('FMU stopped after' in text for _, _, text in logs)
