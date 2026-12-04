"""The TOSUN interfaces against a simulated libTSCAN: the calls they make, with which parameters, and the frames they
exchange. The structure layouts are those of TOSUN's binding (tscan.lib 1.5.9, TSStructure.py, packed)."""

import ctypes

import can
import numpy as np
import pytest

from can_explorer.core.interfaces import tosun
from can_explorer.core.interfaces.tosun import TLIBCAN, TLIBCANFD, TLIBLIN, TosunBus, TosunLinBus

LAYOUTS = [
    (TLIBCAN, None, 24),
    (TLIBCAN, 'FIdentifier', 4),
    (TLIBCAN, 'FTimeUs', 8),
    (TLIBCAN, 'FData', 16),
    (TLIBCANFD, None, 80),
    (TLIBCANFD, 'FFDProperties', 3),
    (TLIBCANFD, 'FData', 16),
    (TLIBLIN, None, 23),
    (TLIBLIN, 'FTimeUs', 7),
    (TLIBLIN, 'FData', 15),
]


@pytest.mark.parametrize('structure, field, expected', LAYOUTS)
def test_structures_match_the_vendor_binding(structure, field, expected):
    assert (ctypes.sizeof(structure) if field is None else getattr(structure, field).offset) == expected


def _target(reference):
    return getattr(reference, '_obj', reference)


class FakeTscan:
    """libTSCAN with one device (two CAN FD channels, one LIN channel). Sent frames are echoed into the FIFO as TX."""

    def __init__(self, serial=b'TS0001', connect_code=0, can_channels=2, is_fd=True, lin_channels=1):
        self.serial = serial
        self.connect_code = connect_code
        self.can_channels, self.is_fd, self.lin_channels = can_channels, is_fd, lin_channels
        self.calls = []
        self.fifo = {}
        self.lin_fifo = []
        self.connected = 0
        self.initialised = 0

    def initialize_lib_tscan(self, fifo, errors, hardware_time):
        self.initialised += 1
        self.calls.append(('init', fifo, errors, hardware_time))

    def tscan_get_error_description(self, code, text):
        _target(text).value = b'device busy'
        return 0

    def tscan_connect(self, serial, handle):
        self.calls.append(('connect', serial))
        if self.connect_code in tosun.CONNECTED_CODES:
            _target(handle).value = 0x55
            self.connected += 1
        return self.connect_code

    def tscan_disconnect_by_handle(self, handle):
        self.calls.append(('disconnect', handle))
        self.connected -= 1
        return 0

    def tscan_scan_devices(self, count):
        _target(count).value = 1
        return 0

    def tscan_get_device_info(self, index, manufacturer, product, serial):
        _target(manufacturer).value = b'TOSUN'
        _target(product).value = b'TC1016'
        _target(serial).value = self.serial
        return 0

    def tscan_get_can_channel_count(self, handle, count, is_fd):
        _target(count).value = self.can_channels
        _target(is_fd).value = self.is_fd
        return 0

    def tscan_get_lin_channel_count(self, handle, count):
        _target(count).value = self.lin_channels
        return 0

    def tscan_config_can_by_baudrate(self, handle, channel, kbit, termination):
        self.calls.append(('config_can', channel, kbit, termination))
        return 0

    def tscan_config_canfd_by_baudrate(self, handle, channel, kbit, data_kbit, controller, mode, termination):
        self.calls.append(('config_canfd', channel, kbit, data_kbit, controller, mode, termination))
        return 0

    def _echo(self, frame):
        echoed = TLIBCANFD.from_buffer_copy(bytes(frame) + bytes(ctypes.sizeof(TLIBCANFD) - ctypes.sizeof(frame)))
        if isinstance(frame, TLIBCAN):  # The classic layout: copy field by field
            echoed = TLIBCANFD(FIdxChn=frame.FIdxChn, FProperties=frame.FProperties, FDLC=frame.FDLC)
            echoed.FIdentifier = frame.FIdentifier
            ctypes.memmove(echoed.FData, frame.FData, 8)
        echoed.FTimeUs = 2_000_000
        self.fifo.setdefault(frame.FIdxChn, []).append(echoed)

    def tscan_transmit_can_async(self, handle, frame):
        frame = TLIBCAN.from_buffer_copy(_target(frame))
        self.calls.append(('tx_can', frame.FIdentifier, frame.FProperties, frame.FDLC, bytes(frame.FData)))
        self._echo(frame)
        return 0

    def tscan_transmit_canfd_async(self, handle, frame):
        frame = TLIBCANFD.from_buffer_copy(_target(frame))
        self.calls.append(('tx_canfd', frame.FIdentifier, frame.FProperties, frame.FDLC, frame.FFDProperties))
        self._echo(frame)
        return 0

    def tsfifo_receive_canfd_msgs(self, handle, buffer, count, channel, include_tx):
        wanted = _target(count).value
        pending = self.fifo.get(channel, [])
        if not include_tx:
            pending[:] = [frame for frame in pending if not frame.FProperties & tosun.PROP_TX]
        taken, pending[:] = pending[:wanted], pending[wanted:]
        for index, frame in enumerate(taken):
            buffer[index] = frame
        _target(count).value = len(taken)
        return 0

    def tslin_set_node_functiontype(self, handle, channel, function):
        self.calls.append(('lin_node', channel, function))
        return 0

    def tslin_config_baudrate(self, handle, channel, kbit, protocol):
        self.calls.append(('lin_baud', channel, kbit, protocol))
        return 0

    def tslin_transmit_lin_async(self, handle, frame):
        frame = TLIBLIN.from_buffer_copy(_target(frame))
        self.calls.append(
            ('tx_lin', frame.FIdentifier, frame.FProperties, frame.FDLC, bytes(frame.FData[: frame.FDLC]))
        )
        return 0

    def tsfifo_receive_lin_msgs(self, handle, buffer, count, channel, include_tx):
        taken, self.lin_fifo = self.lin_fifo[: _target(count).value], self.lin_fifo[_target(count).value :]
        for index, frame in enumerate(taken):
            buffer[index] = frame
        _target(count).value = len(taken)
        return 0


