import dataclasses
import threading
import time

import can
import pytest

from can_explorer.core.interfaces.kline_raw import (
    MODE_FUNCTIONAL,
    MODE_NONE,
    MODE_PHYSICAL,
    FrameParser,
    KLineError,
    KLineLine,
    KLineRawBus,
    KLineTiming,
    checksum,
    encode_frame,
    five_baud_pattern,
    parse_channel,
)

TIMING = dataclasses.replace(KLineTiming().scaled(0.05), p3_max=60.0, frame_gap=1.0, latency=0.2)
KEYWORDS = (0xEF, 0x8F)


class FakeCable:
    """A K-Line cable with one or more KWP2000 modules on the wire. The tester's bytes echo back (one wire); the
    break condition's levels are timed on a virtual clock (`sleep` advances it), from which the modules decode a
    5-baud address or a fast-init pulse. A module answers the init, StartCommunication and `handler(payload)`."""

    def __init__(self, addresses=(0x10, 0x33), handler=None, bit_time=TIMING.five_baud_bit, echo=True):
        self.addresses, self.bit_time, self.echo = set(addresses), bit_time, echo
        self.handler = handler or (lambda payload: b'\x7e' if payload == b'\x3e' else b'\x7f' + payload[:1] + b'\x11')
        self.timeout = 0
        self.clock = 0.0
        self.levels = []  # (virtual time, low)
        self.written = bytearray()
        self.requests = []
        self.inits = []
        self._rx = bytearray()
        self._frame = bytearray()
        self._awaiting = None  # (inverted keyword expected, address) during a 5-baud init
        self._condition = threading.Condition()
        self.closed = False

    # pyserial surface

    def sleep(self, seconds):
        self.clock += seconds
        time.sleep(min(seconds, 0.0005))

    @property
    def break_condition(self):
        return bool(self.levels and self.levels[-1][1])

    @break_condition.setter
    def break_condition(self, low):
        self.levels.append((self.clock, bool(low)))

    @property
    def in_waiting(self):
        self._settle()
        with self._condition:
            return len(self._rx)

    def read(self, count):
        self._settle()
        deadline = time.monotonic() + (self.timeout or 0)
        with self._condition:
            while not self._rx and self.timeout and time.monotonic() < deadline:
                self._condition.wait(deadline - time.monotonic())
            data = bytes(self._rx[:count])
            del self._rx[:count]
            return data

    def write(self, data):
        self._settle()
        self.written.extend(data)
        if self.echo:
            self._put(data)
        for byte in data:
            self._on_byte(byte)

    def flush(self):
        pass

    def reset_input_buffer(self):
        with self._condition:
            self._rx.clear()

    def close(self):
        self.closed = True

    # The modules

    def _put(self, data):
        with self._condition:
            self._rx.extend(data)
            self._condition.notify_all()

    def _settle(self):
        """Decode a finished line pattern (it ends with the line released high)."""
        if not self.levels or self.levels[-1][1]:
            return
        levels, self.levels = self.levels, []
        lows = [(start, end) for (start, low), (end, _) in zip(levels, levels[1:], strict=False) if low]
        if len(lows) == 1 and lows[0][1] - lows[0][0] < self.bit_time / 2:
            self.inits.append('fast')
            return
        bits = []
        for (time_from, low), (time_to, _) in zip(levels, levels[1:], strict=False):
            bits.extend([0 if low else 1] * round((time_to - time_from) / self.bit_time))
        bits = (bits + [1] * 9)[1:9]  # After the start bit, least significant first; the stop bit is the idle high
        address = sum(bit << index for index, bit in enumerate(bits))
        self.inits.append(('slow', address))
        if address in self.addresses:
            self._awaiting = (~KEYWORDS[1] & 0xFF, address)
            self._put(bytes([0x55, *KEYWORDS]))

    def _on_byte(self, byte):
        if self._awaiting is not None:
            expected, address = self._awaiting
            self._awaiting = None
            if byte == expected:
                self._put(bytes([~address & 0xFF]))
            return
        self._frame.append(byte)
        parser = FrameParser(1.0)
        frames = parser.feed(bytes(self._frame), 0.0)
        if not frames and not parser.checksum_errors:
            return
        self._frame.clear()
        for frame in frames:
            self.requests.append(frame)
            if frame.target not in self.addresses and frame.target != 0x33:
                continue
            responder = 0x10 if frame.target == 0x33 else frame.target
            if frame.payload == b'\x81':
                answer = bytes([0xC1, *KEYWORDS])
            else:
                answer = self.handler(frame.payload)
            if answer is not None:
                self._put(encode_frame(MODE_PHYSICAL, frame.source, responder, answer))


