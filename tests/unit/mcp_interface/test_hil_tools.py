"""The HIL MCP tools: simulation variables and I/O devices, and their tiers (control for variables, --allow-io for
outputs)."""

import pytest

from can_explorer.core.hil.variables import VariableDeclaration, save_declarations
from can_explorer.mcp.hil_tools import HilTools
from can_explorer.mcp.service import CanService, SendNotAllowed


def tools(**flags):
    hil = HilTools(CanService(**flags))
    return hil


def test_variables(tmp_path):
    hil = tools(allow_control=True)
    path = save_declarations(
        [
            VariableDeclaration('Bench::KL30', 'float', 'V', 0, 16, 12.0),
            VariableDeclaration('Bench::Mode', 'enum', values={0: 'Off', 1: 'Run'}),
            VariableDeclaration('Bench::Measured', 'float', read_only=True),
        ],
        tmp_path / 'bench.json',
    )
    assert hil.declare_variables(str(path)) == {
        'declared': ['Bench::KL30', 'Bench::Mode', 'Bench::Measured'],
        'problems': [],
    }
    hil.variables['free'] = 3
    listed = hil.list_variables('Bench::*')
    assert [entry['name'] for entry in listed['variables']] == ['Bench::KL30', 'Bench::Measured', 'Bench::Mode']
    assert listed['namespaces'] == ['Bench']
    assert hil.get_variable('Bench::KL30')['text'] == '12 V'
    assert hil.set_variable('Bench::Mode', 'Run')['value'] == 1
    assert 'above the maximum' in hil.set_variable('Bench::KL30', 20)['error']
    assert 'read-only' in hil.set_variable('Bench::Measured', 1.0)['error']
    assert hil.get_variable('nothing') == {'error': "No variable 'nothing'"}
    assert 'error' in hil.declare_variables(str(tmp_path / 'missing.json'))
    with pytest.raises(SendNotAllowed, match='--allow-control'):
        tools().set_variable('x', 1)


def test_io_devices_and_the_io_tier():
    hil = tools(allow_io=True)
    listed = hil.list_io_devices()
    assert any(entry['driver'] == 'simulated' for entry in listed['found'])
    assert listed['drivers']['simulated']['experimental'] is False and listed['open'] == []
    opened = hil.open_io_device('sim', 'simulated')
    assert any(channel['name'] == 'ao0' for channel in opened['channels'])
    assert 'error' in hil.open_io_device('sim', 'simulated')
    assert 'error' in hil.open_io_device('x', 'nothing')
    assert hil.write_io('sim', 'ao0', 3.0) == {'written': 'sim/ao0', 'value': 3.0, 'forced': False}
    assert 'above the channel maximum' in hil.write_io('sim', 'ao0', 30)['error']
    values = hil.read_io('sim', ['ai0', 'ao0'])['values']
    assert set(values) == {'sim/ai0', 'sim/ao0'}
    assert values['sim/ai0']['value'] == 3.0 and values['sim/ai0']['unit'] == 'V'
    assert hil.force_io('sim', 'ai1', 5.0) == {'forced': ['sim/ai1']}
    forced = hil.read_io('sim', ['ai1'])['values']['sim/ai1']
    assert forced['value'] == 5.0 and forced['forced'] is True
    assert hil.force_io('sim', 'ai1', release=True) == {'forced': []}
    assert hil.io_safe_state() == {'errors': [], 'devices': ['sim']}
    assert hil.read_io('sim', ['ai0'])['values']['sim/ai0']['value'] == 0.0
    assert hil.read_io('nothing') == {'error': "No I/O device is open as 'nothing'"}
    assert hil.close_io_device('sim') == {'closed': 'sim', 'errors': []}
    assert 'error' in hil.close_io_device('sim')


def test_outputs_need_the_io_tier_which_send_does_not_grant():
    hil = tools(allow_send=True)
    hil.open_io_device('sim', 'simulated')
    for call in (lambda: hil.write_io('sim', 'do0', True), lambda: hil.force_io('sim', 'do0', True)):
        with pytest.raises(SendNotAllowed, match='--allow-io'):
            call()
    hil.read_io()  # Reading and the safe state are always allowed
    assert hil.io_safe_state()['errors'] == []
    hil.close_io_device('sim')


def test_the_gui_hands_in_its_own_stores():
    from can_explorer.core.hil.io_manager import IoManager
    from can_explorer.core.hil.variables import Variables

    service = CanService(allow_io=True)
    service.variables, service.io = Variables(lambda name, value: None), IoManager()
    hil = HilTools(service)
    assert hil.variables is service.variables and hil.io is service.io
