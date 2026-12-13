"""Bluetooth Low Energy transport for the ELM327 adapter backend: BLE OBD dongles (Veepeak BLE, vLinker, many
unbranded ELM327 clones …) speak the ELM327 command set over a GATT service instead of a serial port. Channel
``ble://<address or name>``: an address (``AA:BB:CC:DD:EE:FF``; on macOS the device UUID CoreBluetooth gives), or
the name the dongle advertises. EXPERIMENTAL: tested against a simulated GATT device, not yet against dongles.

The dongle has one service with a characteristic that notifies what the adapter prints and one that takes the
commands. Known layouts (service, notify, write), from the open-source ha-elm327-ble (MIT), whose authors tested
them on dongles:

- 0000FFF0: notify 0000FFF1, write 0000FFF2 (the most common one, e.g. Veepeak);
- 0000FFE0: 0000FFE1 for both (HM-10 style modules);
- 000018F0: notify 000018F1, write 000018F2.

A device with none of these is searched for any service with a notifying and a writable characteristic, as other
open-source clients do. An unknown dongle can be given its characteristics in the channel:
``ble://OBDII?notify=FFF1&write=FFF2`` (16-bit short or full 128-bit UUIDs).

Writes are split into chunks the link takes (the characteristic's maximum write size, 20 bytes without it).
bleak (a dependency of CANExplorer, bundled in the installers) is asynchronous; it runs on an event loop in one I/O thread of its
own, and this class offers the blocking, serial-like read/write the ELM327 backend uses.
"""

import asyncio
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs

BASE_UUID = '-0000-1000-8000-00805f9b34fb'
KNOWN_LAYOUTS = (  # (service, notify, write)
    ('0000fff0' + BASE_UUID, '0000fff1' + BASE_UUID, '0000fff2' + BASE_UUID),
    ('0000ffe0' + BASE_UUID, '0000ffe1' + BASE_UUID, '0000ffe1' + BASE_UUID),
    ('000018f0' + BASE_UUID, '000018f1' + BASE_UUID, '000018f2' + BASE_UUID),
)
KNOWN_SERVICES = tuple(layout[0] for layout in KNOWN_LAYOUTS)
NAME_HINTS = ('obd', 'elm', 'vlink', 'veepeak', 'obdlink', 'v-link')  # Advertised names of OBD dongles
DEFAULT_CHUNK = 20  # ATT_MTU 23 minus the 3-byte header
CONNECT_TIMEOUT = 20.0
SCAN_TIMEOUT = 5.0
_MAC = re.compile(r'^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$')
_UUID = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')


def is_ble_channel(channel: str) -> bool:
    return channel.strip().lower().startswith('ble://')


def is_classic_bearer_error(error: BaseException) -> bool:
    """Whether a connection failed because BlueZ connected over classic Bluetooth (BR/EDR) instead of LE: a dual-mode
    dongle (classic SPP for Android, a GATT service for iPhones) under one address, which BlueZ connects over BR/EDR
    and then finds no profile it handles (``org.bluez.Error.BREDR.ProfileUnavailable``, ``br-connection-…``)."""
    text = str(error)
    return 'org.bluez.Error.BREDR' in text or 'br-connection' in text.lower()


def full_uuid(text: str) -> str:
    """A 16-bit short UUID ('FFF1') or a full one, as a full lower-case UUID."""
    text = text.strip().lower()
    if re.fullmatch(r'[0-9a-f]{4}', text):
        return f'0000{text}' + BASE_UUID
    if re.fullmatch(r'[0-9a-f]{8}', text):
        return text + BASE_UUID
    if _UUID.match(text):
        return text
    raise ValueError(f'Not a Bluetooth UUID: {text!r}')


@dataclass(frozen=True)
class BleTarget:
    address: Optional[str]  # MAC, or a CoreBluetooth device UUID
    name: Optional[str]
    notify: Optional[str] = None
    write: Optional[str] = None

    def describe(self) -> str:
        return self.address or f'"{self.name}"'


