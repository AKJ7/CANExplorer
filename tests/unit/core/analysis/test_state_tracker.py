import time

import can
import cantools
import numpy as np
import pytest

from can_explorer.core.analysis.state_tracker import (
    MAX_POINTS,
    Band,
    RowSpec,
    StateTracker,
    TrackerError,
    bands,
    edge_times,
    event_columns,
    field_values,
    level_columns,
    measure,
    next_edge,
    nm_states,
    trace_batches,
)
from can_explorer.core.bus.frame_batch import FrameBatch
from can_explorer.core.bus.frames import Frame
from can_explorer.core.databases.decoding import DbcDecoder
from can_explorer.core.reverse.fields import BitField
from can_explorer.core.trace.trace_columns import ColumnarTraceStore
from can_explorer.core.trace.trace_store import TraceStore

EXAMPLE_DBC = 'tests/data/example.dbc'
REVERSE_DBC = 'tests/data/reverse.dbc'


def _frame(timestamp, can_id, data, extended=False, error=False):
    return can.Message(
        timestamp=timestamp,
        arbitration_id=can_id,
        data=bytes(data),
        is_extended_id=extended,
        is_error_frame=error,
        check=False,
    )


def _batch(messages):
    return FrameBatch.from_messages(messages)


def _engine(timestamp, gear, speed=0):
    raw = int(speed / 0.25)
    return _frame(timestamp, 0x100, [raw & 0xFF, raw >> 8, 0, gear, 0, 0, 0, 0])


# Bit fields over payload columns


def test_field_values_match_cantools_for_every_byte_order_and_sign():
    database = cantools.database.load_file(REVERSE_DBC)
    rng = np.random.default_rng(1)
    payloads = rng.integers(0, 256, (200, 8), dtype=np.uint8)
    lengths = np.full(200, 8)
    for message in database.messages:
        for signal in message.signals:
            bit_field = BitField.from_signal(message.frame_id, message.is_extended_frame, signal)
            values, valid = field_values(bit_field, payloads, lengths)
            assert valid.all()
            for value, row in zip(values.tolist(), payloads, strict=True):
                payload = bytearray(row)
                if message.is_multiplexed():
                    payload[0] %= 3  # A page the database defines
                    value = field_values(bit_field, np.array([payload], np.uint8), np.array([8]))[0][0]
                decoded = message.decode(bytes(payload), decode_choices=False, allow_truncated=True)
                if signal.name in decoded:
                    assert value == pytest.approx(float(decoded[signal.name])), (message.name, signal.name)


def test_field_values_mark_short_payloads_invalid():
    bit_field = BitField(0x100, False, 24, 4)
    data = np.zeros((2, 8), np.uint8)
    _, valid = field_values(bit_field, data, np.array([3, 4]))
    assert valid.tolist() == [False, True]


# Edges, bands and measurements


def test_edge_extraction_from_a_known_series():
    times = np.array([0.0, 1.0, 2.0, 3.0, 4.0, 5.0])
    values = np.array([0.0, 0.0, 1.0, 1.0, 0.0, np.nan])
    assert edge_times(times, values).tolist() == [2.0, 4.0, 5.0]
    assert edge_times(times[:1], values[:1]).tolist() == []
    assert edge_times(np.array([0.0, 1.0]), np.array([np.nan, np.nan])).tolist() == []


def test_bands_are_labelled_from_the_value_table():
    times = np.array([0.0, 1.0, 1.5, 3.0])
    values = np.array([0.0, 1.0, 1.0, 2.0])
    labels = {0.0: 'Neutral', 1.0: 'First', 2.0: 'Second'}
    assert bands(times, values, 0.5, 4.0, labels) == [
        Band(0.5, 1.0, 0.0, 'Neutral'),
        Band(1.0, 3.0, 1.0, 'First'),
        Band(3.0, 4.0, 2.0, 'Second'),
    ]
    assert bands(times, values, 0.0, 1.0, {})[0].label == '0'


def test_measurement_between_two_edges():
    edges = np.array([1.0, 2.0, 2.5, 4.0])
    result = measure(edges, 4.0, 2.0)
    assert result.delta == 2.0 and result.edges == 3 and (result.first, result.last) == (2.0, 4.0)
    assert measure(edges, 3.0, 3.5).edges == 0
    assert next_edge(edges, 2.0) == 2.5 and next_edge(edges, 2.0, forward=False) == 1.0
    assert next_edge(edges, 4.0) is None and next_edge(edges, 1.0, forward=False) is None


def test_nm_network_state_from_pdu_times():
    pdus = np.array([1.0, 1.5, 2.0, 10.0, 10.5])
    times, values = nm_states(pdus, 2.0, end=20.0)
    assert times.tolist() == [1.0, 4.0, 10.0, 12.5] and values.tolist() == [1, 0, 1, 0]
    times, values = nm_states(pdus, 2.0, end=11.0)  # Still awake: the timeout has not passed
    assert times.tolist() == [1.0, 4.0, 10.0]


