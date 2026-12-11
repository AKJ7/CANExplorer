"""The vendor I/O drivers against fake driver modules that mirror the calls of nidaqmx 1.7, labjack-ljm 1.23 and
pymodbus 3.16 (the real packages need their vendor libraries and hardware)."""

import enum
import types
from collections import namedtuple

import pytest

from can_explorer.core.hil import io_labjack, io_modbus, io_nidaqmx
from can_explorer.core.hil.io import IoError

# NI-DAQmx


class FakeCo:
    def __init__(self, freq, duty_cycle):
        self.co_pulse_freq, self.co_pulse_duty_cyc = freq, duty_cycle


class FakeCollection(list):
    def __init__(self, task, kind):
        super().__init__()
        self.task, self.kind = task, kind

    def _add(self, physical, **kwargs):
        self.task.channels.append((self.kind, physical, kwargs))

    def add_ai_voltage_chan(self, physical, **kwargs):
        self._add(physical, **kwargs)

    def add_ai_current_chan(self, physical, **kwargs):
        self._add(physical, **kwargs)

    def add_ao_voltage_chan(self, physical, **kwargs):
        self._add(physical, **kwargs)

    def add_di_chan(self, physical, **kwargs):
        self._add(physical, **kwargs)

    def add_do_chan(self, physical, **kwargs):
        self._add(physical, **kwargs)

    def add_ci_freq_chan(self, physical, **kwargs):
        self._add(physical, **kwargs)

    def add_ci_duty_cycle_chan(self, physical, **kwargs):
        self._add(physical, **kwargs)

    def add_co_pulse_chan_freq(self, physical, freq, duty_cycle):
        self._add(physical, freq=freq, duty_cycle=duty_cycle)
        self.append(FakeCo(freq, duty_cycle))


class FakeTask:
    instances = []

    def __init__(self, new_task_name=''):
        self.name, self.channels, self.writes, self.events = new_task_name, [], [], []
        self.ai_channels = FakeCollection(self, 'ai')
        self.ao_channels = FakeCollection(self, 'ao')
        self.di_channels = FakeCollection(self, 'di')
        self.do_channels = FakeCollection(self, 'do')
        self.ci_channels = FakeCollection(self, 'ci')
        self.co_channels = FakeCollection(self, 'co')
        self.timing = types.SimpleNamespace(cfg_implicit_timing=lambda sample_mode: self.events.append(sample_mode))
        self.value = 0.0
        self.closed = False
        FakeTask.instances.append(self)

    def read(self, timeout=10.0):
        return self.value

    def write(self, value):
        self.writes.append(value)

    def start(self):
        self.events.append('start')

    def stop(self):
        self.events.append('stop')

    def close(self):
        self.closed = True


class Collection:
    def __init__(self, names):
        self.channel_names = names


def fake_nidaqmx():
    constants = types.SimpleNamespace(
        LineGrouping=enum.Enum('LineGrouping', {'CHAN_PER_LINE': 0}),
        AcquisitionType=enum.Enum('AcquisitionType', {'CONTINUOUS': 10123}),
        CurrentShuntResistorLocation=enum.Enum('CurrentShuntResistorLocation', {'EXTERNAL': 10167}),
    )
    device = types.SimpleNamespace(
        name='Dev1',
        product_type='USB-6009',
        dev_serial_num=0x1A2B,
        is_simulated=True,
        ai_physical_chans=Collection(['Dev1/ai0', 'Dev1/ai1']),
        ao_physical_chans=Collection(['Dev1/ao0']),
        di_lines=Collection(['Dev1/port0/line0']),
        ai_voltage_rngs=[-1.0, 1.0, -10.0, 10.0],
        ao_voltage_rngs=[0.0, 5.0],
    )
    version = namedtuple('DriverVersion', 'major_version minor_version update_version')(2025, 1, 0)
    system = types.SimpleNamespace(
        Device=lambda name: device,
        System=types.SimpleNamespace(local=lambda: types.SimpleNamespace(devices=[device], driver_version=version)),
    )
    FakeTask.instances = []
    return types.SimpleNamespace(Task=FakeTask, constants=constants, system=system)


def test_nidaqmx_default_channels_are_inputs_and_analogue_outputs():
    module = fake_nidaqmx()
    device = io_nidaqmx.NiDaqmxDevice('Dev1', nidaqmx_module=module)
    channels = {channel.name: channel for channel in device.channels()}
    assert {name: c.kind for name, c in channels.items()} == {
        'ai0': 'analog_in',
        'ai1': 'analog_in',
        'ao0': 'analog_out',
        'port0.line0': 'digital_in',
    }
    assert (channels['ai0'].minimum, channels['ai0'].maximum) == (-10.0, 10.0)  # The widest range
    assert (channels['ao0'].minimum, channels['ao0'].maximum) == (0.0, 5.0)
    ai0 = FakeTask.instances[0]
    assert ai0.channels == [('ai', 'Dev1/ai0', {'min_val': -10.0, 'max_val': 10.0})]
    ai0.value = 1.25
    FakeTask.instances[3].value = True
    samples = device.read()
    assert samples['ai0'].value == 1.25 and samples['port0.line0'].value is True
    device.write('ao0', 2.5)
    assert FakeTask.instances[2].writes == [2.5] and device.read(['ao0'])['ao0'].value == 2.5
    description = device.describe()
    assert (description.model, description.serial, description.driver_version) == ('USB-6009', '1A2B', '2025.1.0')
    device.close()
    assert all(task.closed for task in FakeTask.instances)


