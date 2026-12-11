"""RV-C: the generated DGN table, the decoder (values worked out by hand from the table's scalings), J1939 transport
reassembly, the generated DBC (matched by PGN, whatever the source address) and the RV simulation example."""

import uuid
from pathlib import Path

import can
import cantools

from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.databases.decoding import open_signal_database
from can_explorer.core.protocols import PROTOCOL_DECODERS, create_protocol_decoder
from can_explorer.core.protocols.rvc import NOT_AVAILABLE, RvcDecoder, decode_dgn, dgn_table, lookup, to_dbc
from can_explorer.scripting import ScriptRuntime
from tests.unit.waiting import wait_until

EXAMPLES = Path(__file__).resolve().parents[4] / 'examples'


def _frame(dgn: int, data, source: int = 0x42, priority: int = 6) -> can.Message:
    return can.Message(arbitration_id=(priority << 26) | (dgn << 8) | source, data=bytes(data), is_extended_id=True)


def _fields(dgn: int, data) -> dict:
    return {item.name: item.text() for item in decode_dgn(dgn, bytes(data))}


def test_the_table_is_complete_and_registered():
    table = dgn_table()
    assert len(table) == 204
    assert table[0x1FFFD]['name'] == 'DC_SOURCE_STATUS_1'
    assert RvcDecoder.name in PROTOCOL_DECODERS
    assert isinstance(create_protocol_decoder('RV-C'), RvcDecoder)


def test_dc_source_status():
    # 0x0108 · 0.05 V = 13.2 V; 0x7735_B000 (2 000 007 168) · 0.001 A − 2 000 000 A = 7.168 A; instance 1, priority 100
    fields = _fields(0x1FFFD, [0x01, 100, 0x08, 0x01, 0x00, 0xB0, 0x35, 0x77])
    assert fields == {
        'instance': '1 (main house battery bank)',
        'device priority': 'inverter charger',
        'dc voltage': '13.2 V',
        'dc current': '7.168 A',
    }


def test_temperatures_percentages_and_unavailable_fields():
    # Thermostat: fan speed 0xC8 · 0.5 = 100 %; setpoints 0x2490 · 0.03125 − 273 = 19.5 °C and 0x2510 → 23.5 °C
    fields = _fields(0x1FFE2, [0x01, 0x01, 0xC8, 0x90, 0x24, 0x10, 0x25, 0xFF])
    assert fields['operating mode'] == 'cool'
    assert fields['fan speed'] == '100 %'
    assert fields['setpoint temp heat'] == '19.5 °C'
    assert fields['setpoint temp cool'] == '23.5 °C'
    # All bits set: not available
    assert _fields(0x1FFE2, [0x01, 0x01, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])['fan speed'] == NOT_AVAILABLE


def test_bit_fields_use_their_binary_value_tables():
    # DC_DIMMER_STATUS_3 byte 3: lock status bits 0-1 = 01 (locked), overcurrent bits 2-3 = 00, the rest 11
    fields = _fields(0x1FEDA, [0x02, 0xFF, 0x64, 0b11110001, 0xFF, 0xFF, 0xFF, 0xFF])
    assert fields['lock status'] == 'load is locked'
    assert fields['overcurrent status'] == 'load is not in overcurrent'
    assert fields['enable status'] == 'enable status is unavailable or not supported'
    assert fields['operating status (brightness)'] == '50 %'


def test_alias_fields_are_replaced_by_the_dgns_own_bit_fields():
    # ATS_AC_STATUS_1 splits byte 0 of the shared AC status into instance (bits 0-2) and other fields
    names = [parameter['name'] for parameter in dgn_table()[0x1FFAD]['parameters']]
    assert names.count('instance') == 1 and 'rms voltage' in names
    assert _fields(0x1FFAD, [0b0000_0011, 0x60, 0x09, 0, 0, 0, 0, 0])['instance'] == '3'


def test_fields_without_a_published_scaling_stay_raw():
    fields = _fields(0x1FFB7, [0x00, 50, 100, 0x4B, 0x00, 0x96, 0x00, 0xFF])  # TANK_STATUS
    assert fields['instance'] == '0 (fresh water)'
    assert fields['absolute level'] == '75 (raw, liter)'


