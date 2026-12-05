"""The bench MCP tools against a virtual bus: generators, fault injection and NM nodes (send tier), offline
calibration and CDFX (files only), and the tier checks."""

import asyncio
import json
import uuid
from pathlib import Path

import can
import pytest

from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.calibration.xcp_slave import example_memory
from can_explorer.core.databases.decoding import DbcDecoder
from can_explorer.core.diagnostics.flashing import FlashImage, Segment, intel_hex_text
from can_explorer.mcp.bench_tools import BenchTools
from can_explorer.mcp.service import CanService, SendNotAllowed

DATA = Path(__file__).resolve().parents[2] / 'data'


@pytest.fixture
async def bus():
    channel = f'bench-{uuid.uuid4().hex}'
    service = CanService(
        LiveSource(BusConfig('virtual', channel)), database=DbcDecoder(DATA / 'example.dbc'), allow_send=True
    )
    service.start()
    peer = can.Bus(interface='virtual', channel=channel)
    yield BenchTools(service), peer
    peer.shutdown()
    service.stop()


def drain(peer):
    return list(iter(lambda: peer.recv(timeout=0), None))


async def test_generator_and_manipulation(bus):
    bench, peer = bus
    started = bench.start_generator('EngineData.EngineSpeed', 'constant', {'offset': 1000})
    assert started['started'] == 'EngineData.EngineSpeed' and started['limits'] == (0, 16383.75)
    await asyncio.sleep(0.25)
    assert any(frame.arbitration_id == 256 for frame in drain(peer))
    bench.add_manipulation({'name': 'drop engine', 'action': 'drop', 'selector': 'EngineData'})
    await asyncio.sleep(0.25)
    assert not any(frame.arbitration_id == 256 for frame in drain(peer))
    status = bench.manipulation_status()
    assert status['active'] and status['rules'][0]['applied'] >= 1 and status['recent'][0]['id'] == '100'
    assert bench.clear_manipulations()['rules'] == []
    stopped = bench.stop_generator('EngineData.EngineSpeed')
    assert len(stopped['stopped']) == 1 and bench.list_generators()['generators'] == []
    assert bench.start_generator('var:x', 'sine')['error'].startswith('MCP has no simulation variables')


async def test_nm_node(bus):
    bench, peer = bus
    fast = {'cycle_time': 0.02, 'timeout': 0.1, 'repeat_message_time': 0.05, 'wait_bus_sleep_time': 0.05}
    assert bench.nm_start(0x10, '510', fast)['state'] == 'bus_sleep'
    assert bench.nm_command(0x10, 'request')['state'] == 'repeat_message'
    await asyncio.sleep(0.1)
    assert any(frame.arbitration_id == 0x510 for frame in drain(peer))
    assert bench.nm_status()['nodes'][0x10]['state'] == 'normal_operation'
    assert bench.nm_command(0x10, 'stop') == {'stopped': 0x10}
    assert 'error' in bench.nm_command(0x10, 'request')


async def test_send_tools_need_the_send_tier():
    service = CanService(LiveSource(BusConfig('virtual', f'bench-{uuid.uuid4().hex}')))
    bench = BenchTools(service)
    for call in (
        lambda: bench.start_generator('A.B', 'sine'),
        lambda: bench.add_manipulation({'name': 'x', 'action': 'drop'}),
        lambda: bench.nm_start(1, '501'),
    ):
        with pytest.raises(SendNotAllowed):
            call()


async def test_offline_calibration_tools(tmp_path):
    image = tmp_path / 'cal.hex'
    image.write_text(intel_hex_text(FlashImage([Segment(0x2000, bytes(example_memory()[0x2000:0x2600]))])))
    bench = BenchTools(CanService())
    opened = await bench.offline_open(str(DATA / 'example.a2l'), str(image))
    assert opened['not_in_image'] == [] and opened['characteristics'] > 5
    assert (await bench.offline_write('IdleTarget', 900))['now']['value'] == 900
    edited = await bench.offline_edit_area('FuelMap', 0, 0, 1, 0, 'add', 1)
    before = (await bench.offline_read(['FuelMap']))['values']['FuelMap']['value']
    assert edited['now']['value'] == before
    with pytest.raises(Exception, match='limits'):
        await bench.offline_edit_area('FuelMap', 0, 0, 0, 0, 'set', 1000)
    saved = bench.offline_save(str(tmp_path / 'tuned.hex'))['saved']
    report = await bench.offline_compare(str(DATA / 'example.a2l'), str(image), saved)
    assert sorted(entry['name'] for entry in report['differences']) == ['FuelMap', 'IdleTarget']
    dataset = tmp_path / 'set.json'
    assert (await bench.offline_dataset(str(dataset), apply=False))['values'] > 5
    assert json.loads(dataset.read_text())
    assert bench.offline_undo()['undone']
