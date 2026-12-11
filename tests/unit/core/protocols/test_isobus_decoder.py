"""ISOBUS: the decoder (layouts as AgIsoStack++ reads them), object pool and DDOP collection from ETP transfers, and
the pool parsers against AgIsoStack++'s own sample pools (tests/data/isobus: seeder.iop and aux_functions.iop from
its examples, sprayer.ddop from its ddop_tests.cpp; MIT, Copyright The Open-Agriculture Developers)."""

from pathlib import Path

import can
import pytest

from can_explorer.core.networks.isobus_objects import colour, looks_like_ddop, parse_ddop, parse_object_pool, render_svg
from can_explorer.core.protocols import PROTOCOL_DECODERS
from can_explorer.core.protocols.isobus import IsobusDecoder, collect_pools, ddi_name, ddi_value

DATA = Path(__file__).resolve().parents[3] / 'data' / 'isobus'


def _frame(pgn: int, data, source: int = 0x26, destination: int = 0xFF, priority: int = 6) -> can.Message:
    if (pgn >> 8) & 0xFF < 240:
        pgn |= destination
    return can.Message(arbitration_id=(priority << 26) | (pgn << 8) | source, data=bytes(data), is_extended_id=True)


def _etp(payload: bytes, pgn: int, source: int, destination: int) -> list:
    """An extended transport protocol transfer as the sender puts it on the bus (the receiver's CTS left out)."""
    frames = [
        _frame(0xC800, [20, *len(payload).to_bytes(4, 'little'), *pgn.to_bytes(3, 'little')], source, destination)
    ]
    chunks = [payload[i : i + 7].ljust(7, b'\xff') for i in range(0, len(payload), 7)]
    for block in range(0, len(chunks), 255):
        part = chunks[block : block + 255]
        frames.append(
            _frame(
                0xC800, [22, len(part), *block.to_bytes(3, 'little'), *pgn.to_bytes(3, 'little')], source, destination
            )
        )
        frames += [_frame(0xC700, [i + 1, *chunk], source, destination) for i, chunk in enumerate(part)]
    return frames


def test_registered():
    assert PROTOCOL_DECODERS['ISOBUS'] is IsobusDecoder


def test_vt_messages():
    decoder = IsobusDecoder()
    status = decoder.describe(_frame(0xE600, [0xFE, 0x26, 0xE8, 0x03, 0xFF, 0xFF, 0x00, 0xFF], source=0x26))
    assert 'VT Status: active working set master 0x26, data mask 1000, soft key mask none' in status
    maintenance = decoder.describe(_frame(0xE700, [0xFF, 0x01, 0x06, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF], 0x80, 0x26))
    assert maintenance.endswith('Working Set Maintenance (initiating), VT version 6')
    key = decoder.describe(_frame(0xE600, [0x00, 0x01, 0x10, 0x27, 0x20, 0x4E, 0x03, 0xFF], 0x26, 0x80))
    assert 'Soft Key Activation: key pressed, object 10000, parent 20000, key number 3' in key
    numeric = decoder.describe(_frame(0xE700, [0xA8, 0x64, 0x00, 0xFF, 0x2A, 0x00, 0x00, 0x00], 0x80, 0x26))
    assert 'Change Numeric Value: object 100 = 42' in numeric
    reply = decoder.describe(_frame(0xE600, [0xA8, 0x64, 0x00, 0xFF, 0x2A, 0x00, 0x00, 0x00], 0x26, 0x80))
    assert 'Change Numeric Value response: object 100' in reply
    memory = decoder.describe(_frame(0xE700, [0xC0, 0xFF, 0x00, 0x10, 0x00, 0x00, 0xFF, 0xFF], 0x80, 0x26))
    assert 'Get Memory: 4096 bytes needed' in memory


def test_process_data_with_ddi_names_and_units():
    decoder = IsobusDecoder()
    # Value command: element 0x123 (low nibble in byte 0, high bits in byte 1), DDI 67 Actual Working Width, 12 m
    text = decoder.describe(_frame(0xCB00, [0x33, 0x12, 0x43, 0x00, 0xE0, 0x2E, 0x00, 0x00], 0x80, 0xF7))
    assert 'Value: element 291, DDI 67 Actual Working Width = 12000 mm' in text
    status = decoder.describe(_frame(0xCB00, [0xFE, 0xFF, 0xFF, 0xFF, 0x01, 0x80, 0x03, 0xFF], 0xF7, 0xFF))
    assert 'Status: TC status 0x01, command from 0x80, command 0x03' in status
    assert ddi_name(141) == 'DDI 141 Actual Work State'
    assert ddi_value(1, 150) == '1.50 mm³/m²'


