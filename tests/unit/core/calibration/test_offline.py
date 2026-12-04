"""Calibration without an ECU: an A2L with Intel HEX, S-record and binary images built from the example slave's
memory; reading every record layout, writing, saving (only the changed records differ), comparing, datasets, undo
and characteristics missing from the image."""

from pathlib import Path

import pytest

from can_explorer.core.calibration.a2l import A2lError, load_a2l
from can_explorer.core.calibration.calibration import CalibrationError, load_dataset, read_value, save_dataset
from can_explorer.core.calibration.offline import ImageClient, OfflineCalibration, compare_images
from can_explorer.core.calibration.xcp_slave import example_memory
from can_explorer.core.diagnostics.flashing import FlashImage, Segment, intel_hex_text, load_image

DATA = Path(__file__).resolve().parents[3] / 'data'
START, END = 0x2000, 0x2600


@pytest.fixture(scope='module')
def document():
    return load_a2l(DATA / 'example.a2l')


def srec_text(image: FlashImage) -> str:
    lines = ['S00600004844521B']
    for segment in image.segments:
        for offset in range(0, len(segment.data), 16):
            data = segment.data[offset : offset + 16]
            body = bytes([len(data) + 5]) + (segment.address + offset).to_bytes(4, 'big') + data
            lines.append('S3' + (body + bytes([(sum(body) & 0xFF) ^ 0xFF])).hex().upper())
    lines.append('S70500000000FA')
    return '\r\n'.join(lines) + '\r\n'


@pytest.fixture
def images(tmp_path):
    memory = bytes(example_memory()[START:END])
    image = FlashImage([Segment(START, memory)])
    paths = {
        'hex': tmp_path / 'cal.hex',
        's19': tmp_path / 'cal.s19',
        'bin': tmp_path / 'cal.bin',
    }
    paths['hex'].write_text(intel_hex_text(image))
    paths['s19'].write_text(srec_text(image), newline='')
    paths['bin'].write_bytes(memory)
    return paths


def test_every_layout_reads_like_on_the_ecu(document, images):
    import asyncio

    from can_explorer.core.calibration.calibration import read_dataset

    offline = OfflineCalibration(document, images['hex'])
    taken, errors = offline.take_dataset()
    assert errors == {}
    assert taken['IdleTarget']['value'] == 800
    assert set(taken) >= {'IdleTarget', 'IgnitionCurve', 'FuelMap', 'LoadAxis', 'GearRatios', 'VariantCode'}

    class Memory:  # The same bytes as an ECU's memory
        byte_order, address_granularity = 'little', 1

        async def read(self, address, extension, size):
            return bytes(example_memory()[address : address + size])

    live, _ = asyncio.run(read_dataset(Memory(), document))
    assert live == taken


@pytest.mark.parametrize('kind', ['hex', 's19', 'bin'])
def test_save_changes_only_the_changed_records(document, images, kind):
    offline = OfflineCalibration(document, images[kind], base_address=START if kind == 'bin' else 0)
    before = images[kind].read_bytes()
    offline.write('IdleTarget', 900)
    assert offline.dirty
    saved = offline.save(images[kind].with_name('changed' + images[kind].suffix))
    after = saved.read_bytes()
    if kind == 'bin':
        assert [i for i in range(len(before)) if before[i] != after[i]] == [0, 1]
    else:
        old, new = before.decode().splitlines(True), after.decode().splitlines(True)
        assert len(old) == len(new)
        changed = [index for index, (a, b) in enumerate(zip(old, new, strict=True)) if a != b]
        assert len(changed) == 1  # The record of 0x2000 only, line endings kept
        assert new[changed[0]].endswith(old[changed[0]][-2:] if old[0].endswith('\r\n') else '\n')
    reopened = OfflineCalibration(document, saved, base_address=START if kind == 'bin' else 0)
    assert reopened.read('IdleTarget').value == 900 and not reopened.dirty
    original = load_image(images[kind], START if kind == 'bin' else 0)
    assert load_image(saved, START if kind == 'bin' else 0).size == original.size


def test_maps_compare_and_undo(document, images, tmp_path):
    offline = OfflineCalibration(document, images['hex'])
    fuel = offline.read('FuelMap')
    rows = [[value + 1 for value in row] for row in fuel.value]
    offline.write('FuelMap', rows)
    offline.write('FanOn', 1)
    saved = offline.save(tmp_path / 'tuned.hex')
    report = compare_images(document, images['hex'], saved)
    assert sorted(entry['name'] for entry in report['differences']) == ['FanOn', 'FuelMap']
    assert report['only_in_reference'] == report['only_in_other'] == []
    assert offline.undo() and offline.read('FanOn').value == 0
    assert offline.undo() and offline.read('FuelMap').value == fuel.value
    assert not offline.dirty and not offline.undo()


def test_limits_and_read_only(document, images):
    offline = OfflineCalibration(document, images['hex'])
    with pytest.raises((CalibrationError, A2lError)):
        offline.write('IdleTarget', 9000)  # Above the A2L maximum 8000
    assert offline.read('IdleTarget').value == 800


@pytest.mark.parametrize('suffix', ['.json', '.dcm'])
def test_datasets_onto_an_image(document, images, tmp_path, suffix):
    source = OfflineCalibration(document, images['hex'])
    source.write('IdleTarget', 950)
    source.write('GearRatios', [3.5, 2.0, 1.4, 1.0, 0.8, 0.6])
    dataset, _ = source.take_dataset(['IdleTarget', 'GearRatios'])
    path = tmp_path / f'set{suffix}'
    save_dataset(path, dataset, document)
    target = OfflineCalibration(document, images['s19'])
    errors = target.apply_dataset({**load_dataset(path), 'Unknown': {'kind': 'VALUE', 'value': 1}})
    assert errors == {'Unknown': 'not in the A2L'}
    assert target.read('IdleTarget').value == 950
    assert target.read('GearRatios').value == pytest.approx([3.5, 2.0, 1.4, 1.0, 0.8, 0.6])
    assert target.undo() and target.read('IdleTarget').value == 800  # A dataset is one undo step


def test_characteristics_outside_the_image_are_listed(document, tmp_path):
    memory = bytes(example_memory()[START:0x2300])  # Without LoadAxis, GearRatios, VariantCode
    path = tmp_path / 'part.hex'
    path.write_text(intel_hex_text(FlashImage([Segment(START, memory)])))
    offline = OfflineCalibration(document, path)
    missing = offline.missing()
    assert {'LoadAxis', 'GearRatios', 'VariantCode'} <= set(missing) and 'IdleTarget' not in missing
    with pytest.raises(CalibrationError, match='not in the image'):
        offline.write('GearRatios', [1, 1, 1, 1, 1, 1])


async def test_image_client_inside_an_event_loop(document):
    client = ImageClient(FlashImage([Segment(START, bytes(example_memory()[START:END]))]))
    value = await read_value(client, document.variable('IdleTarget'), document)
    assert value.value == 800
    with pytest.raises(CalibrationError):
        await client.read(0x10, 0, 2)
