import can
import numpy as np
import pytest

from can_explorer.core.bus.frames import Frame
from can_explorer.core.trace.store import IdStatistics, TraceBuffer


def frame(can_id, data, timestamp=0.0, rx=True):
    return Frame(can.Message(arbitration_id=can_id, is_extended_id=False, data=data, timestamp=timestamp, is_rx=rx))


def test_trace_buffer_is_bounded_and_drains():
    buffer = TraceBuffer(3)
    for i in range(5):
        buffer.append(frame(i, b''))
    assert [f.message.arbitration_id for f in buffer] == [2, 3, 4]
    assert buffer.total == 5
    assert [f.message.arbitration_id for f in buffer.drain()] == [2, 3, 4]
    assert buffer.drain() == []


def test_statistics_track_count_cycle_and_changes():
    statistics = IdStatistics()
    statistics.update(frame(0x10, b'\x01\x02', timestamp=1.0))
    assert statistics.drain_changes() == (True, {(0x10, False, True)})
    statistics.update(frame(0x10, b'\x01\x03\x04', timestamp=1.25))
    added, changed = statistics.drain_changes()
    assert not added and changed == {(0x10, False, True)}
    entry = statistics.entries[(0x10, False, True)]
    assert entry.count == 2
    assert entry.cycle_time == 0.25
    assert entry.changed == (False, True, True)


def test_statistics_separate_directions():
    statistics = IdStatistics()
    statistics.update(frame(0x10, b'', rx=True))
    statistics.update(frame(0x10, b'', rx=False))
    assert len(statistics.entries) == 2


def test_statistics_keep_at_most_the_limit_and_count_the_others():
    from can_explorer.core.bus.frame_batch import FrameBatch
    from can_explorer.core.trace.store import OTHER_KEY

    statistics = IdStatistics(max_identifiers=100)
    statistics.update(frame(0x7FF, b'\x01'))
    messages = [
        can.Message(arbitration_id=0x18000000 + i, is_extended_id=True, data=b'\x00', timestamp=i) for i in range(500)
    ]
    statistics.update_batch(FrameBatch.from_messages(messages))
    for msg in messages[:10]:
        statistics.update(Frame(msg))
    assert len(statistics.entries) == 100 and statistics.other_frames == 401 + 10 - 10  # 10 of the 99 kept again
    added, changed = statistics.drain_changes()
    assert added and OTHER_KEY in changed
    assert statistics.entries[(0x18000000, True, True)].count == 2
    assert (0x18000000 + 300, True, True) not in statistics.entries


def test_statistics_long_payloads_and_frame_identity():
    statistics = IdStatistics()
    statistics.update(Frame(can.Message(arbitration_id=0x10, is_fd=True, data=bytes(range(64)), timestamp=1.0)))
    statistics.update(Frame(can.Message(arbitration_id=0x10, is_fd=True, data=bytes(range(1, 13)), timestamp=1.5)))
    entry = statistics.entries[(0x10, True, True)]
    assert bytes(entry.previous_data) == bytes(range(64)) and bytes(entry.last.message.data) == bytes(range(1, 13))
    assert entry.last is entry.last  # Rebuilt once, then cached while unchanged
    assert entry.changed == (True,) * 12
    assert entry.cycle_time == 0.5 and entry.last.message.is_fd
    statistics.clear()
    assert len(statistics.entries) == 0 and statistics.other_frames == 0


def test_statistics_memory_per_identifier_is_small():
    import tracemalloc

    from can_explorer.core.bus.frame_batch import FrameBatch

    statistics = IdStatistics()
    messages = [
        can.Message(arbitration_id=0x18000000 + i, is_extended_id=True, data=bytes(8), timestamp=i, channel='can0')
        for i in range(20_000)
    ]
    batches = [FrameBatch.from_messages(messages[i : i + 2000]) for i in range(0, 20_000, 2000)]
    for batch in batches:
        assert len(batch.id) == 2000  # Columns built before measuring
    tracemalloc.start()
    for batch in batches:
        statistics.update_batch(batch)
        statistics.drain_changes()  # As the GUI does every 33 ms
    used = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    print(f'{used / 20_000:.0f} bytes per identifier')
    assert len(statistics.entries) == 20_000 and used / 20_000 < 330  # Was ~1 500 bytes with an object per entry


def test_previous_long_payload_is_replaced_by_a_short_one():
    statistics = IdStatistics()
    for data in (bytes(range(64)), b'\x01\x02', b'\x03'):
        statistics.update(Frame(can.Message(arbitration_id=0x10, is_fd=True, data=data)))
    assert bytes(statistics.entries[(0x10, True, True)].previous_data) == b'\x01\x02'


def test_interval_statistics_cover_every_interval_of_a_batch():
    from can_explorer.core.bus.frame_batch import FrameBatch

    statistics = IdStatistics()
    times = [0.0, 0.010, 0.020, 0.035, 0.045]  # Intervals 10, 10, 15, 10 ms
    messages = [
        can.Message(arbitration_id=0x100, is_extended_id=False, data=bytes(8), timestamp=t, is_rx=True) for t in times
    ]
    messages += [
        can.Message(arbitration_id=0x200, is_extended_id=False, data=bytes(2), timestamp=t, is_rx=True)
        for t in range(40)
    ]
    statistics.update_batch(FrameBatch.from_messages(messages))  # Over the small-batch size: vectorised
    entry = statistics.entries[(0x100, False, True)]
    assert entry.cycle_min == pytest.approx(0.010, abs=1e-6) and entry.cycle_max == pytest.approx(0.015, abs=1e-6)
    assert entry.cycle_mean == pytest.approx(0.01125)
    assert entry.jitter == pytest.approx(np.std([0.010, 0.010, 0.015, 0.010]))
    assert entry.first_seen == 0.0
    # The interval from the last frame so far to the next batch's first counts as well
    statistics.update(frame(0x100, bytes(8), timestamp=0.105))
    entry = statistics.entries[(0x100, False, True)]
    assert entry.cycle_max == pytest.approx(0.060, abs=1e-6) and entry.cycle_time == pytest.approx(0.060)
    single = IdStatistics()
    single.update(frame(0x7, b'', timestamp=5.0))
    only = single.entries[(0x7, False, True)]
    assert only.cycle_min is None and only.jitter is None and only.first_seen == 5.0


def test_bus_bits_per_identifier():
    statistics = IdStatistics()
    statistics.update(frame(0x100, bytes(8)))
    statistics.update(frame(0x100, bytes(8), timestamp=0.01))
    fd = can.Message(
        arbitration_id=0x300, is_extended_id=False, is_fd=True, bitrate_switch=True, data=bytes(64), is_rx=True
    )
    statistics.update(Frame(fd))
    assert statistics.entries[(0x100, False, True)].bits == (2 * 111, 0.0)
    assert statistics.entries[(0x300, False, True)].bits == (30, 30 + 512)
    nominal, data = statistics.bus_bits()
    assert nominal.sum() == 2 * 111 + 30 and data.sum() == 542
    assert statistics.newest_time == 0.01
