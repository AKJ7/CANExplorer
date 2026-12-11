"""I/O devices for a HIL bench: the channels that drive and read an ECU's pins.

**Channel kinds** (`KINDS`), each with its unit:

| Kind | Value | Unit |
| --- | --- | --- |
| `digital_out`, `digital_in` | a level | — (True/False) |
| `analog_out`, `analog_in` | a voltage | V |
| `pwm_out` | the duty cycle; the frequency is a channel setting (`frequency`) | % |
| `pwm_in` | the measured duty cycle | % |
| `frequency_in` | the measured frequency | Hz |
| `resistance_out` | a resistance (decade or digital potentiometer) | Ω |
| `current_in` | a current | A |

A **ChannelInfo** gives a channel's range, resolution and update rate where the driver knows them, whether its
timing (PWM generation, capture) is done in the device (`device_timing`: yes, no or unknown, as in the hardware
capability model: never guessed from a model name), and the **safe value** written to an output when the bench stops.

An **IoDevice** lists its channels, reads inputs (`read`, blocking, called on a worker thread by
core/hil/io_manager.py) and writes outputs (`write`). Writes are checked first: outputs only, values inside the
channel's range (refused, never clamped), levels for digital channels. Every sample carries a timestamp and says
which clock it comes from (`host`: the computer's clock when the value was read; `device`: the device's own clock
mapped to the computer's).

Drivers (`IO_DRIVERS`): `simulated` (all kinds, with loopback wiring: outputs show up on inputs), `aio_usb` (the
digital lines and analogue inputs of core/bench/physical_io.py), and, as optional extras, `nidaqmx`
(core/hil/io_nidaqmx.py), `labjack` (core/hil/io_labjack.py) and `modbus` (core/hil/io_modbus.py). Plugins and
later phases add more through `register_driver`.

Qt-free.
"""

import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

KINDS = (
    'digital_out',
    'digital_in',
    'analog_out',
    'analog_in',
    'pwm_out',
    'pwm_in',
    'frequency_in',
    'resistance_out',
    'current_in',
)
OUTPUT_KINDS = ('digital_out', 'analog_out', 'pwm_out', 'resistance_out')
UNITS = {
    'digital_out': '',
    'digital_in': '',
    'analog_out': 'V',
    'analog_in': 'V',
    'pwm_out': '%',
    'pwm_in': '%',
    'frequency_in': 'Hz',
    'resistance_out': 'Ω',
    'current_in': 'A',
}
YES, NO, UNKNOWN = 'yes', 'no', 'unknown'
HOST, DEVICE = 'host', 'device'


class IoError(Exception):
    """A device or channel error, or a write that was refused."""


@dataclass
class ChannelInfo:
    name: str
    kind: str
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    unit: str = ''
    resolution: Optional[float] = None  # Smallest step, in the unit
    update_rate: Optional[float] = None  # Highest read/write rate the driver states, Hz
    device_timing: str = UNKNOWN
    safe_value: Any = None  # Written to an output when the bench stops; None: the kind's default
    description: str = ''
    settings: Dict[str, Any] = field(default_factory=dict)  # pwm_out: {'frequency': Hz}

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise IoError(f'{self.name}: the channel kind is one of {", ".join(KINDS)}, not {self.kind!r}')
        if self.device_timing not in (YES, NO, UNKNOWN):
            raise IoError(f'{self.name}: device_timing is yes, no or unknown')
        if not self.unit:
            self.unit = UNITS[self.kind]
        if self.kind == 'pwm_out' and self.minimum is None and self.maximum is None:
            self.minimum, self.maximum = 0.0, 100.0
        if self.safe_value is None and self.output:
            self.safe_value = False if self.digital else (self.minimum if self.minimum and self.minimum > 0 else 0.0)

    @property
    def output(self) -> bool:
        return self.kind in OUTPUT_KINDS

    @property
    def digital(self) -> bool:
        return self.kind in ('digital_out', 'digital_in')

    def check(self, value: Any) -> Any:
        """The value to write to this output, or IoError (an input, not a level, not a number, out of range)."""
        if not self.output:
            raise IoError(f'{self.name} is an input ({self.kind}) and cannot be written')
        if self.digital:
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)) and value in (0, 1):
                return bool(value)
            raise IoError(f'{self.name}: {value!r} is not a level (true/false, 1/0)')
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise IoError(f'{self.name}: {value!r} is not a number')
        value = float(value)
        unit = f' {self.unit}' if self.unit else ''
        if not math.isfinite(value):
            raise IoError(f'{self.name}: {value} is not a finite number')
        if self.minimum is not None and value < self.minimum:
            raise IoError(f'{self.name}: {value:g}{unit} is below the channel minimum {self.minimum:g}{unit}')
        if self.maximum is not None and value > self.maximum:
            raise IoError(f'{self.name}: {value:g}{unit} is above the channel maximum {self.maximum:g}{unit}')
        return value

    def to_dict(self) -> Dict[str, Any]:
        return {
            'name': self.name,
            'kind': self.kind,
            'output': self.output,
            'unit': self.unit,
            'minimum': self.minimum,
            'maximum': self.maximum,
            'resolution': self.resolution,
            'update_rate': self.update_rate,
            'device_timing': self.device_timing,
            'safe_value': self.safe_value,
            'description': self.description,
            'settings': dict(self.settings),
        }


