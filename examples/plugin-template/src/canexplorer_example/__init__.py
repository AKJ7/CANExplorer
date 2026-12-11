"""example: a CANExplorer plugin (from the template: replace the example contributions with your own).

Everything is added through `ctx` in `register`; CANExplorer withdraws it all when the plugin is disabled.
"""

from pathlib import Path

from can_explorer.plugins import Plugin, PluginContext

from canexplorer_example.decoder import HEARTBEAT_ID, HeartbeatDecoder

HERE = Path(__file__).parent


class ExamplePlugin(Plugin):
    name = 'example'
    version = '0.1.0'
    api_version = '1.0'
    description = 'Template plugin: an example decoder, listener, MCP tool, action and view'

    def __init__(self) -> None:
        self.heartbeats = 0
        self.last_node = None

    def register(self, ctx: PluginContext) -> None:
        ctx.add_decoder(HeartbeatDecoder)
        # Filtered: frames with other identifiers cost nothing
        ctx.add_listener(self.on_heartbeat, ids=[HEARTBEAT_ID])
        ctx.add_mcp_tool(
            'heartbeat_count',
            self.heartbeat_count,
            description='How many example heartbeat frames (identifier 0x7F0) were received, and the last node.',
        )
        ctx.add_action('reset', 'Reset the heartbeat count', self.reset)
        ctx.add_view('heartbeats', 'Heartbeats', HERE / 'HeartbeatView.qml', controller=self.create_controller)

    def on_heartbeat(self, msg) -> None:
        self.heartbeats += 1
        if msg.data:
            self.last_node = msg.data[0]

    def heartbeat_count(self) -> dict:
        return {'heartbeats': self.heartbeats, 'last_node': self.last_node}

    def reset(self) -> None:
        self.heartbeats = 0
        self.last_node = None

    def create_controller(self):
        # Qt is imported only here: the MCP server loads plugins without it
        from canexplorer_example.controller import HeartbeatController

        return HeartbeatController(self)


plugin = ExamplePlugin()
