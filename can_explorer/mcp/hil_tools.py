"""MCP tools for the HIL bench: declared simulation variables (core/hil/variables.py) and I/O devices
(core/hil/io.py, core/hil/io_manager.py).

Tiers: reading variables, listing, opening and reading I/O devices, and the safe state are available in every tier
(opening a device configures no output; closing it and the safe state write the outputs' safe values). Setting a
variable needs the control tier (--allow-control). Writing or forcing an I/O output needs --allow-io, which no
other tier grants. In the GUI the tools use the connection's simulation variables and the application's I/O
devices; `can-mcp` has stores of its own. Registered by `register_hil_tools(mcp, service)` from server.build_mcp.
"""

import fnmatch
from typing import Any, Dict, List, Optional

from can_explorer.mcp.service import CanService

CONTROL_TIER = ' Control tier (--allow-control): changes simulation state.'
IO_TIER = ' I/O tier (--allow-io): drives a physical output of an I/O device.'


class HilTools:
    def __init__(self, service: CanService):
        self.service = service

    @property
    def variables(self):
        if self.service.variables is None:
            from can_explorer.core.hil.variables import Variables

            self.service.variables = Variables(lambda name, value: None)
        return self.service.variables

    @property
    def io(self):
        if self.service.io is None:
            from can_explorer.core.hil.io_manager import IoManager

            self.service.io = IoManager()
        return self.service.io

    # Variables

    def list_variables(self, pattern: str = '') -> Dict[str, Any]:
        variables = self.variables
        names = sorted(set(name for name, _ in variables.items()) | set(variables.declarations.names))
        if pattern:
            names = [name for name in names if fnmatch.fnmatchcase(name, pattern)]
        entries = []
        for name in names:
            declaration = variables.declaration(name)
            entry: Dict[str, Any] = {'name': name, 'value': variables.get(name), 'text': variables.text(name)}
            entry.update({'declared': declaration is not None})
            if declaration is not None:
                entry.update(declaration.to_dict())
            entries.append(entry)
        return {'variables': entries, 'namespaces': variables.declarations.namespaces()}

    def get_variable(self, name: str) -> Dict[str, Any]:
        variables = self.variables
        if name not in variables and variables.declaration(name) is None:
            return {'error': f'No variable {name!r}'}
        declaration = variables.declaration(name)
        return {
            'name': name,
            'value': variables.get(name),
            'text': variables.text(name),
            'declaration': declaration.to_dict() if declaration is not None else None,
        }

    def set_variable(self, name: str, value: Any) -> Dict[str, Any]:
        from can_explorer.core.hil.variables import VariableError

        self.service._require_control()
        try:
            self.variables.set_by_user(name, value)
        except VariableError as e:
            return {'error': str(e)}
        return self.get_variable(name)

    def declare_variables(self, path: str) -> Dict[str, Any]:
        from can_explorer.core.hil.variables import VariableError, load_declarations

        try:
            declarations, problems = load_declarations(path)
        except VariableError as e:
            return {'error': str(e)}
        for declaration in declarations:
            self.variables.declare(declaration, reset=False)
        return {'declared': declarations.names, 'problems': problems}

    # I/O

    def list_io_devices(self) -> Dict[str, Any]:
        from can_explorer.core.hil import io

        return {
            'found': io.find_devices(),
            'drivers': {
                name: {'description': d.description, 'available': d.available(), 'experimental': d.experimental}
                for name, d in io.drivers().items()
            },
            'open': self.io.describe(),
        }

    def open_io_device(
        self, alias: str, driver: str, device_id: str = '', options: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        from can_explorer.core.hil.io import IoError

        try:
            entry = self.io.open(alias, driver, device_id, **(options or {}))
        except (IoError, TypeError, OSError) as e:
            return {'error': str(e)}
        return {'opened': alias, 'channels': [channel.to_dict() for channel in entry.device.channels()]}

    def close_io_device(self, alias: str) -> Dict[str, Any]:
        if alias not in self.io.devices:
            return {'error': f'No I/O device is open as {alias!r}'}
        return {'closed': alias, 'errors': self.io.close(alias)}

    def read_io(self, alias: str = '', channels: Optional[List[str]] = None) -> Dict[str, Any]:
        from can_explorer.core.hil.io import IoError

        io = self.io
        if alias and alias not in io.devices:
            return {'error': f'No I/O device is open as {alias!r}'}
        io.poll_sync()
        values = {}
        for entry in io.describe():
            if alias and entry['alias'] != alias:
                continue
            for channel in entry['channels']:
                if channels and channel['name'] not in channels:
                    continue
                values[f'{entry["alias"]}/{channel["name"]}'] = {
                    key: channel[key] for key in ('value', 'unit', 'kind', 'forced', 'timestamp', 'clock')
                }
        missing = [name for name in channels or [] if not any(key.endswith('/' + name) for key in values)]
        if missing:
            raise IoError(f'No channel {", ".join(missing)}')
        return {'values': values, 'errors': io.errors[-10:]}

    def write_io(self, alias: str, channel: str, value: Any) -> Dict[str, Any]:
        from can_explorer.core.hil.io import IoError

        self.service._require_io()
        try:
            self.io.write(alias, channel, value, wait=True)
        except IoError as e:
            return {'error': str(e)}
        forced = f'{alias}/{channel}' in self.io.forced
        return {'written': f'{alias}/{channel}', 'value': self.io.value(alias, channel), 'forced': forced}

    def force_io(self, alias: str, channel: str, value: Any = None, release: bool = False) -> Dict[str, Any]:
        from can_explorer.core.hil.io import IoError

        self.service._require_io()
        try:
            if release:
                self.io.release(alias, channel)
            else:
                self.io.force(alias, channel, value)
        except IoError as e:
            return {'error': str(e)}
        return {'forced': sorted(self.io.forced)}

    def io_safe_state(self) -> Dict[str, Any]:
        return {'errors': self.io.safe_state(), 'devices': list(self.io.devices)}


def register_hil_tools(mcp, service: CanService) -> HilTools:  # noqa: C901 - a flat list of registrations
    hil = HilTools(service)

    @mcp.tool(
        name='list_variables',
        title='Simulation variables',
        description='The simulation variables with their values; declared ones with type, unit, range and access. '
        'pattern filters names with shell wildcards ("Bench::*").',
    )
    async def list_variables(pattern: str = '') -> Dict[str, Any]:
        return hil.list_variables(pattern)

    @mcp.tool(name='get_variable', title='Read a variable', description='The value and declaration of a variable.')
    async def get_variable(name: str) -> Dict[str, Any]:
        return hil.get_variable(name)

    @mcp.tool(
        name='declare_variables',
        title='Declare variables from a file',
        description='Declare the variables of a CANExplorer variable file (.json) or a CANoe system variable file '
        '(.vsysvar); declared variables refuse values of the wrong type or outside their range.',
    )
    async def declare_variables(path: str) -> Dict[str, Any]:
        return hil.declare_variables(path)

    @mcp.tool(
        name='list_io_devices',
        title='I/O devices',
        description='The I/O drivers (simulated, aio_usb, nidaqmx, labjack, modbus), the devices they find, and the '
        'open devices with their channels and latest values.',
    )
    async def list_io_devices() -> Dict[str, Any]:
        return hil.list_io_devices()

    @mcp.tool(
        name='open_io_device',
        title='Open an I/O device',
        description='Open an I/O device under an alias (used as io:ALIAS/CHANNEL). driver: simulated, aio_usb, '
        'nidaqmx, labjack or modbus; device_id from list_io_devices (modbus: host or host:port). options: the '
        'driver\'s options, e.g. {"channels": [...]} (labjack and modbus need their channel list). Opening drives '
        'no output.',
    )
    async def open_io_device(
        alias: str, driver: str, device_id: str = '', options: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        return hil.open_io_device(alias, driver, device_id, options)

    @mcp.tool(
        name='close_io_device',
        title='Close an I/O device',
        description="Write the device's safe output values and close it.",
    )
    async def close_io_device(alias: str) -> Dict[str, Any]:
        return hil.close_io_device(alias)

    @mcp.tool(
        name='read_io',
        title='Read I/O channels',
        description='Read the inputs of the open I/O devices now (alias: one device; channels: some channels) with '
        'their units; outputs show the last value written. forced=true marks an overridden channel.',
    )
    async def read_io(alias: str = '', channels: Optional[List[str]] = None) -> Dict[str, Any]:
        return hil.read_io(alias, channels)

    @mcp.tool(
        name='io_safe_state',
        title='Put the I/O outputs into their safe state',
        description='Release every forced channel and write the safe value of every output of every open device. '
        'Always allowed.',
    )
    async def io_safe_state() -> Dict[str, Any]:
        return hil.io_safe_state()

    if service.can_control:

        @mcp.tool(
            name='set_variable',
            title='Set a variable',
            description='Set a simulation variable (numbers, true/false, text, or a list for arrays; enum variables '
            'also take a value name). Read-only variables and values outside a declared range are refused.'
            + CONTROL_TIER,
        )
        async def set_variable(name: str, value: Any) -> Dict[str, Any]:
            return hil.set_variable(name, value)

    if service.allow_io:

        @mcp.tool(
            name='write_io',
            title='Write an I/O output',
            description='Write an output channel: a level (true/false) for digital outputs, else a number in the '
            "channel's unit (V, % duty, Ω). Values outside the channel range are refused; a forced output keeps "
            'its forced value.' + IO_TIER,
        )
        async def write_io(alias: str, channel: str, value: Any) -> Dict[str, Any]:
            return hil.write_io(alias, channel, value)

        @mcp.tool(
            name='force_io',
            title='Force or release an I/O channel',
            description='Override a channel: a forced output is written and ignores other writes, a forced input '
            'reports the given value to bindings and tests. release=true ends the override.' + IO_TIER,
        )
        async def force_io(alias: str, channel: str, value: Any = None, release: bool = False) -> Dict[str, Any]:
            return hil.force_io(alias, channel, value, release)

    return hil
