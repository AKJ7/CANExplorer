"""Batches of frames as columns, and the batch paths of the trace, statistics, bus load, signals, listeners and
recording: each must give the same result as handling the frames one at a time."""

import asyncio
import random
import uuid
from pathlib import Path

import can
import numpy as np
import pytest

from can_explorer.core.analysis.busstats import BusStatistics
from can_explorer.core.databases.decoding import DbcDecoder, FrameDecoder
from can_explorer.core.bus.frame_batch import SMALL, FrameBatch
from can_explorer.core.bus.frames import Frame
from can_explorer.core.reverse.fields import BitField
from can_explorer.core.security.security_events import SecurityMonitor
from can_explorer.core.bus.session import BusSession
from can_explorer.core.databases.signals import SignalSeries, SignalTracker
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.trace.store import IdStatistics
from can_explorer.core.trace.trace_columns import ColumnarTraceStore
from can_explorer.core.trace.trace_store import SPILL_CHUNK, TraceStore
from tests.unit.waiting import wait_until

DBC = Path(__file__).resolve().parents[3] / 'data' / 'example.dbc'


def messages(count: int, seed: int = 1, ids: int = 40, channel='can0') -> list:
    rng = random.Random(seed)
    result = []
    for i in range(count):
        extended = rng.random() < 0.3
        fd = rng.random() < 0.1
        error = rng.random() < 0.02
        remote = not fd and not error and rng.random() < 0.03
        length = rng.choice([0, 1, 8, 12, 64]) if fd else rng.randrange(9)
        result.append(
            can.Message(
                timestamp=1000.0 + i * 1e-4 + rng.random() * 1e-5,
                arbitration_id=0x100 + rng.randrange(ids) if not extended else 0x18FF0000 + rng.randrange(ids),
                is_extended_id=extended,
                is_fd=fd,
                bitrate_switch=fd and rng.random() < 0.5,
                error_state_indicator=fd and rng.random() < 0.1,
                is_remote_frame=remote,
                is_error_frame=error,
                is_rx=rng.random() < 0.9,
                dlc=length,
                data=bytes(rng.randrange(256) for _ in range(0 if remote else length)),
                channel=channel,
            )
        )
    return result


def same_message(a: can.Message, b: can.Message) -> bool:
    return (
        a.timestamp == pytest.approx(b.timestamp)
        and a.arbitration_id == b.arbitration_id
        and a.is_extended_id == b.is_extended_id
        and a.is_fd == b.is_fd
        and a.bitrate_switch == b.bitrate_switch
        and a.error_state_indicator == b.error_state_indicator
        and a.is_remote_frame == b.is_remote_frame
        and a.is_error_frame == b.is_error_frame
        and a.is_rx == b.is_rx
        and a.dlc == b.dlc
        and bytes(a.data) == bytes(b.data)
        and a.channel == b.channel
    )


def columns_only(batch: FrameBatch) -> FrameBatch:
    """The batch as a source reading straight into columns delivers it: without messages."""
    return FrameBatch(
        batch.timestamp, batch.id, batch.flags, batch.dlc, batch.length, batch.data, batch.channel, batch.channels
    )


# The batch itself


def test_columns_and_messages_round_trip():
    original = messages(300)
    batch = FrameBatch.from_messages(original)
    assert not batch.has_columns and len(batch) == 300  # Columns are built on first use
    assert batch.width == 64 and batch.has_columns and batch.channel == 'can0' and batch.channels is None
    assert batch.messages is not None and batch.messages[5] is original[5]  # The source's own objects are kept
    rebuilt = columns_only(batch)
    assert not rebuilt.has_messages
    assert all(same_message(a, b) for a, b in zip(rebuilt.messages, original, strict=True))
    assert same_message(columns_only(batch).message(17), original[17])


def test_mixed_channels_concatenate_and_select():
    a, b = messages(50, seed=2, channel='a'), messages(30, seed=3, channel='b')
    joined = FrameBatch.concatenate([columns_only(FrameBatch.from_messages(a)), FrameBatch.from_messages(b)])
    assert len(joined) == 80 and joined.channel is None and joined.channels[:1] == ['a'] and joined.channels[-1] == 'b'
    assert all(same_message(x, y) for x, y in zip(joined.messages, a + b, strict=True))
    picked = joined.select(np.array([0, 49, 50, 79]))
    assert [msg.channel for msg in picked.messages] == ['a', 'a', 'b', 'b']
    lazy = FrameBatch.concatenate([FrameBatch.from_messages(a), FrameBatch.from_messages(b)])
    assert not lazy.has_columns and lazy.messages == a + b  # Still messages only


def test_describe_batch_without_protocol_only_describes_error_frames():
    batch = FrameBatch.from_messages(messages(400))
    info = FrameDecoder().describe_batch(batch)
    errors = [row for row, msg in enumerate(batch.messages) if msg.is_error_frame]
    assert errors and all(info[row] for row in errors)
    assert all(text == '' for row, text in enumerate(info) if row not in errors)
    assert FrameDecoder().describe_batch(FrameBatch.from_messages([can.Message(arbitration_id=1)])) is None


