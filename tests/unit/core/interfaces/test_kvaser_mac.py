import ctypes as C
import threading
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
        self.send_results = deque()  # Results of the next writes, before send_result
        self.read_results = deque()  # Results of the next reads, before the queued frames
        self.exit_result = 0
        self.boards = {2: (0, 0)}  # channel -> (can_test return code, board status); others are not present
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
        if self.read_results:
            return self.read_results.popleft()
        if not self.rx:
            return -30
        C.memmove(pointer, C.byref(self.rx.popleft()), C.sizeof(backend.Frame))
        return 0

    def can_write(self, handle, pointer, millis):
        result = self.send_results.popleft() if self.send_results else self.send_result
        if result == 0:
            self.tx.append(backend.Frame.from_buffer_copy(pointer._obj))
        return result

    def can_exit(self, handle):
        self.closed.append(handle)
        return self.exit_result

    def can_test(self, channel, mode, param, status):
        rc, status._obj.value = self.boards.get(channel, (0, -1))
        return rc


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
        driver.send_result = backend.TX_BUSY
        with pytest.raises(can.CanTimeoutError):
            bus.send(accepted, timeout=0.01)
        with pytest.raises(can.CanTimeoutError):
            bus.send(accepted, timeout=0)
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


def test_writes_never_wait_in_the_driver_and_a_full_queue_is_retried(driver):
    # can_write's timeout waits for the bus acknowledge, not for queue space: the backend always writes without
    # waiting and retries while the transmit queue is full, until the caller's timeout (None: until it is queued)
    waits = []
    write = driver.can_write
    driver.can_write = lambda handle, pointer, millis: waits.append(millis) or write(handle, pointer, millis)
    with backend.KvaserMacBus(channel=2) as bus:
        driver.send_results.extend([backend.TX_BUSY] * 3)
        bus.send(can.Message(arbitration_id=1, data=[1]))
        assert len(driver.tx) == 1 and waits == [0, 0, 0, 0]
        driver.send_results.extend([backend.TX_BUSY] * 2)
        bus.send(can.Message(arbitration_id=2, data=[2]), timeout=1.0)
        assert driver.tx[-1].id == 2
        driver.send_result = -93
        with pytest.raises(can.CanOperationError, match='-93') as error:
            bus.send(can.Message(arbitration_id=3), timeout=1.0)
        assert not isinstance(error.value, can.CanTimeoutError)


def test_shutdown_ends_a_send_waiting_for_queue_space(driver):
    bus = backend.KvaserMacBus(channel=2)
    driver.send_result = backend.TX_BUSY
    errors = []

    def send():
        try:
            bus.send(can.Message(arbitration_id=1))
        except can.CanError as exc:
            errors.append(exc)

    sender = threading.Thread(target=send)
    sender.start()
    bus.shutdown()
    sender.join(5)
    assert not sender.is_alive()
    assert 'closed' in str(errors[0])
    assert driver.closed == [2]


def test_receive_survives_lost_frames_and_undecodable_frames(driver, caplog):
    with backend.KvaserMacBus(channel=2) as bus:
        bad = backend.encode(can.Message(arbitration_id=1, data=[1]))
        bad.dlc = 12  # Above 8 without the FD flag
        good = backend.encode(can.Message(arbitration_id=2, data=[2]))
        driver.read_results.extend([backend.QUEUE_OVERRUN, backend.MESSAGE_LOST])
        driver.rx.extend([bad, good])
        assert bus.recv(1.0).arbitration_id == 2
        assert 'queue overrun' in caplog.text and 'dropped a frame' in caplog.text
        driver.read_results.append(-92)
        with pytest.raises(can.CanOperationError, match='invalid handle'):
            bus.recv(1.0)


def test_detection_lists_occupied_channels_and_skips_failed_probes(driver):
    driver.boards = {0: (0, backend.BOARD_OCCUPIED), 1: (-93, -2), 2: (0, backend.BOARD_PRESENT), 3: (-90, -1)}
    assert backend.KvaserMacBus._detect_available_configs() == [
        {'interface': 'kvaser_mac', 'channel': 0, 'description': 'in use'},
        {'interface': 'kvaser_mac', 'channel': 2},
    ]
    driver.boards = {0: (-99, -2)}  # The driver itself fails: reported, not taken for "no channels"
    with pytest.raises(can.CanOperationError, match='driver failure'):
        backend.KvaserMacBus._detect_available_configs()


def test_a_failing_close_is_logged_not_raised(driver, caplog):
    bus = backend.KvaserMacBus(channel=2)
    driver.exit_result = -99
    bus.shutdown()
    assert driver.closed == [2] and 'close channel 2' in caplog.text
    with pytest.raises(can.CanOperationError, match='closed'):
        bus.send(can.Message(arbitration_id=1))
    assert bus.recv(0) is None
    with pytest.raises(can.CanOperationError, match='closed'):
        bus.recv()


def test_the_bundled_library_comes_before_an_installed_one(monkeypatch, tmp_path):
    bundled = tmp_path / 'maccan' / 'libUVCANKVL.dylib'
    bundled.parent.mkdir()
    bundled.write_bytes(b'')
    opened = []
    monkeypatch.setattr(backend.sys, 'platform', 'darwin')
    monkeypatch.setattr(backend, '_DRIVER', None)
    monkeypatch.delenv('CANEXPLORER_KVASER_MAC_LIBRARY', raising=False)
    monkeypatch.setattr(backend, 'BUNDLED_LIBRARY', bundled)
    monkeypatch.setattr(backend, 'open_library', lambda path: opened.append(path) or object())
    backend.load_driver()
    assert opened == [bundled]
    monkeypatch.setattr(backend, '_DRIVER', None)
    explicit = tmp_path / 'own.dylib'
    explicit.write_bytes(b'')
    monkeypatch.setenv('CANEXPLORER_KVASER_MAC_LIBRARY', str(explicit))
    backend.load_driver()
    assert opened[-1] == explicit.resolve()
