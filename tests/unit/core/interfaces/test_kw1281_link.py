import dataclasses
import threading
import time

import can
import pytest

from can_explorer.core.interfaces.kline_raw import KLineLine, KLineRawBus, KLineTiming, parse_channel
from can_explorer.core.interfaces.kw1281_link import Kw1281Link, Kw1281LinkError, Kw1281Timing
from can_explorer.core.protocols import kw1281 as k
from tests.unit.waiting import wait_until_sync

TIMING = dataclasses.replace(Kw1281Timing().scaled(0.02), latency=0.3, block_timeout=0.5, keep_alive=0.02)
CODING_BLOCK = bytes.fromhex('0003 21 86 9F')  # vwradio's logged example: coding 00400, workshop code 99999


def ident_blocks(more=False):
    part = bytearray(b'1J0920905L ')
    if more:
        part[0] |= 0x80
    return [(k.ASCII_DATA, bytes(part)), (k.ASCII_DATA, b'KOMBI+WEGFAHRSPERRE'), (k.ASCII_DATA, CODING_BLOCK)]


class Kw1281Module:
    """A KW1281 module behind a fake K-Line cable, at byte level: the 5-baud address (odd parity checked), the
    keyword handshake, complements for every byte but the block end, block counters, and answers from `answers`
    (request (title, data) -> list of (title, data) blocks; an empty list answers ACK; None answers nothing)."""

    def __init__(self, address=0x17, bit_time=TIMING.five_baud_bit, keywords=(0x01, 0x8A), counter_skip=False):
        self.address, self.bit_time, self.keywords, self.counter_skip = address, bit_time, keywords, counter_skip
        self.timeout = 0
        self.baudrate = None
        self.clock = 0.0
        self.levels = []
        self.requests = []
        self.woken = []
        self.ident_rounds = 0
        self.mute = False  # Stop answering (a lost link)
        self._rx = bytearray()
        self._condition = threading.Condition()
        self._state = 'off'
        self._out = b''  # The block being sent
        self._pending = []  # Blocks still to send in this answer
        self._in = bytearray()
        self._counter = 0
        self.closed = False

    # pyserial surface

    def sleep(self, seconds):
        self.clock += seconds
        time.sleep(min(seconds, 0.0002))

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
        self._put(data)  # The K-Line echo
        for byte in data:
            self._on_byte(byte)

    def flush(self):
        pass

    def reset_input_buffer(self):
        with self._condition:
            self._rx.clear()

    def close(self):
        self.closed = True

    # The module

    def _put(self, data):
        with self._condition:
            self._rx.extend(data)
            self._condition.notify_all()

    def _settle(self):
        if not self.levels or self.levels[-1][1]:
            return
        levels, self.levels = self.levels, []
        bits = []
        for (time_from, low), (time_to, _) in zip(levels, levels[1:], strict=False):
            bits.extend([0 if low else 1] * round((time_to - time_from) / self.bit_time))
        bits = (bits + [1] * 9)[1:9]
        byte = sum(bit << index for index, bit in enumerate(bits))
        self.woken.append(byte)
        if bin(byte).count('1') % 2 != 1 or byte & 0x7F != self.address:
            return  # Wrong parity or another module: silence
        self._state = 'keyword'
        self._counter = 0
        self._put(bytes([0x55, *self.keywords]))

    def _block(self, title, data):
        self._counter = (self._counter + (2 if self.counter_skip else 1)) & 0xFF
        return bytes([len(data) + 3, self._counter, title]) + bytes(data) + b'\x03'

    def _send(self, blocks):
        self._pending = list(blocks)
        self._next()

    def _next(self):
        if self._pending:
            self._out = self._block(*self._pending.pop(0))
        else:
            self._out = self._block(k.ACK, b'')
        self._state = 'sending'
        self._index = 0
        self._put(self._out[:1])

    def _on_byte(self, byte):
        if self.mute or self._state == 'off':
            return
        if self._state == 'keyword':
            if byte == ~self.keywords[1] & 0xFF:
                self._send(ident_blocks())
            return
        if self._state == 'sending':
            if byte != ~self._out[self._index] & 0xFF:
                self._state = 'off'
                return
            self._index += 1
            if self._index == len(self._out) - 1:
                self._put(b'\x03')
                self._state = 'receiving'
                self._in = bytearray()
            else:
                self._put(self._out[self._index : self._index + 1])
            return
        # Receiving a tester block
        self._in.append(byte)
        length = self._in[0]
        if len(self._in) <= length:
            self._put(bytes([~byte & 0xFF]))
            return
        assert byte == 0x03
        counter, title, data = self._in[1], self._in[2], bytes(self._in[3:-1])
        self._counter = counter
        if title == k.ACK:
            self._next()  # The next block of the answer, or ACK: the tester's turn
            return
        self.requests.append((title, data))
        if title == k.END:
            self._state = 'off'
            return
        self._send(self.answer(title, data))

    def answer(self, title, data):
        if title == k.READ_IDENT:
            self.ident_rounds += 1
            return ident_blocks(more=self.ident_rounds == 1) if self.ident_rounds == 1 else [(k.ASCII_DATA, b'EXTRA')]
        if title == k.GROUP_READ:
            return [(k.GROUP_RESPONSE, bytes.fromhex('01C818 05 0A 8C'.replace(' ', '')))]
        if title == k.READ_FAULTS:
            return [(k.FAULT_CODES, bytes.fromhex('01F423 FFFF88')), (k.FAULT_CODES, bytes.fromhex('0280A3'))]
        if title == k.CLEAR_FAULTS:
            return []
        return [(k.NAK, b'')]


