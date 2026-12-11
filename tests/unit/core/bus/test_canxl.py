"""CAN XL frames in the SocketCAN canxl_frame layout (Linux include/uapi/linux/can.h)."""

import struct

import pytest

from can_explorer.core.bus import canxl


def test_layout_of_the_linux_canxl_frame():
    # prio 0x123 with VCID 7, flags XLF | SEC, SDT 0x03, len 4, AF 0xCAFE0001, little endian as on x86
    raw = struct.pack('<IBBHI', 0x123 | (7 << 16), 0x81, 0x03, 4, 0xCAFE0001) + b'\x01\x02\x03\x04' + b'pad'
    frame = canxl.parse(raw, '<')
    assert (frame.priority, frame.vcid, frame.sdt, frame.acceptance_field) == (0x123, 7, 0x03, 0xCAFE0001)
    assert frame.data == b'\x01\x02\x03\x04' and frame.sec and not frame.rrs
    assert frame.describe() == (
        'CAN XL prio 0x123 VCID 7 SDT 0x03 (CAN CC/CAN FD tunnelling) AF 0xCAFE0001 4 bytes '
        '[SEC: CANsec (CiA 613-2) or segmentation (CiA 613-3) header, not expanded]'
    )
    assert canxl.build(frame, '<') == raw[:-3]
    assert canxl.parse(canxl.build(frame)) == frame  # Host byte order both ways
    assert canxl.HEADER_SIZE == 12


@pytest.mark.parametrize(
    'raw, message',
    [
        (struct.pack('<IBBHI', 1, 0x00, 0, 1, 0) + b'x', 'XLF flag'),
        (struct.pack('<IBBHI', 1, 0x80, 0, 0, 0), '1 to 2048 bytes'),
        (struct.pack('<IBBHI', 1, 0x80, 0, 8, 0) + b'x', 'shorter than its 8-byte payload'),
        (b'\x00' * 5, '12-byte header'),
    ],
)
def test_malformed_frames(raw, message):
    with pytest.raises(canxl.CanXlError, match=message):
        canxl.parse(raw, '<')
    assert canxl.try_parse(raw, '<') is None


FRAME = canxl.CanXlFrame(priority=0x123, vcid=0x45, sdt=0x04, acceptance_field=0x12345678, data=bytes(range(7)))


def test_sdu_type_names_follow_wireshark():
    assert canxl.sdt_name(0x03) == 'CAN CC/CAN FD tunnelling'
    assert canxl.sdt_name(0x0A) == 'CiA 613-2 (CANsec key agreement)'
    assert canxl.sdt_name(0x42) == 'SDU type 0x42'
    assert '(IEEE 802.3 (MAC frame))' in FRAME.describe()


def test_pcap_record_mixes_byte_orders():
    # LINKTYPE_CAN_SOCKETCAN: priority/VCID big-endian, length and acceptance field little-endian
    record = canxl.build_pcap(FRAME)
    assert record[:12] == bytes.fromhex('00450123') + bytes([0x80, 0x04]) + bytes.fromhex('0700') + bytes.fromhex(
        '78563412'
    )
    assert record[12:] == FRAME.data
    assert canxl.parse_pcap(record, 1.5, 'can0') == canxl.CanXlFrame(
        **{**FRAME.__dict__, 'timestamp': 1.5, 'channel': 'can0'}
    )
    assert canxl.is_canxl(record) and not canxl.is_canxl(bytes([0, 0, 1, 0x23, 8, 0, 0, 0]) + bytes(8))


def test_candump_text_matches_can_utils():
    # The example of can-utils' lib.h: VCID 0x45, PRIO 0x123, flags 0x81, SDT 0x00, AF 0x12345678
    frame = canxl.parse_candump('45123#81:00:12345678#11223344.556677')
    assert (frame.vcid, frame.priority, frame.sec, frame.sdt, frame.acceptance_field) == (
        0x45,
        0x123,
        True,
        0,
        0x12345678,
    )
    assert frame.data == bytes.fromhex('11223344556677')
    assert canxl.format_candump(frame) == '45123#81:00:12345678#11223344556677'
    assert canxl.format_candump(frame, separator=True) == '45123#81:00:12345678#11.22.33.44.55.66.77'
    assert canxl.parse_candump('00123#00:00:00000000#AA').flags == canxl.CANXL_XLF  # XLF is implied
    assert canxl.is_candump_frame('45123#81:00:12345678#11') and not canxl.is_candump_frame('123#1122334455667788')


@pytest.mark.parametrize('text', ['45123#81-00:12345678#11', '45123#81:00:1234567G#11', '45123#81:00:12345678#'])
def test_malformed_candump_text(text):
    with pytest.raises(canxl.CanXlError):
        canxl.parse_candump(text)


def test_frame_as_values_cuts_long_payloads():
    frame = canxl.CanXlFrame(priority=1, vcid=0, sdt=1, acceptance_field=0, data=bytes(100), is_rx=False)
    values = frame.to_dict(data_limit=2)
    assert values['data'] == '00 00 …' and values['length'] == 100 and values['direction'] == 'tx'
    assert frame.to_dict(None)['data'].count('00') == 100
