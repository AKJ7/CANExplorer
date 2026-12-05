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
        'CAN XL prio 0x123 VCID 7 SDT 0x03 AF 0xCAFE0001 4 bytes '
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
