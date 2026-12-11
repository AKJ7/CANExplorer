"""The USB-CAN Analyzer backend: frames against byte strings built as kobolt/usb-can's canusb.c builds them (and as
python-can's seeedstudio backend does), resynchronisation after garbage, and a serial loopback (pyserial loop://)."""

import can
import pytest

from can_explorer.core.interfaces import usbcan_analyzer
from can_explorer.core.interfaces.usbcan_analyzer import (
    StreamParser,
    UsbCanAnalyzerBus,
    encode_frame,
    settings_frame,
)


def test_settings_frame_as_canusb_c_builds_it():
    # command_settings(speed=500k (0x03), mode normal, frame standard): AA 55 12 03 01, 8 zero filter/mask bytes,
    # mode 00, 01, four 00, checksum of bytes 2..18 (0x12 + 0x03 + 0x01 + 0x01 = 0x17)
    expected = bytes.fromhex('aa 55 12 03 01 00000000 00000000 00 01 00000000 17'.replace(' ', ''))
    assert settings_frame(500_000) == expected and len(expected) == 20
    silent = settings_frame(1_000_000, 'silent', 'extended')
    assert silent[3:5] == b'\x01\x02' and silent[13] == 0x02 and silent[19] == (0x12 + 0x01 + 0x02 + 0x02 + 0x01)
    with pytest.raises(ValueError, match='Bit rate 333333'):
        settings_frame(333_333)
    with pytest.raises(ValueError, match='Mode'):
        settings_frame(500_000, 'quiet')


def test_data_frames_as_canusb_c_builds_them():
    # send_data_frame(STD, 0x005, BE EE): AA, C0|DLC 2, id lsb msb, data, 55
    assert encode_frame(0x005, False, b'\xbe\xee') == bytes.fromhex('aac20500beee55')
    # Extended: info C0 | 20 | DLC, four identifier bytes little endian
    assert encode_frame(0x18DAF110, True, b'\x02\x10\x03') == bytes.fromhex('aae310f1da1802100355')
    assert encode_frame(0x7FF, False, b'') == bytes.fromhex('aac0ff0755')
    for args, error in (
        ((0x800, False, b''), '11 bits'),
        ((0x20000000, True, b''), '29 bits'),
        ((1, False, bytes(9)), '8'),
    ):
        with pytest.raises(ValueError, match=error):
            encode_frame(*args)


def test_parser_frames_and_commands():
    parser = StreamParser()
    status = bytes([0xAA, 0x55, 0x04]) + bytes(16)
    status += bytes([sum(status[2:19]) & 0xFF])
    stream = encode_frame(0x123, False, b'\x01\x02') + status + encode_frame(0x18DAF110, True, bytes(range(8)))
    assert parser.feed(stream) == [
        (0x123, False, False, 2, b'\x01\x02'),
        (0x18DAF110, True, False, 8, bytes(range(8))),
    ]
    assert parser.commands == [status] and parser.skipped == 0


def test_parser_across_reads_and_remote_frames():
    parser = StreamParser()
    stream = encode_frame(0x100, False, b'\xaa\x55\xaa')  # Data bytes equal to the markers
    frames = []
    for byte in stream:
        frames += parser.feed(bytes([byte]))
    assert frames == [(0x100, False, False, 3, b'\xaa\x55\xaa')]
    remote = bytes([0xAA, 0xD2, 0x00, 0x02, 0x00, 0x00, 0x55])  # Bit 4: remote, DLC 2, read as python-can does
    assert parser.feed(remote) == [(0x200, False, True, 2, b'\x00\x00')]


def test_parser_resynchronises_after_garbage():
    parser = StreamParser()
    good = encode_frame(0x321, False, b'\x11')
    bad_end = bytearray(encode_frame(0x111, False, b'\x22'))
    bad_end[-1] = 0x00  # No end marker
    bad_dlc = bytes([0xAA, 0xCF, 0, 0, 0x55])  # DLC 15
    bad_id = bytes([0xAA, 0xC0, 0x00, 0x08, 0x55])  # 0x800: not a standard identifier
    bad_checksum = bytes([0xAA, 0x55, 0x04]) + bytes(17)
    bad_checksum = bad_checksum[:19] + b'\x99'
    stream = b'\x00\x13\x37' + bytes(bad_end) + bad_dlc + bad_id + bad_checksum + good
    assert parser.feed(stream) == [(0x321, False, False, 1, b'\x11')]
    assert parser.skipped > 0 and parser.bad_checksums == 1
    assert parser.feed(b'\xaa') == [] and parser.feed(b'\xc1\x10') == []  # Incomplete: kept for the next read
    assert parser.feed(b'\x00\x99\x55') == [(0x010, False, False, 1, b'\x99')]


def test_loopback_round_trip():
    bus = can.Bus(interface='usbcan_analyzer', channel='loop://', bitrate=250_000, receive_own_messages=True)
    try:
        assert isinstance(bus, UsbCanAnalyzerBus) and bus.channel_info == 'USB-CAN Analyzer on loop:// at 250000 bit/s'
        message = can.Message(arbitration_id=0x18FEF100, is_extended_id=True, data=b'\x01\x02\x03')
        bus.send(message)
        received = [bus.recv(1), bus.recv(1)]
        echo = next(item for item in received if not item.is_rx)
        looped = next(item for item in received if item.is_rx)  # loop:// sends the bytes back like a module would
        assert echo.arbitration_id == looped.arbitration_id == 0x18FEF100 and looped.data == b'\x01\x02\x03'
        assert bus.parser.commands[0] == settings_frame(250_000)  # The settings frame, read back
        bus.send(can.Message(arbitration_id=0x7E0, is_extended_id=False, data=b'\x02\x01\x0d'))
        ids, rx = [], []
        while len(ids) < 2:  # The echo and the looped frame, in one batch or two
            batch = bus.recv_batch(1)
            assert batch is not None
            ids += batch.id.tolist()
            rx += [message.is_rx for message in batch.messages]
        assert ids == [0x7E0, 0x7E0] and sum(rx) == 1
        with pytest.raises(can.CanOperationError, match='data frames'):
            bus.send(can.Message(arbitration_id=0x100, is_remote_frame=True, dlc=2))
        assert bus.recv(0.05) is None
    finally:
        bus.shutdown()


def test_options():
    with pytest.raises(can.CanInterfaceNotImplementedError, match='classic CAN'):
        UsbCanAnalyzerBus('loop://', fd=True)
    with pytest.raises(can.CanInitializationError, match='Bit rate'):
        UsbCanAnalyzerBus('loop://', bitrate=333)
    bus = UsbCanAnalyzerBus('loop://', listen_only=True)
    try:
        assert bus.parser.feed(b'') == [] and bus.listen_only
        with pytest.raises(can.CanOperationError, match='silent'):
            bus.send(can.Message(arbitration_id=1, data=b'\x00'))
    finally:
        bus.shutdown()


def test_detection_by_usb_ids(monkeypatch):
    from types import SimpleNamespace

    from serial.tools import list_ports

    ports = [
        SimpleNamespace(device='/dev/ttyUSB1', vid=0x1A86, pid=0x7523),
        SimpleNamespace(device='/dev/ttyACM0', vid=0x2341, pid=0x0043),
        SimpleNamespace(device='/dev/ttyS0', vid=None, pid=None),
    ]
    monkeypatch.setattr(list_ports, 'comports', lambda: ports)
    assert usbcan_analyzer.UsbCanAnalyzerBus._detect_available_configs() == [
        {'interface': 'usbcan_analyzer', 'channel': '/dev/ttyUSB1'}
    ]
