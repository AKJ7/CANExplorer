import uuid

import pytest

from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.diagnostics.diagnostic_labels import LabelFile
from can_explorer.core.diagnostics.kw1281 import Kw1281Client, Kw1281Refused, Kw1281Transport
from can_explorer.core.diagnostics.kwp2000_client import KwpError
from can_explorer.core.diagnostics.kwp_scan import parse_targets, scan_links
from can_explorer.core.diagnostics.kwp_transport import KwpLink, KwpLinkError, open_channel
from can_explorer.core.diagnostics.measuring_blocks import read_measuring_block
from can_explorer.core.protocols import kw1281 as k
from tests.unit.core.diagnostics.kwp_fakes import Kw1281Module
from tests.unit.waiting import wait_until


@pytest.fixture
async def sessions():
    channel = f'kw1281-{uuid.uuid4().hex}'
    tester = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    tester.start()
    ecu.start()
    yield tester, ecu
    tester.stop()
    ecu.stop()


async def test_client_services(sessions):
    tester, ecu = sessions
    module = Kw1281Module(ecu, 0x17)
    transport = Kw1281Transport(tester, 0x17)
    client = Kw1281Client(transport, timeout=1.0, first_timeout=1.0)
    try:
        ident = await client.read_identification()
        assert ident.part_number == '1J0920905L' and ident.component == 'KOMBI'
        assert (ident.coding, ident.workshop_code) == (400, 99999)
        assert [block.title for block in transport.wakeup_blocks] == [k.ASCII_DATA] * 3

        table = LabelFile.from_dict({'formulas': {'0x01': {'expression': 'a * b / 5', 'unit': '/min'}}}).formula_table()
        block = await read_measuring_block(client, 1, table)
        assert block.values[0].value == 0xC8 * 0x18 / 5 and block.values[0].unit == '/min'
        assert block.values[1].formula == 0x1A and block.values[1].value is None  # No formula: raw
        assert await client.read_group(2) == b''  # A group without values

        assert await client.read_fault_codes() == [k.FaultCode(0x01F4, 0x23), k.FaultCode(0x0280, 0xA3)]
        await client.clear_fault_codes()
        await client.login(12345, 99999)
        assert module.requests[-1] == (k.LOGIN, bytes.fromhex('3039 01869F'))
        with pytest.raises(Kw1281Refused, match='NAK'):
            await client.login(1, 0)

        raw = await client.request(b'\x21\x01')  # Adaptation: named, not structured; this module refuses it
        assert not raw.positive and raw.description == 'NAK' and raw.response == b'\x0a'
        positive = await client.request(b'\x29\x01')
        assert positive.positive and positive.description.startswith('GroupReadResponse: formula 0x01')
        assert (await client.request(b'')).error

        with pytest.raises(KwpError, match='no diagnostic sessions'):
            await client.start_diagnostic_session(0x89)
        with pytest.raises(KwpError, match='Login'):
            await client.security_access(1, lambda level, seed: seed)
        assert (await client.read_ecu_identification()).startswith(b'1J0920905L')

        await client.end()
        assert await wait_until(lambda: module.requests[-1] == (k.END, b''))
    finally:
        transport.close()
        module.close()


async def test_timeouts_and_addresses(sessions):
    tester, _ = sessions
    transport = Kw1281Transport(tester, 0x01)
    try:
        result = await Kw1281Client(transport, timeout=0.05, first_timeout=0.05).request(b'\x29\x01')
        assert 'Timeout' in result.error and result.description == result.error
    finally:
        transport.close()
    with pytest.raises(KwpError, match='00-7F'):
        Kw1281Transport(tester, 0x80)


async def test_link_channel_and_scan(sessions):
    tester, ecu = sessions
    module = Kw1281Module(ecu, 0x17)
    try:
        assert KwpLink.build('kw1281', '17').describe() == 'KW1281 module 0x17'
        with pytest.raises(KwpLinkError, match='00-7F'):
            KwpLink.build('kw1281', '97')
        assert KwpLink.from_label(0x17, {'kind': 'kw1281'}).kind == 'kw1281'
        channel = await open_channel(tester, KwpLink.kw1281('17'), first_timeout=1.0)
        assert not channel.keeps_session
        assert (await channel.client.read_fault_codes())[0].code == 500
        channel.close()  # Ends the link with the module
        assert await wait_until(lambda: module.requests[-1] == (k.END, b''))

        results = [r async for r in scan_links(tester, parse_targets('kw1281', '16-17'), probe=0.3)]
        assert [(r.address, r.found) for r in results] == [(0x16, False), (0x17, True)]
        assert results[1].identification_text.startswith('1J0920905L')
    finally:
        module.close()
