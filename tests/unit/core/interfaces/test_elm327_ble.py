"""The Bluetooth LE transport of the ELM327 backend against a simulated GATT dongle: channel parsing, the choice of
characteristics (known layouts from ha-elm327-ble, the generic fallback, UUIDs in the channel), chunked writes, line
reassembly from notifications, detection, and a whole ELM327 conversation through Elm327Bus."""

import socket
import threading

import can
import pytest

from can_explorer.core.interfaces import elm327_ble
from can_explorer.core.interfaces.elm327 import Elm327Bus
from can_explorer.core.interfaces.elm327_ble import (
    BleSerial,
    BleTarget,
    find_characteristics,
    full_uuid,
    looks_like_obd_dongle,
    parse_channel,
    scan_dongles,
)
from tests.unit.core.interfaces.test_elm327 import ElmAdapter, wait_until


class Characteristic:
    def __init__(self, uuid, properties, max_write=None):
        self.uuid, self.properties = full_uuid(uuid), properties
        if max_write is not None:
            self.max_write_without_response_size = max_write


class Service:
    def __init__(self, uuid, characteristics):
        self.uuid, self.characteristics = full_uuid(uuid), characteristics


def veepeak_services(max_write=None):
    """FFF0 with notify FFF1 and write FFF2, and a vendor service that also has an FFF1."""
    return [
        Service('180A', [Characteristic('2A29', ['read'])]),
        Service('E7810A71-73AE-499D-8C15-FAA9AEF0C3F2', [Characteristic('FFF1', ['notify'])]),
        Service(
            'FFF0',
            [Characteristic('FFF1', ['notify']), Characteristic('FFF2', ['write-without-response'], max_write)],
        ),
    ]


class Dongle:
    """A BLE dongle in front of a simulated ELM327 adapter (a TCP socket): notifications carry what the adapter
    prints, in pieces as small as a BLE link sends them; writes go to the adapter."""

    def __init__(self, adapter, services, name='OBDII', notify_piece=7):
        self.adapter, self.services, self.name, self.notify_piece = adapter, services, name, notify_piece
        self.writes = []  # (characteristic uuid, data, with response)
        self.connected = False
        self._socket = None
        self._callback = None
        self._disconnected = None

    # Backend interface

    async def find(self, target: BleTarget, timeout):
        if target.address not in (None, 'AA:BB:CC:DD:EE:FF') or target.name not in (None, self.name):
            return None
        return type('Device', (), {'name': self.name, 'address': 'AA:BB:CC:DD:EE:FF'})()

    def client(self, device, disconnected):
        self._disconnected = disconnected
        return self

    async def scan(self, timeout):
        return [
            ('AA:BB:CC:DD:EE:FF', self.name, []),
            ('11:22:33:44:55:66', 'Headphones', ['0000110b' + elm327_ble.BASE_UUID]),
            ('22:33:44:55:66:77', None, ['0000fff0' + elm327_ble.BASE_UUID]),
        ]

    # Client interface

    async def connect(self):
        host, port = self.adapter.url.removeprefix('socket://').split(':')
        self._socket = socket.create_connection((host, int(port)))
        self.connected = True
        threading.Thread(target=self._pump, daemon=True).start()

    async def start_notify(self, characteristic, callback):
        self._callback = callback

    async def write_gatt_char(self, characteristic, data, response=None):
        self.writes.append((characteristic.uuid, bytes(data), response))
        self._socket.sendall(bytes(data))

    async def disconnect(self):
        self.connected = False
        if self._socket is not None:
            self._socket.close()

    def _pump(self):
        while self.connected:
            try:
                data = self._socket.recv(4096)
            except OSError:
                break
            if not data:
                break
            for start in range(0, len(data), self.notify_piece):
                while self._callback is None:
                    pass
                self._callback(None, bytearray(data[start : start + self.notify_piece]))
        if self.connected and self._disconnected is not None:
            self.connected = False
            self._disconnected(self)


@pytest.fixture
def adapter():
    adapter = ElmAdapter()
    yield adapter
    adapter.close()


