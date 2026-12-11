import uuid

import pytest
from click.testing import CliRunner

from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.mcp.__main__ import main
from can_explorer.mcp.service import CanService


def _service(**kwargs):
    source = LiveSource(BusConfig('virtual', f'mcp-{uuid.uuid4().hex}'))
    return CanService(source, **kwargs)


async def _tool_names(**kwargs):
    from can_explorer.mcp.server import build_mcp

    server = build_mcp(_service(**kwargs))
    return {tool.name for tool in await server.list_tools()}


DIAGNOSTIC_READS = {
    'query_obd',
    'obd_status',
    'obd_dtcs',
    'obd_vin',
    'obd_supported',
    'obd_read',
    'uds_read_did',
    'j1939_request',
    'uds_read_dtcs',
    'uds_dtc_details',
    'uds_find_ecus',
    'xcp_connect',
    'xcp_disconnect',
    'xcp_status',
    'xcp_read',
    'xcp_read_memory',
    'xcp_measure',
    'xcp_daq_info',
    'xcp_flash_info',
    'kwp_read_measuring_block',
    'kwp_read_identification',
    'kwp_scan_modules',
    'kw1281_read_identification',
    'kw1281_read_fault_codes',
    'coding_read',
}
CONTROL_TOOLS = {
    'set_variable',
    'obd_clear',
    'uds_reset',
    'uds_routine',
    'uds_request',
    'kwp_request',
    'kw1281_clear_fault_codes',
    'kw1281_login',
    'coding_write',
    'uds_secured_request',
    'uds_authenticate',
    'uds_deauthenticate',
    'uds_transmit_certificate',
    'xcp_write',
    'xcp_write_memory',
    'xcp_stimulate',
    'xcp_program',
    'sign_image',
}
SEND_TOOLS = {
    'send_frame',
    'canxl_send',
    'send_message',
    'j1939_send',
    # Active security tests on authorised benches
    'replay_test',
    'forgery_test',
    'dos_resilience_test',
    'functional_bypass_test',
    'reset_bypass_test',
    'session_race_test',
    # Bench: stimulus, fault injection, network management
    'start_generator',
    'stop_generator',
    'replay_signals',
    'fmu_start',
    'fmu_stop',
    'add_manipulation',
    'clear_manipulations',
    'nm_start',
    'nm_command',
}
# Files only (offline calibration, CDFX, MF4 recording) and status: every tier
HIL_READ_ONLY = {
    'list_variables',
    'get_variable',
    'declare_variables',
    'list_io_devices',
    'open_io_device',
    'close_io_device',
    'read_io',
    'io_safe_state',
}
IO_TOOLS = {'write_io', 'force_io'}  # Physical outputs: only with --allow-io
BENCH_READ_ONLY = {
    'offline_open',
    'offline_read',
    'offline_write',
    'offline_edit_area',
    'offline_dataset',
    'offline_undo',
    'offline_save',
    'offline_compare',
    'cdfx_update',
    'xcp_record',
    'bench_status',
}
# Security and gateway analysis of captures and findings: read-only, they send nothing
SECURITY_ANALYSIS = {
    'access_matrix',
    'analyse_auth_timing',
    'analyse_doip_gateway',
    'analyse_e2e_secoc_interaction',
    'analyse_gateway_auth',
    'analyse_gateway_filtering',
    'analyse_reset_behaviour',
    'assess_fd_security',
    'assess_frame_security',
    'assess_secoc_strength',
    'assess_seed_quality',
    'attack_surface_report',
    'auth_state_machine',
    'brute_plan',
    'classify_did_security',
    'classify_secoc_profile',
    'compute_e2e',
    'correlate_ecu_seeds',
    'crack_seed_key',
    'detect_bus_segments',
    'detect_e2e',
    'detect_rewriting',
    'detect_secoc_bypass',
    'detect_secoc_layout',
    'detect_shared_secoc_keys',
    'detect_timing_side_channel',
    'differential_analysis',
    'disclosure_report',
    'discover_unlock_chains',
    'enumerate_plan',
    'export_gateway_report',
    'extract_unlock_sequence',
    'fingerprint_ecu',
    'gateway_compliance_report',
    'gateway_findings_to_dbc',
    'gateway_report',
    'identify_ecu',
    'infer_filter_rules',
    'infer_routing_table',
    'map_gateway',
    'oem_token_providers',
    'offline_tickets',
    'plan_probing',
    'predict_freshness',
    'preview_probe_plan',
    'replay_window',
    'request_oem_token',
    'scan_plan_non_standard',
    'security_policy',
    'security_addons',
    'verify_image',
    'try_secoc_key_recovery',
}


