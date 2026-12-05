"""The Measurement setup tool: one picture of how frames flow through all connections (core/app/measurement_setup.py
draws the graph). Its boxes change the existing settings through the same controllers as the other views: the display
filter of the trace, the recording blocks of a connection, the gateway rules, starting and stopping the simulation,
the restbus and the generators. A box's `action` tells QML which existing view or dialog to open."""

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QObject, QTimer, QUrl, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.app.measurement_setup import build_graph

REFRESH_MS = 1000


def describe_connection(connection) -> Dict[str, Any]:
    """The setup description of an open connection (see core/app/measurement_setup.py)."""
    session = connection.session
    recordings: List[Dict[str, Any]] = [
        {
            'id': 'main',
            'name': 'Recording',
            'file': Path(connection.recording_file).name if connection.recording else 'not recording',
            'filter': '',
            'trigger': session.recorder.trigger.start if connection.recording_triggered else '',
            'active': connection.recording,
        }
    ]
    for block in connection.recording_blocks:
        recordings.append(
            {
                'id': f'block:{block["index"]}',
                'name': block['name'],
                'file': block['file'],
                'filter': block['filter'],
                'trigger': block['trigger'],
                'active': block['active'],
            }
        )
    senders: List[Dict[str, Any]] = []
    simulation = connection.simulation
    for script in simulation.runtime.scripts:
        nodes = script.nodes or [None]
        for node in nodes:
            senders.append(
                {
                    'id': f'node:{script.path.name}:{node.name if node is not None else ""}',
                    'kind': 'simulation',
                    'label': node.name if node is not None else script.path.name,
                    'detail': f'Simulation node, {script.path.name}' if node is not None else script.error or 'Script',
                    'active': bool(simulation.running),
                }
            )
    restbus = connection.restbus
    if restbus.enabled_count:
        senders.append(
            {
                'id': 'restbus',
                'kind': 'restbus',
                'label': 'Restbus',
                'detail': f'{restbus.enabled_count} messages',
                'active': bool(restbus.running),
            }
        )
    bench = connection.bench
    if bench.generators:
        senders.append(
            {
                'id': 'generators',
                'kind': 'generators',
                'label': 'Signal generators',
                'detail': ', '.join(row['target'] for row in bench.generators),
                'active': bool(bench.generators_running),
            }
        )
    if getattr(bench, '_nm', None) is not None:
        senders.append({'id': 'nm', 'kind': 'nm', 'label': 'NM node', 'detail': 'AUTOSAR CanNm', 'active': True})
    periodic = connection.periodic_count
    if periodic:
        senders.append(
            {
                'id': 'periodic',
                'kind': 'periodic',
                'label': 'Periodic frames',
                'detail': f'{periodic} from the transmit panel',
                'active': True,
            }
        )
    return {
        'name': connection.name,
        'kind': 'replay' if connection.is_replay else 'bus',
        'detail': connection.description,
        'active': bool(connection.connected),
        'filter': connection.filter_text,
        'recordings': recordings,
        'senders': senders,
    }


def describe_setup(manager) -> Dict[str, Any]:
    gateway = manager.gateway
    return {
        'connections': [describe_connection(connection) for connection in manager.connections],
        'gateway': {'running': bool(gateway.running), 'rules': gateway.rules},
    }


