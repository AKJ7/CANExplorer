"""FMU co-simulation against an FMU built in the test: a model description written here (FMI 2.0 and 3.0, read by
FMPy) and a simulated FMI slave in place of the FMU's binary, so no native code runs. The slave computes
y = gain * u and counts its steps."""

import asyncio
import zipfile
from pathlib import Path

import cantools
import pytest

fmpy = pytest.importorskip('fmpy')

from can_explorer.core.bench import fmu  # noqa: E402
from can_explorer.core.bench.fmu import FmuCoSimulation, FmuError, FmuMapping, FmuModel, check_mappings  # noqa: E402
from can_explorer.core.bench.generators import Target  # noqa: E402
from tests.unit.waiting import wait_until  # noqa: E402

DBC = Path(__file__).parents[3] / 'data' / 'example.dbc'

FMI2 = """<?xml version="1.0" encoding="UTF-8"?>
<fmiModelDescription fmiVersion="2.0" modelName="Gain" guid="{1234}" numberOfEventIndicators="0">
  <CoSimulation modelIdentifier="Gain" canHandleVariableCommunicationStepSize="true"/>
  <UnitDefinitions><Unit name="rpm"/><Unit name="km/h"/></UnitDefinitions>
  <DefaultExperiment stepSize="0.01"/>
  <ModelVariables>
    <ScalarVariable name="time" valueReference="0" causality="independent" variability="continuous"><Real/></ScalarVariable>
    <ScalarVariable name="u" valueReference="1" causality="input" variability="continuous"><Real start="0" unit="rpm"/></ScalarVariable>
    <ScalarVariable name="y" valueReference="2" causality="output" variability="continuous" initial="calculated"><Real unit="km/h"/></ScalarVariable>
    <ScalarVariable name="gain" valueReference="3" causality="parameter" variability="tunable"><Real start="2"/></ScalarVariable>
    <ScalarVariable name="fixed" valueReference="4" causality="parameter" variability="fixed"><Real start="1"/></ScalarVariable>
    <ScalarVariable name="mode" valueReference="5" causality="input" variability="discrete"><Integer start="0"/></ScalarVariable>
    <ScalarVariable name="on" valueReference="6" causality="output" variability="discrete" initial="calculated"><Boolean/></ScalarVariable>
    <ScalarVariable name="label" valueReference="7" causality="input" variability="discrete"><String start="x"/></ScalarVariable>
  </ModelVariables>
  <ModelStructure><Outputs><Unknown index="3"/><Unknown index="7"/></Outputs><InitialUnknowns><Unknown index="3"/><Unknown index="7"/></InitialUnknowns></ModelStructure>
</fmiModelDescription>
"""

FMI3 = """<?xml version="1.0" encoding="UTF-8"?>
<fmiModelDescription fmiVersion="3.0" modelName="Gain" instantiationToken="{5678}">
  <CoSimulation modelIdentifier="Gain"/>
  <ModelVariables>
    <Float64 name="time" valueReference="0" causality="independent" variability="continuous"/>
    <Float64 name="u" valueReference="1" causality="input" variability="continuous" start="0"/>
    <Float64 name="y" valueReference="2" causality="output" variability="continuous"/>
    <Float64 name="gain" valueReference="3" causality="parameter" variability="tunable" start="2"/>
    <UInt8 name="mode" valueReference="5" causality="input" variability="discrete" start="0"/>
  </ModelVariables>
  <ModelStructure><Output valueReference="2"/></ModelStructure>
</fmiModelDescription>
"""

ME_ONLY = FMI2.replace('<CoSimulation modelIdentifier="Gain" canHandleVariableCommunicationStepSize="true"/>', (
    '<ModelExchange modelIdentifier="Gain"/>'
))  # fmt: skip


def build_fmu(path: Path, description: str, platform: str = '') -> Path:
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('modelDescription.xml', description)
        archive.writestr(
            f'binaries/{platform or fmpy.platform}/Gain{fmpy.sharedLibraryExtension}',
            b'not loaded: the slave is simulated',
        )
    return path