@dataclass
class Sample:
    value: Any
    timestamp: float  # Seconds since the epoch, on the computer's clock
    clock: str = HOST  # Where the timestamp comes from: host or device


@dataclass
class DeviceDescription:
    driver: str
    device_id: str
    model: str = ''
    serial: str = ''
    firmware: str = ''
    driver_version: str = ''

    def to_dict(self) -> Dict[str, str]:
        return {
            'driver': self.driver,
            'device_id': self.device_id,
            'model': self.model,
            'serial': self.serial,
            'firmware': self.firmware,
            'driver_version': self.driver_version,
        }


class IoDevice:
    """An open I/O device. Calls block; the I/O manager runs them on a worker thread of the device."""

    driver = ''

    def __init__(self, device_id: str):
        self.device_id = device_id
        self._channels: Dict[str, ChannelInfo] = {}

    # Implemented by drivers

    def describe(self) -> DeviceDescription:
        return DeviceDescription(self.driver, self.device_id)

    def _read(self, names: Sequence[str]) -> Dict[str, Sample]:
        raise NotImplementedError

    def _write(self, channel: ChannelInfo, value: Any) -> None:
        raise NotImplementedError

    def _configure(self, channel: ChannelInfo, settings: Dict[str, Any]) -> None:
        raise IoError(f'{channel.name} has no settings')

    def close(self) -> None:
        pass

    # Common

    def channels(self) -> List[ChannelInfo]:
        return list(self._channels.values())

    def channel(self, name: str) -> ChannelInfo:
        try:
            return self._channels[name]
        except KeyError:
            raise IoError(f'{self.device_id} has no channel {name!r}') from None

    def _add(self, channel: ChannelInfo) -> None:
        if channel.name in self._channels:
            raise IoError(f'Channel {channel.name!r} is defined twice')
        self._channels[channel.name] = channel

    def read(self, names: Optional[Sequence[str]] = None) -> Dict[str, Sample]:
        """Samples of the given channels (default: every input). Outputs read back their last written value where
        the device cannot measure them."""
        names = list(names) if names is not None else [c.name for c in self._channels.values() if not c.output]
        for name in names:
            self.channel(name)
        return self._read(names) if names else {}

    def write(self, name: str, value: Any) -> Any:
        """Write an output after checking it; returns the value written."""
        channel = self.channel(name)
        value = channel.check(value)
        self._write(channel, value)
        return value

    def configure(self, name: str, **settings: Any) -> None:
        """Change channel settings, e.g. `configure('pwm0', frequency=200)`."""
        channel = self.channel(name)
        self._configure(channel, settings)
        channel.settings.update(settings)

    def safe_state(self) -> List[str]:
        """Write every output's safe value; returns the errors (all outputs are tried)."""
        errors = []
        for channel in self.channels():
            if channel.output and channel.safe_value is not None:
                try:
                    self.write(channel.name, channel.safe_value)
                except Exception as e:  # noqa: BLE001 - every output must be tried
                    errors.append(f'{channel.name}: {e}')
        return errors


