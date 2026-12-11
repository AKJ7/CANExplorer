"""NI-DAQmx devices (USB/PCIe/PXI multifunction DAQ) as HIL I/O, through NI's `nidaqmx` Python package (the `daq`
extra) and the NI-DAQmx driver, which NI installs separately.

Written from the source of nidaqmx 1.7.0 (MIT licence): `nidaqmx.system.System.local()` (`devices`,
`driver_version`), `nidaqmx.system.Device` (`product_type`, `dev_serial_num`, the `ai_physical_chans`,
`ao_physical_chans`, `di_lines`, `do_lines`, `ci_physical_chans`, `co_physical_chans` collections with
`channel_names`, `ai_voltage_rngs`, `ao_voltage_rngs`), and `nidaqmx.Task` with `ai_channels.add_ai_voltage_chan`,
`ai_channels.add_ai_current_chan`, `ao_channels.add_ao_voltage_chan`, `di_channels.add_di_chan` /
`do_channels.add_do_chan` (one channel per line), `co_channels.add_co_pulse_chan_freq` (with
`timing.cfg_implicit_timing(sample_mode=AcquisitionType.CONTINUOUS)`, duty and frequency changed through
`co_pulse_duty_cyc` / `co_pulse_freq`), `ci_channels.add_ci_freq_chan` and `ci_channels.add_ci_duty_cycle_chan`.
Every read and write is a single on-demand sample (software timed); PWM generation and frequency/duty measurement
run in the device's counters.

Channels: without a `channels` option, every analogue input and output (with the widest range the device reports)
and every digital line as an **input** — outputs and counters only when listed, so opening a device never drives a
pin by surprise. A listed channel is `{'name': 'pwm0', 'physical': 'Dev1/ctr0', 'kind': 'pwm_out', 'frequency':
200}`; `minimum`/`maximum` set the task's range; `pwm_in`/`frequency_in` take `min_frequency`/`max_frequency`
(Hz, default 2 to 10 000); `current_in` takes `shunt` (Ω, external shunt; default: the device's internal one).

Experimental: not yet run on an NI device.
"""

import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from can_explorer.core.hil.io import (
    HOST,
    NO,
    YES,
    ChannelInfo,
    DeviceDescription,
    IoDevice,
    IoDriver,
    IoError,
    Sample,
)

NAME = 'nidaqmx'
READ_TIMEOUT = 1.0  # Seconds; counters wait for an edge


def available() -> bool:
    try:
        import nidaqmx  # noqa: F401
    except ImportError:
        return False
    return True


def _nidaqmx():
    try:
        import nidaqmx
        import nidaqmx.constants
        import nidaqmx.system
    except ImportError as e:
        raise IoError('NI-DAQmx devices need the "daq" extra (the nidaqmx package)') from e
    return nidaqmx


def find() -> List[Tuple[str, str]]:
    nidaqmx = _nidaqmx()
    devices = []
    for device in nidaqmx.system.System.local().devices:
        simulated = ' (simulated in NI MAX)' if getattr(device, 'is_simulated', False) else ''
        devices.append((device.name, f'{device.product_type} {device.name}{simulated}'))
    return devices


def _short(physical: str) -> str:
    """'Dev1/port0/line3' -> 'port0.line3' (a channel name without the device and without '/')."""
    return physical.partition('/')[2].replace('/', '.') or physical


def _widest(ranges: Sequence[float]) -> Tuple[Optional[float], Optional[float]]:
    pairs = [(ranges[i], ranges[i + 1]) for i in range(0, len(ranges) - 1, 2)]
    if not pairs:
        return None, None
    return min(low for low, _ in pairs), max(high for _, high in pairs)