def parse_channel(channel: str) -> BleTarget:
    """``ble://<address or name>[?notify=<uuid>&write=<uuid>]``."""
    text = channel.strip()
    if not text.lower().startswith('ble://'):
        raise ValueError(f'Not a BLE channel: {channel!r} (use ble://<address or name>)')
    text = text[len('ble://') :]
    target, _, query = text.partition('?')
    target = target.strip().rstrip('/')
    if not target:
        raise ValueError('Give the dongle: ble://AA:BB:CC:DD:EE:FF or ble://<its name>')
    options = {key.lower(): values[-1] for key, values in parse_qs(query).items()}
    unknown = set(options) - {'notify', 'write'}
    if unknown:
        raise ValueError(f'Unknown option(s) {", ".join(sorted(unknown))}: only notify= and write=')
    if ('notify' in options) != ('write' in options):
        raise ValueError('Give both notify= and write=')
    notify = full_uuid(options['notify']) if 'notify' in options else None
    write = full_uuid(options['write']) if 'write' in options else None
    if _MAC.match(target):
        return BleTarget(target.upper(), None, notify, write)
    if _UUID.match(target):
        return BleTarget(target.upper(), None, notify, write)
    return BleTarget(None, target, notify, write)


def _properties(characteristic) -> List[str]:
    return [str(item).lower() for item in getattr(characteristic, 'properties', [])]


def _notifies(characteristic) -> bool:
    return any(item in ('notify', 'indicate') for item in _properties(characteristic))


def _writable(characteristic) -> bool:
    return any(item in ('write', 'write-without-response') for item in _properties(characteristic))


def find_characteristics(services, target: BleTarget) -> Tuple[Any, Any]:
    """The (notify, write) characteristics of a connected device's services: the ones the channel names, else a
    known layout, else the first service with a notifying and a writable characteristic. Raises LookupError."""
    if target.notify:
        notify = write = None
        for service in services:
            for characteristic in service.characteristics:
                if str(characteristic.uuid).lower() == target.notify and notify is None:
                    notify = characteristic
                if str(characteristic.uuid).lower() == target.write and write is None:
                    write = characteristic
        if notify is None or write is None:
            raise LookupError(f'The dongle has no characteristic {target.notify if notify is None else target.write}')
        return notify, write
    by_uuid = {str(service.uuid).lower(): service for service in services}
    for service_uuid, notify_uuid, write_uuid in KNOWN_LAYOUTS:
        service = by_uuid.get(service_uuid)
        if service is None:
            continue
        uuids = {str(characteristic.uuid).lower(): characteristic for characteristic in service.characteristics}
        if notify_uuid in uuids and write_uuid in uuids:
            return uuids[notify_uuid], uuids[write_uuid]
    for service in services:
        notify = next((c for c in service.characteristics if _notifies(c)), None)
        write = next((c for c in service.characteristics if _writable(c)), None)
        if notify is not None and write is not None:
            return notify, write
    raise LookupError('The device has no service with a notifying and a writable characteristic: not a BLE OBD dongle?')


def chunk_size(characteristic) -> int:
    size = getattr(characteristic, 'max_write_without_response_size', None)
    return size if isinstance(size, int) and size > 0 else DEFAULT_CHUNK


def looks_like_obd_dongle(name: Optional[str], service_uuids) -> bool:
    """For detection: a device advertising a known service, or named like an OBD dongle."""
    if any(str(uuid).lower() in KNOWN_SERVICES for uuid in service_uuids or ()):
        return True
    return bool(name) and any(hint in name.lower() for hint in NAME_HINTS)


class _Bleak:
    """The parts of bleak used here, replaceable in tests."""

    @staticmethod
    async def find(target: BleTarget, timeout: float):
        from bleak import BleakScanner

        if target.address:
            return await BleakScanner.find_device_by_address(target.address, timeout=timeout)
        wanted = target.name.lower()
        return await BleakScanner.find_device_by_filter(
            lambda device, advertisement: (device.name or advertisement.local_name or '').lower() == wanted,
            timeout=timeout,
        )

    @staticmethod
    def client(device, disconnected: Callable[[Any], None]):
        from bleak import BleakClient

        return BleakClient(device, disconnected_callback=disconnected)

    @staticmethod
    async def scan(timeout: float) -> List[Tuple[str, Optional[str], List[str]]]:
        """(address, name, advertised service UUIDs) of the devices in range."""
        from bleak import BleakScanner

        found = await BleakScanner.discover(timeout=timeout, return_adv=True)
        return [
            (device.address, device.name or advertisement.local_name, list(advertisement.service_uuids or []))
            for device, advertisement in found.values()
        ]


default_backend: Any = None  # None: bleak; tests put a simulated dongle here


