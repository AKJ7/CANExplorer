import can
from can_explorer.testing.plugin import check_plugin

from canexplorer_example import ExamplePlugin
from canexplorer_example.decoder import HeartbeatDecoder


def test_conformance():
    """CANExplorer's conformance kit: metadata, register(), decoders on odd frames, MCP tool schemas, ..."""
    report = check_plugin(ExamplePlugin())
    assert report.ok, report.text()


def test_decoder():
    decoder = HeartbeatDecoder()
    heartbeat = can.Message(arbitration_id=0x7F0, data=[3, 7], is_extended_id=False)
    assert decoder.describe(heartbeat) == 'Heartbeat node 3 #7'
    assert decoder.describe(can.Message(arbitration_id=0x7F0, data=[3, 9], is_extended_id=False)).endswith('jumped)')
    assert decoder.describe(can.Message(arbitration_id=0x123, data=[3, 9], is_extended_id=False)) is None


def test_listener_and_tool():
    plugin = ExamplePlugin()
    plugin.on_heartbeat(can.Message(arbitration_id=0x7F0, data=[5, 1], is_extended_id=False))
    assert plugin.heartbeat_count() == {'heartbeats': 1, 'last_node': 5}
    plugin.reset()
    assert plugin.heartbeat_count()['heartbeats'] == 0


def test_trace_action():
    plugin = ExamplePlugin()
    heartbeat = can.Message(arbitration_id=0x7F0, data=[5, 1], is_extended_id=False)
    other = can.Message(arbitration_id=0x100, data=[], is_extended_id=False)
    assert plugin.count_in_selection([heartbeat, other, heartbeat]) == '2 example heartbeats in 3 frames'