def test_decoder_output_and_unknown_dgns():
    decoder = RvcDecoder()
    text = decoder.describe(_frame(0x1FFFD, [0x01, 100, 0x08, 0x01, 0x00, 0xB0, 0x35, 0x77]))
    assert text.startswith('DGN 1FFFD DC_SOURCE_STATUS_1 SA=0x42: instance 1 (main house battery bank)')
    assert decoder.describe(_frame(0x1F123, [1, 2, 3])) == 'PGN 0x1F123 SA=0x42: 01 02 03'
    assert decoder.describe(can.Message(arbitration_id=0x123, data=b'\x01', is_extended_id=False)) is None
    # J1939 messages RV-C shares: a request for a DGN, by name
    request = can.Message(arbitration_id=(6 << 26) | (0xEAFF << 8) | 0x42, data=b'\xfd\xff\x01', is_extended_id=True)
    assert 'requests DGN 1FFFD DC_SOURCE_STATUS_1' in decoder.describe(request)


def test_pdu1_dgns_are_found_with_any_destination():
    found = lookup((6 << 26) | (0x17F42 << 8) | 0x10)  # GENERAL_RESET addressed to 0x42
    assert found is not None and found[1]['name'] == 'GENERAL_RESET'
    text = RvcDecoder().describe(_frame(0x17F42, [0b01, 0, 0, 0, 0, 0, 0, 0], source=0x10))
    assert 'GENERAL_RESET SA=0x10 DA=0x42: reboot Reboot' in text


def test_transport_messages_are_reassembled_and_decoded():
    decoder = RvcDecoder()
    payload = bytes([0x01, 100, 0x08, 0x01, 0x00, 0xB0, 0x35, 0x77, 0xAA])  # 9 bytes: needs a BAM
    announce = [32, len(payload), 0, 2, 0xFF, 0xFD, 0xFF, 0x01]
    decoder.describe(_frame(0xECFF, announce))
    decoder.describe(_frame(0xEBFF, [1, *payload[:7]]))
    text = decoder.describe(_frame(0xEBFF, [2, *payload[7:], 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]))
    assert 'complete DGN 1FFFD DC_SOURCE_STATUS_1 (9 B)' in text and 'dc voltage 13.2 V' in text


def test_the_dbc_matches_the_table_and_any_source_address(tmp_path):
    database = cantools.database.load_string(to_dbc(), 'dbc')
    message = database.get_message_by_name('DC_SOURCE_STATUS_1')
    assert message.protocol == 'j1939'
    values = message.decode(bytes([0x01, 100, 0x08, 0x01, 0x00, 0xB0, 0x35, 0x77]), decode_choices=False)
    assert abs(values['dc_voltage'] - 13.2) < 1e-9 and abs(values['dc_current'] - 7.168) < 1e-6
    shipped = EXAMPLES / 'rvc' / 'rvc.dbc'
    assert shipped.read_text(encoding='cp1252') == to_dbc()  # tools/generate_rvc.py was run after the last change
    signals = open_signal_database(shipped)
    frame = _frame(0x1FFFD, [0x01, 100, 0x08, 0x01, 0x00, 0xB0, 0x35, 0x77], source=0x17, priority=3)
    assert signals.message_definition(frame).name == 'DC_SOURCE_STATUS_1'  # Not the source address of the DBC
    assert 'dc_voltage=13.2 V' in signals.describe(frame)


async def test_the_rv_simulation_example_runs():
    channel = f'tests-{uuid.uuid4().hex}'
    listener = can.Bus(interface='virtual', channel=channel)
    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    session.decoder.database = open_signal_database(EXAMPLES / 'rvc' / 'rvc.dbc')
    session.start()
    simulation = ScriptRuntime(session, lambda: session.decoder.database)
    simulation.load(EXAMPLES / 'rvc' / 'rv_simulation.py')
    simulation.variables['lights'] = 50
    simulation.start()
    decoder, seen = RvcDecoder(), set()
    try:

        def received() -> bool:
            while (msg := listener.recv(0)) is not None:
                text = decoder.describe(msg)
                seen.add(text.split(':')[0].split(' SA=')[0])
            return {'DGN 1FFB7 TANK_STATUS', 'DGN 1FEDA DC_DIMMER_STATUS_3', 'DGN 1FFE2 THERMOSTAT_STATUS_1'} <= seen

        await wait_until(received)
    finally:
        simulation.stop()
        session.stop()
        listener.shutdown()
    assert 'DGN 1FFFD DC_SOURCE_STATUS_1' in seen
