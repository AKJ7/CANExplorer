"""The public plugin API: what a CANExplorer plugin imports. See docs/development/writing-a-plugin.md.

    from can_explorer.plugins import Plugin, PluginContext

    class MyPlugin(Plugin):
        name = 'my-plugin'
        version = '0.1.0'
        api_version = '1.1'
        description = 'What it adds'

        def register(self, ctx: PluginContext) -> None:
            ctx.add_decoder(MyDecoder)

    plugin = MyPlugin()

and in the package's pyproject.toml:

    [project.entry-points."can_explorer.plugins"]
    my-plugin = "my_package:plugin"

Since API 1.1 a plugin can send diagnostic requests on the user's active connection, once the user allowed it:

    async with ctx.diagnostics.uds(request=0x714, response=0x77E) as uds:
        vin = await uds.read_data_by_identifier(0xF190)
    async with ctx.diagnostics.kwp(KwpLink.tp20(0x09)) as kwp:
        identification = await kwp.read_identification(0x9B)

Only the names here are the stable API (versioned by API_VERSION); everything under can_explorer.core may change.

`python -m can_explorer.plugins new <name> [--directory DIR]` creates a plugin project from the template.
"""

from can_explorer.core.app.plugin_diagnostics import (
    DiagnosticsAccess,
    DiagnosticsError,
    DiagnosticsRefused,
    DiagnosticsUnavailable,
    TransportInUse,
)
from can_explorer.core.app.plugins import API_VERSION, Plugin, PluginContext, PluginSettings
from can_explorer.core.diagnostics.kwp_transport import KwpLink

__all__ = [
    'API_VERSION',
    'DiagnosticsAccess',
    'DiagnosticsError',
    'DiagnosticsRefused',
    'DiagnosticsUnavailable',
    'KwpLink',
    'Plugin',
    'PluginContext',
    'PluginSettings',
    'TransportInUse',
]


def main(argv=None) -> int:
    import argparse
    from pathlib import Path

    from can_explorer.core.app import plugin_scaffold

    parser = argparse.ArgumentParser(prog='python -m can_explorer.plugins', description='CANExplorer plugin tools.')
    commands = parser.add_subparsers(dest='command', required=True)
    new = commands.add_parser('new', help='Create a plugin project from the template.')
    new.add_argument('name', help='Plugin name, e.g. "acme-bus" (the package becomes canexplorer_acme_bus).')
    new.add_argument('--directory', '-d', default='.', help='Where to create the project folder (default: here).')
    arguments = parser.parse_args(argv)
    try:
        project = plugin_scaffold.create(arguments.name, Path(arguments.directory))
    except plugin_scaffold.ScaffoldError as e:
        parser.exit(1, f'error: {e}\n')
    print(f'Created {project}. Next: cd {project} && uv sync && uv run pytest')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
