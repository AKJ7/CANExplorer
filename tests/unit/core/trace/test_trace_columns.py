import gc
import random

import can
import pytest

from can_explorer.core.trace.filters import MessageFilter
from can_explorer.core.bus.frames import Frame
from can_explorer.core.trace.trace_columns import STAGE_FRAMES, ColumnarTraceStore
from can_explorer.core.trace.trace_store import PAGE_FRAMES, SPILL_CHUNK, TraceStore


def frame(index, **kwargs):
    defaults = dict(arbitration_id=index % 0x800, data=index.to_bytes(4, 'little'), timestamp=index * 1e-3)
    return Frame(can.Message(**{**defaults, **kwargs}), f'info {index}')


def random_frames(count, seed=1):
    rng = random.Random(seed)
    frames = []
    for i in range(count):
        extended = rng.random() < 0.3
        fd = rng.random() < 0.2
        frames.append(
            frame(
                i,
                arbitration_id=rng.randrange(0x20000000 if extended else 0x800),
                is_extended_id=extended,
                is_fd=fd,
                is_rx=rng.random() < 0.8,
                data=bytes(
                    rng.randrange(256) for _ in range(rng.choice([0, 3, 8, 12, 64]) if fd else rng.randrange(9))
                ),
            )
        )
    return frames


def same(a: Frame, b: Frame, check_channel=True) -> bool:
    return (
        a.info == b.info
        and a.message.timestamp == b.message.timestamp
        and a.message.equals(b.message, timestamp_delta=None, check_channel=check_channel)
    )


def test_frames_come_back_exactly_with_channel_and_fd_data():
    frames = random_frames(3 * STAGE_FRAMES)
    for i, item in enumerate(frames):
        item.message.channel = f'can{i % 3}'
    store = ColumnarTraceStore(10 * STAGE_FRAMES)
    for item in frames:
        store.append(item)
    assert len(store) == len(frames)
    assert all(same(a, b) for a, b in zip(frames, store, strict=True))
    assert all(same(store.get(i), frames[i]) for i in (0, STAGE_FRAMES, len(frames) - 1))


def test_staged_frames_are_returned_as_appended():
    store = ColumnarTraceStore(100)
    item = frame(0)
    store.append(item)
    assert store.get(0) is item  # Not written to the columns yet
    assert len(store) == 1 and same(store.get(0), item)  # Reading writes it


def test_read_frames_keep_their_identity_while_cached():
    store = ColumnarTraceStore(10_000)
    for i in range(3 * PAGE_FRAMES):
        store.append(frame(i))
    shown = store.get(PAGE_FRAMES + 5)
    shown.details = (1, 'decoded')
    assert store.get(PAGE_FRAMES + 5) is shown and store.get(PAGE_FRAMES + 5).details == (1, 'decoded')


def test_a_partly_filled_page_grows_with_new_frames():
    store = ColumnarTraceStore(10_000)
    store.append(frame(0))
    assert store.get(0).info == 'info 0' and store.get(1) is None
    for i in range(1, 10):
        store.append(frame(i))
    assert [store.get(i).info for i in range(10)] == [f'info {i}' for i in range(10)]


def test_pages_starting_before_the_oldest_frame_stay_aligned():
    store = ColumnarTraceStore(PAGE_FRAMES + 10)
    for i in range(2 * PAGE_FRAMES + 3):
        store.append(frame(i))
    first = store.first
    assert first % PAGE_FRAMES and store.get(first - 1) is None
    assert store.get(first).info == f'info {first}' and store.get(first + 1).info == f'info {first + 1}'


def test_columns_grow_and_wrap_around():
    store = ColumnarTraceStore(10_000)  # The columns start smaller than that
    for i in range(25_000):
        store.append(frame(i))
    assert store.first == 15_000 and len(store) == 10_000
    assert [f.info for f in store.iter_from(24_998)] == ['info 24998', 'info 24999']
    assert store.get(15_000).info == 'info 15000'