def test_frame_helpers_and_parsers():
    assert k.odd_parity(0x01) == 0x01 and k.odd_parity(0x17) == 0x97 and k.odd_parity(0x00) == 0x80
    with pytest.raises(k.Kw1281Error):
        k.odd_parity(0x80)
    assert k.keyword_version(0x01, 0x8A) == 1281
    assert k.parse_coding_block(CODING_BLOCK) == (400, 99999)
    codes, rest = k.parse_fault_codes(bytes.fromhex('01F423 FFFF88 0280'))
    assert codes == [k.FaultCode(0x01F4, 0x23)] and rest == b'\x02\x80'
    assert codes[0].describe() == '00500 (status 0x23)'
    ident = k.parse_identification([(t, d) for t, d in ident_blocks(more=True)] + [(k.ACK, b'')])
    assert ident.part_number == '1J0920905L' and ident.component == 'KOMBI+WEGFAHRSPERRE'
    assert (ident.coding, ident.workshop_code) == (400, 99999)
    assert ident.describe() == '1J0920905L | KOMBI+WEGFAHRSPERRE | coding 00400, workshop code 99999'
    assert k.login_data(12345, 99999) == bytes.fromhex('3039 01869F')
    with pytest.raises(k.Kw1281Error):
        k.login_data(70000, 0)
    assert k.describe_block(k.FAULT_CODES, bytes.fromhex('FFFF88')) == 'FaultCodes: no fault codes'
    assert k.describe_block(k.GROUP_READ, b'\x01') == 'GroupRead group 1'
    assert k.describe_block(k.LOGIN, k.login_data(12345, 99999)) == 'Login: code 12345, workshop code 99999'
    assert 'more on request' in k.describe_block(k.ASCII_DATA, ident_blocks(more=True)[0][1])
    assert k.describe_block(0x21, b'\x01') == 'AdaptationRead: 01'  # Named, not structured


def test_decoder():
    decoder = k.Kw1281Decoder()
    module = can.Message(arbitration_id=k.frame_id(0x17), is_extended_id=True, data=bytes.fromhex('E7 01C818'))
    assert decoder.describe(module) == 'KW1281 module 0x17 → GroupReadResponse: formula 0x01 a=200 b=24'
    request = can.Message(arbitration_id=k.frame_id(0x17), is_extended_id=True, is_rx=False, data=b'\x29\x01')
    assert decoder.describe(request) == 'KW1281 tester → module 0x17 GroupRead group 1'
    wakeup = can.Message(arbitration_id=k.frame_id(0x17, wakeup=True), is_extended_id=True, data=b'\xf6ABC')
    assert decoder.describe(wakeup) == 'KW1281 module 0x17 → (after wake-up) AsciiData: "ABC"'
    assert decoder.describe(can.Message(arbitration_id=0x7E8, data=b'\x01')) is None
    decoder.reset()


def test_link_wake_up_and_blocks():
    module = Kw1281Module(address=0x17)
    link = Kw1281Link(KLineLine(module, KLineTiming(latency=0.3), module.sleep), TIMING, 9600)
    link.wake_up(0x17)
    assert module.woken == [0x97] and module.baudrate == 9600  # Odd parity: 0x17 has four 1 bits
    titles = []
    for _ in range(3):  # The identification the module sends on its own, each block acknowledged
        titles.append(link.receive_block()[0])
        link.send_block(k.ACK)
    assert titles == [k.ASCII_DATA] * 3
    assert link.receive_block() == (k.ACK, b'')  # The tester's turn
    assert link.keep_alive() == (k.ACK, b'')
    assert link.counter is not None and link.counter_errors == 0


