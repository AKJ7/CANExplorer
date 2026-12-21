"""Plugin diagnostics (plugin API 1.1): ctx.diagnostics, consent, per-address claims, withdraw, MCP tool tiers."""

import asyncio
from types import SimpleNamespace

import pytest

from can_explorer.core.app import plugin_diagnostics, plugins
from can_explorer.core.app.plugin_diagnostics import (
    DiagnosticsAccess,
    DiagnosticsHost,
    DiagnosticsRefused,
    DiagnosticsUnavailable,
    TransportInUse,
    TransportLocks,
    kwp_key,
)
from can_explorer.core.diagnostics.kwp_transport import KwpLink
from can_explorer.core.diagnostics.tp20 import Tp20Error
from can_explorer.mcp.service import CanService
from can_explorer.testing.diagnostics import kwp_answers, simulated_diagnostics
from can_explorer.testing.plugin import RecordingContext, check_plugin
from tests.unit.core.app.test_plugins import SamplePlugin, _manager_with, make_manager  # noqa: F401 - fixture
from tests.unit.waiting import wait_until

VIN = b'WVWZZZ1KZ6W000001'


def _session(open_=True, can_send=True):
    return SimpleNamespace(is_open=open_, source=SimpleNamespace(can_send=can_send, description='test'))


def _access(session=None, allowed=True, ask=None):
    host = DiagnosticsHost(session=lambda: session, ask=ask)
    return DiagnosticsAccess('tester', lambda: host, lambda: allowed, TransportLocks())


# --- Availability ---


@pytest.mark.parametrize(
    'session, reason',
    [
        (None, 'No connection'),
        (_session(open_=False), 'not open'),
        (_session(can_send=False), 'cannot transmit'),  # A replayed log
    ],
)
async def test_unavailable_without_a_connection_that_can_send(session, reason):
    access = _access(session)
    assert not access.available and reason in access.unavailable_reason
    with pytest.raises(DiagnosticsUnavailable, match=reason):
        async with access.uds(0x7E0, 0x7E8):
            pass


def test_available_on_an_open_live_connection():
    access = _access(_session())
    assert access.available and access.unavailable_reason == ''


def test_a_failing_host_means_no_session():
    def broken():
        raise RuntimeError('gone')

    host = DiagnosticsHost(session=broken)
    assert not DiagnosticsAccess('x', lambda: host).available


# --- Clients over the simulated modules ---


async def test_uds_reads_a_did_from_the_simulated_server():
    async with simulated_diagnostics() as bench:
        bench.uds_server.dids[0xF190] = VIN
        async with bench.access.uds(0x7E0, 0x7E8) as uds:
            assert await uds.read_data_by_identifier(0xF190) == VIN
            assert bench.access.open_count == 1
        assert bench.access.open_count == 0
        # The request went over the tester's session: it is in the trace like any other
        assert any(frame.message.arbitration_id == 0x7E0 for frame in bench.tester.trace)


async def test_kwp_over_tp20_opens_and_disconnects_the_channel():
    handler = kwp_answers(identification={0x9B: b'TESTPART  '})
    async with simulated_diagnostics(uds=(), tp20=(0x09,), tp20_handler=handler) as bench:
        module = bench.tp20_modules[0x09]
        async with bench.access.kwp(KwpLink.tp20(0x09)) as kwp:
            assert module.connected
            answer = await kwp.request(bytes([0x1A, 0x9B]))
            assert answer.positive and answer.response[2:] == b'TESTPART  '
        assert await wait_until(lambda: not module.connected)
        assert bench.access.open_count == 0


async def test_keep_alive_runs_only_inside_the_block():
    async with simulated_diagnostics(uds=(), tp20=(0x01,)) as bench:
        module = bench.tp20_modules[0x01]
        async with bench.access.kwp(KwpLink.tp20(0x01), keep_alive=True):
            assert await wait_until(lambda: b'\x3e' in module.requests, timeout=5)
        count = len(module.requests)
        await asyncio.sleep(0.05)
        assert len(module.requests) == count


# --- Exclusive use ---


