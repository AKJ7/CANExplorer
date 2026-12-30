import ctypes as C
import threading
from collections import deque

import can
import pytest

from can_explorer.core.analysis.bushealth import decode_error_frame
from can_explorer.core.interfaces import kvaser_mac as backend


class FakeDriver:
    def __init__(self):
        self.rx = deque()
        self.tx = []
        self.closed = []
        self.clock = 80000000
        self.start_result = 0
        self.send_result = 0
        self.send_results = deque()  # Results of the next writes, before send_result
        self.read_results = deque()  # Results of the next reads, before the queued frames
        self.exit_result = 0
        self.boards = {2: (0, 0)}  # channel -> (can_test return code, board status); others are not present
        self.opened = set()
        self.overflows = 0
        self.mode = None
        self.timing = None

    def can_init(self, channel, mode, param):
        self.mode = mode
        self.opened.add(channel)
        return channel

    def can_start(self, handle, timing):
        self.timing = backend.Bitrate.from_buffer_copy(timing._obj)
        return self.start_result

    def can_property(self, handle, param, value, size):
        value._obj.value = {backend.PROPERTY_CAN_CLOCK: self.clock, backend.PROPERTY_RX_OVERFLOWS: self.overflows}[
            param
        ]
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
        self.opened.discard(handle)
        return self.exit_result

    def can_test(self, channel, mode, param, status):
        # Like MacCAN, a channel that is open reports as occupied
        rc, status._obj.value = (0, 1) if channel in self.opened else self.boards.get(channel, (0, -1))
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
        bad.dlc = 16  # Not a four-bit DLC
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


class FakeClock:
    """Replaces the backend's time module: sleeping only moves the clock."""

    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    time = monotonic


@pytest.mark.parametrize('timeout, writes', [(0, 1), (0.0005, 2), (0.0025, 4)])
def test_send_never_sleeps_past_its_timeout(driver, monkeypatch, timeout, writes):
    clock = FakeClock()
    attempts = []
    with backend.KvaserMacBus(channel=2) as bus:
        monkeypatch.setattr(backend, 'time', clock)
        driver.can_write = lambda handle, pointer, millis: attempts.append(clock.now) or backend.TX_BUSY
        with pytest.raises(can.CanTimeoutError):
            bus.send(can.Message(arbitration_id=1), timeout=timeout)
    assert len(attempts) == writes
    assert attempts[-1] == pytest.approx(100.0 + timeout, abs=1e-9)
    assert sum(clock.sleeps) == pytest.approx(timeout, abs=1e-9)


def test_send_does_not_retry_when_the_sleep_wakes_after_the_deadline(driver, monkeypatch):
    class LateClock(FakeClock):
        def sleep(self, seconds):
            super().sleep(seconds + 0.0005)

    driver.send_results.extend([backend.TX_BUSY, 0])
    with backend.KvaserMacBus(channel=2) as bus:
        monkeypatch.setattr(backend, 'time', LateClock())
        with pytest.raises(can.CanTimeoutError):
            bus.send(can.Message(arbitration_id=1), timeout=0.0005)
    assert list(driver.send_results) == [0]  # One write only
    assert driver.tx == []


@pytest.mark.parametrize('dlc', [9, 12, 15])
def test_classic_dlc_codes_above_8_mean_8_bytes(driver, dlc):
    data = bytes(range(8))
    frame = backend.encode(can.Message(arbitration_id=0x123, is_extended_id=False, data=data))
    frame.dlc = dlc
    driver.rx.append(frame)
    with backend.KvaserMacBus(channel=2) as bus:
        message = bus.recv(1.0)
    assert (message.arbitration_id, message.dlc, bytes(message.data)) == (0x123, 8, data)


def test_error_frames_are_not_read_as_socketcan_error_classes():
    frame = backend.Frame(id=0x40, flags=backend.FLAG_ERROR, dlc=4)  # 0x40: bus off in SocketCAN
    message = backend.decode(frame, 1.0, 0)
    assert message.is_error_frame and message.arbitration_id == 0
    info = decode_error_frame(message)
    assert info.state is None and info.kinds == ('unspecified',)


def test_receive_queue_overflows_are_logged_once(driver, caplog, monkeypatch):
    monkeypatch.setattr(backend, 'HEALTH_CHECK_S', 0)
    with backend.KvaserMacBus(channel=2) as bus:
        assert bus.recv(0) is None and not caplog.records
        driver.overflows = 3
        driver.rx.append(backend.encode(can.Message(arbitration_id=1)))
        assert bus.recv(1.0).arbitration_id == 1  # Also noticed while frames keep arriving
        bus.recv(0)
        driver.overflows = 5
        bus.recv(0)
    assert [record.getMessage().split(', ')[1] for record in caplog.records] == ['3 frame(s) lost', '2 frame(s) lost']


@pytest.mark.parametrize('board', [-1, backend.BOARD_PRESENT])  # Unplugged; unplugged and plugged in again
def test_an_unplugged_adapter_ends_reception_after_the_queued_frames(driver, monkeypatch, board):
    monkeypatch.setattr(backend, 'HEALTH_CHECK_S', 0)
    with backend.KvaserMacBus(channel=2) as bus:
        assert bus.recv(0) is None
        driver.rx.append(backend.encode(can.Message(arbitration_id=1)))
        driver.opened.clear()
        driver.boards = {2: (0, board)}
        assert bus.recv(1.0).arbitration_id == 1
        with pytest.raises(can.CanOperationError, match='disconnected'):
            bus.recv()


@pytest.mark.parametrize('clock', [24000000, 80000000])
@pytest.mark.parametrize('bitrate', [5000, 33333, 40000, 83333, 95200, 200000, 400000])
def test_classic_bitrates_without_a_driver_preset(driver, clock, bitrate):
    driver.clock = clock
    with backend.KvaserMacBus(channel=2, bitrate=bitrate):
        nominal = driver.timing.btr.nominal
    quanta = 1 + nominal.tseg1 + nominal.tseg2
    assert clock / (nominal.brp * quanta) == pytest.approx(bitrate, rel=1 / 256)
    assert nominal.tseg1 <= 16 and nominal.tseg2 <= 8 and nominal.sjw <= min(4, nominal.tseg2)
    assert (1 + nominal.tseg1) / quanta == pytest.approx(0.8, abs=0.05)


def test_an_impossible_classic_bitrate_is_reported(driver):
    with pytest.raises(can.CanInitializationError, match='bit timing'):
        backend.KvaserMacBus(channel=2, bitrate=970000)
    assert driver.closed == [2]
