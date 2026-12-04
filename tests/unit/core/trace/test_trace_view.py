import can
import pytest

from can_explorer.core.databases.decoding import DbcDecoder
from can_explorer.core.bus.frame_batch import FrameBatch
from can_explorer.core.bus.frames import Frame
from can_explorer.core.trace.trace_columns import ColumnarTraceStore
from can_explorer.core.trace.trace_store import TraceStore
from can_explorer.core.trace.trace_view import previous_of_id, row_at_time, signal_rows

EXAMPLE_DBC = 'tests/data/example.dbc'


def message(can_id, timestamp, extended=False, error=False):
    return can.Message(
        arbitration_id=can_id, is_extended_id=extended, data=b'\x01', timestamp=timestamp, is_error_frame=error
    )


@pytest.mark.parametrize('columnar', [True, False])
def test_previous_frame_of_an_identifier(columnar):
    store = ColumnarTraceStore(1000) if columnar else TraceStore(1000)
    messages = [message(0x100, 0.0), message(0x200, 0.1), message(0x100, 0.2, extended=True)]
    messages += [message(0x100, 0.3, error=True), message(0x300, 0.4), message(0x100, 0.5)]
    if columnar:
        store.append_batch(FrameBatch.from_messages(messages))
    else:
        for msg in messages:
            store.append(Frame(msg))
    assert previous_of_id(store, 5, 0x100, False) == 0  # Not the extended one, not the error frame
    assert previous_of_id(store, 2, 0x100, True) is None
    assert previous_of_id(store, 5, 0x100, False, lookback=3) is None


def test_signal_rows_with_units_and_value_tables():
    database = DbcDecoder(EXAMPLE_DBC)
    definition = next(m for m in database.messages() if m.name == 'EngineData')
    data = definition.encode({'EngineSpeed': 1500, 'CoolantTemp': 90, 'GearPosition': 2}, strict=False)
    rows = dict(signal_rows(database, can.Message(arbitration_id=definition.frame_id, is_extended_id=False, data=data)))
    assert rows['EngineSpeed'].startswith('1500') and rows['GearPosition'] == 'Second'
    assert signal_rows(database, can.Message(arbitration_id=0x7FF, is_extended_id=False)) == []
    assert signal_rows(None, can.Message()) == []


def test_row_at_time():
    times = [1.0, 2.0, 2.0, 3.0, None]
    assert row_at_time(4, times.__getitem__, 2.5) == 2
    assert row_at_time(4, times.__getitem__, 0.5) == 0
    assert row_at_time(4, times.__getitem__, 9.0) == 3
    assert row_at_time(0, times.__getitem__, 1.0) == -1


def test_signal_names_are_fixed_per_message():
    from can_explorer.core.trace.trace_view import signal_names, signal_values

    database = DbcDecoder(EXAMPLE_DBC)
    definition = next(m for m in database.messages() if m.name == 'EngineData')
    msg = can.Message(arbitration_id=definition.frame_id, is_extended_id=False, data=bytes(8))
    assert signal_names(database, msg) == [signal.name for signal in definition.signals]
    assert set(signal_values(database, msg)) == set(signal_names(database, msg))