def test_nidaqmx_listed_channels_and_counters():
    module = fake_nidaqmx()
    device = io_nidaqmx.NiDaqmxDevice(
        'Dev1',
        channels=[
            {'name': 'pwm0', 'physical': 'ctr0', 'kind': 'pwm_out', 'frequency': 200},
            {'name': 'speed', 'physical': 'Dev1/ctr1', 'kind': 'frequency_in', 'max_frequency': 5000},
            {'name': 'duty', 'physical': 'ctr2', 'kind': 'pwm_in'},
            {'name': 'relay', 'physical': 'port0/line1', 'kind': 'digital_out'},
            {'name': 'load', 'physical': 'ai3', 'kind': 'current_in', 'shunt': 0.1, 'minimum': 0, 'maximum': 0.02},
        ],
        nidaqmx_module=module,
    )
    pwm, speed, duty, relay, load = FakeTask.instances
    assert pwm.channels == [('co', 'Dev1/ctr0', {'freq': 200.0, 'duty_cycle': 1e-06})]
    assert [event.name for event in pwm.events] == ['CONTINUOUS'] and device.channel('pwm0').device_timing == 'yes'
    assert speed.channels == [('ci', 'Dev1/ctr1', {'min_val': 2.0, 'max_val': 5000.0})]
    assert load.channels[0][2]['ext_shunt_resistor_val'] == 0.1
    device.write('pwm0', 25)
    assert pwm.co_channels[0].co_pulse_duty_cyc == 0.25 and pwm.events[-1] == 'start'
    device.configure('pwm0', frequency=500)
    assert pwm.co_channels[0].co_pulse_freq == 500.0 and pwm.events[-2:] == ['stop', 'start']
    device.write('pwm0', 0)  # 0 %: stopped, idle
    assert pwm.events[-1] == 'stop'
    duty.value = 0.4
    speed.value = 123.0
    samples = device.read()
    assert samples['duty'].value == pytest.approx(40.0) and samples['speed'].value == 123.0
    device.write('relay', True)
    assert relay.writes == [True]
    with pytest.raises(IoError, match='needs its physical channel'):
        io_nidaqmx.NiDaqmxDevice('Dev1', channels=[{'kind': 'analog_in'}], nidaqmx_module=module)
    with pytest.raises(IoError, match='not supported'):
        io_nidaqmx.NiDaqmxDevice('Dev1', channels=[{'physical': 'x', 'kind': 'resistance_out'}], nidaqmx_module=module)
    assert FakeTask.instances[-1].closed  # The task of a refused channel is closed again


# LabJack


class FakeLjm:
    constants = types.SimpleNamespace(NO_IP_ADDRESS=0)

    def __init__(self):
        self.registers = {'AIN0': 1.5, 'FIO4': 1.0}
        self.writes, self.closed, self.opened = [], [], []

    def openS(self, device_type, connection, identifier):
        self.opened.append((device_type, connection, identifier))
        return 7

    def getHandleInfo(self, handle):
        return 7, 1, 470012345, 0, 0, 64

    def eReadNames(self, handle, count, names):
        assert count == len(names)
        return [self.registers[name] for name in names]

    def eWriteName(self, handle, name, value):
        self.writes.append((name, value))

    def close(self, handle):
        self.closed.append(handle)

    def listAllS(self, device_type, connection):
        return 2, [7, 4], [1, 3], [470012345, 440000001], [0, 3232235777]

    def numberToIP(self, number):
        return '192.168.0.1'


def test_labjack():
    ljm = FakeLjm()
    device = io_labjack.LabJackDevice(
        'ANY',
        channels=[
            {'name': 'AIN0', 'kind': 'analog_in', 'minimum': -10, 'maximum': 10},
            {'name': 'DAC0', 'kind': 'analog_out', 'minimum': 0, 'maximum': 5},
            {'name': 'button', 'register': 'FIO4', 'kind': 'digital_in'},
        ],
        device_type='T7',
        ljm_module=ljm,
    )
    assert ljm.opened == [('T7', 'ANY', 'ANY')]
    samples = device.read()
    assert samples['AIN0'].value == 1.5 and samples['button'].value is True
    device.write('DAC0', 2.0)
    assert ljm.writes == [('DAC0', 2.0)] and device.read(['DAC0'])['DAC0'].value == 2.0
    assert device.describe().model == 'LabJack T7' and device.describe().serial == '470012345'
    device.close()
    assert ljm.closed == [7]
    with pytest.raises(IoError, match='List the LabJack channels'):
        io_labjack.LabJackDevice('ANY', ljm_module=ljm)
    with pytest.raises(IoError, match='LabJack channels are'):
        io_labjack.LabJackDevice('ANY', channels=[{'name': 'X', 'kind': 'pwm_out'}], ljm_module=ljm)


