import cantools
import pytest

from can_explorer.core.bench.interactive_generator import GeneratorRow, GeneratorRowError, database_messages
from can_explorer.core.bench.restbus import checksum
from can_explorer.core.databases.decoding import DbcDecoder

EXAMPLE_DBC = 'tests/data/example.dbc'
REVERSE_DBC = 'tests/data/reverse.dbc'


def _message(path, name):
    return cantools.database.load_file(path).get_message_by_name(name)


def test_signal_edits_produce_the_expected_bytes():
    row = GeneratorRow(_message(EXAMPLE_DBC, 'EngineData'))
    row.set_value('EngineSpeed', '1000')  # 1000 rpm / 0.25 = 4000 = 0x0FA0
    row.set_value('GearPosition', 'Second')  # By value-table text
    row.set_value('CoolantTemp', '20')  # 20 °C + 40 = 60 = 0x3C
    # Unused bits are padded with ones, as the restbus sends them
    assert row.preview() == bytes([0xA0, 0x0F, 0x3C, 0xF2, 0xFF, 0xFF, 0xFF, 0xFF])
    assert row.next_frame().data == row.preview() and row.next_frame().arbitration_id == 0x100
    fields = {field.name: field for field in row.fields()}
    assert fields['GearPosition'].value == 'Second' and fields['GearPosition'].choices == ['Neutral', 'First', 'Second']
    assert fields['EngineSpeed'].unit == 'rpm' and not fields['EngineSpeed'].computed
    row.set_value('GearPosition', '1')  # Or by number
    assert row.preview()[3] & 0x0F == 1


def test_invalid_values_are_refused():
    row = GeneratorRow(_message(EXAMPLE_DBC, 'EngineData'))
    with pytest.raises(GeneratorRowError, match='outside'):
        row.set_value('EngineSpeed', '20000')
    with pytest.raises(GeneratorRowError, match='Neutral'):
        row.set_value('GearPosition', 'Fifth')
    with pytest.raises(GeneratorRowError, match='no signal'):
        row.set_value('Nope', '1')
    with pytest.raises(GeneratorRowError):
        row.set_cycle(0)
    with pytest.raises(GeneratorRowError):
        row.set_burst(0)


def test_counters_count_and_checksums_are_computed_per_frame():
    row = GeneratorRow(_message(REVERSE_DBC, 'Powertrain'))
    assert row.counters == ['Counter']  # Found by its name, as by the restbus
    row.set_role('Checksum', 'checksum', 'xor')
    row.set_value('Gear', '3')
    frames = [row.next_frame().data for _ in range(17)]
    assert [(frame[1] & 0x0F) for frame in frames] == list(range(16)) + [0]  # 4-bit counter wraps
    for frame in frames:
        assert frame[0] == checksum('xor', bytes(frame[1:]))
    fields = {field.name: field for field in row.fields()}
    assert fields['Counter'].computed and fields['Checksum'].role == 'checksum'
    with pytest.raises(GeneratorRowError, match='whole byte'):
        row.set_role('Gear', 'checksum')
    with pytest.raises(GeneratorRowError, match='Unknown role'):
        row.set_role('Gear', 'magic')


def test_multiplexed_messages_are_edited_by_page():
    row = GeneratorRow(_message(REVERSE_DBC, 'Battery'))
    assert row.multiplexer == 'CellGroup' and row.pages == [0, 1, 2] and row.page == 0
    assert [field.name for field in row.fields()] == ['CellGroup', 'CellA0', 'CellB0', 'Temperature']
    row.set_page(1)
    assert [field.name for field in row.fields()] == ['CellGroup', 'CellA1', 'CellB1', 'Temperature']
    row.set_value('CellA1', '1.0')  # 1000 mV raw
    frame = row.next_frame().data
    assert frame[0] == 1 and frame[1:3] == (1000).to_bytes(2, 'little')
    assert row.next_frame().data[0] == 1  # The page stays
    with pytest.raises(GeneratorRowError, match='no page'):
        row.set_page(7)
    with pytest.raises(GeneratorRowError, match='multiplexer'):
        row.set_value('CellGroup', '2')


def test_rows_saved_and_restored():
    messages = database_messages(DbcDecoder(REVERSE_DBC))
    row = GeneratorRow(next(message for message in messages if message.name == 'Battery'), 'Cells')
    row.set_page(2)
    row.set_value('CellA2', '3.3')
    row.set_cycle(50)
    row.set_burst(5)
    row.key = 'F6'
    saved = row.to_dict()
    assert saved == {
        'message': 'Battery',
        'label': 'Cells',
        'values': {'CellA2': 3.3},
        'page': 2,
        'cycle_ms': 50,
        'key': 'F6',
        'burst': 5,
    }
    restored = GeneratorRow.from_dict(messages, saved)
    assert restored.to_dict() == saved and restored.preview() == row.preview()
    with pytest.raises(GeneratorRowError, match='No message'):
        GeneratorRow.from_dict(messages, {'message': 'Nope'})
    assert database_messages(None) == []