def received(identifier, data, channel=0, extended=False, fd=False, brs=False, time_us=1_000_000, error=False):
    frame = TLIBCANFD(FIdxChn=channel, FIdentifier=identifier)
    frame.FProperties = (tosun.PROP_EXTENDED if extended else 0) | (tosun.PROP_ERROR if error else 0)
    frame.FDLC = tosun.dlc_code(len(data))
    frame.FFDProperties = (tosun.FD_EDL if fd else 0) | (tosun.FD_BRS if brs else 0)
    frame.FTimeUs = time_us
    ctypes.memmove(frame.FData, data, len(data))
    return frame


@pytest.mark.parametrize(
    'channel, expected',
    [('', ('', 0)), ('1', ('', 1)), ('TS0001:1', ('TS0001', 1)), ('A1B2C3D4', ('A1B2C3D4', 0)), (None, ('', 0))],
)
def test_channels(channel, expected):
    assert tosun.parse_channel(channel) == expected


def test_bad_channel():
    with pytest.raises(can.CanInitializationError):
        tosun.parse_channel('TS0001:x')


def test_classic_can_configuration_send_and_receive():
    library = FakeTscan()
    bus = TosunBus('TS0001:1', bitrate=250000, library=library, termination=False)
    try:
        assert ('connect', b'TS0001') in library.calls
        assert ('init', True, True, True) in library.calls
        assert ('config_can', 1, 250.0, False) in library.calls
        bus.send(can.Message(arbitration_id=0x18FF0001, is_extended_id=True, data=b'\x01\x02\x03'))
        assert library.calls[-1] == (
            'tx_can',
            0x18FF0001,
            tosun.PROP_TX | tosun.PROP_EXTENDED,
            3,
            b'\x01\x02\x03' + bytes(5),
        )
        assert bus.recv(0.05) is None  # The echo is TX: not shown without receive_own_messages
        library.fifo[1] = [received(0x123, b'\xaa\xbb', channel=1)]
        message = bus.recv(0.5)
        assert (message.arbitration_id, bytes(message.data), message.is_rx) == (0x123, b'\xaa\xbb', True)
        assert not message.is_extended_id and not message.is_fd and message.channel == 1
    finally:
        bus.shutdown()
    assert library.connected == 0