class FakeSlave:
    """An FMI 2/3 co-simulation slave: y = gain * u, on = mode > 0."""

    instances = []

    def __init__(self, guid, unzipDirectory, modelIdentifier, instanceName):  # noqa: N803 - FMPy's names
        self.guid, self.folder = guid, unzipDirectory
        self.values = {1: 0.0, 3: 2.0, 4: 1.0, 5: 0}
        self.calls = []
        self.steps = []
        FakeSlave.instances.append(self)

    def _set(self, references, values):
        if self.calls[-1:] == ['exitInitializationMode'] and 4 in references:
            raise RuntimeError('fixed parameter after initialisation')
        self.values.update(zip(references, values, strict=True))

    def _get(self, references):
        self.values[2] = self.values[3] * self.values[1]
        self.values[6] = self.values[5] > 0
        return [self.values[reference] for reference in references]

    setReal = setFloat64 = setInteger = setUInt8 = setBoolean = _set  # noqa: N815
    getReal = getFloat64 = getInteger = getUInt8 = getBoolean = _get  # noqa: N815

    def __getattr__(self, name):
        if name in ('instantiate', 'setupExperiment', 'enterInitializationMode', 'exitInitializationMode',
                    'terminate', 'freeInstance'):  # fmt: skip
            return lambda *args, **kwargs: self.calls.append(name)
        raise AttributeError(name)

    def doStep(self, currentCommunicationPoint, communicationStepSize):  # noqa: N802, N803
        self.steps.append((currentCommunicationPoint, communicationStepSize))
        return (False, False, False, currentCommunicationPoint + communicationStepSize)


@pytest.fixture
def slave(monkeypatch):
    FakeSlave.instances = []
    monkeypatch.setattr('fmpy.fmi2.FMU2Slave', FakeSlave)
    monkeypatch.setattr('fmpy.fmi3.FMU3Slave', FakeSlave)
    return FakeSlave


@pytest.fixture
def fmi2(tmp_path):
    return build_fmu(tmp_path / 'gain2.fmu', FMI2)


@pytest.fixture(scope='module')
def database():
    return cantools.database.load_file(str(DBC))


def test_model_description(fmi2):
    model = FmuModel(fmi2)
    assert model.fmi_version == '2.0' and model.default_step == 0.01
    assert [v.name for v in model.inputs] == ['u', 'mode', 'label']
    assert [v.name for v in model.outputs] == ['y', 'on']
    assert model.variable('u').unit == 'rpm' and model.variable('gain').variability == 'tunable'
    with pytest.raises(FmuError, match='no variable'):
        model.variable('nope')


def test_open_sets_parameters_before_initialisation_and_steps(fmi2, slave):
    with FmuModel(fmi2) as model:
        model.open({'gain': 3.0, 'fixed': 5.0})
        instance = slave.instances[0]
        assert instance.guid == '{1234}' and instance.values[3] == 3.0 and instance.values[4] == 5.0
        assert instance.calls == ['instantiate', 'setupExperiment', 'enterInitializationMode', 'exitInitializationMode']
        model.set('u', 2)
        model.set('mode', 1.6)  # Integers are rounded
        model.step(0.01)
        model.step(0.01)
        assert model.get('y') == 6.0 and model.get('on') is True and instance.values[5] == 2
        assert instance.steps == [(0.0, 0.01), (0.01, 0.01)] and model.time == pytest.approx(0.02)
        with pytest.raises(FmuError, match='String'):
            model.set('label', 'x')
        folder = Path(instance.folder)
        assert folder.is_dir()
    assert instance.calls[-2:] == ['terminate', 'freeInstance'] and not folder.exists()


def test_fmi3(tmp_path, slave):
    model = FmuModel(build_fmu(tmp_path / 'gain3.fmu', FMI3))
    model.open()
    assert model.is_fmi3 and slave.instances[0].guid == '{5678}'
    assert 'setupExperiment' not in slave.instances[0].calls
    model.set('u', 1.5)
    model.set('mode', 3)
    model.step(0.1)
    assert model.get('y') == 3.0
    model.close()


def test_unusable_fmus(tmp_path, slave):
    with pytest.raises(FmuError, match='model exchange'):
        FmuModel(build_fmu(tmp_path / 'me.fmu', ME_ONLY))
    with pytest.raises(FmuError, match='no binary for this platform'):
        FmuModel(build_fmu(tmp_path / 'other.fmu', FMI2, platform='riscv64'))
    with pytest.raises(FmuError, match='No FMU'):
        FmuModel(tmp_path / 'missing.fmu')
    (tmp_path / 'broken.fmu').write_bytes(b'not a zip')
    with pytest.raises(FmuError, match='not a readable FMU'):
        FmuModel(tmp_path / 'broken.fmu')
    with pytest.raises(FmuError, match='not a parameter'):
        FmuModel(build_fmu(tmp_path / 'p.fmu', FMI2)).open({'y': 1})


def test_missing_extra(monkeypatch, fmi2):
    monkeypatch.setitem(__import__('sys').modules, 'fmpy', None)
    assert not fmu.fmpy_available()
    with pytest.raises(FmuError, match='"fmi" extra'):
        FmuModel(fmi2)


