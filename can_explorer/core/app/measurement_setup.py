"""The measurement setup as a graph: how frames flow from what sends them, through the buses and playbacks, to the
recordings and to the views behind each connection's display filter, with the gateway between connections.

The graph shows and edits what exists; it is not a second configuration. It is built from a *description*, a plain
dict made from the open connections (gui/measurement_setup.py) or from a workspace file (`describe_workspace`), so
the same graph can be checked without a GUI:

    {'connections': [{'name', 'kind': 'bus' | 'replay', 'detail', 'active', 'filter',
                      'recordings': [{'id', 'name', 'file', 'filter', 'trigger', 'active'}],
                      'senders': [{'id', 'kind', 'label', 'detail', 'active'}]}],
     'gateway': {'running': bool, 'rules': [{'index', 'name', 'source', 'destination', 'filter', 'enabled'}]}}

Columns, left to right: what sends onto a bus (simulation scripts, the restbus, signal generators, the NM node, gateway
rules forwarding from another connection), the bus or playback, the recordings and the display filter, the views.
Each connection is a band of rows; a box knows what it opens (`action`) and what can be edited on it (`edit`).

Qt-free.
"""

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List

SENDERS, SOURCES, FILTERS, VIEWS = range(4)
COLUMN_TITLES = ('Sends', 'Bus', 'Filters and recordings', 'Views')


@dataclass(frozen=True)
class SetupNode:
    id: str
    kind: str  # sender, source, filter, recording, views, gateway
    label: str
    detail: str
    column: int
    row: int
    connection: int = -1  # Index of the connection it belongs to
    active: bool = False  # Connected, running, recording or enabled
    action: str = ''  # What the box opens: 'page:<view>' of its connection, or 'tool:<tool>'
    edit: str = ''  # What can be changed on the box: 'filter', 'toggle' (start/stop), 'remove' (comma-separated)
    value: str = ''  # The current value of an editable filter


@dataclass(frozen=True)
class SetupEdge:
    source: str
    target: str
    label: str = ''
    active: bool = True


@dataclass
class SetupGraph:
    nodes: List[SetupNode] = field(default_factory=list)
    edges: List[SetupEdge] = field(default_factory=list)
    rows: int = 0

    def node(self, ident: str) -> SetupNode:
        return next(node for node in self.nodes if node.id == ident)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'nodes': [asdict(node) for node in self.nodes],
            'edges': [asdict(edge) for edge in self.edges],
            'rows': self.rows,
            'columns': list(COLUMN_TITLES),
        }


SENDER_PAGES = {
    'simulation': 'page:simulation',
    'restbus': 'page:restbus',
    'generators': 'page:bench',
    'nm': 'page:bench',
    'periodic': 'page:trace',
}