def test_canfd_configuration_and_frames():
    library = FakeTscan()
    bus = TosunBus('0', fd=True, data_bitrate=5000000, receive_own_messages=True, library=library)
    try:
        assert ('config_canfd', 0, 500.0, 5000.0, tosun.CONTROLLER_ISO_CANFD, tosun.MODE_NORMAL, True) in library.calls
        bus.send(
            can.Message(
                arbitration_id=0x10, is_extended_id=False, is_fd=True, bitrate_switch=True, data=bytes(range(20))
            )
        )
        assert library.calls[-1] == (
            'tx_canfd',
            0x10,
            tosun.PROP_TX,
            11,
            tosun.FD_EDL | tosun.FD_BRS,
        )  # 20 bytes: DLC 11
        echo = bus.recv(0.5)
        assert echo.is_fd and echo.bitrate_switch and not echo.is_rx and len(echo.data) == 20
        library.fifo[0] = [received(0x7FF, bytes(64), fd=True, brs=True), received(0x1, b'', error=True)]
        batch = bus.recv_batch(0.5)
        assert len(batch) == 2
        first, second = batch.messages
        assert first.is_fd and first.bitrate_switch and len(first.data) == 64
        assert second.is_error_frame
    finally:
        bus.shutdown()


def test_non_iso_and_listen_only():
    library = FakeTscan()
    bus = TosunBus('0', fd=True, fd_non_iso=True, listen_only=True, library=library)
    try:
        assert (
            'config_canfd',
            0,
            500.0,
            2000.0,
            tosun.CONTROLLER_NON_ISO_CANFD,
            tosun.MODE_ACK_OFF,
            True,
        ) in library.calls
        with pytest.raises(can.CanOperationError, match='listen only'):
            bus.send(can.Message(arbitration_id=1, data=b'1'))
    finally:
        bus.shutdown()
    classic = FakeTscan()
    bus = TosunBus('0', listen_only=True, library=classic)
    bus.shutdown()
    assert ('config_canfd', 0, 500.0, 500.0, tosun.CONTROLLER_CAN, tosun.MODE_ACK_OFF, True) in classic.calls


def test_timestamps_follow_the_hardware_clock():
    library = FakeTscan()
    bus = TosunBus('0', library=library)
    try:
        library.fifo[0] = [received(1, b'1', time_us=1_000_000), received(2, b'2', time_us=1_250_000)]
        batch = bus.recv_batch(0.5)
        times = [message.timestamp for message in batch.messages]
        assert times[1] - times[0] == pytest.approx(0.25)
    finally:
        bus.shutdown()


def test_two_channels_share_one_connection():
    library = FakeTscan()
    first = TosunBus('TS0001:0', library=library)
    second = TosunBus('TS0001:1', library=library)
    assert [call for call in library.calls if call[0] == 'connect'] == [('connect', b'TS0001')]
    first.shutdown()
    assert library.connected == 1
    second.shutdown()
    assert library.connected == 0


def test_errors():
    with pytest.raises(can.CanInitializationError, match='device busy'):
        TosunBus('0', library=FakeTscan(connect_code=3))
    assert TosunBus('0', library=FakeTscan(connect_code=5)).shutdown() is None  # 5 also means connected
    library = FakeTscan()
    with pytest.raises(can.CanInitializationError, match='2 CAN channel'):
        TosunBus('5', library=library)
    assert library.connected == 0  # Released after the failed configuration
    with pytest.raises(can.CanInterfaceNotImplementedError):
        TosunBus('0', fd=True, library=FakeTscan(is_fd=False))
    bus = TosunBus('0', library=FakeTscan())
    try:
        with pytest.raises(can.CanOperationError):
            bus.send(can.Message(arbitration_id=1, is_fd=True, data=b'1'))
        with pytest.raises(can.CanOperationError, match='error frames'):
            bus.send(can.Message(is_error_frame=True))
    finally:
        bus.shutdown()


def test_missing_library(monkeypatch, tmp_path):
    monkeypatch.setenv(tosun.LIBRARY_VARIABLE, str(tmp_path / 'missing.so'))
    monkeypatch.setattr(tosun, '_package_folder', lambda: None)
    if not (tosun.sys.platform == 'win32' or tosun.sys.platform.startswith('linux')):
        pytest.skip('libTSCAN exists for Windows and Linux only')
    with pytest.raises(can.CanInitializationError, match=tosun.LIBRARY_VARIABLE):
        tosun.load_library()
    assert tosun.library_candidates('/x/lib.so')[:2] == ['/x/lib.so', str(tmp_path / 'missing.so')]