def test_checksum_and_frames_match_the_published_examples():
    # OBD9141's examples: a KWP request, its answer, and the fast-init StartCommunication
    assert encode_frame(MODE_FUNCTIONAL, 0x33, 0xF1, b'\x01\x0d') == bytes.fromhex('C233F1010DF4')
    assert checksum(bytes.fromhex('83F111410D00')) == 0xD3
    assert encode_frame(MODE_FUNCTIONAL, 0x33, 0xF1, b'\x81') == bytes.fromhex('C133F18166')
    long = encode_frame(MODE_PHYSICAL, 0x10, 0xF1, bytes(70))
    assert long[:4] == bytes([0x80, 0x10, 0xF1, 70]) and len(long) == 4 + 70 + 1
    assert encode_frame(MODE_NONE, 0, 0, b'\x3e') == bytes([0x01, 0x3E, 0x3F])
    for payload in (b'', bytes(256)):
        with pytest.raises(KLineError, match='1-255'):
            encode_frame(MODE_PHYSICAL, 0x10, 0xF1, payload)


def test_parser():
    parser = FrameParser(gap=0.05)
    answer = bytes.fromhex('83F111410D00D3')
    assert parser.feed(answer[:3], 0.0) == []
    frames = parser.feed(answer[3:] + encode_frame(MODE_PHYSICAL, 0xF1, 0x10, bytes(70)), 0.01)
    assert [(f.format, f.target, f.source, f.payload) for f in frames] == [
        (0x83, 0xF1, 0x11, b'\x41\x0d\x00'),
        (0x80, 0xF1, 0x10, bytes(70)),
    ]
    message = frames[0].to_message('ttyUSB0')
    assert message.arbitration_id == 0x83F111 and message.is_extended_id and bytes(message.data) == b'\x41\x0d\x00'
    assert frames[1].to_message().is_fd  # More than eight bytes, marked as the elm327_kline backend does
    assert parser.feed(bytes([0x01, 0x3E, 0x3F]), 0.02)[0].payload == b'\x3e'
    # A bad checksum is dropped and counted; a stalled partial frame is dropped after the gap
    assert parser.feed(bytes.fromhex('83F111410D00D4'), 0.03) == [] and parser.checksum_errors == 1
    assert parser.feed(answer[:4], 0.04) == []
    assert [f.payload for f in parser.feed(answer, 0.2)] == [b'\x41\x0d\x00']  # The stalled bytes went
    assert parser.dropped_bytes == 4


def test_five_baud_pattern_of_the_obd_address():
    # 0x33 at 5 bit/s: start 200 ms low, then 400 ms high/low/high/low, stop 200 ms high (as OBD9141 drives it)
    assert five_baud_pattern(0x33, 0.2) == [
        (True, 0.2),
        (False, pytest.approx(0.4)),
        (True, pytest.approx(0.4)),
        (False, pytest.approx(0.4)),
        (True, pytest.approx(0.4)),
        (False, 0.2),
    ]
    assert five_baud_pattern(0x00, 1.0) == [(True, 9.0), (False, 1.0)]
    with pytest.raises(KLineError):
        five_baud_pattern(0x100, 0.2)


def test_parse_channel():
    assert parse_channel('/dev/ttyUSB0') == ('/dev/ttyUSB0', 'kwp-fast', 10400)
    assert parse_channel('COM5@KWP-slow') == ('COM5', 'kwp-slow', 10400)
    with pytest.raises(can.CanInitializationError, match='Unknown K-Line protocol'):
        parse_channel('COM5@kw2000')


def test_line_write_checks_the_echo():
    cable = FakeCable(echo=False)
    line = KLineLine(cable, TIMING, cable.sleep)
    with pytest.raises(KLineError, match='echo was nothing'):
        line.write(b'\x01\x02')
    assert bytes(cable.written) == b'\x01\x02'


def open_bus(cable, protocol='kwp-fast', **kwargs):
    return KLineRawBus(f'fake@{protocol}', timing=TIMING, serial_port=cable, sleep=cable.sleep, **kwargs)


def request(target, payload, mode=MODE_PHYSICAL, source=0xF1):
    return can.Message(
        arbitration_id=((mode | len(payload)) << 16) | (target << 8) | source, is_extended_id=True, data=payload
    )


