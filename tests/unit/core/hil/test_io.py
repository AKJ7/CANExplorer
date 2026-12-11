import asyncio

import pytest

from can_explorer.core.bench import physical_io
from can_explorer.core.hil import io
from can_explorer.core.hil.io import (
    AioUsbIoDevice,
    ChannelInfo,
    IoDriver,
    IoError,
    SimulatedIoDevice,
    channels_from_options,
)
from can_explorer.core.hil.io_manager import IoManager
from tests.unit.waiting import wait_until, wait_until_sync


def test_channel_info_defaults_and_checks():
    analog = ChannelInfo('ao0', 'analog_out', 0.5, 10)
    assert (analog.unit, analog.output, analog.safe_value) == ('V', True, 0.5)
    assert ChannelInfo('pwm', 'pwm_out').to_dict()['maximum'] == 100.0
    assert ChannelInfo('do', 'digital_out').safe_value is False
    assert ChannelInfo('ai', 'analog_in').safe_value is None
    assert analog.check(3) == 3.0 and ChannelInfo('do', 'digital_out').check(1) is True
    with pytest.raises(IoError, match='above the channel maximum 10 V'):
        analog.check(10.5)
    with pytest.raises(IoError, match='below the channel minimum'):
        analog.check(0)
    with pytest.raises(IoError, match='not a number'):
        analog.check(True)
    with pytest.raises(IoError, match='not a level'):
        ChannelInfo('do', 'digital_out').check(2)
    with pytest.raises(IoError, match='is an input'):
        ChannelInfo('ai', 'analog_in').check(1)
    with pytest.raises(IoError, match='kind is one of'):
        ChannelInfo('x', 'servo')
    channels = channels_from_options([{'name': 'K1', 'kind': 'digital_out', 'safe_value': True}])
    assert channels[0].safe_value is True
    with pytest.raises(IoError, match='name and a kind'):
        channels_from_options([{'name': 'x'}])


def test_simulated_device_wiring():
    device = SimulatedIoDevice()
    kinds = {channel.kind for channel in device.channels()}
    assert kinds == set(io.KINDS)
    device.write('do1', True)
    device.write('ao0', 4.0)
    device.write('res0', 10_000)
    device.configure('pwm0', frequency=250)
    device.write('pwm0', 30)
    values = {name: sample.value for name, sample in device.read().items()}
    assert values['di1'] is True and values['di0'] is False
    assert values['ai0'] == 4.0 and values['ai3'] == 0.0
    assert values['ai2'] == pytest.approx(2.5)
    assert values['pwm_in0'] == 30 and values['freq_in0'] == 250
    assert values['cur0'] == pytest.approx(0.4)
    assert set(values) == {c.name for c in device.channels() if not c.output}
    assert device.read(['ao0'])['ao0'].value == 4.0  # Outputs read back
    with pytest.raises(IoError, match='above the channel maximum'):
        device.write('ao0', 11)
    with pytest.raises(IoError, match='no channel'):
        device.read(['nothing'])
    with pytest.raises(IoError, match='only PWM outputs'):
        device.configure('ao0', frequency=1)
    with pytest.raises(IoError, match='between 0 and 100 kHz'):
        device.configure('pwm0', frequency=0)
    assert device.safe_state() == []
    assert device.outputs['do1'] is False and device.outputs['res0'] == 100_000 and device.outputs['ao0'] == 0.0
    with pytest.raises(IoError, match='output to an input'):
        SimulatedIoDevice(wiring={'do0': 'di0'})


def test_aio_usb_device_over_the_physical_io_backend():
    backend = physical_io.SimulatedIoBackend()
    device = AioUsbIoDevice('sim', outputs=[0, 1], reference=3.3, backend=backend)
    channels = {channel.name: channel.kind for channel in device.channels()}
    assert channels['line0'] == 'digital_out' and channels['line4'] == 'digital_in' and channels['ai0'] == 'analog_in'
    device.write('line0', True)
    samples = device.read()
    assert samples['line4'].value is True and samples['line5'].value is False  # Loopback line 0 → line 4
    assert 0 <= samples['ai0'].value <= 3.3 and samples['ai0'].clock == io.HOST
    assert device.describe().firmware == '1.0.0'
    with pytest.raises(IoError, match='is an input'):
        device.write('line4', True)