def test_discovery_lists_every_channel():
    library = FakeTscan()
    configs = tosun.detect_devices(library)
    assert [config['channel'] for config in configs] == ['TS0001:0', 'TS0001:1']
    assert configs[0]['interface'] == 'tosun' and configs[0]['fd'] is True and 'TC1016' in configs[0]['description']
    assert library.connected == 0
    lin = tosun.detect_devices(library, lin=True)
    assert [(config['interface'], config['channel']) for config in lin] == [('tosun_lin', 'TS0001:0')]


def test_dlc_codes():
    assert [tosun.dlc_code(length) for length in (0, 8, 9, 12, 13, 64)] == [0, 8, 9, 9, 10, 15]
    with pytest.raises(can.CanOperationError):
        tosun.dlc_code(65)


def test_lin_master_publishes_and_requests():
    library = FakeTscan()
    bus = TosunLinBus('TS0001:0', bitrate=19200, library=library)
    try:
        assert ('lin_node', 0, tosun.LIN_MASTER) in library.calls
        assert ('lin_baud', 0, 19.2, tosun.LIN_PROTOCOL_21) in library.calls
        assert library.calls.index(('lin_node', 0, tosun.LIN_MASTER)) < library.calls.index(
            ('lin_baud', 0, 19.2, tosun.LIN_PROTOCOL_21)
        )
        bus.send(can.Message(arbitration_id=0x10, is_extended_id=False, data=b'\x01\x02'))
        assert library.calls[-1] == ('tx_lin', 0x10, tosun.PROP_TX, 2, b'\x01\x02')
        bus.send(can.Message(arbitration_id=0x31, is_extended_id=False, is_remote_frame=True, dlc=3))
        assert library.calls[-1] == ('tx_lin', 0x31, 0, 3, b'\x00\x00\x00')  # Header only, as TOSUN's demo
        answer = TLIBLIN(FIdxChn=0, FIdentifier=0x31, FDLC=3, FTimeUs=10)
        ctypes.memmove(answer.FData, b'\x12\x34\x56', 3)
        broken = TLIBLIN(FIdxChn=0, FIdentifier=0x20, FDLC=0, FErrStatus=4, FTimeUs=20)
        library.lin_fifo = [answer, broken]
        message = bus.recv(0.5)
        assert (message.arbitration_id, bytes(message.data)) == (0x31, b'\x12\x34\x56')
        error = bus.recv(0.5)
        assert error.is_error_frame and error.arbitration_id == 0x20
    finally:
        bus.shutdown()
    assert library.connected == 0


def test_lin_slave_only_listens():
    library = FakeTscan()
    bus = TosunLinBus('0@slave', library=library, checksum='classic')
    try:
        assert ('lin_node', 0, tosun.LIN_MONITOR) in library.calls
        assert ('lin_baud', 0, 19.2, tosun.LIN_PROTOCOL_13) in library.calls
        with pytest.raises(can.CanOperationError, match='slave'):
            bus.send(can.Message(arbitration_id=0x10, is_extended_id=False, data=b'\x01'))
    finally:
        bus.shutdown()
    with pytest.raises(can.CanInitializationError, match='LIN channel'):
        TosunLinBus('3', library=FakeTscan())


def test_declare_accepts_the_demo_spelling():
    class Library:
        pass

    library = Library()
    for name in ('initialize_lib_tscan', 'tscan_connect'):
        setattr(library, name, ctypes.CFUNCTYPE(None)(lambda: None))
    library.tslin_set_node_funtiontype = ctypes.CFUNCTYPE(ctypes.c_int32)(lambda: 0)
    tosun.declare(library)
    assert library.tslin_set_node_functiontype is library.tslin_set_node_funtiontype


def test_batches_match_messages():
    library = FakeTscan()
    bus = TosunBus('0', fd=True, library=library)
    try:
        frames = [received(i, bytes([i]) * (i % 9), extended=bool(i % 2), time_us=1000 * i) for i in range(1, 30)]
        library.fifo[0] = list(frames)
        batch = bus.recv_batch(0.5)
        assert [m.arbitration_id for m in batch.messages] == list(range(1, 30))
        assert [bytes(m.data) for m in batch.messages] == [bytes([i]) * (i % 9) for i in range(1, 30)]
        assert np.all(np.diff([m.timestamp for m in batch.messages]) > 0)
    finally:
        bus.shutdown()