def test_tractor_messages():
    decoder = IsobusDecoder()
    speed = decoder.describe(_frame(0xFE48, [0x10, 0x27, 0x40, 0x42, 0x0F, 0x00, 0xFF, 0x05]))
    assert '10.000 m/s, 1000.000 m, forward, key switch not off' in speed
    selected = decoder.describe(_frame(0xF022, [0xE8, 0x03, 0, 0, 0, 0, 0xFF, 0b00001001]))
    assert '1.000 m/s' in selected and 'source navigation-based' in selected
    # Time/date: seconds ×4, day in quarter days (day 10 → 37), year − 1985, offsets − 125
    time_date = decoder.describe(_frame(0xFEE6, [120, 30, 14, 12, 37, 41, 125, 126]))
    assert '2026-12-10 14:30:30.00 UTC, local offset +1 h +0 min' in time_date
    language = decoder.describe(_frame(0xFE0F, [ord('d'), ord('e'), 0x00, 0x00, 0x00, 0x00, ord('D'), ord('E')]))
    assert 'language "de", country "DE", decimal comma, time 24 h, date ddmmyyyy' in language
    guidance = decoder.describe(_frame(0xAD00, [0x88, 0x7D, 0x01, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]))
    assert 'curvature 2.00 km⁻¹, intended to steer' in guidance  # 0x7D88 · 0.25 − 8032
    assert 'sequence 7' in decoder.describe(_frame(0xF0E4, [7, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]))


def test_name_with_agricultural_device_class():
    name = (1 << 63) | (2 << 60) | (6 << 49) | (128 << 40) | (101 << 21) | 1
    text = IsobusDecoder().describe(_frame(0xEE00, name.to_bytes(8, 'little')))
    assert 'device class 6 (sprayer)' in text and 'Agriculture' in text


def test_an_object_pool_transfer_is_collected_and_parsed():
    pool = (DATA / 'seeder.iop').read_bytes()
    frames = _etp(b'\x11' + pool, 0xE700, 0x80, 0x26)
    frames.append(_frame(0xE700, [0x12, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF], 0x80, 0x26))
    pools, count = collect_pools(frames)
    assert count == len(frames)
    [transferred] = pools
    assert transferred.kind == 'vt' and transferred.source == 0x80 and transferred.data == pool
    parsed = parse_object_pool(transferred.data)
    assert parsed.unparsed == 0 and parsed.note == ''
    assert parsed.summary()['types']['WorkingSet'] == 1


def test_a_ddop_transfer_is_collected():
    ddop = (DATA / 'sprayer.ddop').read_bytes()
    pools, _ = collect_pools(_etp(b'\x61' + ddop, 0xCB00, 0x80, 0xF7))  # Device descriptor, object-pool transfer
    [transferred] = pools
    assert transferred.kind == 'ddop' and transferred.data == ddop and looks_like_ddop(transferred.data)


@pytest.mark.parametrize('name, objects', [('seeder.iop', 206), ('aux_functions.iop', 8)])
def test_sample_object_pools_parse_completely(name, objects):
    pool = parse_object_pool((DATA / name).read_bytes())
    assert len(pool.objects) == objects and pool.unparsed == 0 and pool.note == ''


def test_object_pool_tree_and_rendering():
    pool = parse_object_pool((DATA / 'seeder.iop').read_bytes())
    [working_set] = [i for i in pool.order if pool.objects[i].object_type == 0]
    assert pool.roots()[0] == working_set
    tree = pool.tree(working_set)
    assert tree['type'] == 'WorkingSet' and tree['children']
    mask = pool.objects[working_set].attributes['active mask ref']
    svg = render_svg(pool, mask)
    assert svg.startswith('<svg') and '<text' in svg
    with pytest.raises(KeyError):
        render_svg(pool, 0xFFFE)


def test_a_damaged_pool_keeps_what_came_before():
    data = (DATA / 'aux_functions.iop').read_bytes()
    pool = parse_object_pool(data[:-5])
    assert pool.objects and 'truncated' in pool.note and pool.unparsed > 0
    unknown = bytes([0x01, 0x00, 44, 0, 0, 0])  # An Animation object: layout not known
    pool = parse_object_pool(unknown)
    assert not pool.objects and 'Animation' in pool.note and pool.unparsed == len(unknown)


def test_sample_ddop():
    ddop = parse_ddop((DATA / 'sprayer.ddop').read_bytes())
    assert len(ddop.objects) == 97 and ddop.unparsed == 0
    device = ddop.objects[0]
    assert device.tag == 'DVC' and device.fields['designator'] == 'AgIsoStack++ UnitTest'
    [top] = ddop.tree(ddi_name)
    assert top['designator'] == 'Sprayer' and top['type'] == 'Device'
    names = [entry['ddi_name'] for entry in top['objects']]
    assert 'DDI 141 Actual Work State' in names
    boom = next(element for element in top['elements'] if element['designator'] == 'Boom')
    assert len([e for e in boom['elements'] if e['type'] == 'Section']) == 16
    units = {item.fields['unit'] for item in ddop.objects.values() if item.tag == 'DVP'}
    assert {'mm', 'm', 'minutes'} <= units


def test_a_truncated_ddop_keeps_what_came_before():
    data = (DATA / 'sprayer.ddop').read_bytes()
    ddop = parse_ddop(data[:300])
    assert 0 < len(ddop.objects) < 97 and ddop.note


def test_colours():
    assert colour(0) == '#000000' and colour(12) == '#ff0000'
    assert colour(16) == '#000000' and colour(231) == '#ffffff'