def test_driver_registry():
    assert {'simulated', 'aio_usb', 'nidaqmx', 'labjack', 'modbus'} <= set(io.drivers())
    found = io.find_devices()
    assert {'driver': 'simulated', 'device_id': 'simulated', 'description': 'Simulated I/O (no hardware)'} in found
    for name in ('nidaqmx', 'labjack', 'modbus'):  # Listed even when their packages are missing
        assert any(entry['driver'] == name for entry in found)
    assert isinstance(io.open_device('simulated'), SimulatedIoDevice)
    with pytest.raises(IoError, match='Unknown I/O driver'):
        io.open_device('nothing')
    extra = IoDriver('extra', 'test', lambda: False, lambda: [], lambda device_id: None, missing='a package')
    io.register_driver(extra)
    try:
        with pytest.raises(IoError, match='needs a package'):
            io.open_device('extra')
        with pytest.raises(IoError, match='exists already'):
            io.register_driver(extra)
    finally:
        io.unregister_driver('extra')
    assert 'extra' not in io.drivers()


def test_manager_open_write_force_and_safe_state():
    errors = []
    manager = IoManager(on_error=errors.append)
    manager.open('sim', 'simulated')
    with pytest.raises(IoError, match='open as'):
        manager.open('sim', 'simulated')
    with pytest.raises(IoError, match='not a device alias'):
        manager.open('a/b', 'simulated')
    changes = []
    manager.add_listener(lambda alias, channel, value, timestamp: changes.append((f'{alias}/{channel}', value)))
    manager.write('sim', 'ao0', 2.0, wait=True)
    manager.poll_sync()
    assert manager.value('sim', 'ai0') == 2.0 and ('sim/ai0', 2.0) in changes
    with pytest.raises(IoError, match='above the channel maximum'):  # Refused at once, nothing queued
        manager.write('sim', 'ao0', 20)
    assert manager.value('sim', 'ao0') == 2.0
    # A forced input reports the forced value; a forced output ignores writes
    manager.force('sim', 'ai1', 7.5)
    manager.force('sim', 'do0', True)
    manager.write('sim', 'do0', False, wait=True)
    manager.poll_sync()
    assert manager.value('sim', 'ai1') == 7.5 and manager.value('sim', 'di0') is True
    assert set(manager.forced) == {'sim/ai1', 'sim/do0'}
    described = {c['name']: c for c in manager.describe()[0]['channels']}
    assert described['ai1']['forced'] and described['ai1']['endpoint'] == 'io:sim/ai1'
    manager.release('sim', 'ai1')
    assert ('sim/ai1', 0.0) == changes[-1]
    assert manager.safe_state() == []
    manager.poll_sync()
    assert manager.forced == {} and manager.value('sim', 'di0') is False and manager.value('sim', 'ai0') == 0.0
    # A write the device refuses later is reported, and the requested value goes back
    manager.devices['sim'].device.closed = True
    manager.write('sim', 'ao1', 1.0)
    assert wait_until_sync(lambda: any('writing 1.0 failed' in error for error in errors))  # Its callback has run
    assert manager.devices['sim'].written['ao1'] == 0.0
    manager.devices['sim'].device.closed = False
    assert set(manager.channel_infos()) >= {'sim/ao0', 'sim/ai0'}
    assert manager.close_all() == [] and manager.devices == {}


def test_manager_workspace_round_trip():
    manager = IoManager()
    manager.open('bench', 'simulated', wiring={'di0': 'do0'})
    saved = manager.to_list()
    assert saved == [{'alias': 'bench', 'driver': 'simulated', 'device_id': '', 'options': {'wiring': {'di0': 'do0'}}}]
    other = IoManager()
    problems = other.apply(saved + [{'alias': 'gone', 'driver': 'nothing'}])
    assert list(other.devices) == ['bench'] and len(problems) == 1 and 'gone' in problems[0]
    assert other.devices['bench'].device.wiring == {'di0': 'do0'}
    other.close_all()
    manager.close_all()


async def test_manager_polls_on_the_event_loop_without_blocking_it():
    manager = IoManager(poll_period=0.01)
    manager.open('sim', 'simulated')
    seen = []
    manager.add_listener(lambda alias, channel, value, timestamp: seen.append((channel, value)))
    manager.start()
    assert manager.running
    manager.write('sim', 'do2', True)
    assert await wait_until(lambda: ('di2', True) in seen)
    manager.force('sim', 'ai3', 1.0)
    manager.stop()
    assert not manager.running and manager.forced == {}
    await asyncio.sleep(0)
    manager.close_all()


async def test_a_slow_device_is_not_read_twice_at_once():
    manager = IoManager()
    manager.open('sim', 'simulated')
    entry = manager.devices['sim']
    calls = []
    original = entry.device.read

    def slow_read(names=None):
        calls.append(1)
        import time

        time.sleep(0.05)
        return original(names)

    entry.device.read = slow_read
    first = asyncio.ensure_future(manager.poll())
    await asyncio.sleep(0.01)
    await manager.poll()  # Skipped: the first read is still running
    await first
    assert len(calls) == 1
    manager.close_all()
