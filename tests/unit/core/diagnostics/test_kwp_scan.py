import asyncio
import uuid

import pytest

from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.diagnostics.diagnostic_labels import LabelFile
from can_explorer.core.diagnostics.kwp_scan import (
    DEFAULT_TARGETS,
    parse_isotp_pairs,
    parse_targets,
    probe_timeout,
    scan_links,
)
from can_explorer.core.diagnostics.kwp_transport import KwpLink, KwpLinkError
from tests.unit.core.diagnostics.kwp_fakes import IsoTpModule, KLineModule
from tests.unit.core.diagnostics.test_tp20 import FakeModule


@pytest.fixture
async def sessions():
    channel = f'kwp-scan-{uuid.uuid4().hex}'
    tester = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    tester.start()
    ecu.start()
    yield tester, ecu
    tester.stop()
    ecu.stop()


def test_parse_isotp_pairs():
    links = parse_isotp_pairs('7E0-7E2')
    assert [(link.request_id, link.response_id) for link in links] == [(0x7E0, 0x7E8), (0x7E1, 0x7E9), (0x7E2, 0x7EA)]
    assert not links[0].extended
    explicit = parse_isotp_pairs('7E0/7E8, 6F1:12/612:F1; 18DA10F1/18DAF110')
    assert [link.request_text for link in explicit] == ['7E0', '6F1:12', '18DA10F1']
    assert explicit[2].extended
    assert [link.response_id for link in parse_isotp_pairs('700-701', offset=0x20)] == [0x720, 0x721]
    assert parse_isotp_pairs('7F8')[0].extended  # 7F8 + 8 is above 7FF
    for text, message in (
        ('', 'No identifiers'),
        ('zz', 'Invalid identifier range'),
        ('7E7-7E0', 'low to high'),
        ('0-FFF', 'At most'),
    ):
        with pytest.raises(KwpLinkError, match=message):
            parse_isotp_pairs(text)
    with pytest.raises(KwpLinkError, match='negative'):
        parse_isotp_pairs('7', offset=-8)


def test_parse_targets_and_defaults():
    assert [link.address for link in parse_targets('tp20', '01-02')] == [1, 2]
    assert [link.kind for link in parse_targets('kline', '10, 17')] == ['kline', 'kline']
    assert parse_targets('isotp', '7E0')[0].response_id == 0x7E8
    for kind, text in DEFAULT_TARGETS.items():
        assert parse_targets(kind, text)
    assert probe_timeout('isotp') < probe_timeout('kline')


async def test_isotp_scan_with_labels_and_identification(sessions):
    tester, ecu = sessions
    labels = LabelFile.from_dict(
        {'modules': {'10': {'name': 'Engine', 'transport': {'kind': 'isotp', 'request': '7E0', 'response': '7E8'}}}}
    )
    engine = IsoTpModule(ecu, 0x7E0, 0x7E8)
    refusing = IsoTpModule(ecu, 0x7E2, 0x7EA, handler=lambda request: b'\x7f' + request[:1] + b'\x11')
    try:
        results = [
            result
            async for result in scan_links(
                tester, parse_isotp_pairs('7E0-7E2'), identification=0x9B, diagnostic_session=0x89, labels=labels
            )
        ]
        assert [r.found for r in results] == [True, False, True]
        first = results[0]
        assert (first.address, first.name, first.identification_text) == (0x10, 'Engine', '4B0907551K  ENGINE')
        assert first.as_dict() == {
            'address': '10',
            'transport': 'isotp',
            'request': '7E0',
            'response': '7E8',
            'name': 'Engine',
            'tester_transmits_on': '7E0',
            'module_transmits_on': '7E8',
            'identification': first.as_dict()['identification'],
            'identification_text': '4B0907551K  ENGINE',
        }
        assert engine.requests == [b'\x3e', b'\x10\x89', b'\x1a\x9b']
        # A negative answer still means a module is there; its failed identification is reported
        assert results[2].address is None and results[2].as_dict()['address'] == ''
        assert 'serviceNotSupported' in results[2].error
    finally:
        engine.close()
        refusing.close()


async def test_kline_scan(sessions):
    tester, ecu = sessions
    module = KLineModule(ecu, 0x17)
    try:
        links = parse_targets('kline', '16-17')
        results = [result async for result in scan_links(tester, links, probe=0.1)]
        assert [(r.address, r.found) for r in results] == [(0x16, False), (0x17, True)]
        assert results[1].as_dict()['transport'] == 'kline' and module.requests == [b'\x3e']
    finally:
        module.close()


async def test_tp20_links_use_the_tp20_scan(sessions):
    tester, ecu = sessions
    module = FakeModule(ecu, 0x01)
    try:
        results = [result async for result in scan_links(tester, parse_targets('tp20', '01-02'))]
        assert [(r.address, r.found) for r in results] == [(0x01, True), (0x02, False)]
        assert results[0].link is None and results[0].tx_id is not None
        with pytest.raises(KwpLinkError, match='one transport'):
            [r async for r in scan_links(tester, [KwpLink.tp20(1), KwpLink.kline(1)])]
    finally:
        module.close()


async def test_cancelling_an_isotp_scan_closes_its_endpoint(sessions):
    tester, _ = sessions
    listeners = len(tester._listeners)

    async def run():
        async for _ in scan_links(tester, parse_isotp_pairs('700-77F'), probe=0.05):
            pass

    task = asyncio.ensure_future(run())
    await asyncio.sleep(0.12)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(tester._listeners) == listeners  # The endpoint of the pair in flight stopped listening