def build_graph(description: Dict[str, Any]) -> SetupGraph:
    """The graph of a setup description (see the module docstring)."""
    graph = SetupGraph()
    connections = description.get('connections') or []
    names = {entry.get('name'): index for index, entry in enumerate(connections)}
    gateway = description.get('gateway') or {}
    rules = gateway.get('rules') or []
    row = 0
    for index, entry in enumerate(connections):
        name = str(entry.get('name', f'Connection {index + 1}'))
        prefix = f'c{index}'
        source_id = f'{prefix}:source'
        senders = list(entry.get('senders') or [])
        recordings = list(entry.get('recordings') or [])
        incoming = [rule for rule in rules if rule.get('destination') == name]
        height = max(1, len(senders) + len(incoming), len(recordings) + 1)
        replay = entry.get('kind') == 'replay'
        graph.nodes.append(
            SetupNode(
                source_id,
                'source',
                name,
                str(entry.get('detail', 'Playback' if replay else 'Bus')),
                SOURCES,
                row,
                index,
                bool(entry.get('active')),
                'page:dashboard',
                'toggle',
            )
        )
        sender_row = row
        for sender in senders:
            ident = f'{prefix}:sender:{sender.get("id", sender.get("kind"))}'
            kind = str(sender.get('kind', ''))
            graph.nodes.append(
                SetupNode(
                    ident,
                    'sender',
                    str(sender.get('label', kind)),
                    str(sender.get('detail', '')),
                    SENDERS,
                    sender_row,
                    index,
                    bool(sender.get('active')),
                    SENDER_PAGES.get(kind, ''),
                    'toggle' if kind in ('simulation', 'restbus', 'generators') else '',
                )
            )
            graph.edges.append(SetupEdge(ident, source_id, 'sends', bool(sender.get('active'))))
            sender_row += 1
        for rule in incoming:
            ident = f'gateway:{rule.get("index")}'
            graph.nodes.append(
                SetupNode(
                    ident,
                    'gateway',
                    str(rule.get('name', 'Gateway rule')),
                    f'{rule.get("source")} → {name}' + (f', filter {rule["filter"]}' if rule.get('filter') else ''),
                    SENDERS,
                    sender_row,
                    index,
                    bool(rule.get('enabled')) and bool(gateway.get('running')),
                    'tool:gateway',
                    'toggle',
                )
            )
            graph.edges.append(SetupEdge(ident, source_id, 'forwards', bool(rule.get('enabled'))))
            source_index = names.get(rule.get('source'))
            if source_index is not None:
                graph.edges.append(SetupEdge(f'c{source_index}:source', ident, 'receives', bool(rule.get('enabled'))))
            sender_row += 1
        display_filter = str(entry.get('filter', ''))
        filter_id = f'{prefix}:filter'
        graph.nodes.append(
            SetupNode(
                filter_id,
                'filter',
                'Display filter',
                display_filter or 'every frame',
                FILTERS,
                row,
                index,
                bool(display_filter),
                'page:trace',
                'filter',
                display_filter,
            )
        )
        graph.edges.append(SetupEdge(source_id, filter_id))
        views_id = f'{prefix}:views'
        graph.nodes.append(
            SetupNode(
                views_id,
                'views',
                'Views',
                str(entry.get('views', 'Trace, overview, signals, state tracker, dashboard')),
                VIEWS,
                row,
                index,
                bool(entry.get('active')),
                'page:trace',
            )
        )
        graph.edges.append(SetupEdge(filter_id, views_id))
        for offset, recording in enumerate(recordings, start=1):
            ident = f'{prefix}:recording:{recording.get("id", offset)}'
            parts = [str(recording.get('file', ''))]
            parts.append(f'filter {recording["filter"]}' if recording.get('filter') else 'every frame')
            if recording.get('trigger'):
                parts.append(f'trigger {recording["trigger"]}')
            main = str(recording.get('id')) == 'main'
            graph.nodes.append(
                SetupNode(
                    ident,
                    'recording',
                    str(recording.get('name', 'Recording')),
                    ', '.join(part for part in parts if part),
                    FILTERS,
                    row + offset,
                    index,
                    bool(recording.get('active')),
                    'dialog:record' if main else '',
                    'toggle' if main else 'toggle,filter,remove',
                    str(recording.get('filter', '')),
                )
            )
            graph.edges.append(SetupEdge(source_id, ident, 'records', bool(recording.get('active'))))
        row += height
    graph.rows = row
    return graph


def _connection_detail(entry: Dict[str, Any]) -> str:
    if entry.get('kind') == 'replay':
        return f'Playback of {Path(str(entry.get("path", ""))).name}'
    settings = entry.get('settings') or {}
    interface, channel = settings.get('interface', ''), settings.get('channel', '')
    return ' '.join(str(part) for part in (interface, channel) if part) or 'Bus'


def describe_workspace(data: Dict[str, Any]) -> Dict[str, Any]:
    """A setup description from a workspace file's contents (gui/workspace.py): what it would set up when opened,
    with nothing running."""
    connections = []
    for entry in data.get('connections') or []:
        senders = []
        for script in (entry.get('simulation') or {}).get('scripts') or []:
            senders.append(
                {'id': f'script:{script}', 'kind': 'simulation', 'label': Path(script).name, 'detail': 'Simulation'}
            )
        if entry.get('restbus'):
            senders.append({'id': 'restbus', 'kind': 'restbus', 'label': 'Restbus', 'detail': 'Database messages'})
        bench = entry.get('bench') or {}
        if bench.get('generators'):
            count = len(bench['generators'])
            senders.append(
                {
                    'id': 'generators',
                    'kind': 'generators',
                    'label': 'Generators',
                    'detail': f'{count} signal generators',
                }
            )
        recordings = []
        for number, block in enumerate(entry.get('recordings') or [], start=1):
            trigger = block.get('trigger') or {}
            recordings.append(
                {
                    'id': f'block:{number}',
                    'name': block.get('name', f'Recording {number}'),
                    'file': Path(str(block.get('path', ''))).name,
                    'filter': block.get('filter', ''),
                    'trigger': trigger.get('start', ''),
                    'active': False,
                }
            )
        connections.append(
            {
                'name': entry.get('name', ''),
                'kind': entry.get('kind', 'bus'),
                'detail': _connection_detail(entry),
                'active': False,
                'filter': entry.get('filter', ''),
                'recordings': recordings,
                'senders': senders,
            }
        )
    gateway = data.get('gateway') or {}
    rules = [{**rule, 'index': index} for index, rule in enumerate(gateway.get('rules') or [])]
    return {'connections': connections, 'gateway': {'running': False, 'rules': rules}}