def test_channels():
    assert parse_channel('ble://aa:bb:cc:dd:ee:ff') == BleTarget('AA:BB:CC:DD:EE:FF', None)
    assert parse_channel('ble://OBDII') == BleTarget(None, 'OBDII')
    mac_uuid = '12345678-1234-1234-1234-123456789ABC'
    assert parse_channel(f'ble://{mac_uuid.lower()}').address == mac_uuid  # macOS device identifier
    custom = parse_channel('ble://My Dongle?notify=FFE4&write=0000ffe9-0000-1000-8000-00805f9b34fb')
    assert custom == BleTarget(None, 'My Dongle', '0000ffe4' + elm327_ble.BASE_UUID, '0000ffe9' + elm327_ble.BASE_UUID)
    for bad, error in (
        ('OBDII', 'Not a BLE channel'),
        ('ble://', 'Give the dongle'),
        ('ble://x?notify=FFF1', 'both'),
        ('ble://x?speed=1', 'Unknown option'),
        ('ble://x?notify=nope&write=FFF2', 'Not a Bluetooth UUID'),
    ):
        with pytest.raises(ValueError, match=error):
            parse_channel(bad)


def test_characteristics_known_layout_first():
    notify, write = find_characteristics(veepeak_services(), BleTarget(None, 'x'))
    assert notify.uuid.startswith('0000fff1') and write.uuid.startswith('0000fff2')
    services = veepeak_services()
    notify, _ = find_characteristics(services, BleTarget(None, 'x'))
    assert notify is services[2].characteristics[0]  # The FFF1 of FFF0, not the vendor service's


def test_characteristics_single_hm10_and_fallback_and_explicit():
    hm10 = [Service('FFE0', [Characteristic('FFE1', ['notify', 'write-without-response'])])]
    notify, write = find_characteristics(hm10, BleTarget(None, 'x'))
    assert notify is write
    vendor = [
        Service('180F', [Characteristic('2A19', ['read', 'notify'])]),  # Battery: notifies, cannot be written
        Service('AE30', [Characteristic('AE02', ['notify']), Characteristic('AE01', ['write'])]),
    ]
    with pytest.raises(LookupError):  # The battery service has no writable characteristic; fallback goes on
        find_characteristics(vendor[:1], BleTarget(None, 'x'))
    notify, write = find_characteristics(vendor, BleTarget(None, 'x'))
    assert (notify.uuid, write.uuid) == (full_uuid('AE02'), full_uuid('AE01'))
    explicit = BleTarget(None, 'x', full_uuid('AE02'), full_uuid('AE01'))
    assert find_characteristics(vendor, explicit) == (notify, write)
    with pytest.raises(LookupError, match='no characteristic'):
        find_characteristics(vendor, BleTarget(None, 'x', full_uuid('FFF1'), full_uuid('FFF2')))


def test_detection_filters_obd_dongles():
    dongle = Dongle(None, [])
    assert scan_dongles(backend=dongle) == [
        {'interface': 'elm327', 'channel': 'ble://AA:BB:CC:DD:EE:FF', 'name': 'OBDII'},
        {'interface': 'elm327', 'channel': 'ble://22:33:44:55:66:77', 'name': ''},
    ]
    assert looks_like_obd_dongle('vLinker MC-IOS', []) and not looks_like_obd_dongle('Speaker', [])


def test_writes_are_chunked_and_reads_reassembled(adapter):
    dongle = Dongle(adapter, veepeak_services(max_write=8))
    link = BleSerial('ble://OBDII', timeout=0.5, backend=dongle)
    try:
        link.write(b'ATZ\r')
        link.write(b'0123456789ABCDEF\r')  # 17 bytes: 8 + 8 + 1
        assert [len(data) for _, data, _ in dongle.writes] == [4, 8, 8, 1]
        assert all(response is False for _, _, response in dongle.writes)  # Write without response
        wait_until(lambda: b'>' in bytes(link._buffer) and link._buffer.count(b'>') >= 2)
        received = b''
        while link.in_waiting:
            received += link.read(64)
        assert b'ELM327 v1.5' in received and b'NO DATA' in received
        link.reset_input_buffer()
        assert link.in_waiting == 0 and link.read(10) == b''
    finally:
        link.close()


def test_missing_dongle_and_service(adapter):
    with pytest.raises(OSError, match='No Bluetooth LE device "Other"'):
        BleSerial('ble://Other', backend=Dongle(adapter, veepeak_services()))
    with pytest.raises(OSError, match='not a BLE OBD dongle'):
        BleSerial('ble://OBDII', backend=Dongle(adapter, [Service('180A', [Characteristic('2A29', ['read'])])]))


def test_a_disconnect_is_reported(adapter):
    dongle = Dongle(adapter, veepeak_services())
    link = BleSerial('ble://AA:BB:CC:DD:EE:FF', timeout=0.2, backend=dongle)
    try:
        link.write(b'ATZ\r')
        wait_until(lambda: adapter.connection is not None and b'>' in bytes(link._buffer))
        adapter.connection.shutdown(socket.SHUT_RDWR)  # The dongle goes away
        wait_until(lambda: link.disconnected)
        link.reset_input_buffer()
        with pytest.raises(OSError, match='disconnected'):
            link.read(10)
        with pytest.raises(OSError, match='disconnected'):
            link.write(b'ATZ\r')
    finally:
        link.close()


