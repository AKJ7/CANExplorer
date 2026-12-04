import can
import numpy as np

from can_explorer.core.databases.decoding import DbcDecoder
from can_explorer.core.analysis.signal_analysis import (
    alignment_offset,
    latest_match,
    limit_violations,
    outside_now,
    read_overlay,
    signal_reader,
    state_segments,
    xy_pairs,
)

EXAMPLE_DBC = 'tests/data/example.dbc'


def test_state_segments_merge_equal_values():
    assert state_segments(np.array([0, 1, 2, 3.0]), np.array([1, 1, 2, np.nan]), 5.0) == [(0, 2, 1.0), (2, 3, 2.0)]
    assert state_segments(np.array([0.0]), np.array([4.0]), 2.0) == [(0.0, 2.0, 4.0)]


def test_limit_violations():
    times = np.array([0, 1, 2, 3, 4.0])
    values = np.array([5, 12, 13, 5, -1.0])
    assert limit_violations(times, values, 0, 10, 6.0) == [(1.0, 3.0), (4.0, 6.0)]
    assert limit_violations(times, values, None, None, 6.0) == []
    assert outside_now(11, None, 10) and not outside_now(None, 0, 1)


def test_xy_pairs_hold_values():
    xs, ys = xy_pairs(np.array([0, 2.0]), np.array([10, 20.0]), np.array([1, 3.0]), np.array([1, 2.0]))
    assert xs.tolist() == [10, 20, 20] and ys.tolist() == [1, 1, 2]
    xs, _ = xy_pairs(np.array([0, 2.0]), np.array([10, 20.0]), np.array([1, 3.0]), np.array([1, 2.0]), start=2.5)
    assert xs.tolist() == [20]


def test_overlay_aligned_on_a_trigger():
    database = DbcDecoder(EXAMPLE_DBC)
    definition = next(m for m in database.messages() if m.name == 'EngineData')

    def engine(speed, timestamp):
        data = definition.encode({'EngineSpeed': speed, 'CoolantTemp': 0, 'GearPosition': 0}, strict=False)
        return can.Message(arbitration_id=definition.frame_id, is_extended_id=False, data=data, timestamp=timestamp)

    log = [engine(0, 100.0), engine(500, 100.5), engine(3000, 101.0), engine(1000, 102.0)]
    readers = {'EngineData.EngineSpeed': signal_reader('EngineData.EngineSpeed', database, {}, {})}
    overlay = read_overlay('log.asc', readers, 'EngineData.EngineSpeed > 2000', database, messages=log)
    assert overlay.start == 100.0 and overlay.trigger == 101.0 and overlay.frames == 4
    times, values = overlay.series['EngineData.EngineSpeed']
    assert times.tolist() == [100.0, 100.5, 101.0, 102.0] and values[2] == 3000
    live_trigger = latest_match(
        [engine(2500, 7.0), engine(100, 8.0), engine(2600, 9.0)], 'EngineData.EngineSpeed > 2000', database
    )
    assert live_trigger == 9.0
    offset = alignment_offset(overlay, live_trigger, 5.0)
    assert offset == -92.0 and overlay.shifted(offset)['EngineData.EngineSpeed'][0][2] == 9.0
    assert alignment_offset(overlay, None, 5.0) == -95.0  # Start onto start without a live trigger
