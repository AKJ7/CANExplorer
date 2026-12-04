"""The columnar SocketCAN reader decodes frames exactly as python-can's SocketCAN backend does."""

import asyncio
import socket
import struct
from pathlib import Path

import can
import pytest
from can.interfaces.socketcan import socketcan as pycan_socketcan

from can_explorer.core.bus import socket_tuning
from can_explorer.core.bus.socketcan_reader import CAN_EFF_FLAG, MSG_DONTROUTE, SO_TIMESTAMPNS, decode_frames
from tests.unit.waiting import wait_until

FIELDS = (
    'timestamp',
    'arbitration_id',
    'is_extended_id',
    'is_remote_frame',
    'is_error_frame',
    'is_fd',
    'is_rx',
    'bitrate_switch',
    'error_state_indicator',
    'dlc',
    'channel',
)


def raw_frame(msg: can.Message) -> bytes:
    return pycan_socketcan.build_can_frame(msg)


def classic_with_len8_dlc(can_id: int, len8_dlc: int) -> bytes:
    """A classic frame of 8 bytes whose DLC (9..15) is above 8, which python-can's builder cannot make."""
    return struct.pack('=IBBBB8s', can_id, 8, 0, 0, len8_dlc, bytes(range(8)))


class FakeSocket:
    """Returns given (frame, timestamp, flags) as `recvmsg` would, for python-can's `capture_message`."""

    def __init__(self, items):
        self._items = list(items)

    def recvmsg(self, *_):
        frame, timestamp, flags = self._items.pop(0)
        return frame, [(socket.SOL_SOCKET, SO_TIMESTAMPNS, timestamp)], flags, ('vcan9',)


def frames_under_test():
    return [
        raw_frame(can.Message(arbitration_id=0x123, data=b'\x01\x02', is_extended_id=False)),
        raw_frame(can.Message(arbitration_id=0x18DAF110, data=bytes(8), is_extended_id=True)),
        raw_frame(can.Message(arbitration_id=0x7FF, is_remote_frame=True, dlc=4, is_extended_id=False)),
        raw_frame(can.Message(arbitration_id=0x0, data=bytes(8), is_error_frame=True, is_extended_id=False)),
        raw_frame(can.Message(arbitration_id=0x456, data=bytes(range(12)), is_fd=True, bitrate_switch=True)),
        raw_frame(can.Message(arbitration_id=0x1ABCDE, data=bytes(64), is_fd=True, error_state_indicator=True, dlc=64)),
        raw_frame(can.Message(arbitration_id=0x200, data=b'', is_fd=True, is_extended_id=False)),
        classic_with_len8_dlc(0x321, 13),
        classic_with_len8_dlc(0x322 | CAN_EFF_FLAG, 9),
    ]


@pytest.mark.parametrize('local', [False, True])
def test_decoding_matches_python_can(local):
    frames = frames_under_test()
    timestamps = [struct.pack('@ll', 1_700_000_000 + i, 123_456_789 * i % 1_000_000_000) for i in range(len(frames))]
    flags = [MSG_DONTROUTE if local else 0] * len(frames)
    expected = []
    fake = FakeSocket(zip(frames, timestamps, flags, strict=True))
    for _ in frames:
        msg = pycan_socketcan.capture_message(fake)
        msg.channel = 'vcan9'
        expected.append(msg)
    batch = decode_frames(frames, timestamps, flags, 'vcan9')
    assert len(batch) == len(frames)
    for got, want in zip(batch.messages, expected, strict=True):
        for name in FIELDS:
            assert getattr(got, name) == pytest.approx(getattr(want, name)), (name, got, want)
        assert bytes(got.data) == bytes(want.data)


def test_classic_only_batches_keep_eight_byte_rows():
    frames = [raw_frame(can.Message(arbitration_id=i, data=bytes([i]))) for i in range(5)]
    batch = decode_frames(frames, [bytes(16)] * 5, [0] * 5, 'vcan9')
    assert batch.width == 8 and batch.id.tolist() == list(range(5)) and batch.length.tolist() == [1] * 5


def vcan(name: str) -> bool:
    return Path(f'/sys/class/net/{name}').exists()


@pytest.mark.skipif(not vcan('vcan0'), reason='needs a vcan0 interface')
async def test_live_socketcan_session_receives_into_columns():
    from can_explorer.core.bus.session import BusSession
    from can_explorer.core.bus.sources import BusConfig, LiveSource

    session = BusSession(LiveSource(BusConfig(interface='socketcan', channel='vcan0')))
    session.start()
    assert session.source._reader is not None  # The columnar reader, not python-can's notifier
    assert session.source.receive_buffer and session.source.receive_buffer > 212_992
    peer = can.Bus(interface='socketcan', channel='vcan0')
    try:
        for i in range(500):
            peer.send(can.Message(arbitration_id=0x100 + i % 7, data=i.to_bytes(2, 'little'), is_extended_id=False))
        assert await wait_until(lambda: session.trace.total == 500)
        frames = list(session.trace)
        assert [frame.message.arbitration_id for frame in frames[:7]] == [0x100 + i for i in range(7)]
        assert bytes(frames[-1].message.data) == (499).to_bytes(2, 'little')
        assert session.statistics.entries[(0x100, False, False)].count == 72  # 500 frames over 7 identifiers
        assert session.dropped_frames == 0
    finally:
        peer.shutdown()
        session.stop()
    await asyncio.sleep(0)


@pytest.mark.skipif(not vcan('vcan0'), reason='needs a vcan0 interface')
def test_socket_drops_and_buffer_size():
    sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    try:
        sock.bind(('vcan0',))
        default = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        assert socket_tuning.enlarge_receive_buffer(sock, 1 << 20) > default
        assert socket_tuning.socket_drops(sock) == 0
    finally:
        sock.close()


def test_socket_tuning_without_socketcan():
    """Sockets that do not report drops or refuse a size: None, never an exception."""

    class Refusing:
        def setsockopt(self, *_):
            raise OSError('not permitted')

        def getsockopt(self, *_):
            raise OSError('not supported')

    assert socket_tuning.enlarge_receive_buffer(Refusing()) is None
    assert socket_tuning.socket_drops(Refusing()) is None