def test_a_whole_conversation_through_the_bus(adapter, monkeypatch):
    dongle = Dongle(adapter, veepeak_services(), notify_piece=5)
    monkeypatch.setattr(elm327_ble, 'default_backend', dongle)
    adapter.responses['02010D'] = ['7E8 8 03 41 0D 2A 00 00 00 00']
    bus = can.Bus(interface='elm327', channel='ble://OBDII')
    try:
        assert isinstance(bus, Elm327Bus) and bus.channel_info == 'ELM327 v1.5 on ble://OBDII'
        assert 'ATPBE001' in adapter.commands
        wait_until(lambda: adapter.monitoring)
        adapter.receive('123 2 AA BB')
        received = bus.recv(2)
        assert received.arbitration_id == 0x123 and received.data == b'\xaa\xbb'
        bus.send(can.Message(arbitration_id=0x7DF, is_extended_id=False, data=[2, 1, 0x0D]))
        response = bus.recv(2)
        assert response.arbitration_id == 0x7E8 and response.data[:3] == b'\x03\x41\x0d'
    finally:
        bus.shutdown()
    assert not dongle.connected


def test_without_bleak(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_bleak(name, *args, **kwargs):
        if name == 'bleak' or name.startswith('bleak.'):
            raise ImportError('no bleak')
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', no_bleak)
    with pytest.raises(OSError, match='Bluetooth LE is not available: bleak cannot be loaded'):
        BleSerial('ble://OBDII')
    assert scan_dongles() == []


def test_elm327_detection_lists_ble_dongles(monkeypatch):
    monkeypatch.setattr(
        elm327_ble, 'scan_dongles', lambda: [{'interface': 'elm327', 'channel': 'ble://AA', 'name': 'OBDII'}]
    )
    configs = Elm327Bus._detect_available_configs()
    assert configs[0] == {'interface': 'elm327', 'channel': 'ble://AA'}


BREDR_ERROR = '[org.bluez.Error.BREDR.ProfileUnavailable] No more profile to connect to'


class DualModeDongle(Dongle):
    """A dongle with classic SPP and BLE under one address, which BlueZ connects over classic Bluetooth."""

    async def connect(self):
        raise Exception(BREDR_ERROR)  # bleak's BleakDBusError is no OSError


def test_classic_bearer_errors():
    assert elm327_ble.is_classic_bearer_error(Exception(BREDR_ERROR))
    assert elm327_ble.is_classic_bearer_error(Exception('br-connection-profile-unavailable'))
    assert not elm327_ble.is_classic_bearer_error(Exception('[org.bluez.Error.Failed] le-connection-abort-by-local'))


def test_a_dual_mode_dongle_falls_back_to_rfcomm(adapter, monkeypatch):
    import serial

    from can_explorer.core.interfaces import elm327_bluetooth

    opened = []

    def rfcomm(channel, timeout):
        opened.append(channel)
        return serial.serial_for_url(adapter.url, timeout=timeout)

    monkeypatch.setattr(elm327_ble, 'default_backend', DualModeDongle(adapter, veepeak_services()))
    monkeypatch.setattr(elm327_bluetooth, 'RfcommSerial', rfcomm)
    bus = can.Bus(interface='elm327', channel='ble://AA:BB:CC:DD:EE:FF')
    try:
        assert opened == ['bt://AA:BB:CC:DD:EE:FF']
        assert 'ATPBE001' in adapter.commands
    finally:
        bus.shutdown()


def test_a_dual_mode_dongle_without_rfcomm_says_to_pair(adapter, monkeypatch):
    from can_explorer.core.interfaces import elm327_bluetooth

    def rfcomm(channel, timeout):
        raise OSError('Host is down')

    monkeypatch.setattr(elm327_ble, 'default_backend', DualModeDongle(adapter, veepeak_services()))
    monkeypatch.setattr(elm327_bluetooth, 'RfcommSerial', rfcomm)
    with pytest.raises(can.CanInitializationError, match=r'Host is down.*pair it first.*bt://AA:BB:CC:DD:EE:FF'):
        can.Bus(interface='elm327', channel='ble://AA:BB:CC:DD:EE:FF')
    # By name there is no address for RFCOMM: the BLE error stays as it is
    with pytest.raises(can.CanInitializationError, match='ProfileUnavailable'):
        can.Bus(interface='elm327', channel='ble://OBDII')