@pytest.mark.parametrize('text', ['100-1FF', '!0-100 ext', 'rx fd', 'tx std 0-7FF', 'std ext', 'rx tx', '1-2 !1'])
def test_filtering_the_columns_matches_the_filter(tmp_path, text):
    message_filter = MessageFilter.parse(text)
    frames = random_frames(3 * SPILL_CHUNK)
    columnar = ColumnarTraceStore(SPILL_CHUNK // 2, 10 * SPILL_CHUNK, tmp_path)  # Most frames on disk
    objects = TraceStore(SPILL_CHUNK // 2, 10 * SPILL_CHUNK, tmp_path)
    for item in frames:
        columnar.append(item)
        objects.append(item)
    assert columnar.disk_frames > 0
    expected = [i for i, f in enumerate(frames) if message_filter.matches(f.message)]
    assert list(columnar.matching_indices(message_filter, 0)) == expected
    assert list(objects.matching_indices(message_filter, 0)) == expected
    assert list(columnar.matching_indices(message_filter, 5000)) == [i for i in expected if i >= 5000]


def test_retained_frames_are_not_tracked_by_the_garbage_collector():
    store = ColumnarTraceStore(50_000)
    before = len(gc.get_objects())
    for i in range(50_000):
        store.append(frame(i))
    len(store)  # Writes the staged frames
    gc.collect()
    assert len(gc.get_objects()) - before < 1_000  # An object store would keep 50k frames and messages


# Phase 3: rows of 24 bytes, the payload arena, the text table, compressed chunks, the memory budget


def odd_frames(count, seed=2):
    """Frames whose data does not follow from their DLC, mixed with FD and remote frames."""
    rng = random.Random(seed)
    frames = []
    for i in range(count):
        kind = i % 5
        if kind == 0:
            msg = can.Message(arbitration_id=i % 0x800, is_extended_id=False, dlc=8, data=b'\x01', check=False)
        elif kind == 1:
            msg = can.Message(arbitration_id=0x100, is_extended_id=False, is_remote_frame=True, dlc=6)
        elif kind == 2:
            msg = can.Message(arbitration_id=0x200, is_fd=True, data=bytes(rng.randrange(256) for _ in range(48)))
        elif kind == 3:
            msg = can.Message(arbitration_id=0x300, is_extended_id=False, dlc=13, data=bytes(8), check=False)
        else:
            msg = can.Message(arbitration_id=0x400, is_extended_id=False, data=bytes([i % 256] * 8))
        msg.timestamp = 1700000000.0 + i * 1e-4
        frames.append(Frame(msg, f'text {i % 7}' if i % 3 else ''))
    return frames


def test_rows_take_24_bytes_and_odd_payloads_come_back_exactly():
    frames = odd_frames(5000)
    store = ColumnarTraceStore(10_000)
    for item in frames:
        store.append(item)
    assert all(same(a, b) for a, b in zip(frames, store, strict=True))
    row = sum(
        getattr(store, name).itemsize * (8 if name == '_data' else 1)
        for name in ('_timestamp', '_id', '_flags', '_dlc', '_channel', '_data')
    )
    assert row == 24 and store._info is not None and len(store._texts) == 8  # The 7 distinct texts and ''


def test_the_arena_survives_wrapping_and_growing():
    store = ColumnarTraceStore(300)  # A ring: payloads of dropped rows are freed
    frames = [
        Frame(can.Message(arbitration_id=i % 0x800, is_fd=True, data=bytes([i % 256]) * 64, timestamp=i))
        for i in range(5000)
    ]
    for item in frames:
        store.append(item)
    assert len(store) == 300 and all(same(a, b) for a, b in zip(frames[-300:], store, strict=True))
    assert len(store._arena) <= 4 * 300 * 65  # Bounded by the rows kept, not the frames seen


@pytest.mark.parametrize('history', [5 * SPILL_CHUNK, 50 * SPILL_CHUNK])
def test_compressed_chunks_in_memory_keep_frames_exactly(history):
    frames = odd_frames(4 * SPILL_CHUNK) + random_frames(3 * SPILL_CHUNK)
    for i, item in enumerate(frames):
        item.message.timestamp = 1700000000.0 + i * 1e-4 + (i % 13) * 1e-7
        item.message.channel = f'can{i % 2}'
    store = ColumnarTraceStore(SPILL_CHUNK, history, None, memory_budget=1 << 30, disk=False)
    for item in frames:
        store.append(item)
    tiers = store.storage()
    assert tiers['warm_frames'] > 0 and tiers['disk_frames'] == 0 and not store._files
    retained = frames[-len(store) :]
    assert len(store) == min(len(frames), history)
    assert all(same(a, b) for a, b in zip(retained, store, strict=True))
    for chunk in store._chunks:
        chunk.settle(wait=True)
    store._decoded.clear()
    assert all(same(a, b) for a, b in zip(retained, store, strict=True))  # From the compressed blobs


def test_the_memory_budget_moves_chunks_to_disk_or_drops_them(tmp_path):
    frames = random_frames(12 * SPILL_CHUNK)
    spilled = ColumnarTraceStore(SPILL_CHUNK, 100 * SPILL_CHUNK, tmp_path, memory_budget=60_000)
    dropped = ColumnarTraceStore(SPILL_CHUNK, 100 * SPILL_CHUNK, None, memory_budget=60_000, disk=False)
    for item in frames:
        spilled.append(item)
        dropped.append(item)
    tiers = spilled.storage()
    assert tiers['disk_frames'] > 0 and tiers['warm_bytes'] <= 60_000 + 100_000
    assert len(spilled) == len(frames) and all(same(a, b) for a, b in zip(frames, spilled, strict=True))
    tiers = dropped.storage()
    assert tiers['disk_frames'] == 0 and len(dropped) < len(frames) and tiers['warm_bytes'] <= 60_000 + 100_000
    assert all(same(a, b) for a, b in zip(frames[-len(dropped) :], dropped, strict=True))


def test_filters_skip_chunks_that_cannot_match():
    store = ColumnarTraceStore(SPILL_CHUNK, 100 * SPILL_CHUNK, None, memory_budget=1 << 30, disk=False)
    for i in range(10 * SPILL_CHUNK):
        can_id = 0x7FF if i == 5 else 0x100 + i % 16  # 0x7FF only in the first chunk
        store.append(frame(i, arbitration_id=can_id, is_extended_id=False))
    for chunk in store._chunks:
        chunk.settle(wait=True)
    store._decoded.clear()
    assert list(store.matching_indices(MessageFilter.parse('7FF'), 0)) == [5]
    assert len(store._decoded) == 0 and len(store._indices) == 1  # Only the index of the chunk with 0x7FF was read
    assert list(store.matching_indices(MessageFilter.parse('fd'), 0)) == []


def test_batches_read_across_tiers(tmp_path):
    frames = random_frames(6 * SPILL_CHUNK)
    store = ColumnarTraceStore(SPILL_CHUNK, 100 * SPILL_CHUNK, tmp_path, memory_budget=50_000)
    for item in frames:
        store.append(item)
    start = SPILL_CHUNK // 2
    batch = store.batch(start, store.total - 10)
    assert len(batch) == store.total - 10 - start
    assert all(same(Frame(m, t), f) for m, t, f in zip(batch.messages, batch.info, frames[start:-10], strict=True))


def test_the_text_table_keeps_only_texts_in_use(monkeypatch):
    from can_explorer.core.trace import trace_columns

    monkeypatch.setattr(trace_columns, 'TEXT_TABLE_MIN', 100)
    store = ColumnarTraceStore(50)
    for i in range(5000):
        store.append(frame(i))  # Every frame has its own text
    assert len(store) == 50 and len(store._texts) <= 2 * store._size + 1
    assert [f.info for f in store] == [f'info {i}' for i in range(4950, 5000)]
