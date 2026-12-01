import gc
import random

import can
import pytest

from can_explorer.core.filters import MessageFilter
from can_explorer.core.frames import Frame
from can_explorer.core.trace_columns import STAGE_FRAMES, ColumnarTraceStore
from can_explorer.core.trace_store import PAGE_FRAMES, SPILL_CHUNK, TraceStore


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