def test_mapping_checks(fmi2, database):
    model = FmuModel(fmi2)
    mappings = [
        FmuMapping('u', 'EngineData.EngineSpeed'),  # rpm = rpm
        FmuMapping('y', 'VehicleSpeed.WheelSpeed', 'output'),  # km/h = km/h
        FmuMapping('gain', 'var:gain'),  # A tunable parameter can be an input
        FmuMapping('fixed', 'var:fixed'),
        FmuMapping('y', 'var:y', 'input'),
        FmuMapping('nope', 'var:x'),
        FmuMapping('label', 'var:label'),
        FmuMapping('mode', 'EngineData.Missing'),
        FmuMapping('u', 'var:again'),
    ]
    problems = check_mappings(model, mappings, database)
    assert problems == [
        'fixed: a fixed parameter cannot be an input',
        'y: a continuous output cannot be an input',
        'nope: no such FMU variable',
        'label: a String cannot be mapped (numbers and Booleans only)',
        'mode: no signal EngineData.Missing in the database',
        'u: fed by both EngineData.EngineSpeed and var:again',
    ]
    unit = check_mappings(model, [FmuMapping('u', 'VehicleSpeed.WheelSpeed')], database)
    assert unit == ['u is in rpm, VehicleSpeed.WheelSpeed in km/h: set a scale and offset to convert']
    assert check_mappings(model, [FmuMapping('u', 'VehicleSpeed.WheelSpeed', scale=0.1)], database) == []
    with pytest.raises(FmuError):
        FmuMapping('u', 'var:x', 'sideways')
    mapping = FmuMapping('y', 'var:y', 'output', 2.0, 1.0)
    assert FmuMapping.from_dict(mapping.to_dict()).to_dict() == mapping.to_dict() and mapping.convert(3) == 7


def test_co_simulation_maps_inputs_and_outputs(fmi2, slave):
    inputs = {Target('EngineData', 'EngineSpeed'): 100.0}
    outputs = []
    simulation = FmuCoSimulation(
        FmuModel(fmi2),
        [
            FmuMapping('u', 'EngineData.EngineSpeed', scale=0.5),
            FmuMapping('y', 'var:speed', 'output', offset=1),
            FmuMapping('on', 'var:on', 'output'),
            FmuMapping('mode', 'var:missing'),
        ],
        read_input=inputs.get,
        write_output=lambda target, value: outputs.append((str(target), value)),
        parameters={'gain': 4.0},
    )
    assert simulation.step_size == 0.01  # The FMU's default experiment
    simulation.run_for(0.03)
    assert simulation.status.steps == 3 and simulation.status.model_time == pytest.approx(0.03)
    assert outputs[:2] == [('var:speed', 201.0), ('var:on', 0.0)]  # 100 * 0.5 * 4 + 1
    inputs[Target('EngineData', 'EngineSpeed')] = 10.0
    simulation.step_once()
    assert outputs[-2] == ('var:speed', 21.0)
    assert simulation.to_dict()['mappings'][0] == {'fmu': 'u', 'target': 'EngineData.EngineSpeed',
                                                   'direction': 'input', 'scale': 0.5, 'offset': 0.0}  # fmt: skip
    simulation.stop()


def test_errors_are_kept_not_raised(fmi2, slave):
    def failing(target, value):
        raise ValueError('restbus not running')

    simulation = FmuCoSimulation(FmuModel(fmi2), [FmuMapping('y', 'A.B', 'output')], write_output=failing)
    simulation.run_for(0.02)
    assert simulation.status.steps == 2
    assert simulation.status.errors == ['output y to A.B: restbus not running']
    simulation.stop()
    with pytest.raises(FmuError, match='no such'):
        FmuCoSimulation(FmuModel(fmi2), [FmuMapping('nope', 'var:x')]).open()


def test_real_time_stepping_counts_overruns(fmi2, slave):
    async def run():
        simulation = FmuCoSimulation(FmuModel(fmi2), [], step_size=0.002, max_catch_up=3)
        simulation.start()
        assert await wait_until(lambda: simulation.status.steps > 10)  # Windows sleeps ~15 ms: fewer steps per second
        loop = asyncio.get_running_loop()
        blocked_until = loop.time() + 0.03  # Block the loop: the model falls behind
        while loop.time() < blocked_until:
            pass
        assert await wait_until(lambda: simulation.status.max_lateness >= 0.02)
        simulation.stop()
        return simulation.status

    status = asyncio.run(run())
    assert status.steps > 10
    assert status.overruns >= 1 and status.resyncs >= 1 and status.max_lateness >= 0.02
