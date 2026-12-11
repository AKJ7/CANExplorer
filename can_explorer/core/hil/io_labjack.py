"""LabJack T-series devices (T4, T7, T8) as HIL I/O, through LabJack's LJM library and its Python wrapper
`labjack-ljm` (the `labjack` extra; the LJM library itself comes from LabJack's installer).

Written from the source of labjack-ljm 1.23.0 (MIT licence): `ljm.listAllS(deviceType, connectionType)`,
`ljm.openS(deviceType, connectionType, identifier)`, `ljm.getHandleInfo`, `ljm.eReadNames`, `ljm.eWriteName`,
`ljm.close`; registers are addressed by name (`AIN0`, `DAC0`, `FIO4`, …) as LabJack's Modbus map documents them.
Reading a digital line by name makes it an input and writing it makes it an output, as the T-series do.

The models differ in which registers exist and what range they have, so channels are always listed in the
`channels` option, nothing is assumed from the model: `[{'name': 'AIN0', 'kind': 'analog_in', 'minimum': -10,
'maximum': 10}, {'name': 'DAC0', 'kind': 'analog_out', 'minimum': 0, 'maximum': 5}, {'name': 'FIO4', 'kind':
'digital_out'}]` (`register` when the channel name differs from the register name). Supported kinds: analog_in,
analog_out, digital_in, digital_out. PWM and frequency through the DIO extended features are not supported yet.

The device id is `ANY` (the first device) or a serial number, IP address or name; `device_type` (ANY, T4, T7, T8)
and `connection` (ANY, USB, ETHERNET, WIFI) narrow the search. Experimental: not yet run on a LabJack.
"""

import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from can_explorer.core.hil.io import (
    HOST,
    NO,
    ChannelInfo,
    DeviceDescription,
    IoDevice,
    IoDriver,
    IoError,
    Sample,
    channels_from_options,
)

NAME = 'labjack'
KINDS = ('analog_in', 'analog_out', 'digital_in', 'digital_out')
MODELS = {4: 'T4', 7: 'T7', 8: 'T8'}


def _ljm():
    try:
        from labjack import ljm
    except ImportError as e:
        raise IoError('LabJack devices need the "labjack" extra (labjack-ljm) and the LJM library') from e
    return ljm


def available() -> bool:
    try:
        _ljm()
    except Exception:  # noqa: BLE001 - also a missing LJM library
        return False
    return True


def find() -> List[Tuple[str, str]]:
    ljm = _ljm()
    count, types, connections, serials, addresses = ljm.listAllS('ANY', 'ANY')
    devices = []
    for index in range(count):
        model = MODELS.get(types[index], f'type {types[index]}')
        address = ljm.numberToIP(addresses[index]) if addresses[index] != ljm.constants.NO_IP_ADDRESS else ''
        devices.append(
            (str(serials[index]), f'LabJack {model} {serials[index]}' + (f' at {address}' if address else ''))
        )
    return devices


class LabJackDevice(IoDevice):
    driver = NAME

    def __init__(
        self,
        device_id: str = 'ANY',
        channels: Optional[List[Dict[str, Any]]] = None,
        device_type: str = 'ANY',
        connection: str = 'ANY',
        ljm_module=None,
    ):
        super().__init__(device_id or 'ANY')
        if not channels:
            raise IoError('List the LabJack channels to use (option "channels"): register names differ per model')
        self._ljm = ljm_module or _ljm()
        self._registers: Dict[str, str] = {}
        for entry, channel in zip(channels, channels_from_options(channels), strict=True):
            if channel.kind not in KINDS:
                raise IoError(f'{channel.name}: LabJack channels are {", ".join(KINDS)}, not {channel.kind}')
            channel.device_timing = NO
            self._add(channel)
            self._registers[channel.name] = str(entry.get('register') or channel.name)
        self._handle = self._ljm.openS(device_type, connection, self.device_id)
        self._written: Dict[str, Any] = {}

    def describe(self) -> DeviceDescription:
        device_type, _, serial, *_ = self._ljm.getHandleInfo(self._handle)
        return DeviceDescription(NAME, self.device_id, f'LabJack {MODELS.get(device_type, device_type)}', str(serial))

    def _read(self, names: Sequence[str]) -> Dict[str, Sample]:
        inputs = [name for name in names if not self.channel(name).output]
        values = self._ljm.eReadNames(self._handle, len(inputs), [self._registers[n] for n in inputs]) if inputs else []
        now = time.time()
        samples = {}
        for name, value in zip(inputs, values, strict=True):
            samples[name] = Sample(bool(round(value)) if self.channel(name).digital else float(value), now, HOST)
        for name in names:
            if name not in samples:
                channel = self.channel(name)
                samples[name] = Sample(self._written.get(name, channel.safe_value), now, HOST)
        return samples

    def _write(self, channel: ChannelInfo, value: Any) -> None:
        self._ljm.eWriteName(self._handle, self._registers[channel.name], float(value))
        self._written[channel.name] = value

    def close(self) -> None:
        handle, self._handle = getattr(self, '_handle', None), None
        if handle is not None:
            try:
                self._ljm.close(handle)
            except Exception:  # noqa: BLE001 - closing must not raise
                pass


DRIVER = IoDriver(
    NAME,
    'LabJack T4/T7/T8 (analogue and digital registers)',
    available,
    find,
    lambda device_id, **options: LabJackDevice(device_id, **options),
    missing='the "labjack" extra and the LJM library',
)