# Channel definitions in options


def channels_from_options(entries: Sequence[Dict[str, Any]]) -> List[ChannelInfo]:
    """ChannelInfo records from option dicts: name, kind, minimum, maximum, unit, safe_value, description, …"""
    channels = []
    for entry in entries or []:
        if not isinstance(entry, dict) or 'name' not in entry or 'kind' not in entry:
            raise IoError(f'A channel needs a name and a kind: {entry!r}')
        known = {
            key: entry[key]
            for key in ('minimum', 'maximum', 'unit', 'resolution', 'update_rate', 'safe_value', 'description')
            if key in entry
        }
        channels.append(ChannelInfo(str(entry['name']), str(entry['kind']), **known))
    return channels


# The simulated device

SIMULATED = 'simulated'


class SimulatedIoDevice(IoDevice):
    """Every channel kind, without hardware. Outputs are wired back to inputs (`wiring`: input name → output name),
    so a bench and its tests run on a desk:

    - do0…do3 → di0…di3; ao0, ao1 (0–10 V) → ai0, ai1 (ai2, ai3 read 0 V)
    - pwm0 (duty %, `frequency` setting, default 100 Hz) → pwm_in0 (duty) and freq_in0 (frequency)
    - res0 (0–100 kΩ) → ai2 reads the voltage of res0 in a divider: 5 V · res0 / (res0 + 10 kΩ)
    - cur0 reads ao0 / 10 Ω (a resistive load on ao0)

    Inputs that are not wired read their `forced` value, else 0 / False.
    """

    driver = SIMULATED
    DEFAULT_WIRING = {
        'di0': 'do0',
        'di1': 'do1',
        'di2': 'do2',
        'di3': 'do3',
        'ai0': 'ao0',
        'ai1': 'ao1',
        'ai2': 'res0',
        'pwm_in0': 'pwm0',
        'freq_in0': 'pwm0',
        'cur0': 'ao0',
    }

    def __init__(self, device_id: str = SIMULATED, wiring: Optional[Dict[str, str]] = None):
        super().__init__(device_id)
        for index in range(4):
            self._add(ChannelInfo(f'do{index}', 'digital_out', device_timing=NO))
            self._add(ChannelInfo(f'di{index}', 'digital_in', device_timing=NO))
        for index in range(2):
            self._add(ChannelInfo(f'ao{index}', 'analog_out', 0.0, 10.0, resolution=0.001, device_timing=NO))
        for index in range(4):
            self._add(ChannelInfo(f'ai{index}', 'analog_in', 0.0, 10.0, resolution=0.001, device_timing=NO))
        self._add(ChannelInfo('pwm0', 'pwm_out', 0.0, 100.0, device_timing=YES, settings={'frequency': 100.0}))
        self._add(ChannelInfo('pwm_in0', 'pwm_in', 0.0, 100.0, device_timing=YES))
        self._add(ChannelInfo('freq_in0', 'frequency_in', 0.0, 100_000.0, device_timing=YES))
        self._add(ChannelInfo('res0', 'resistance_out', 0.0, 100_000.0, resolution=1.0, safe_value=100_000.0))
        self._add(ChannelInfo('cur0', 'current_in', 0.0, 5.0, device_timing=NO))
        self.wiring = dict(self.DEFAULT_WIRING if wiring is None else wiring)
        for source, output in self.wiring.items():
            if self.channel(source).output or not self.channel(output).output:
                raise IoError(f'Simulated wiring connects an output to an input, not {output} → {source}')
        self.outputs: Dict[str, Any] = {c.name: c.safe_value for c in self.channels() if c.output}
        self.forced: Dict[str, Any] = {}
        self.writes: List[Tuple[str, Any]] = []
        self.closed = False

    def _input(self, name: str) -> Any:
        channel = self.channel(name)
        if channel.output:
            return self.outputs[name]
        if name in self.forced:
            return self.forced[name]
        source = self.wiring.get(name)
        if source is None:
            return False if channel.digital else 0.0
        value = self.outputs[source]
        if channel.kind == 'frequency_in':
            return float(self.channel(source).settings.get('frequency', 0.0)) if value else 0.0
        if self.channel(source).kind == 'resistance_out':
            return 5.0 * value / (value + 10_000.0)
        if channel.kind == 'current_in':
            return float(value) / 10.0
        return value

    def _read(self, names: Sequence[str]) -> Dict[str, Sample]:
        now = time.time()
        return {name: Sample(self._input(name), now, HOST) for name in names}

    def _write(self, channel: ChannelInfo, value: Any) -> None:
        if self.closed:
            raise IoError('The simulated device is closed')
        self.outputs[channel.name] = value
        self.writes.append((channel.name, value))

    def _configure(self, channel: ChannelInfo, settings: Dict[str, Any]) -> None:
        if channel.kind != 'pwm_out' or set(settings) - {'frequency'}:
            raise IoError(f'{channel.name}: only PWM outputs have a setting (frequency)')
        frequency = settings.get('frequency')
        if not isinstance(frequency, (int, float)) or not 0 < frequency <= 100_000:
            raise IoError(f'{channel.name}: the frequency is between 0 and 100 kHz')

    def close(self) -> None:
        self.closed = True