def test_link_refuses_another_protocol_and_silence():
    module = Kw1281Module(keywords=(0xEF, 0x8F))  # KWP2000 keywords
    link = Kw1281Link(KLineLine(module, KLineTiming(latency=0.05), module.sleep), TIMING)
    with pytest.raises(Kw1281LinkError, match='not KW1281'):
        link.wake_up(0x17)
    nobody = Kw1281Module(address=0x01)
    link = Kw1281Link(KLineLine(nobody, KLineTiming(latency=0.05), nobody.sleep), TIMING)
    with pytest.raises(Kw1281LinkError, match='sync byte'):
        link.wake_up(0x17)


def open_bus(module, channel='fake@kw1281', **kwargs):
    return KLineRawBus(channel, kw1281_timing=TIMING, serial_port=module, sleep=module.sleep, **kwargs)


def request(address, title, data=b''):
    return can.Message(arbitration_id=k.frame_id(address), is_extended_id=True, data=bytes([title]) + data)


def blocks_until_end(bus, timeout=3.0):
    """Frames from the bus until an ACK/NAK frame (included)."""
    frames, deadline = [], time.monotonic() + timeout
    while time.monotonic() < deadline:
        msg = bus.recv(0.05)
        if msg is None:
            continue
        frames.append(msg)
        if msg.data[0] in (k.ACK, k.NAK) and not k.is_wakeup_frame(msg):
            return frames
    raise AssertionError(f'No closing ACK/NAK, got {frames}')


def test_bus_session_with_a_module():
    assert parse_channel('COM3@KW1281:9600') == ('COM3', 'kw1281', 9600)
    for bad in ('COM3@kwp-fast:9600', 'COM3@kw1281:fast', 'COM3@kw1281:300'):
        with pytest.raises(can.CanInitializationError):
            parse_channel(bad)
    module = Kw1281Module(address=0x17)
    bus = open_bus(module, 'fake@kw1281:9600')
    try:
        assert '9600 baud' in bus.channel_info
        bus.send(request(0x17, k.GROUP_READ, b'\x01'))
        frames = blocks_until_end(bus)
        wakeup = [f for f in frames if k.is_wakeup_frame(f)]
        answer = [f for f in frames if not k.is_wakeup_frame(f)]
        assert [bytes(f.data[:1]) for f in wakeup] == [b'\xf6'] * 3  # The identification, sent on its own
        assert [f.data[0] for f in answer] == [k.GROUP_RESPONSE, k.ACK]
        assert all(f.arbitration_id & 0xFF == 0x17 and f.is_rx for f in frames)
        assert module.requests == [(k.GROUP_READ, b'\x01')]

        # Several blocks in one answer, each acknowledged by the backend
        bus.send(request(0x17, k.READ_FAULTS))
        assert [f.data[0] for f in blocks_until_end(bus)] == [k.FAULT_CODES, k.FAULT_CODES, k.ACK]
        bus.send(request(0x17, 0x21, b'\x01'))  # Not answered by this module: NAK
        assert [f.data[0] for f in blocks_until_end(bus)] == [k.NAK]

        # Idle: the backend keeps the link up with ACK blocks, which are not presented
        time.sleep(0.2)
        assert bus.recv(0.05) is None and module._state != 'off'
        bus.send(request(0x17, k.END))
        assert wait_until_sync(lambda: module.requests[-1] == (k.END, b'') and module._state == 'off')
        bus.send(request(0x17, k.END))  # Ending a link that is down: no wake-up for it
        time.sleep(0.1)
        assert module.woken == [0x97]
    finally:
        bus.shutdown()


def test_bus_wakes_up_again_after_a_lost_link_and_counts_counter_errors():
    module = Kw1281Module(address=0x17, counter_skip=True)
    bus = open_bus(module)
    try:
        bus.send(request(0x17, k.GROUP_READ, b'\x01'))
        blocks_until_end(bus)
        assert bus.counter_errors > 0  # Adopted, not refused
        module.mute = True
        time.sleep(0.3)  # The keep-alive fails: the link is down
        module.mute = False
        module._state = 'off'
        bus.send(request(0x17, k.GROUP_READ, b'\x01'))
        frames = blocks_until_end(bus, 4.0)
        assert frames[-1].data[0] == k.ACK and module.woken == [0x97, 0x97]
        assert 'block' in bus.last_error or 'complement' in bus.last_error
    finally:
        bus.shutdown()


def test_bus_refuses_other_frames():
    module = Kw1281Module()
    bus = open_bus(module)
    try:
        with pytest.raises(can.CanOperationError, match='KW1281 frame'):
            bus.send(can.Message(arbitration_id=0x8201F1, is_extended_id=True, data=b'\x10\x89'))
    finally:
        bus.shutdown()
