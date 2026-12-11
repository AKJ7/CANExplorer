"""Modbus TCP I/O modules (remote I/O couplers, PLC I/O, relay and analogue modules) as HIL I/O, through pymodbus
(the `modbus` extra).

Written from the source of pymodbus 3.16.3 (BSD licence): `pymodbus.client.ModbusTcpClient(host, port=…,
timeout=…)` with `connect`, `close`, `read_coils`, `read_discrete_inputs`, `read_holding_registers`,
`read_input_registers` (`address`, `count=`, `device_id=`), `write_coil` and `write_register`; responses have
`isError()`, `bits` and `registers`. The `device_id` keyword needs pymodbus 3.10 or newer.

Modbus says nothing about what a register means, so there are no built-in module tables: each channel names its
register from the module maker's manual:

    {'name': 'K1', 'kind': 'digital_out', 'table': 'coil', 'address': 0}
    {'name': 'IN3', 'kind': 'digital_in', 'table': 'discrete', 'address': 2}
    {'name': 'AI0', 'kind': 'analog_in', 'table': 'input', 'address': 0, 'scale': 0.001, 'signed': True}
    {'name': 'AO0', 'kind': 'analog_out', 'table': 'holding', 'address': 16, 'scale': 0.001,
     'minimum': 0, 'maximum': 10}

`table` is coil, discrete, input or holding; addresses count from 0 on the wire (manuals that count from 1, or
write 40001, need 1 or 40001 subtracted). Register values are one 16-bit word: value = raw · `scale` + `offset`
(`signed` for two's complement); writes are converted back and rounded to the nearest raw value, and refused when
that does not fit 16 bits. Any kind may be given (e.g. `resistance_out` for a module that sets a resistance).

The device id is `host` or `host:port` (default port 502); `unit` is the Modbus device id (default 1).
Experimental: not yet run on a real module.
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

NAME = 'modbus'
TABLES = ('coil', 'discrete', 'input', 'holding')
DEFAULT_PORT = 502


def available() -> bool:
    try:
        import pymodbus.client  # noqa: F401
    except ImportError:
        return False
    return True


def _client_class():
    try:
        from pymodbus.client import ModbusTcpClient
    except ImportError as e:
        raise IoError('Modbus TCP modules need the "modbus" extra (pymodbus)') from e
    return ModbusTcpClient


def parse_address(device_id: str) -> Tuple[str, int]:
    host, separator, port = str(device_id).strip().rpartition(':')
    if not separator:
        return port, DEFAULT_PORT
    try:
        return host, int(port)
    except ValueError:
        raise IoError(f'{device_id!r} is not host or host:port') from None


class _Register:
    def __init__(self, entry: Dict[str, Any], channel: ChannelInfo):
        self.table = str(entry.get('table', '')).strip().lower()
        if self.table not in TABLES:
            raise IoError(f'{channel.name}: the table is one of {", ".join(TABLES)}')
        try:
            self.address = int(entry['address'])
        except (KeyError, TypeError, ValueError):
            raise IoError(f'{channel.name}: an address (0 to 65535) is needed') from None
        if not 0 <= self.address <= 0xFFFF:
            raise IoError(f'{channel.name}: the address {self.address} is outside 0 to 65535')
        self.scale = float(entry.get('scale', 1.0))
        self.offset = float(entry.get('offset', 0.0))
        self.signed = bool(entry.get('signed', False))
        if self.scale == 0:
            raise IoError(f'{channel.name}: the scale cannot be 0')
        bit_table = self.table in ('coil', 'discrete')
        if bit_table != channel.digital:
            raise IoError(f'{channel.name}: digital channels use coils or discrete inputs, others registers')
        if channel.output and self.table not in ('coil', 'holding'):
            raise IoError(f'{channel.name}: outputs are coils or holding registers')

    def to_value(self, raw: int) -> float:
        if self.signed and raw >= 0x8000:
            raw -= 0x10000
        return raw * self.scale + self.offset

    def to_raw(self, value: float, name: str) -> int:
        raw = round((value - self.offset) / self.scale)
        low, high = (-0x8000, 0x7FFF) if self.signed else (0, 0xFFFF)
        if not low <= raw <= high:
            raise IoError(f'{name}: {value:g} needs the raw value {raw}, which does not fit 16 bits')
        return raw & 0xFFFF


class ModbusIoDevice(IoDevice):
    driver = NAME

    def __init__(
        self,
        device_id: str,
        channels: Optional[List[Dict[str, Any]]] = None,
        unit: int = 1,
        timeout: float = 1.0,
        client=None,
    ):
        super().__init__(device_id)
        if not channels:
            raise IoError('List the Modbus channels (option "channels"): each names its table and address')
        self.unit = int(unit)
        self._registers: Dict[str, _Register] = {}
        for entry, channel in zip(channels, channels_from_options(channels), strict=True):
            channel.device_timing = NO
            self._registers[channel.name] = _Register(entry, channel)
            self._add(channel)
        if client is None:
            host, port = parse_address(device_id)
            client = _client_class()(host, port=port, timeout=float(timeout))
            if not client.connect():
                raise IoError(f'No Modbus TCP connection to {host}:{port}')
        self._client = client
        self._written: Dict[str, Any] = {}

    def describe(self) -> DeviceDescription:
        return DeviceDescription(NAME, self.device_id, f'Modbus TCP unit {self.unit}')

    def _call(self, name: str, function: str, *args, **kwargs):
        response = getattr(self._client, function)(*args, device_id=self.unit, **kwargs)
        if response is None or response.isError():
            raise IoError(f'{name}: {function} failed: {response}')
        return response

    def _read(self, names: Sequence[str]) -> Dict[str, Sample]:
        samples = {}
        for name in names:
            channel, register = self.channel(name), self._registers[name]
            if register.table in ('coil', 'discrete'):
                function = 'read_coils' if register.table == 'coil' else 'read_discrete_inputs'
                value: Any = bool(self._call(name, function, register.address, count=1).bits[0])
            else:
                function = 'read_holding_registers' if register.table == 'holding' else 'read_input_registers'
                value = register.to_value(self._call(name, function, register.address, count=1).registers[0])
            samples[name] = Sample(value, time.time(), HOST)
            if channel.output:
                self._written[name] = value
        return samples

    def _write(self, channel: ChannelInfo, value: Any) -> None:
        register = self._registers[channel.name]
        if register.table == 'coil':
            self._call(channel.name, 'write_coil', register.address, bool(value))
        else:
            self._call(channel.name, 'write_register', register.address, register.to_raw(float(value), channel.name))
        self._written[channel.name] = value

    def close(self) -> None:
        client, self._client = getattr(self, '_client', None), None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - closing must not raise
                pass


DRIVER = IoDriver(
    NAME,
    'Modbus TCP I/O modules (coils and registers from the module manual)',
    available,
    lambda: [],  # No discovery: enter host or host:port
    lambda device_id, **options: ModbusIoDevice(device_id, **options),
    missing='the "modbus" extra (pymodbus)',
)
