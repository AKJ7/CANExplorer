"""CAN XL frames through the receive pipeline: batches, the trace stores, statistics, filters and descriptions."""

import struct

import can
import numpy as np
import pytest

from can_explorer.core.analysis.busstats import BusStatistics, frame_bits
from can_explorer.core.bus import canxl
from can_explorer.core.bus.canxl import XlMessage, xl_identifier
from can_explorer.core.bus.frame_batch import XL, FrameBatch, identifier_key
from can_explorer.core.bus.frames import Frame, clone_message, format_data, format_identifier, frame_type
from can_explorer.core.bus.socketcan_reader import TIMESPEC, decode_frames
from can_explorer.core.databases.decoding import FrameDecoder
from can_explorer.core.protocols import create_protocol_decoder
from can_explorer.core.trace.filters import MessageFilter
from can_explorer.core.trace.store import IdStatistics
from can_explorer.core.trace.trace_columns import ColumnarTraceStore, filter_mask
from can_explorer.core.trace.trace_store import SPILL_CHUNK, TraceStore


def xl(timestamp=1.0, priority=0x123, vcid=7, size=300, sec=False, sdt=0x04, af=0xCAFE0001, rx=True) -> XlMessage:
    data = bytes((int(timestamp * 1000) + i) % 256 for i in range(int(size)))
    return XlMessage(timestamp, priority, vcid, sdt, af, data, sec=sec, is_rx=rx, channel='can0')


def classic(timestamp=1.0, can_id=0x123, data=b'\x01\x02') -> can.Message:
    return can.Message(timestamp=timestamp, arbitration_id=can_id, data=data, is_extended_id=False, channel='can0')


def same(got: can.Message, want: can.Message) -> None:
    assert type(got) is type(want)
    assert (got.timestamp, got.arbitration_id, bytes(got.data), got.is_rx) == pytest.approx(
        (want.timestamp, want.arbitration_id, bytes(want.data), want.is_rx)
    )
    if isinstance(want, XlMessage):
        assert (got.sdt, got.acceptance_field, got.sec, got.rrs) == (
            want.sdt,
            want.acceptance_field,
            want.sec,
            want.rrs,
        )
    else:
        assert (got.is_fd, got.dlc, got.is_extended_id) == (want.is_fd, want.dlc, want.is_extended_id)