# Consumers: the batch path equals frame by frame


@pytest.mark.parametrize('size', [5, 2000])  # Below and above the size handled frame by frame
@pytest.mark.parametrize('with_columns', [False, True])
def test_statistics_batch_equals_frame_by_frame(size, with_columns):
    frames = messages(size, seed=4)
    one, many = IdStatistics(), IdStatistics()
    for msg in frames:
        one.update(Frame(msg))
    batch = FrameBatch.from_messages(frames)
    many.update_batch(columns_only(batch) if with_columns else batch)
    assert one.entries.keys() == many.entries.keys()
    for key, entry in one.entries.items():
        other = many.entries[key]
        assert entry.count == other.count and same_message(entry.last.message, other.last.message)
        assert entry.cycle_time == pytest.approx(other.cycle_time)
        assert (entry.previous_data is None) == (other.previous_data is None)
        if entry.previous_data is not None:
            assert bytes(entry.previous_data) == bytes(other.previous_data)
    assert one.drain_changes() == many.drain_changes()


def test_statistics_batches_continue_earlier_entries():
    frames = messages(3000, seed=5)
    one, many = IdStatistics(), IdStatistics()
    for msg in frames:
        one.update(Frame(msg))
    for start in range(0, 3000, 700):
        many.update_batch(columns_only(FrameBatch.from_messages(frames[start : start + 700])))
    for key, entry in one.entries.items():
        assert entry.count == many.entries[key].count
        assert entry.cycle_time == pytest.approx(many.entries[key].cycle_time)
        assert bytes(entry.previous_data or b'') == bytes(many.entries[key].previous_data or b'')


@pytest.mark.parametrize('bitrates', [(500_000, None), (500_000, 2_000_000), None])
def test_bus_statistics_batch_equals_frame_by_frame(bitrates):
    frames = messages(2000, seed=6)
    one, many = BusStatistics(bitrates), BusStatistics(bitrates)
    for msg in frames:
        one.update(msg)
    many.update_batch(columns_only(FrameBatch.from_messages(frames)))
    assert (one.error_frames, one._rx, one._tx) == (many.error_frames, many._rx, many._tx)
    assert one._busy_time == pytest.approx(many._busy_time)


def tracker_with_everything() -> SignalTracker:
    tracker = SignalTracker()
    tracker.track('EngineData', 'EngineSpeed', 'rpm')
    tracker.track_field(BitField(0x105, False, 0, 8))
    tracker.track_interval(0x10A, False)
    return tracker


def test_signal_tracking_batch_equals_frame_by_frame():
    database = DbcDecoder(DBC)
    frames = messages(3000, seed=7, ids=12)
    one, many = tracker_with_everything(), tracker_with_everything()
    for msg in frames:
        one.update(msg, database)
    for start in range(0, 3000, 1000):
        many.update_batch(columns_only(FrameBatch.from_messages(frames[start : start + 1000])), database)
    assert set(one.series) == set(many.series)
    for key, series in one.series.items():
        assert len(series) > 0, key
        assert series.times.tolist() == pytest.approx(many.series[key].times.tolist())
        assert series.values.tolist() == pytest.approx(many.series[key].values.tolist())


def test_signal_tracking_follows_changes_of_what_is_tracked():
    tracker = SignalTracker()
    frames = [can.Message(arbitration_id=0x105, data=bytes([i]), timestamp=i, is_extended_id=False) for i in range(100)]
    tracker.update_batch(FrameBatch.from_messages(frames), None)  # Nothing tracked yet
    key = tracker.track_field(BitField(0x105, False, 0, 8))
    tracker.update_batch(columns_only(FrameBatch.from_messages(frames)), None)
    assert tracker.series[key].values.tolist() == list(range(100))
    tracker.untrack_key(key)
    tracker.update_batch(columns_only(FrameBatch.from_messages(frames)), None)
    assert key not in tracker.series


@pytest.mark.parametrize('history', [0, 3 * SPILL_CHUNK])
def test_columnar_trace_batches_equal_single_appends(tmp_path, history):
    frames = messages(5 * SPILL_CHUNK, seed=8)
    one = ColumnarTraceStore(SPILL_CHUNK, history, tmp_path / 'one')
    many = ColumnarTraceStore(SPILL_CHUNK, history, tmp_path / 'many')
    for msg in frames:
        one.append(Frame(msg, f'text {msg.arbitration_id}'))
    row = 0
    for size in [1, 3, 700, 2 * SPILL_CHUNK, 5 * SPILL_CHUNK]:  # Mixed sizes, one larger than the memory
        part = frames[row : row + size]
        if not part:
            break
        batch = columns_only(FrameBatch.from_messages(part))
        batch.info = [f'text {msg.arbitration_id}' for msg in part]
        many.append_batch(batch)
        row += len(part)
    assert (one.total, one.first, len(one)) == (many.total, many.first, len(many))
    for a, b in zip(one, many, strict=True):
        assert same_message(a.message, b.message) and a.info == b.info
    one.close()
    many.close()