async def test_one_user_per_address():
    async with simulated_diagnostics(uds=((0x7E0, 0x7E8), (0x714, 0x77E))) as bench:
        other = bench.access_for('other')
        async with bench.access.uds(0x7E0, 0x7E8):
            with pytest.raises(TransportInUse, match='in use by plugin test'):
                async with other.uds(0x7E0, 0x7E8):
                    pass
            async with other.uds(0x714, 0x77E) as uds:  # Another pair is free
                assert await uds.read_data_by_identifier(0xF190)
        async with other.uds(0x7E0, 0x7E8):  # Released when the block ended
            pass


async def test_a_page_claim_is_named_in_the_error():
    async with simulated_diagnostics(uds=(), tp20=(0x01,)) as bench:
        link = KwpLink.tp20(0x01)
        release = bench.locks.claim(bench.tester, kwp_key(link), 'the TP 2.0 page')
        with pytest.raises(TransportInUse, match='TP 2.0 module 0x01 is in use by the TP 2.0 page'):
            async with bench.access.kwp(link):
                pass
        release()
        async with bench.access.kwp(link):
            pass


def test_claims_are_per_session_and_not_reentrant():
    locks = TransportLocks()
    first, second = object(), object()
    release = locks.claim(first, ('tp20', 1), 'a')
    locks.claim(second, ('tp20', 1), 'b')  # Another bus
    with pytest.raises(TransportInUse):
        locks.claim(first, ('tp20', 1), 'a')
    release()
    assert locks.owner(first, ('tp20', 1)) == '' and locks.owner(second, ('tp20', 1)) == 'b'


async def test_a_failed_open_releases_the_address():
    async with simulated_diagnostics(uds=(), tp20=()) as bench:
        bench.add_tp20_module(0x01, refuse=0xD6)
        with pytest.raises(Tp20Error):
            async with bench.access.kwp(KwpLink.tp20(0x01), timeout=0.2):
                pass
        assert bench.locks.owner(bench.tester, ('tp20', 1)) == ''


# --- Consent ---


async def test_without_consent_and_no_one_to_ask_it_is_refused():
    async with simulated_diagnostics() as bench:
        access = bench.access_for('shy', allowed=False)
        with pytest.raises(DiagnosticsRefused, match='allow it in the Plugins dialog'):
            async with access.uds(0x7E0, 0x7E8):
                pass


@pytest.mark.parametrize('asynchronous', [False, True])
async def test_the_host_is_asked_with_the_plugin_and_connection(asynchronous):
    questions = []

    def ask(plugin, where):
        questions.append((plugin, where))
        answer = len(questions) > 1  # No, then yes
        if not asynchronous:
            return answer

        async def later():
            return answer

        return later()

    async with simulated_diagnostics() as bench:
        access = bench.access_for('asking', allowed=False, ask=ask)
        with pytest.raises(DiagnosticsRefused, match='not allowed'):
            async with access.uds(0x7E0, 0x7E8):
                pass
        async with access.uds(0x7E0, 0x7E8) as uds:
            assert await uds.read_data_by_identifier(0xF190)
    assert questions == [('asking', 'virtual')] * 2


# --- In the plugin manager ---


def test_ctx_diagnostics_is_one_object_per_plugin(make_manager):  # noqa: F811
    seen = []
    manager, _record = _manager_with(make_manager, lambda ctx: seen.append(ctx.diagnostics))
    assert seen[0] is manager.diagnostics_for('tester') and not seen[0].available


def test_allow_diagnostics_is_remembered(make_manager, tmp_path):  # noqa: F811
    manager, record = _manager_with(make_manager, None)
    manager.set_allow_diagnostics('tester', True)
    assert record.allow_diagnostics and record.as_dict()['allow_diagnostics']
    assert manager.diagnostics_for('tester')._allowed()
    config = plugins.PluginConfig(manager.config.path)
    assert config.allow_diagnostics == {'tester'}
    manager.set_allow_diagnostics('tester', False)
    assert plugins.PluginConfig(manager.config.path).allow_diagnostics == set()


