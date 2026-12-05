import uuid

import pytest

from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.diagnostics.coding import CodingRecord, write_record
from can_explorer.core.diagnostics.diagnostic_labels import LabelError, LabelFile
from can_explorer.core.diagnostics.kwp_transport import (
    KwpChannel,
    KwpLink,
    KwpLinkError,
    open_channel,
    parse_transport,
)
from tests.unit.core.diagnostics.kwp_fakes import IsoTpModule, KLineModule
from tests.unit.core.diagnostics.test_tp20 import FakeModule


@pytest.fixture
async def sessions():
    channel = f'kwp-link-{uuid.uuid4().hex}'
    tester = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    tester.start()
    ecu.start()
    yield tester, ecu
    tester.stop()
    ecu.stop()


def test_parse_transport():
    assert parse_transport('TP 2.0') == 'tp20' and parse_transport('ISO-TP') == 'isotp'
    assert parse_transport('K-Line') == 'kline' and parse_transport('ISO 15765') == 'isotp'
    for text in ('flexray', 'can'):  # 'can' is ambiguous: TP 2.0 runs on CAN too
        with pytest.raises(KwpLinkError, match='Unknown KWP2000 transport'):
            parse_transport(text)


def test_links_from_fields():
    link = KwpLink.build('isotp', '', '7E0', '7E8')
    assert (link.request_id, link.response_id, link.extended, link.address) == (0x7E0, 0x7E8, False, None)
    assert link.describe() == 'ISO-TP 7E0 → 7E8' and link.as_dict() == {
        'transport': 'isotp',
        'request': '7E0',
        'response': '7E8',
    }
    extended = KwpLink.build('isotp', '10', '6F1:12', '612:F1')
    assert (extended.request_address, extended.response_address, extended.address) == (0x12, 0xF1, 0x10)
    assert extended.request_text == '6F1:12'
    wide = KwpLink.build('isotp', '', '18DA10F1', '18DAF110')
    assert wide.extended and wide.request_text == '18DA10F1'
    assert KwpLink.build('tp20', '17').address == 0x17
    numeric = KwpLink.build('isotp', '', 0x7E0, 0x18DAF110)
    assert (numeric.request_id, numeric.response_id, numeric.extended) == (0x7E0, 0x18DAF110, True)
    with pytest.raises(KwpLinkError, match='out of range'):
        KwpLink.isotp(0x20000000, 0x7E8)
    kline = KwpLink.build('kline', '10', source='F0')
    assert (kline.address, kline.source) == (0x10, 0xF0) and kline.describe() == 'K-Line target 0x10 from 0xF0'
    assert KwpLink.build('kline', '33').source == 0xF1
    for args, message in (
        (('tp20', ''), 'Enter the module address'),
        (('kline', ''), 'Enter the target address'),
        (('tp20', '1FF'), 'must be 00-FF'),
        (('tp20', 'zz'), 'hex byte'),
        (('isotp', '', '', '7E8'), 'Enter the request identifier'),
        (('isotp', '', '800', '7E8'), None),  # 800 is a valid 29-bit identifier
        (('isotp', '', 'xyz', '7E8'), 'Invalid request identifier'),
    ):
        if message is None:
            assert KwpLink.build(*args).extended
            continue
        with pytest.raises(KwpLinkError, match=message):
            KwpLink.build(*args)


def test_label_file_transport_entries():
    labels = LabelFile.from_dict(
        {
            'version': 1,
            'modules': {
                '10': {'name': 'Engine', 'transport': {'kind': 'isotp', 'request': '7E0', 'response': '7E8'}},
                '17': {'name': 'Cluster', 'transport': {'kind': 'kline', 'target': '17'}},
                '01': {'name': 'VW engine', 'transport': {'kind': 'tp20'}},
                '25': {'name': 'No transport'},
            },
        }
    )
    assert labels.link(0x10).request_id == 0x7E0 and labels.link(0x10).address == 0x10
    assert labels.link(0x17).kind == 'kline' and labels.link(0x01).kind == 'tp20'
    assert labels.link(0x25) is None and labels.link(0x99) is None
    assert labels.module_for(KwpLink.isotp('7E0', '7E8')) == 0x10
    assert labels.module_for(KwpLink.isotp('7E1', '7E9')) is None
    assert labels.module_for(KwpLink.kline('17')) == 0x17 and labels.module_for(KwpLink.kline('18')) is None
    with pytest.raises(LabelError, match='format version 2'):
        LabelFile.from_dict({'version': 2})
    with pytest.raises(LabelError, match='whole number'):
        LabelFile.from_dict({'version': '1'})
    with pytest.raises(LabelError, match='Unknown KWP2000 transport'):
        LabelFile.from_dict({'modules': {'10': {'transport': {'kind': 'most'}}}})
    with pytest.raises(LabelError, match='must be an object'):
        LabelFile.from_dict({'modules': {'10': {'transport': 'isotp'}}})


async def test_channel_over_isotp_reads_kwp_and_uds_records(sessions):
    tester, ecu = sessions
    coding = bytearray(b'\x00\x11\x22\x33')

    def handler(request):
        if request == b'\x22\x06\x00':
            return b'\x62\x06\x00' + bytes(coding)
        if request[:3] == b'\x2e\x06\x00':
            coding[:] = request[3:]
            return b'\x6e\x06\x00'
        if request == b'\x22\x06\x01':
            return b'\x62\x07\x00\x01'  # The wrong identifier echoed
        return b'\x7f' + request[:1] + b'\x11'

    module = IsoTpModule(ecu, 0x7E0, 0x7E8, handler)
    try:
        channel = await open_channel(tester, KwpLink.isotp('7E0', '7E8'))
        assert channel.is_open and channel.describe() == 'ISO-TP 7E0 → 7E8'
        record = CodingRecord('Long coding', 'uds', 0x0600)
        assert await record.read(channel.client) == b'\x00\x11\x22\x33'
        result = await write_record(channel.client, record, b'\x00\x11\x22\x44')
        assert result.verified and bytes(coding) == b'\x00\x11\x22\x44'
        assert module.requests[-2][:3] == b'\x2e\x06\x00'
        with pytest.raises(Exception, match='expected 0x0601'):
            await channel.client.read_data_by_identifier(0x0601)
        channel.close()
        channel.close()  # Twice is harmless
        assert not channel.is_open
    finally:
        module.close()


async def test_channel_over_kline_and_tp20(sessions):
    tester, ecu = sessions
    module = KLineModule(ecu, 0x10)
    tp20_module = FakeModule(ecu, 0x01, handler=lambda request: b'\x50\x89')
    try:
        channel = await open_channel(tester, KwpLink.kline('10'))
        assert await channel.client.read_ecu_identification(0x9B) == b'4B0907551K  ENGINE'
        await channel.aclose()
        assert not channel.is_open

        tp20 = await KwpChannel(tester, KwpLink.tp20('01')).open()
        assert tp20.is_open and tp20.describe().startswith('module 0x01: tester on 0x')
        assert await tp20.client.start_diagnostic_session(0x89) == b''
        await tp20.aclose()
        assert not tp20.is_open
    finally:
        module.close()
        tp20_module.close()