async def test_tools_registered_read_only():
    pytest.importorskip('mcp')
    names = await _tool_names()
    assert (
        names
        == {
            'bus_status',
            'connect',
            'disconnect',
            'list_identifiers',
            'get_frames',
            'decode_frame',
            'decode_protocol',
            'isobus_object_pools',
            'bap_summary',
            'timing',
            'analyze_identifier',
            'bit_activity',
            'extract_field',
            'related_signals',
            'capture_reaction',
            'mark',
            'clear_markers',
            'reaction_at_markers',
            'load_database',
            'unload_database',
            'secoc_status',
            'correlate',
            'promote_to_dbc',
            'list_interfaces',
            'list_plugins',
            'flexray_load_cluster',
            'flexray_read_log',
            'flexray_analyze_log',
            'flexray_decode',
            'canxl_read_log',
            'canxl_capture',
            'xcp_list_variables',
        }
        | SECURITY_ANALYSIS
        | BENCH_READ_ONLY
        | HIL_READ_ONLY
    )
    # No diagnostics, control, send or I/O tools in read-only mode
    assert not (names & (DIAGNOSTIC_READS | CONTROL_TOOLS | SEND_TOOLS | IO_TOOLS))


async def test_permission_tiers_gate_tools():
    pytest.importorskip('mcp')
    diagnostics = await _tool_names(allow_diagnostics=True)
    assert DIAGNOSTIC_READS <= diagnostics and not (diagnostics & (CONTROL_TOOLS | SEND_TOOLS))

    control = await _tool_names(allow_control=True)
    assert (DIAGNOSTIC_READS | CONTROL_TOOLS) <= control and not (control & SEND_TOOLS)

    send = await _tool_names(allow_send=True)
    assert (DIAGNOSTIC_READS | CONTROL_TOOLS | SEND_TOOLS) <= send  # --allow-send grants every bus tier
    assert not (send & IO_TOOLS)  # but not physical outputs

    io = await _tool_names(allow_io=True)
    assert IO_TOOLS <= io and not (io & (DIAGNOSTIC_READS | CONTROL_TOOLS | SEND_TOOLS))


async def test_resources_and_prompts_registered():
    pytest.importorskip('mcp')
    from can_explorer.mcp.server import build_mcp

    server = build_mcp(_service())
    resources = {str(resource.uri) for resource in await server.list_resources()}
    assert {'can://status', 'can://identifiers', 'can://frames', 'can://database'} <= resources
    prompts = {prompt.name for prompt in await server.list_prompts()}
    assert {'reverse_engineer_identifier', 'diagnose_trouble_codes', 'find_signal'} <= prompts


async def test_everything_has_a_name_title_and_description():
    """An agent picks tools by their description and a client shows people the title: every tool, resource and
    prompt (of every tier) carries both, and each gated tool says which tier it needs."""
    pytest.importorskip('mcp')
    from can_explorer.mcp.server import build_mcp

    server = build_mcp(_service(allow_send=True, allow_io=True))  # Every tier
    tools = await server.list_tools()
    resources = await server.list_resources()
    prompts = await server.list_prompts()
    for item in [*tools, *resources, *prompts]:
        assert item.name and item.title and item.description, item.name
        assert len(item.description) > 20, item.name
    for tool in tools:
        if tool.name in DIAGNOSTIC_READS:
            assert '--allow-diagnostics' in tool.description, tool.name
        elif tool.name in CONTROL_TOOLS:
            assert '--allow-control' in tool.description, tool.name
        elif tool.name in SEND_TOOLS:
            assert '--allow-send' in tool.description, tool.name
        elif tool.name in IO_TOOLS:
            assert '--allow-io' in tool.description, tool.name
        else:
            assert '--allow-' not in tool.description, tool.name
    # Resources are named for what they hold, not after the Python function behind them
    by_uri = {str(resource.uri): resource.name for resource in resources}
    assert by_uri == {
        'can://status': 'status',
        'can://identifiers': 'identifiers',
        'can://frames': 'frames',
        'can://database': 'database',
    }
    # Titles are distinct, so a client listing them can tell them apart
    titles = [tool.title for tool in tools]
    assert len(titles) == len(set(titles))


def test_cli_help_is_fast():
    """The command's --help works without building the server (the server is imported lazily inside main)."""
    result = CliRunner().invoke(main, ['--help'])
    assert result.exit_code == 0
    assert '--allow-send' in result.output and '--interface' in result.output