def load_bleak() -> None:
    try:
        import bleak  # noqa: F401
    except ImportError as e:
        raise OSError(f'Bluetooth LE is not available: bleak cannot be loaded ({e}); reinstall CANExplorer') from e


class BleSerial:
    """A pyserial-like wrapper over a BLE OBD dongle, with just what the ELM327 backend uses: read, write,
    in_waiting, reset_input_buffer, close and a (meaningless) baudrate."""

    is_bluetooth = True

    def __init__(
        self,
        channel: str,
        timeout: float = 0.02,
        connect_timeout: float = CONNECT_TIMEOUT,
        backend: Any = None,
    ):
        self.target = parse_channel(channel)
        self.baudrate = 0
        self.timeout = timeout
        self._backend = backend or default_backend
        if self._backend is None:
            load_bleak()
            self._backend = _Bleak
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self._data = threading.Condition(self._lock)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name=f'BLE {self.target.describe()}', daemon=True
        )
        self._thread.start()
        self._client = None
        self._write = None
        self._chunk = DEFAULT_CHUNK
        self._with_response = False
        self.disconnected = False
        self.device_name: Optional[str] = None
        try:
            self._run(self._connect(connect_timeout), connect_timeout + 5)
        except BaseException:
            self.close()
            raise

    def _run(self, coroutine, timeout: float):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(timeout)

    async def _connect(self, timeout: float) -> None:
        device = await self._backend.find(self.target, timeout)
        if device is None:
            raise OSError(f'No Bluetooth LE device {self.target.describe()} in range')
        self.device_name = getattr(device, 'name', None)
        self._client = self._backend.client(device, self._on_disconnect)
        await asyncio.wait_for(self._client.connect(), timeout)
        try:
            notify, write = find_characteristics(self._client.services, self.target)
        except LookupError as e:
            raise OSError(str(e)) from None
        self._write = write
        self._chunk = chunk_size(write)
        # Use write with response only when the characteristic cannot take writes without one
        self._with_response = 'write-without-response' not in _properties(write)
        await self._client.start_notify(notify, self._on_notify)

    def _on_notify(self, _characteristic, data: bytearray) -> None:
        with self._data:
            self._buffer.extend(data)
            self._data.notify_all()

    def _on_disconnect(self, _client) -> None:
        self.disconnected = True
        with self._data:
            self._data.notify_all()

    async def _send(self, data: bytes) -> None:
        for start in range(0, len(data), self._chunk):
            await self._client.write_gatt_char(
                self._write, data[start : start + self._chunk], response=self._with_response
            )

    # The serial-like interface

    @property
    def in_waiting(self) -> int:
        with self._lock:
            return len(self._buffer)

    def read(self, size: int) -> bytes:
        if size <= 0:
            return b''
        deadline = time.monotonic() + self.timeout
        with self._data:
            while not self._buffer and not self.disconnected:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._data.wait(remaining)
            if not self._buffer and self.disconnected:
                raise OSError(f'{self.target.describe()} disconnected')
            data = bytes(self._buffer[:size])
            del self._buffer[:size]
            return data

    def write(self, data: bytes) -> int:
        if self.disconnected:
            raise OSError(f'{self.target.describe()} disconnected')
        self._run(self._send(bytes(data)), 10)
        return len(data)

    def reset_input_buffer(self) -> None:
        with self._lock:
            self._buffer.clear()

    def close(self) -> None:
        if self._loop.is_closed():
            return
        if self._client is not None:
            try:
                self._run(self._client.disconnect(), 5)
            except Exception:  # noqa: BLE001 - already gone
                pass
            self._client = None
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        self._loop.close()


def scan_dongles(timeout: float = SCAN_TIMEOUT, backend: Any = None) -> List[Dict[str, Any]]:
    """BLE OBD dongles in range, as python-can configurations (ble://<address>). Empty without bleak or Bluetooth."""
    if backend is None:
        try:
            load_bleak()
        except OSError:
            return []
        backend = _Bleak
    try:
        found = asyncio.run(backend.scan(timeout))
    except Exception:  # noqa: BLE001 - no adapter, Bluetooth off, no permission
        return []
    return [
        {'interface': 'elm327', 'channel': f'ble://{address}', 'name': name or ''}
        for address, name, services in found
        if looks_like_obd_dongle(name, services)
    ]