class MeasurementSetupController(QObject):
    changed = pyqtSignal()
    # A box asked to open a view: tool key (e.g. 'gateway') or '' with a connection index and its page key, or
    # 'record' to open the record dialog of a connection
    open_requested = pyqtSignal(str, int, str)

    def __init__(self, manager, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._manager = manager
        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self.changed)  # Running only while the view is shown (`active`)
        manager.connections_changed.connect(self.changed)

    active_changed = pyqtSignal()

    @pyqtProperty(bool, notify=active_changed)
    def active(self) -> bool:
        return self._timer.isActive()

    @active.setter
    def active(self, active: bool):
        if active and not self._timer.isActive():
            self._timer.start()
            self.changed.emit()
        elif not active and self._timer.isActive():
            self._timer.stop()
        self.active_changed.emit()

    @pyqtProperty('QVariantMap', notify=changed)
    def graph(self) -> Dict[str, Any]:
        return build_graph(describe_setup(self._manager)).to_dict()

    # Resolving boxes

    def _connection(self, node_id: str) -> Tuple[Optional[Any], List[str]]:
        head, *rest = node_id.split(':')
        if not head.startswith('c'):
            return None, []
        try:
            index = int(head[1:])
        except ValueError:
            return None, []
        connections = self._manager.connections
        return (connections[index] if 0 <= index < len(connections) else None), rest

    @staticmethod
    def _block_index(rest: List[str]) -> Optional[int]:
        if len(rest) == 3 and rest[0] == 'recording' and rest[1] == 'block':
            return int(rest[2])
        return None

    # Edits

    @pyqtSlot(str, str, result=str)
    def set_filter(self, node_id: str, text: str) -> str:
        """The display filter of a connection, or the filter of a recording block. Returns an error, or ''."""
        connection, rest = self._connection(node_id)
        if connection is None:
            return 'No such box'
        if rest == ['filter']:
            connection.set_filter(text)
            error = connection.filter_error
        else:
            index = self._block_index(rest)
            error = connection.set_recording_block_filter(index, text) if index is not None else 'No filter here'
        self.changed.emit()
        return error

    @pyqtSlot(str, result=str)
    def toggle(self, node_id: str) -> str:
        """Start or stop what a box stands for: a connection, a recording, a simulation, the restbus, the
        generators, a gateway rule. Returns an error, 'record' when the record dialog must ask for a file, or ''."""
        if node_id.startswith('gateway:'):
            gateway = self._manager.gateway
            index = int(node_id.split(':')[1])
            rules = gateway.rules
            if 0 <= index < len(rules):
                gateway.set_rule_enabled(index, not rules[index]['enabled'])
            self.changed.emit()
            return ''
        connection, rest = self._connection(node_id)
        if connection is None:
            return 'No such box'
        error = ''
        kind = rest[1] if len(rest) > 1 else ''
        if rest == ['source']:
            if connection.connected:
                connection.close()
            else:
                connection.open()
        elif rest == ['recording', 'main']:
            if not connection.recording:
                return 'record'
            connection.stop_recording()
        elif self._block_index(rest) is not None:
            index = self._block_index(rest)
            if connection.recording_blocks[index]['active']:
                connection.stop_recording_block(index)
            else:
                error = connection.start_recording_block(index)
        elif rest and rest[0] == 'sender' and kind == 'node':
            simulation = connection.simulation
            if simulation.running:
                simulation.stop()
            else:
                error = simulation.start()
        elif rest == ['sender', 'restbus']:
            restbus = connection.restbus
            if restbus.running:
                restbus.stop()
            else:
                error = restbus.start()
        elif rest == ['sender', 'generators']:
            bench = connection.bench
            if bench.generators_running:
                bench.stop_generators()
            else:
                error = bench.start_generators()
        else:
            error = 'This box cannot be started or stopped here'
        self.changed.emit()
        return error or ''

    @pyqtSlot(str)
    def remove(self, node_id: str):
        connection, rest = self._connection(node_id)
        index = self._block_index(rest)
        if connection is not None and index is not None:
            connection.remove_recording_block(index)
            self.changed.emit()

    @pyqtSlot(int, QUrl, 'QVariantMap', result=str)
    def add_recording(self, connection_index: int, url: QUrl, options: Dict[str, Any]) -> str:
        """A recording block of a connection, started at once when the connection is open. Options as for the
        record dialog plus name and filter. Returns an error, or ''."""
        connections = self._manager.connections
        if not 0 <= connection_index < len(connections):
            return 'No such connection'
        connection = connections[connection_index]
        error = connection.add_recording_block({**options, 'url': url, 'record_now': connection.connected})
        self.changed.emit()
        return error

    @pyqtSlot(str)
    def open(self, node_id: str):
        """Ask QML to open what a box stands for (its `action`)."""
        graph = build_graph(describe_setup(self._manager))
        node = next((node for node in graph.nodes if node.id == node_id), None)
        if node is None or not node.action:
            return
        what, _, target = node.action.partition(':')
        if what == 'tool':
            self.open_requested.emit(target, -1, '')
        elif what == 'dialog':
            self.open_requested.emit(target, node.connection, '')
        else:
            self.open_requested.emit('', node.connection, target)