class NiDaqmxDevice(IoDevice):
    driver = NAME

    def __init__(self, device_id: str, channels: Optional[List[Dict[str, Any]]] = None, nidaqmx_module=None):
        super().__init__(device_id)
        self._nidaqmx = nidaqmx_module or _nidaqmx()
        self._device = self._nidaqmx.system.Device(device_id)
        self._tasks: Dict[str, Any] = {}
        self._physical: Dict[str, str] = {}
        self._written: Dict[str, Any] = {}  # Last value written to each output
        self._pwm_started: set = set()  # Counter outputs that are running
        try:
            for entry in channels if channels is not None else self._default_channels():
                self._create(entry)
        except Exception:
            self.close()
            raise

    def _default_channels(self) -> List[Dict[str, Any]]:
        device = self._device
        entries: List[Dict[str, Any]] = []
        low, high = _widest(list(device.ai_voltage_rngs))
        for physical in device.ai_physical_chans.channel_names:
            entries.append({'physical': physical, 'kind': 'analog_in', 'minimum': low, 'maximum': high})
        low, high = _widest(list(device.ao_voltage_rngs))
        for physical in device.ao_physical_chans.channel_names:
            entries.append({'physical': physical, 'kind': 'analog_out', 'minimum': low, 'maximum': high})
        for physical in device.di_lines.channel_names:
            entries.append({'physical': physical, 'kind': 'digital_in'})
        return entries

    def _create(self, entry: Dict[str, Any]) -> None:
        constants = self._nidaqmx.constants
        physical = str(entry.get('physical', '')).strip()
        if not physical:
            raise IoError(f'An NI-DAQmx channel needs its physical channel: {entry!r}')
        if '/' not in physical:
            physical = f'{self.device_id}/{physical}'
        kind = str(entry.get('kind', ''))
        name = str(entry.get('name') or _short(physical))
        minimum, maximum = entry.get('minimum'), entry.get('maximum')
        timing = YES if kind in ('pwm_out', 'pwm_in', 'frequency_in') else NO
        settings = {'frequency': float(entry.get('frequency', 100.0))} if kind == 'pwm_out' else {}
        channel = ChannelInfo(
            name,
            kind,
            minimum,
            maximum,
            device_timing=timing,
            safe_value=entry.get('safe_value'),
            description=physical,
            settings=settings,
        )
        task = self._nidaqmx.Task(new_task_name=f'canexplorer {self.device_id} {name}')
        try:
            ranges = {}
            if minimum is not None:
                ranges['min_val'] = float(minimum)
            if maximum is not None:
                ranges['max_val'] = float(maximum)
            if kind == 'analog_in':
                task.ai_channels.add_ai_voltage_chan(physical, **ranges)
            elif kind == 'current_in':
                extra = {}
                if entry.get('shunt'):
                    extra = {
                        'shunt_resistor_loc': constants.CurrentShuntResistorLocation.EXTERNAL,
                        'ext_shunt_resistor_val': float(entry['shunt']),
                    }
                task.ai_channels.add_ai_current_chan(physical, **ranges, **extra)
            elif kind == 'analog_out':
                task.ao_channels.add_ao_voltage_chan(physical, **ranges)
            elif kind == 'digital_in':
                task.di_channels.add_di_chan(physical, line_grouping=constants.LineGrouping.CHAN_PER_LINE)
            elif kind == 'digital_out':
                task.do_channels.add_do_chan(physical, line_grouping=constants.LineGrouping.CHAN_PER_LINE)
            elif kind == 'pwm_out':
                task.co_channels.add_co_pulse_chan_freq(
                    physical, freq=settings['frequency'], duty_cycle=self._duty(channel.safe_value)
                )
                task.timing.cfg_implicit_timing(sample_mode=constants.AcquisitionType.CONTINUOUS)
            elif kind in ('frequency_in', 'pwm_in'):
                low = float(entry.get('min_frequency', 2.0))
                high = float(entry.get('max_frequency', 10_000.0))
                if kind == 'frequency_in':
                    task.ci_channels.add_ci_freq_chan(physical, min_val=low, max_val=high)
                else:
                    task.ci_channels.add_ci_duty_cycle_chan(physical, min_freq=low, max_freq=high)
            else:
                raise IoError(f'{name}: NI-DAQmx channels of kind {kind} are not supported')
        except Exception:
            task.close()
            raise
        self._add(channel)
        self._tasks[name] = task
        self._physical[name] = physical

    @staticmethod
    def _duty(percent: Any) -> float:
        """The duty cycle NI-DAQmx takes (a fraction strictly between 0 and 1) for a duty in %."""
        fraction = float(percent or 0.0) / 100.0
        return min(max(fraction, 1e-6), 1 - 1e-6)

    def describe(self) -> DeviceDescription:
        try:
            version = self._nidaqmx.system.System.local().driver_version
            driver_version = f'{version.major_version}.{version.minor_version}.{version.update_version}'
        except Exception:  # noqa: BLE001 - informative only
            driver_version = ''
        return DeviceDescription(
            NAME,
            self.device_id,
            str(getattr(self._device, 'product_type', '')),
            f'{getattr(self._device, "dev_serial_num", 0):X}',
            '',
            driver_version,
        )

    def _read(self, names: Sequence[str]) -> Dict[str, Sample]:
        samples = {}
        for name in names:
            channel = self.channel(name)
            if channel.output:
                samples[name] = Sample(self._written.get(name, channel.safe_value), time.time(), HOST)
                continue
            value = self._tasks[name].read(timeout=READ_TIMEOUT)
            if channel.kind == 'pwm_in':
                value = float(value) * 100.0
            elif channel.kind == 'digital_in':
                value = bool(value)
            samples[name] = Sample(value, time.time(), HOST)
        return samples

    def _write(self, channel: ChannelInfo, value: Any) -> None:
        task = self._tasks[channel.name]
        if channel.kind == 'pwm_out':
            self._restart_pwm(channel, task, duty=value)
        else:
            task.write(value)
        self._written[channel.name] = value

    def _restart_pwm(self, channel: ChannelInfo, task, duty: Optional[float] = None, frequency=None) -> None:
        """Change a running counter output: stop the task, set duty and frequency, start it again."""
        started = channel.name in self._pwm_started
        if started:
            task.stop()
        co = task.co_channels[0]
        if duty is not None:
            co.co_pulse_duty_cyc = self._duty(duty)
        if frequency is not None:
            co.co_pulse_freq = float(frequency)
        if duty is None or duty > 0:
            task.start()
            self._pwm_started.add(channel.name)
        else:
            self._pwm_started.discard(channel.name)  # 0 %: the counter stays stopped (idle low)

    def _configure(self, channel: ChannelInfo, settings: Dict[str, Any]) -> None:
        if channel.kind != 'pwm_out' or set(settings) - {'frequency'}:
            raise IoError(f'{channel.name}: only PWM outputs have a setting (frequency)')
        frequency = settings['frequency']
        if not isinstance(frequency, (int, float)) or frequency <= 0:
            raise IoError(f'{channel.name}: the frequency is a positive number of Hz')
        if channel.name in self._pwm_started:
            self._restart_pwm(channel, self._tasks[channel.name], frequency=frequency)
        else:
            self._tasks[channel.name].co_channels[0].co_pulse_freq = float(frequency)

    def close(self) -> None:
        tasks, self._tasks = self._tasks, {}
        for task in tasks.values():
            try:
                task.close()
            except Exception:  # noqa: BLE001 - closing must not raise
                pass


DRIVER = IoDriver(
    NAME,
    'NI-DAQmx multifunction DAQ (analogue, digital, counters)',
    available,
    find,
    lambda device_id, **options: NiDaqmxDevice(device_id, **options),
    missing='the "daq" extra and the NI-DAQmx driver',
)