async def test_disabling_the_plugin_closes_its_channels(make_manager):  # noqa: F811
    async with simulated_diagnostics(uds=(), tp20=(0x01,)) as bench:
        manager, _record = _manager_with(make_manager, None)
        manager.set_allow_diagnostics('tester', True)
        manager.set_diagnostics_host(DiagnosticsHost(session=lambda: bench.tester))
        access = manager.diagnostics_for('tester')
        module = bench.tp20_modules[0x01]
        opened, finish = asyncio.Event(), asyncio.Event()

        async def use():
            async with access.kwp(KwpLink.tp20(0x01), keep_alive=True):
                opened.set()
                await finish.wait()

        task = asyncio.ensure_future(use())
        await asyncio.wait_for(opened.wait(), 5)
        assert module.connected
        manager.set_enabled('tester', False)
        assert await wait_until(lambda: not module.connected)
        assert access.open_count == 0
        assert plugin_diagnostics.TRANSPORT_LOCKS.owner(bench.tester, ('tp20', 1)) == ''
        finish.set()
        await task


# --- MCP tool tiers ---


def _tool(limit: int = 1) -> dict:
    return {'limit': limit}


def test_mcp_tools_are_filtered_by_tier(make_manager):  # noqa: F811
    def register(ctx):
        ctx.add_mcp_tool('read', _tool, description='Reads nothing.')
        ctx.add_mcp_tool('scan', _tool, description='Scans.', tier='diagnostics')
        ctx.add_mcp_tool('code', _tool, description='Codes.', tier='Control')
        assert not ctx.add_mcp_tool('bad', _tool, description='Bad.', tier='root')

    manager, record = _manager_with(make_manager, register)
    manager.set_expose_mcp('tester', True)
    assert any('unknown tier' in note for note in record.notes)

    def names(*permissions):
        return sorted(tool.name.rsplit('_', 1)[1] for tool in manager.mcp_tools(*permissions))

    assert names(False, False, False) == ['read']
    assert names(True, False, False) == ['read', 'scan']
    assert names(True, True, False) == ['code', 'read', 'scan']
    assert record.as_dict()['diagnostics_tools'] == ['plugin_tester_scan', 'plugin_tester_code']


def test_add_plugin_tools_follows_the_server_tier(make_manager):  # noqa: F811
    from mcp.server import MCPServer

    from can_explorer.mcp.server import add_plugin_tools

    def register(ctx):
        ctx.add_mcp_tool('read', _tool, description='Reads nothing.')
        ctx.add_mcp_tool('scan', _tool, description='Scans.', tier='diagnostics')
        ctx.add_mcp_tool('code', _tool, description='Codes.', tier='control')

    manager, _record = _manager_with(make_manager, register)
    manager.set_expose_mcp('tester', True)
    plugins.set_manager(manager)
    assert add_plugin_tools(MCPServer('t')) == ['plugin_tester_read']
    assert add_plugin_tools(MCPServer('t'), CanService(allow_diagnostics=True)) == [
        'plugin_tester_read',
        'plugin_tester_scan',
    ]
    assert len(add_plugin_tools(MCPServer('t'), CanService(allow_control=True))) == 3


def test_can_mcp_consent_is_the_server_tier():
    from can_explorer.mcp.__main__ import diagnostics_host

    assert diagnostics_host(CanService(allow_diagnostics=True)).ask('vag', 'can0') is True
    assert diagnostics_host(CanService()).ask('vag', 'can0') is False
    assert diagnostics_host(CanService()).session() is None


# --- Conformance kit ---


def test_recording_context_has_no_connection():
    ctx = RecordingContext('x')
    assert not ctx.diagnostics.available


def test_conformance_checks_the_tier():
    plugin = SamplePlugin(lambda ctx: ctx.add_mcp_tool('t', _tool, description='T.', tier='everything'))
    report = check_plugin(plugin)
    assert not report.ok and 'unknown tier' in report.text()
    plugin = SamplePlugin(lambda ctx: ctx.add_mcp_tool('t', _tool, description='T.', tier='diagnostics'))
    assert check_plugin(plugin).ok