def receive(bus, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        msg = bus.recv(0.05)
        if msg is not None:
            return msg
    return None


@pytest.mark.parametrize('protocol', ['kwp-fast', 'kwp-slow'])
def test_bus_initialises_and_exchanges_frames(protocol):
    cable = FakeCable(handler=lambda payload: b'\x5a\x9b' + b'ENGINE' if payload == b'\x1a\x9b' else b'\x7e')
    bus = open_bus(cable, protocol)
    try:
        assert 'plain cable' in bus.channel_info
        bus.send(request(0x10, b'\x1a\x9b'))
        answer = receive(bus)
        assert answer is not None and bytes(answer.data) == b'\x5a\x9bENGINE'
        assert answer.arbitration_id == ((0x80 | 8) << 16) | (0xF1 << 8) | 0x10
        assert bus.keywords == KEYWORDS
        expected_init = 'fast' if protocol == 'kwp-fast' else ('slow', 0x10)
        assert cable.inits == [expected_init]
        if protocol == 'kwp-slow':  # The tester sent the inverted second keyword
            assert cable.written[0] == ~KEYWORDS[1] & 0xFF
        else:  # StartCommunication to the target, physical addressing
            assert cable.requests[0].payload == b'\x81' and cable.requests[0].target == 0x10

        # The same target: no new init; another target: a new init
        bus.send(request(0x10, b'\x3e'))
        assert bytes(receive(bus).data) == b'\x7e'
        assert len(cable.inits) == 1
        bus.send(request(0x33, b'\x3e', MODE_FUNCTIONAL))
        assert bytes(receive(bus).data) == b'\x7e'
        assert len(cable.inits) == 2
        assert cable.requests[-1].format == MODE_FUNCTIONAL | 1 and cable.requests[-1].target == 0x33
    finally:
        bus.shutdown()
    assert cable.closed


def test_failed_init_is_logged_and_the_next_request_tries_again():
    cable = FakeCable(addresses=(0x10,))
    bus = open_bus(cable, 'kwp-slow')
    try:
        bus.send(request(0x22, b'\x3e'))  # Nobody at 0x22
        assert wait_until_sync(lambda: bus.init_errors == 1)
        assert 'sync byte' in bus.last_error
        assert receive(bus, 0.2) is None
        bus.send(request(0x10, b'\x3e'))
        assert bytes(receive(bus).data) == b'\x7e'
        assert [init[1] for init in cable.inits] == [0x22, 0x10]
    finally:
        bus.shutdown()


def test_idle_session_is_initialised_again():
    cable = FakeCable()
    bus = KLineRawBus('fake', timing=dataclasses.replace(TIMING, p3_max=0.05), serial_port=cable, sleep=cable.sleep)
    try:
        bus.send(request(0x10, b'\x3e'))
        assert receive(bus) is not None
        time.sleep(0.1)  # Longer than P3max: the module has ended the session
        bus.send(request(0x10, b'\x3e'))
        assert receive(bus) is not None
        assert cable.inits == ['fast', 'fast']
    finally:
        bus.shutdown()


def test_own_messages_and_refusals():
    cable = FakeCable()
    bus = open_bus(cable, receive_own_messages=True)
    try:
        bus.send(request(0x10, b'\x3e'))
        own = receive(bus)
        answer = receive(bus)
        assert not own.is_rx and bytes(own.data) == b'\x3e' and answer.is_rx
        with pytest.raises(can.CanOperationError, match='extended identifier'):
            bus.send(can.Message(arbitration_id=0x7E0, is_extended_id=False, data=b'\x3e'))
    finally:
        bus.shutdown()
    with pytest.raises(can.CanOperationError, match='closed'):
        bus.send(request(0x10, b'\x3e'))
    with pytest.raises(can.CanInterfaceNotImplementedError):
        KLineRawBus('fake', fd=True, serial_port=FakeCable())


def test_opening_a_missing_port_fails_cleanly():
    with pytest.raises(can.CanInitializationError, match='Could not open'):
        KLineRawBus('/dev/does-not-exist-kline@kwp-fast')


def test_entry_point_is_registered():
    from importlib.metadata import entry_points

    names = {entry.name: entry.value for entry in entry_points(group='can.interface')}
    assert names.get('kline_raw') == 'can_explorer.core.interfaces.kline_raw:KLineRawBus'


def wait_until_sync(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()