# aio_usb adapters (core/bench/physical_io.py)

AIO_USB = 'aio_usb'


class AioUsbIoDevice(IoDevice):
    """The digital lines and analogue inputs of an aio_usb adapter (or physical_io's simulated device).

    Options: `outputs`, the line numbers used as outputs (default: none, every line is an input, which is safe);
    `reference`, the analogue reference voltage (default 3.3 V). Do not open the same adapter in the Physical I/O
    tool at the same time."""

    driver = AIO_USB

    def __init__(self, device_id: str, outputs: Sequence[int] = (), reference: float = 3.3, backend=None):
        from can_explorer.core.bench import physical_io

        super().__init__(device_id)
        self._physical_io = physical_io
        self.backend = backend if backend is not None else physical_io.open_device(device_id)
        self.info = self.backend.info
        self.reference = float(reference)
        outputs = set(int(line) for line in outputs)
        try:
            for line in range(self.info.io_count):
                if line in outputs:
                    if not self.info.can_output(line):
                        raise IoError(f'Line {line} of {device_id} cannot be an output')
                    self.backend.configure_line(line, physical_io.LineConfig(output=True))
                    self._add(ChannelInfo(f'line{line}', 'digital_out', device_timing=NO))
                elif self.info.can_input(line):
                    self.backend.configure_line(line, physical_io.LineConfig(output=False))
                    self._add(ChannelInfo(f'line{line}', 'digital_in', device_timing=NO))
            step = self.reference / self.info.analog_full_scale if self.info.analog_full_scale else None
            for index in range(self.info.analog_count):
                self._add(ChannelInfo(f'ai{index}', 'analog_in', 0.0, self.reference, resolution=step))
        except Exception:
            self.backend.close()
            raise
        self._levels: Dict[int, bool] = {}

    def describe(self) -> DeviceDescription:
        version = self._physical_io.version_text(self.info.sw_version)
        return DeviceDescription(self.driver, self.device_id, self.info.name, '', version)

    def _read(self, names: Sequence[str]) -> Dict[str, Sample]:
        snapshot = self.backend.read_status()
        volts = snapshot.analog_volts(self.info, reference=self.reference) if self.info.analog_count else []
        samples = {}
        for name in names:
            if name.startswith('line'):
                value: Any = snapshot.level(int(name[4:]))
            else:
                value = volts[int(name[2:])]
            samples[name] = Sample(value, snapshot.timestamp, HOST)
        return samples

    def _write(self, channel: ChannelInfo, value: Any) -> None:
        line = int(channel.name[4:])
        self.backend.set_outputs(1 << line, int(bool(value)) << line)

    def close(self) -> None:
        self.backend.close()


