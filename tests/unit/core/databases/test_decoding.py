import can
import pytest

from can_explorer.core.databases.decoding import DbcDecoder, FrameDecoder
from can_explorer.core.bus.frames import Frame
from can_explorer.core.protocols import PROTOCOL_DECODERS, create_protocol_decoder


@pytest.fixture
def dbc(data_dir):
    return DbcDecoder(data_dir / 'example.dbc')


def test_decodes_standard_frame(dbc):
    msg = can.Message(arbitration_id=0x100, is_extended_id=False, data=bytes([0x00, 0x10, 90, 2, 0, 0, 0, 0]))
    assert dbc.describe(msg) == 'EngineData: EngineSpeed=1024 rpm, CoolantTemp=50 degC, GearPosition=Second'
    assert dbc.decode(msg)['CoolantTemp'] == 50


def test_decodes_extended_frame(dbc):
    msg = can.Message(arbitration_id=0x18FEF1FE, data=bytes([0, 0x00, 0x30, 0, 0, 0, 0, 0]))
    assert dbc.describe(msg) == 'VehicleSpeed: WheelSpeed=48 km/h'


def test_unknown_or_mismatched_frames(dbc):
    assert dbc.describe(can.Message(arbitration_id=0x555, is_extended_id=False)) is None
    assert dbc.describe(can.Message(arbitration_id=0x100, is_extended_id=True, data=bytes(8))) is None


def test_frame_decoder_combines_protocol_and_database(dbc):
    decoder = FrameDecoder(create_protocol_decoder('J1939'))
    msg = can.Message(arbitration_id=0x18FEF1FE, data=bytes([0, 0x00, 0x30, 0, 0, 0, 0, 0]))
    frame = Frame(msg, decoder.describe(msg))
    assert frame.info == 'PGN 0x0FEF1 CCVS1 SA=0xFE DA=0xFF P6'
    assert decoder.full_description(frame) == frame.info
    decoder.database = dbc
    expected = 'PGN 0x0FEF1 CCVS1 SA=0xFE DA=0xFF P6 | VehicleSpeed: WheelSpeed=48 km/h'
    assert decoder.full_description(frame) == expected
    assert frame.details[1] == expected
    decoder.database = None  # Invalidates the cached description
    assert decoder.full_description(frame) == frame.info
    assert decoder.describe(can.Message(is_error_frame=True)) == 'error frame'  # Decoded by the bus health module


def test_database_signal_listing(dbc):
    keys = [signal.key for signal in dbc.signals()]
    assert keys == [
        'EngineData.EngineSpeed',
        'EngineData.CoolantTemp',
        'EngineData.GearPosition',
        'VehicleSpeed.WheelSpeed',
    ]
    assert dbc.signals()[0].unit == 'rpm'


def test_protocol_registry():
    assert create_protocol_decoder('Raw') is None
    for name in PROTOCOL_DECODERS:
        decoder = create_protocol_decoder(name)
        assert decoder is None or decoder.name == name
    with pytest.raises(ValueError):
        create_protocol_decoder('Unknown')


def test_signal_value_matches_names_and_numbers():
    from cantools.database.namedsignalvalue import NamedSignalValue

    from can_explorer.core.databases.decoding import signal_value_matches

    fresh = NamedSignalValue(0, 'fresh water')
    assert signal_value_matches(fresh, 'fresh water') and signal_value_matches(fresh, 0)
    assert not signal_value_matches(fresh, 'gray waste') and not signal_value_matches(fresh, 1)
    assert signal_value_matches(2, 2) and signal_value_matches(2, 2.0) and signal_value_matches(1.5, 1.5)
    assert signal_value_matches(1, True) and not signal_value_matches(0, True)
    assert signal_value_matches(3, '3')  # A number named in text
    assert not signal_value_matches(None, 0) and not signal_value_matches(0, None)
    assert not signal_value_matches('text', 1)