def test_object_trace_takes_batches():
    store = TraceStore(1000)
    stored = store.append_batch(FrameBatch.from_messages(messages(50)))
    assert store.total == 50 and [frame.message for frame in store] == [frame.message for frame in stored]


def test_security_monitor_batches_find_the_same_refusals():
    refusal = can.Message(arbitration_id=0x7E8, data=bytes([0x03, 0x7F, 0x27, 0x35, 0, 0, 0, 0]), timestamp=5.0)
    frames = messages(500, seed=9)
    frames.insert(250, refusal)
    one, many = SecurityMonitor(FrameDecoder()), SecurityMonitor(FrameDecoder())
    for msg in frames:
        one.on_message(msg)
    many.on_batch(columns_only(FrameBatch.from_messages(frames)))
    assert [row['title'] for row in one.rows()] == [row['title'] for row in many.rows()] != []
    assert one.start == many.start


# Signal series


def test_series_trims_in_chunks_and_extends():
    series = SignalSeries(max_points=100)
    for i in range(1000):
        series.append(float(i), float(i))
    assert 100 <= len(series) <= 125 and series.times[-1] == 999.0 and series.first[0] >= 875.0
    series.extend(np.arange(1000.0, 1300.0), np.arange(300.0))
    assert len(series) == 100 and series.last == (1299.0, 299.0) and series.first == (1200.0, 200.0)
    assert len(series._times) <= 125  # About 20 bytes per point at most, 16 per point kept


# The session: listeners and recording


@pytest.fixture
def channel():
    return f'batch-{uuid.uuid4().hex}'


def burst(count: int, can_id=lambda i: 0x100 + i % 5) -> list:
    return [can.Message(arbitration_id=can_id(i), data=bytes([i % 256]), is_extended_id=False) for i in range(count)]


async def test_filtered_listeners_get_only_their_frames_in_order(channel):
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    everything, ones, errors = [], [], []
    session.add_message_listener(everything.append)
    session.add_message_listener(ones.append, ids=[0x101])
    session.add_message_listener(errors.append, error_frames=True)
    for size in (3, 500):  # Frame by frame, and with numpy
        session._ingest(burst(size) + [can.Message(arbitration_id=0x20000080, is_error_frame=True, data=bytes(8))])
    assert len(everything) == 3 + 500 + 2
    assert [msg.data[0] for msg in ones] == [1] + [i % 256 for i in range(500) if i % 5 == 1]
    assert len(errors) == 2 and all(msg.is_error_frame for msg in errors)


async def test_listeners_added_or_removed_by_a_callback_take_effect_at_the_next_frame(channel):
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    later = []

    def first(msg):
        if msg.data[0] == 9:
            session.add_message_listener(later.append, ids=[0x100])
            session.remove_message_listener(first)

    session.add_message_listener(first)
    session._ingest(burst(400))
    expected = [i % 256 for i in range(10, 400) if i % 5 == 0]
    assert [msg.data[0] for msg in later] == expected


async def test_columns_only_batches_reach_listeners_as_messages(channel):
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    received = []
    session.add_message_listener(received.append, ids=[0x102])
    session._ingest(columns_only(FrameBatch.from_messages(burst(300))))
    assert len(received) == 60 and all(msg.arbitration_id == 0x102 for msg in received)
    assert session.trace.total == 300 and session.statistics.entries[(0x102, False, True)].count == 60


async def test_batch_listeners_and_live_frames(channel):
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    batches = []
    session.add_batch_listener(batches.append)
    session.start()
    peer = can.Bus(interface='virtual', channel=channel)
    try:
        for msg in burst(2000):
            peer.send(msg)
        assert await wait_until(lambda: session.trace.total == 2000)
        assert sum(map(len, batches)) == 2000
        assert any(len(batch) > SMALL for batch in batches) or len(batches) == 2000
    finally:
        peer.shutdown()
        session.stop()


async def test_recording_runs_on_its_own_thread_and_is_complete_when_stopped(channel, tmp_path):
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    session.start()
    path = tmp_path / 'capture.asc'
    session.start_recording(path)
    peer = can.Bus(interface='virtual', channel=channel)
    try:
        for msg in burst(3000):
            peer.send(msg)
        assert await wait_until(lambda: session.trace.total == 3000)
        session.stop_recording()
        assert session.recording_backlog == 0
        with can.LogReader(path) as reader:
            assert sum(1 for _ in reader) == 3000
    finally:
        peer.shutdown()
        session.stop()
    await asyncio.sleep(0)
