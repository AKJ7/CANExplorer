"""CAN XL on Linux SocketCAN (core/bus/canxl_socket.py)."""

import os
import socket
import struct
from dataclasses import replace

import can
import numpy as np
import pytest

from can_explorer.core.bus import canxl, canxl_socket
from can_explorer.core.bus.canxl import CanXlFrame
from can_explorer.core.bus.socketcan_reader import MSG_DONTROUTE, TIMESPEC
from tests.unit.waiting import wait_until

FRAME = CanXlFrame(priority=0x10, vcid=3, sdt=0x01, acceptance_field=0xA5, data=bytes(range(200)))


def timespec(seconds: int, nanoseconds: int) -> bytes:
    return np.array([(seconds, nanoseconds)], TIMESPEC).tobytes()


def test_received_canxl_frames_carry_time_channel_and_direction():
    got = canxl_socket.decode_received(canxl.build(FRAME), timespec(12, 500_000_000), MSG_DONTROUTE, 'vcan7')
    assert isinstance(got, CanXlFrame)
    assert got.data == FRAME.data and (got.priority, got.vcid, got.sdt) == (0x10, 3, 0x01)
    assert got.timestamp == pytest.approx(12.5) and got.channel == 'vcan7' and not got.is_rx


def test_received_can_cc_and_fd_frames_become_messages():
    classic = struct.pack('=IB3x8s', 0x123, 2, b'\x01\x02')
    got = canxl_socket.decode_received(classic, timespec(1, 0), 0, 'vcan7')
    assert isinstance(got, can.Message) and got.arbitration_id == 0x123 and bytes(got.data) == b'\x01\x02'
    assert got.is_rx and not got.is_fd
    fd = struct.pack('=IBBxx64s', 0x456, 12, 0x01, bytes(range(12)))
    got = canxl_socket.decode_received(fd, timespec(1, 0), 0, 'vcan7')
    assert got.is_fd and got.bitrate_switch and len(got.data) == 12
    with pytest.raises(canxl.CanXlError):
        canxl_socket.decode_received(bytes(20), timespec(1, 0), 0, 'vcan7')


def test_interfaces_without_the_canxl_mtu_are_refused(monkeypatch):
    monkeypatch.setattr(canxl_socket, 'interface_mtu', lambda channel: 72 if channel == 'can0' else None)
    if not hasattr(socket, 'AF_CAN'):
        pytest.skip('needs SocketCAN')
    with pytest.raises(canxl_socket.CanXlSocketError, match='MTU 72, CAN XL needs 2060'):
        canxl_socket.CanXlSocket('can0')
    with pytest.raises(canxl_socket.CanXlSocketError, match='No network interface'):
        canxl_socket.CanXlSocket('nothing0')


# A vcan with the CAN XL MTU: ip link add vcanxl0 type vcan && ip link set vcanxl0 mtu 2060 up
LIVE = os.environ.get('CANXL_TEST_CHANNEL', 'vcanxl0')


@pytest.mark.skipif(not canxl_socket.supports_canxl(LIVE), reason=f'needs a CAN XL interface {LIVE} (MTU 2060)')
def test_live_canxl_and_classic_frames_on_one_interface():
    with canxl_socket.CanXlSocket(LIVE) as receiver, canxl_socket.CanXlSocket(LIVE, receive_own_messages=True) as peer:
        assert receiver.vcid_options and peer.vcid_options
        peer.send(FRAME)
        got = receiver.recv(2.0)
        assert isinstance(got, CanXlFrame) and got.data == FRAME.data and got.vcid == 3
        assert got.timestamp > 0
        own = peer.recv(2.0)  # On a vcan every frame is from this host, so none is "rx"
        assert isinstance(own, CanXlFrame) and not own.is_rx
        raw = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        raw.bind((LIVE,))
        raw.send(struct.pack('=IB3x8s', 0x7DF, 8, bytes(8)))
        raw.close()
        got = receiver.recv(2.0)
        assert isinstance(got, can.Message) and got.arbitration_id == 0x7DF
        peer.send(replace(FRAME, vcid=0))  # Received by default too: all VCIDs
        assert receiver.recv(2.0).vcid == 0
        receiver.set_vcid_options(rx_vcid=9)  # Only VCID 9 from now on
        peer.send(FRAME)
        assert receiver.recv(0.2) is None
        peer.set_vcid_options(tx_vcid=9)  # Every frame sent with VCID 9
        peer.send(FRAME)
        assert receiver.recv(2.0).vcid == 9


@pytest.mark.skipif(not canxl_socket.supports_canxl(LIVE), reason=f'needs a CAN XL interface {LIVE} (MTU 2060)')
async def test_live_session_shows_and_sends_canxl_frames():
    from can_explorer.core.bus.canxl import XlMessage, xl_identifier
    from can_explorer.core.bus.session import BusSession
    from can_explorer.core.bus.sources import BusConfig, LiveSource

    session = BusSession(LiveSource(BusConfig(interface='socketcan', channel=LIVE)))
    session.start()
    try:
        assert session.source.canxl
        with canxl_socket.CanXlSocket(LIVE) as peer:
            peer.send(FRAME)
            raw = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
            raw.bind((LIVE,))
            raw.send(struct.pack('=IB3x8s', 0x7DF, 8, bytes(8)))
            raw.close()
            assert await wait_until(lambda: len(session.trace) >= 2)
            first = session.trace.get(0)
            assert isinstance(first.message, XlMessage) and bytes(first.message.data) == FRAME.data
            assert first.message.vcid == 3 and first.info.startswith('SDT 01 Content-based addressing')
            assert (xl_identifier(0x10, 3), False, False) in session.statistics.entries
            session.send(XlMessage(0, 0x20, 5, 0x03, 0x1, bytes(100)))
            sent = peer.recv(2.0)
            while sent is not None and not isinstance(sent, CanXlFrame):  # The classic frame sent before
                sent = peer.recv(2.0)
            assert isinstance(sent, CanXlFrame) and (sent.priority, sent.vcid, len(sent.data)) == (0x20, 5, 100)
    finally:
        session.stop()