def test_drawing_reductions_are_bounded_by_the_width():
    times = np.linspace(0, 10, 100_000)
    assert event_columns(times, 2.0, 4.0, 100).size == 100
    columns, low, high = level_columns(times, (np.arange(times.size) % 2).astype(float), 0, 10, 50)
    assert columns.size == 50 and low.min() == 0 and high.max() == 1


# Rows fed with frames


def _tracker(path=EXAMPLE_DBC):
    database = DbcDecoder(path)
    return StateTracker(lambda: database)


def test_signal_row_bands_and_measurement_match_the_frames():
    tracker = _tracker()
    gear = tracker.add(RowSpec('signal', 'EngineData.GearPosition'))
    engine = tracker.add(RowSpec('message', 'EngineData'))
    frames = [_engine(t / 10, gear=1 if t >= 10 else 0) for t in range(30)]
    frames[20:] = [_engine(t / 10, gear=2) for t in range(20, 30)]
    tracker.on_batch(_batch(frames))
    assert tracker.labels(gear)[2.0] == 'Second'
    assert tracker.edges(gear).tolist() == [1.0, 2.0]
    assert [band.label for band in bands(*tracker.series(gear), 0, 3, tracker.labels(gear))] == [
        'Neutral',
        'First',
        'Second',
    ]
    assert tracker.measure(gear, 0.5, 2.0).edges == 2
    assert tracker.measure(engine, 0.0, 0.95).edges == 10
    assert tracker.value_at(gear, 1.5) == 'First' and tracker.value_at(engine, 1.5) is None
    assert tracker.next_edge(gear, 1.0) == 2.0


def test_multiplexed_signal_reads_only_its_page():
    tracker = _tracker(REVERSE_DBC)
    row = tracker.add(RowSpec('signal', 'Battery.CellA1'))
    frames = [
        _frame(0.0, 0x600, [0, 0x10, 0x27, 0, 0, 0, 0, 0]),  # Page 0: CellA0
        _frame(0.1, 0x600, [1, 0xE8, 0x03, 0, 0, 0, 0, 0]),  # Page 1: CellA1 = 1.0 V
    ]
    tracker.on_batch(_batch(frames))
    times, values = tracker.series(row)
    assert times.tolist() == [0.1] and values.tolist() == pytest.approx([1.0])


def test_condition_rows_signal_and_frame_conditions():
    tracker = _tracker()
    second = tracker.add(RowSpec('condition', 'EngineData.GearPosition == Second'))
    fast = tracker.add(RowSpec('condition', 'EngineData.EngineSpeed > 1000'))
    negative = tracker.add(RowSpec('condition', '7E8 data[1] == 0x7F'))
    frames = [
        _engine(0.0, 0, speed=800),
        _engine(1.0, 2, speed=1200),
        _frame(1.5, 0x7E8, [0x03, 0x7F, 0x22, 0x31]),
        _frame(2.0, 0x7E8, [0x03, 0x62, 0xF1, 0x90]),
    ]
    tracker.on_batch(_batch(frames))
    assert tracker.series(second)[1].tolist() == [0, 1]
    assert tracker.series(fast)[1].tolist() == [0, 1]
    assert tracker.series(negative)[1].tolist() == [1, 0]
    assert tracker.value_at(second, 1.2) == 'true'


def test_rows_report_problems_instead_of_failing():
    tracker = StateTracker()
    row = tracker.add(RowSpec('signal', 'EngineData.GearPosition'))
    assert 'database' in tracker.problem(row)
    with_database = _tracker()
    fifth = with_database.add(RowSpec('condition', 'EngineData.GearPosition == Fifth'))
    assert 'value table' in with_database.problem(fifth)
    tracker.on_batch(_batch([_engine(0.0, 1)]))  # No matcher: ignored
    with pytest.raises(TrackerError):
        RowSpec('bogus')
    with pytest.raises(TrackerError):
        RowSpec('signal', '')


def test_resolving_again_after_the_database_changes():
    database = [None]
    tracker = StateTracker(lambda: database[0])
    row = tracker.add(RowSpec('signal', 'EngineData.GearPosition'))
    assert tracker.problem(row)
    database[0] = DbcDecoder(EXAMPLE_DBC)
    assert tracker.resolve() == [row] and not tracker.problem(row)
    tracker.on_batch(_batch([_engine(0.0, 1)]), rows=[row])
    assert tracker.value_at(row, 0.0) == 'First'


def test_error_bus_off_and_diagnostics_rows():
    tracker = StateTracker()
    errors = tracker.add(RowSpec('error_frames'))
    bus_off = tracker.add(RowSpec('bus_off'))
    diagnostics = tracker.add(RowSpec('diagnostics', '7E0,7E8'))
    frames = [
        _frame(0.0, 0x004, [0, 0x10, 0, 0, 0, 0, 0, 0], error=True),  # Controller problem
        _frame(1.0, 0x040, [0] * 8, error=True),  # Bus off
        _frame(2.0, 0x7E0, [0x02, 0x10, 0x03]),
        _frame(2.1, 0x7E8, [0x03, 0x7F, 0x10, 0x22]),
        _frame(2.2, 0x7E8, [0x02, 0x50, 0x03]),
    ]
    tracker.on_batch(_batch(frames))
    assert tracker.edges(errors).tolist() == [0.0, 1.0]
    assert tracker.edges(bus_off).tolist() == [1.0]
    assert tracker.series(diagnostics)[1].tolist() == [1.0, 3.0, 2.0]


