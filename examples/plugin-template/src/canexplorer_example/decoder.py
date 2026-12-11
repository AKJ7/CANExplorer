"""The example heartbeat protocol, made up for the template: identifier 0x7F0, byte 0 the node, byte 1 a counter."""

from typing import Dict, Optional

HEARTBEAT_ID = 0x7F0


class HeartbeatDecoder:
    """A protocol decoder: `describe(msg)` returns a text for frames it knows and None for every other frame (never
    raises); `reset()` forgets the state. It runs for every frame, so keep it cheap."""

    name = 'Example heartbeat'

    def __init__(self) -> None:
        self._counters: Dict[int, int] = {}

    def describe(self, msg) -> Optional[str]:
        if msg.arbitration_id != HEARTBEAT_ID or msg.is_extended_id or msg.is_error_frame or len(msg.data) < 2:
            return None
        node, counter = msg.data[0], msg.data[1]
        previous = self._counters.get(node)
        self._counters[node] = counter
        lost = previous is not None and counter != (previous + 1) % 256
        return f'Heartbeat node {node} #{counter}' + (' (counter jumped)' if lost else '')

    def reset(self) -> None:
        self._counters.clear()
