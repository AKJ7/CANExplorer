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
    description = 'Template plugin: an example decoder, listener, MCP tool, actions, view and translation'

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
        ctx.add_trace_action('count', 'Count example heartbeats', self.count_in_selection)
        ctx.add_view('heartbeats', 'Heartbeats', HERE / 'HeartbeatView.qml', controller=self.create_controller)
        # Qt Linguist files <anything>_<language>.ts (or compiled .qm) for the qsTr texts of the view
        ctx.add_translations(HERE / 'i18n')

    def on_heartbeat(self, msg) -> None:
        self.heartbeats += 1
        if msg.data:
            self.last_node = msg.data[0]

    def heartbeat_count(self) -> dict:
        return {'heartbeats': self.heartbeats, 'last_node': self.last_node}

    def reset(self) -> None:
        self.heartbeats = 0
        self.last_node = None

    def count_in_selection(self, messages) -> str:
        # The selected trace frames as can.Message; the returned text is shown under the trace
        count = sum(1 for msg in messages if msg.arbitration_id == HEARTBEAT_ID and not msg.is_extended_id)
        return f'{count} example heartbeats in {len(messages)} frames'

    def create_controller(self):
        # Qt is imported only here: the MCP server loads plugins without it
        from canexplorer_example.controller import HeartbeatController

        return HeartbeatController(self)


plugin = ExamplePlugin()