def test_nm_and_variable_rows():
    tracker = StateTracker()
    nm = tracker.add(RowSpec('nm', '500-5FF', timeout=1.0))
    ignition = tracker.add(RowSpec('variable', 'ignition'))
    gear = tracker.add(RowSpec('variable', 'gear'))
    tracker.on_batch(_batch([_frame(t, 0x510, [0x10, 0]) for t in (0.0, 0.5, 1.0)]))
    tracker.set_variable('ignition', True, 0.2)
    tracker.set_variable('ignition', False, 5.0)
    tracker.set_variable('gear', 'First', 0.3)
    tracker.set_variable('gear', 'Second', 0.4)
    assert tracker.edges(nm).tolist() == [2.0]  # Asleep one timeout after the last PDU
    assert tracker.value_at(nm, 1.5) == 'Awake' and tracker.value_at(nm, 2.5) == 'Bus sleep'
    assert tracker.value_at(ignition, 1.0) == 'true' and tracker.value_at(ignition, 6.0) == 'false'
    assert tracker.value_at(gear, 0.45) == 'Second'


def test_rows_saved_and_restored():
    tracker = _tracker()
    tracker.add(RowSpec('signal', 'EngineData.GearPosition', label='Gear'))
    tracker.add(RowSpec('nm', '', timeout=3.0))
    saved = tracker.to_list()
    assert saved == [
        {'kind': 'signal', 'target': 'EngineData.GearPosition', 'label': 'Gear'},
        {'kind': 'nm', 'timeout': 3.0},
    ]
    other = _tracker()
    assert other.restore(saved + [{'kind': 'nope'}, 'x']) and other.rows == tracker.rows
    other.move(1, 0)
    assert other.rows[0].kind == 'nm'
    other.remove(0)
    assert len(other) == 1 and other.rows[0].title == 'Gear'


@pytest.mark.parametrize('columnar', [True, False])
def test_rows_filled_from_the_trace(columnar):
    store = ColumnarTraceStore(1000, 10_000, None) if columnar else TraceStore(1000, 10_000, None)
    for t in range(50):
        store.append(Frame(_engine(t / 10, gear=t // 20), ''))
    tracker = _tracker()
    row = tracker.add(RowSpec('signal', 'EngineData.GearPosition'))
    for batch in trace_batches(store, chunk=16):
        tracker.on_batch(batch, rows=[row])
    assert tracker.edges(row).tolist() == pytest.approx([2.0, 4.0])


def test_a_ten_minute_full_bus_recording_scrolls_quickly():
    """10 minutes of a full 500 kbit/s bus (~4000 frames/s, 2.4 M frames): taking them in and drawing a window
    must stay far below a frame time per redraw."""
    tracker = _tracker()
    gear = tracker.add(RowSpec('signal', 'EngineData.GearPosition'))
    engine = tracker.add(RowSpec('message', 'EngineData'))
    condition = tracker.add(RowSpec('condition', 'EngineData.EngineSpeed > 1000'))
    rate, seconds = 4000, 600
    total = rate * seconds
    chunk = 200_000
    rng = np.random.default_rng(0)
    for start in range(0, total, chunk):
        count = min(chunk, total - start)
        timestamps = (start + np.arange(count)) / rate
        ids = rng.choice(np.array([0x100, 0x200, 0x300, 0x400], np.uint32), count)
        data = np.zeros((count, 8), np.uint8)
        data[:, 3] = (timestamps // 7 % 3).astype(np.uint8)
        data[:, 1] = (timestamps // 3 % 32).astype(np.uint8)
        batch = FrameBatch(
            timestamps,
            ids,
            np.zeros(count, np.uint8),
            np.full(count, 8, np.uint8),
            np.full(count, 8, np.uint8),
            data,
        )
        tracker.on_batch(batch)
    assert len(tracker.series(engine)[0]) <= MAX_POINTS
    deadline = time.perf_counter() + 30.0  # Generous for slow CI; the loop below takes well under a second
    started = time.perf_counter()
    for step in range(100):
        start = step * 5.5
        end = start + 60.0
        for row in (gear, condition):
            times, values = tracker.series(row)
            bands(times, values, start, end, tracker.labels(row))
            level_columns(times, values, start, end, 1200)
        event_columns(tracker.series(engine)[0], start, end, 1200)
        tracker.measure(gear, start, end)
        assert time.perf_counter() < deadline
    assert (time.perf_counter() - started) / 100 < 0.1  # Each redraw well under 100 ms