# Drivers


@dataclass
class IoDriver:
    name: str
    description: str
    available: Callable[[], bool]  # Whether its package (and library) is installed
    find: Callable[[], List[Tuple[str, str]]]  # (device id, description) of the devices it sees
    open: Callable[..., IoDevice]  # open(device_id, **options)
    missing: str = ''  # What to install when not available
    experimental: bool = True  # Not yet checked on real hardware


def _aio_find() -> List[Tuple[str, str]]:
    from can_explorer.core.bench import physical_io

    return physical_io.list_devices()


def _aio_available() -> bool:
    return True  # The simulated adapter of physical_io always works; real ones report what is missing when opened


def _nidaqmx_driver() -> IoDriver:
    from can_explorer.core.hil import io_nidaqmx

    return io_nidaqmx.DRIVER


def _labjack_driver() -> IoDriver:
    from can_explorer.core.hil import io_labjack

    return io_labjack.DRIVER


def _modbus_driver() -> IoDriver:
    from can_explorer.core.hil import io_modbus

    return io_modbus.DRIVER


IO_DRIVERS: Dict[str, IoDriver] = {
    SIMULATED: IoDriver(
        SIMULATED,
        'Simulated I/O (every channel kind, outputs wired back to inputs)',
        lambda: True,
        lambda: [(SIMULATED, 'Simulated I/O (no hardware)')],
        lambda device_id=SIMULATED, **options: SimulatedIoDevice(device_id or SIMULATED, **options),
        experimental=False,
    ),
    AIO_USB: IoDriver(
        AIO_USB,
        'aio_usb adapters: digital lines and analogue inputs',
        _aio_available,
        _aio_find,
        lambda device_id, **options: AioUsbIoDevice(device_id, **options),
        missing='the "io" extra',
    ),
}
_LAZY_DRIVERS: Dict[str, Callable[[], IoDriver]] = {
    'nidaqmx': _nidaqmx_driver,
    'labjack': _labjack_driver,
    'modbus': _modbus_driver,
}


def register_driver(driver: IoDriver) -> None:
    """Add a driver (plugins). Built-in drivers win."""
    if driver.name in IO_DRIVERS or driver.name in _LAZY_DRIVERS:
        raise IoError(f'An I/O driver called {driver.name!r} exists already')
    IO_DRIVERS[driver.name] = driver


def unregister_driver(name: str) -> None:
    if name not in (SIMULATED, AIO_USB):
        IO_DRIVERS.pop(name, None)


def drivers() -> Dict[str, IoDriver]:
    """Every driver by name (optional ones are loaded on first use)."""
    for name, load in list(_LAZY_DRIVERS.items()):
        if name not in IO_DRIVERS:
            IO_DRIVERS[name] = load()
    return dict(IO_DRIVERS)


def driver(name: str) -> IoDriver:
    found = drivers().get(name)
    if found is None:
        raise IoError(f'Unknown I/O driver {name!r}; known: {", ".join(sorted(drivers()))}')
    return found


def find_devices() -> List[Dict[str, Any]]:
    """Devices of every available driver: driver, device_id, description; and drivers that are not installed."""
    found = []
    for name, entry in drivers().items():
        if not entry.available():
            found.append({'driver': name, 'device_id': '', 'description': f'Not installed: {entry.missing}'})
            continue
        try:
            devices = entry.find()
        except Exception as e:  # noqa: BLE001 - one driver's failure must not hide the others
            found.append({'driver': name, 'device_id': '', 'description': f'Detection failed: {e}'})
            continue
        for device_id, description in devices:
            found.append({'driver': name, 'device_id': device_id, 'description': description})
    return found


def open_device(driver_name: str, device_id: str = '', **options: Any) -> IoDevice:
    entry = driver(driver_name)
    if not entry.available():
        raise IoError(f'The {driver_name} I/O driver needs {entry.missing}')
    return entry.open(device_id, **options)