def test_labjack_find(monkeypatch):
    monkeypatch.setattr(io_labjack, '_ljm', FakeLjm)
    assert io_labjack.find() == [
        ('470012345', 'LabJack T7 470012345'),
        ('440000001', 'LabJack T4 440000001 at 192.168.0.1'),
    ]


# Modbus TCP


class Response:
    def __init__(self, bits=None, registers=None, error=False):
        self.bits, self.registers, self.error = bits, registers, error

    def isError(self):
        return self.error


class FakeModbus:
    def __init__(self):
        self.coils, self.discrete, self.input, self.holding = {0: False}, {2: True}, {0: 0xFFF6}, {16: 0}
        self.calls = []

    def read_coils(self, address, count=1, device_id=1):
        return Response(bits=[self.coils[address]])

    def read_discrete_inputs(self, address, count=1, device_id=1):
        self.calls.append(('discrete', device_id))
        return Response(bits=[self.discrete[address]])

    def read_input_registers(self, address, count=1, device_id=1):
        return Response(registers=[self.input[address]])

    def read_holding_registers(self, address, count=1, device_id=1):
        if address not in self.holding:
            return Response(error=True)
        return Response(registers=[self.holding[address]])

    def write_coil(self, address, value, device_id=1):
        self.coils[address] = value
        return Response()

    def write_register(self, address, value, device_id=1):
        self.holding[address] = value
        return Response()

    def close(self):
        self.calls.append('close')


CHANNELS = [
    {'name': 'K1', 'kind': 'digital_out', 'table': 'coil', 'address': 0},
    {'name': 'IN3', 'kind': 'digital_in', 'table': 'discrete', 'address': 2},
    {'name': 'AI0', 'kind': 'analog_in', 'table': 'input', 'address': 0, 'scale': 0.01, 'signed': True},
    {'name': 'AO0', 'kind': 'analog_out', 'table': 'holding', 'address': 16, 'scale': 0.001, 'maximum': 10},
]


def test_modbus():
    client = FakeModbus()
    device = io_modbus.ModbusIoDevice('10.0.0.5', channels=CHANNELS, unit=3, client=client)
    samples = device.read()
    assert samples['IN3'].value is True and samples['AI0'].value == pytest.approx(-0.1)
    assert ('discrete', 3) in client.calls
    device.write('K1', True)
    device.write('AO0', 2.5)
    assert client.coils[0] is True and client.holding[16] == 2500
    assert device.read(['AO0', 'K1'])['AO0'].value == pytest.approx(2.5)
    device.close()
    assert client.calls[-1] == 'close'


def test_modbus_refusals():
    client = FakeModbus()
    with pytest.raises(IoError, match='List the Modbus channels'):
        io_modbus.ModbusIoDevice('host', client=client)
    for entry, message in [
        ({'name': 'x', 'kind': 'analog_in', 'table': 'coils', 'address': 0}, 'table is one of'),
        ({'name': 'x', 'kind': 'analog_in', 'table': 'input'}, 'an address'),
        ({'name': 'x', 'kind': 'analog_in', 'table': 'input', 'address': 70000}, 'outside 0 to 65535'),
        ({'name': 'x', 'kind': 'digital_in', 'table': 'input', 'address': 0}, 'digital channels use coils'),
        ({'name': 'x', 'kind': 'analog_out', 'table': 'input', 'address': 0}, 'outputs are coils or holding'),
        ({'name': 'x', 'kind': 'analog_in', 'table': 'input', 'address': 0, 'scale': 0}, 'scale cannot be 0'),
    ]:
        with pytest.raises(IoError, match=message):
            io_modbus.ModbusIoDevice('host', channels=[entry], client=client)
    device = io_modbus.ModbusIoDevice(
        'host',
        channels=[{'name': 'AO', 'kind': 'analog_out', 'table': 'holding', 'address': 99, 'scale': 0.001}],
        client=client,
    )
    with pytest.raises(IoError, match='does not fit 16 bits'):
        device.write('AO', 70.0)
    with pytest.raises(IoError, match='read_holding_registers failed'):
        device.read(['AO'])
    assert io_modbus.parse_address('plc.local:1502') == ('plc.local', 1502)
    assert io_modbus.parse_address('10.0.0.5') == ('10.0.0.5', 502)
    with pytest.raises(IoError, match='host:port'):
        io_modbus.parse_address('host:x')
