import ctypes as C
from collections import deque

import can
import pytest

from can_explorer.core.interfaces import kvaser_mac as backend


class FakeDriver:
    def __init__(self):
        self.rx = deque()
        self.tx = []
        self.closed = []
        self.start_result = 0
        self.send_result = 0
        self.mode = None
        self.timing = None

    def can_init(self, channel, mode, param):
        self.mode = mode
        return channel

    def can_start(self, handle, timing):
        self.timing = backend.Bitrate.from_buffer_copy(timing._obj)
        return self.start_result

    def can_property(self, handle, param, value, size):
        value._obj.value = 80000000
        return 0

    def can_read(self, handle, pointer, millis):
        if not self.rx:
            return -30
        C.memmove(pointer, C.byref(self.rx.popleft()), C.sizeof(backend.Frame))
        return 0

    def can_write(self, handle, pointer, millis):
        self.tx.append(backend.Frame.from_buffer_copy(pointer._obj))
        return self.send_result

    def can_exit(self, handle):
        self.closed.append(handle)
        return 0

    def can_test(self, channel, mode, param, status):
        status._obj.value = 0 if channel == 2 else -1
        return 0


@pytest.fixture
def driver(monkeypatch):
    obj = FakeDriver()
    monkeypatch.setattr(backend, 'load_driver', lambda: obj)
    return obj


def test_discovery_and_normal_bus_factory(driver):
    assert can.detect_available_configs('kvaser_mac') == [{'interface': 'kvaser_mac', 'channel': 2}]
    with can.Bus(interface='kvaser_mac', channel='2', bitrate=500000) as bus:
        assert bus.protocol == can.CanProtocol.CAN_20
        assert driver.timing.index == -2
    assert driver.closed == [2]


@pytest.mark.parametrize(
    'message',
    [
        can.Message(arbitration_id=0x123, is_extended_id=False, data=[1, 2, 3]),
        can.Message(arbitration_id=0x18DAF110, data=bytes(range(8))),
        can.Message(arbitration_id=0x123, is_extended_id=False, is_remote_frame=True, dlc=8),
        can.Message(arbitration_id=0x123, is_fd=True, bitrate_switch=True, data=bytes(range(64))),
    ],
)
def test_frame_round_trip(message):
    decoded = backend.decode(backend.encode(message), 12.0, 0)
    assert message.equals(decoded, timestamp_delta=None, check_channel=False)


def test_send_receive_filter_echo(driver):
    with backend.KvaserMacBus(
        channel=2, receive_own_messages=True, can_filters=[{'can_id': 0x123, 'can_mask': 0x7FF}]
    ) as bus:
        rejected = can.Message(arbitration_id=0x124, is_extended_id=False, data=[1])
        accepted = can.Message(arbitration_id=0x123, is_extended_id=False, data=[2])
        driver.rx.extend([backend.encode(rejected), backend.encode(accepted)])
        assert bus.recv(0.1).data == bytearray([2])
        assert bus.recv(0) is None
        bus.send(accepted)
        assert driver.tx[-1].id == 0x123
        assert bus.recv(0.1).is_rx is False
        driver.send_result = -50
        with pytest.raises(can.CanTimeoutError):
            bus.send(accepted, timeout=0.01)
        assert bus.recv(0) is None


def test_fd_timing_and_classic_frames(driver):
    with backend.KvaserMacBus(channel=2, bitrate=500000, fd=True, data_bitrate=2000000) as bus:
        assert bus.protocol == can.CanProtocol.CAN_FD
        assert driver.mode == 0xC2
        t = driver.timing.btr
        assert t.frequency // (t.nominal.brp * (1 + t.nominal.tseg1 + t.nominal.tseg2)) == 500000
        assert t.frequency // (t.data.brp * (1 + t.data.tseg1 + t.data.tseg2)) == 2000000
        bus.send(can.Message(arbitration_id=1, data=[1]))
        for length in (12, 16, 20, 24, 32, 48, 64):
            msg = can.Message(arbitration_id=1, is_fd=True, bitrate_switch=True, data=bytes(length))
            bus.send(msg)
            assert driver.tx[-1].dlc == backend.LENGTHS.index(length)


def test_failures_and_shutdown(driver):
    driver.start_result = -91
    with pytest.raises(can.CanInitializationError):
        backend.KvaserMacBus(channel=2)
    assert driver.closed == [2]
    driver.start_result = 0
    bus = backend.KvaserMacBus(channel=2, listen_only=True)
    assert driver.mode == 3
    with pytest.raises(can.CanOperationError):
        bus.send(can.Message(arbitration_id=1))
    bus.shutdown()
    bus.shutdown()
    assert driver.closed == [2, 2]


def test_validation(driver):
    with backend.KvaserMacBus() as bus:
        with pytest.raises(can.CanOperationError):
            bus.send(can.Message(arbitration_id=1, is_fd=True, data=[1]))
        with pytest.raises(can.CanOperationError):
            bus.send(can.Message(arbitration_id=1, is_extended_id=False, dlc=8, data=[1]))
        assert not driver.tx


def test_missing_driver_reports_installation(monkeypatch, tmp_path):
    monkeypatch.setattr(backend.sys, 'platform', 'darwin')
    monkeypatch.setattr(backend, '_DRIVER', None)
    monkeypatch.setenv('CANEXPLORER_KVASER_MAC_LIBRARY', str(tmp_path / 'missing.dylib'))
    with pytest.raises(can.CanInterfaceNotImplementedError, match='Install libUVCANKVL.dylib'):
        backend.KvaserMacBus._detect_available_configs()


def test_non_mac_reports_unsupported(monkeypatch):
    monkeypatch.setattr(backend.sys, 'platform', 'linux')
    with pytest.raises(can.CanInterfaceNotImplementedError, match='requires macOS'):
        backend.KvaserMacBus._detect_available_configs()
