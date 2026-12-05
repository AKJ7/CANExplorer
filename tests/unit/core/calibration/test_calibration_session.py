import uuid
from pathlib import Path

from can_explorer.core.calibration.calibration_session import CalibrationSession
from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.calibration.xcp_slave import DEFAULT_STATIC_LISTS, XcpSlaveSimulator, example_memory

A2L = Path(__file__).resolve().parents[3] / 'data' / 'example.a2l'


async def test_measure_uses_static_daq_lists():
    channel = f'calibration-session-{uuid.uuid4().hex}'
    master = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    master.start()
    ecu.start()
    simulator = XcpSlaveSimulator(ecu, memory=example_memory(), static_daq=DEFAULT_STATIC_LISTS)
    calibration = CalibrationSession()
    try:
        calibration.load(str(A2L))
        assert (await calibration.connect(master))['connected']
        measured = await calibration.measure(['EngineSpeed', 'CoolantTemp'], duration=0.3)
        assert measured['method'] == "DAQ (event 0, the ECU's static DAQ lists)"
        assert measured['values']['EngineSpeed']['last'] == 1500.0 and measured['values']['CoolantTemp']['samples'] > 3
    finally:
        await calibration.disconnect()
        simulator.stop()
        master.stop()
        ecu.stop()


async def test_measurements_and_changes_into_one_mf4(tmp_path):
    from asammdf import MDF

    channel = f'calibration-session-{uuid.uuid4().hex}'
    master = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    master.start()
    ecu.start()
    simulator = XcpSlaveSimulator(ecu, memory=example_memory())
    calibration = CalibrationSession()
    try:
        calibration.load(str(A2L))
        await calibration.connect(master)
        calibration.start_recording()
        await calibration.measure(['EngineSpeed'], duration=0.2)
        await calibration.write('IdleTarget', 900)
        await calibration.write('GearRatios', [3, 2, 1.5, 1, 0.8, 0.6])
        result = calibration.save_recording(str(tmp_path / 'session.mf4'))
    finally:
        await calibration.disconnect()
        simulator.stop()
        master.stop()
        ecu.stop()
    assert result['measurements'] == 1 and result['changes'] == 2
    with MDF(tmp_path / 'session.mf4') as mdf:
        speed = mdf.get('EngineSpeed')
        assert len(speed.samples) > 3 and speed.unit
        idle = mdf.get('IdleTarget')
        assert list(idle.samples) == [900] and idle.timestamps[0] > speed.timestamps[0]
        events = [bytes(text).decode() for text in mdf.get('CalibrationEvents').samples]
        assert events[0].startswith('IdleTarget = 900') and events[1].startswith('GearRatios = [3')