def mixed(count: int, every: int = 7) -> list:
    """CAN CC, CAN FD and CAN XL frames (of 1 to 2048 bytes, some with SEC), interleaved."""
    sizes = [1, 9, 64, 65, 300, 2048]
    messages = []
    for i in range(count):
        t = 1.0 + i * 0.001
        if i % every == 0:
            messages.append(xl(t, 0x100 + i % 5, i % 3, sizes[(i // every) % len(sizes)], sec=i % 2 == 0, af=i))
        elif i % every == 1:
            messages.append(can.Message(timestamp=t, arbitration_id=0x18DAF110, data=bytes(range(48)), is_fd=True))
        else:
            messages.append(classic(t, 0x100 + i % 5, bytes([i % 256]) * (i % 9)))
    return messages


def test_canxl_identifiers_never_meet_can_identifiers():
    message = xl()
    assert message.arbitration_id == canxl.XL_ID | 7 << 11 | 0x123 and message.dlc == 300
    batch = FrameBatch.from_messages([message, classic()])
    keys = batch.keys().tolist()
    assert keys[1] == identifier_key(0x123, False) and keys[0] != keys[1]
    assert batch.flags.tolist()[0] & XL and batch.length.tolist() == [300, 2] and batch.width == 300
    assert batch.xl[0].tolist() == (0x04, 0x80, 0xCAFE0001)


def test_batches_keep_canxl_frames_through_every_operation():
    messages = mixed(40)
    batch = FrameBatch.from_messages(messages)
    columns = FrameBatch(batch.timestamp, batch.id, batch.flags, batch.dlc, batch.length, batch.data, xl=batch.xl)
    for got, want in zip(columns.messages, messages, strict=True):
        same(got, want)
    rows = np.array([0, 3, 7, 21])
    for got, row in zip(columns.select(rows).messages, rows.tolist(), strict=True):
        same(got, messages[row])
    joined = FrameBatch.concatenate([columns.slice(0, 10), FrameBatch.from_messages(messages[10:])])
    for got, want in zip(joined.messages, messages, strict=True):
        same(got, want)


@pytest.mark.parametrize('kind', ['columnar', 'objects'])
def test_trace_stores_keep_canxl_frames_in_memory_and_on_disk(kind, tmp_path):
    messages = mixed(6 * SPILL_CHUNK)
    if kind == 'columnar':  # Most frames in compressed chunks on disk
        store = ColumnarTraceStore(SPILL_CHUNK // 2, len(messages), tmp_path)
    else:
        store = TraceStore(SPILL_CHUNK // 2, len(messages), tmp_path)
    batch = FrameBatch.from_messages(messages)
    batch.info = ['x' if isinstance(m, XlMessage) else '' for m in messages]
    store.append_batch(batch)
    assert len(store) == len(messages) and store.disk_frames > len(messages) // 2  # Read back from disk below
    for index in (0, 7, 14, 700, len(messages) - 7, len(messages) - 1):
        frame = store.get(index)
        same(frame.message, messages[index])
        assert frame.info == batch.info[index]
    if kind == 'columnar':
        read = store.batch(0, 50)
        for got, want in zip(read.messages, messages[:50], strict=True):
            same(got, want)
        indices = store.matching_indices(MessageFilter.parse('xl'), 0).tolist()
        assert indices == [i for i, m in enumerate(messages) if isinstance(m, XlMessage)]


def test_single_canxl_frames_are_staged_like_others():
    store = ColumnarTraceStore(100)
    store.append(Frame(xl(size=1), 'one'))
    store.append(Frame(classic(), ''))
    same(store.get(0).message, xl(size=1))
    assert store.get(0).info == 'one'


def test_overview_keeps_canxl_frames_apart():
    statistics = IdStatistics()
    messages = [xl(1.0, size=100), classic(1.0), xl(1.01, size=2048, sec=True), classic(1.02)]
    statistics.update_batch(FrameBatch.from_messages(messages * 10))  # A batch over SMALL: the vectorised path
    entries = statistics.entries
    xl_key = (xl_identifier(0x123, 7), False, True)
    assert set(entries) == {xl_key, (0x123, False, True)}
    last = entries[xl_key].last.message
    same(last, messages[2])
    assert entries[xl_key].count == 20 and entries[xl_key].cycle_time == pytest.approx(0.01)
    assert len(entries[xl_key].previous_data) == 100
    ids, flags, _, _ = statistics.columns()
    assert sorted(ids.tolist()) == [0x123, xl_identifier(0x123, 7)]
    assert statistics.matching_keys(MessageFilter.parse('xl')) == [xl_key]


def test_filters_treat_canxl_as_a_frame_kind_matched_by_priority():
    messages = [xl(), classic(), can.Message(arbitration_id=0x123, is_extended_id=True)]
    batch = FrameBatch.from_messages(messages)
    for text, wanted in [
        ('xl', [True, False, False]),
        ('std', [False, True, False]),
        ('std xl', [True, True, False]),
        ('ext', [False, False, True]),
        ('123', [True, True, True]),
        ('!123', [False, False, False]),
        ('124', [False, False, False]),
    ]:
        message_filter = MessageFilter.parse(text)
        assert [message_filter.matches(m) for m in messages] == wanted, text
        assert filter_mask(message_filter, batch.id, batch.flags).tolist() == wanted, text


def test_canxl_frames_are_described_not_decoded_as_can():
    decoder = FrameDecoder(protocol=create_protocol_decoder('J1939'))
    message = xl(sec=True)
    assert decoder.describe(message) == (
        'SDT 04 IEEE 802.3 (MAC frame) · AF CAFE0001 · SEC: CANsec or segmentation header, not expanded'
    )
    plain = FrameDecoder()
    info = plain.describe_batch(FrameBatch.from_messages([classic(), message] * 20))
    assert info[0] == '' and info[1].startswith('SDT 04')
    assert plain.describe_batch(FrameBatch.from_messages([message]))[0].startswith('SDT 04')


def test_tables_show_priority_vcid_and_a_cut_payload():
    assert format_identifier(xl()) == '123 VCID 7' and format_identifier(xl(vcid=0)) == '123'
    assert frame_type(xl(sec=True)) == 'XL SEC' and frame_type(classic()) == 'Std'
    text = format_data(xl(size=300))
    assert text.endswith(' …') and len(text.split()) == 65
    clone = clone_message(xl(sec=True))
    assert isinstance(clone, XlMessage) and clone.sec and clone.timestamp == 0.0


def test_bus_time_of_canxl_frames():
    batch = FrameBatch.from_messages([xl(size=100), classic()])
    nominal, data = frame_bits(batch)
    assert nominal.tolist()[0] == 34 and data.tolist()[0] == 115 + 800
    statistics = BusStatistics((500_000, 2_000_000))
    for message in batch.messages:
        statistics.update(message)
    statistics.update_batch(FrameBatch.from_messages(batch.messages * 20))
    assert statistics.total_bytes == 21 * 102


def test_socketcan_reader_decodes_canxl_between_can_frames():
    def stamp(seconds):
        return np.array([(seconds, 0)], TIMESPEC).tobytes()

    raw = [
        struct.pack('=IB3x8s', 0x100, 1, b'\x01'),
        canxl.build(xl().to_frame()),
        canxl.build(xl(priority=0x10, size=8).to_frame()),
        struct.pack('=IBBxx64s', 0x200, 12, 0x01, bytes(12)),
    ]
    batch = decode_frames(raw, [stamp(i) for i in range(4)], [0] * 4, 'can0', xl=True)
    messages = batch.messages
    assert [type(m).__name__ for m in messages] == ['Message', 'XlMessage', 'XlMessage', 'Message']
    assert [m.timestamp for m in messages] == [0, 1, 2, 3]
    assert messages[1].data == xl().data and messages[3].is_fd and messages[2].priority == 0x10
