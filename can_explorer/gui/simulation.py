import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import can
from PyQt6.QtCore import QObject, QTimer, QUrl, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtQml import qmlEngine

from can_explorer.core.bus.frames import parse_can_id, parse_hex_bytes
from can_explorer.core.databases.decoding import signal_value_matches
from can_explorer.core.hil.bindings import (
    Binding,
    BindingError,
    binding_edges,
    bindings_from_list,
    check_bindings,
    fmu_writers,
)
from can_explorer.core.hil.variables import (
    TYPES,
    Declarations,
    VariableDeclaration,
    VariableError,
    load_declarations,
    parse_value_text,
    save_declarations,
)
from can_explorer.gui.models import LogLinesModel, RowsModel
from can_explorer.scripting import ScriptError, ScriptRuntime
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

MAX_CONSOLE_LINES = 1_000
PANEL_REFRESH_INTERVAL_MS = 50
VARIABLES_REFRESH_INTERVAL_MS = 100  # Variables set by scripts are shown at most this often


def _local_path(url: QUrl | str) -> Path:
    if isinstance(url, QUrl):
        return Path(url.toLocalFile() if url.isLocalFile() else url.toString())
    return Path(url)


def _range_text(declaration) -> str:
    if declaration.type == 'enum':
        return ', '.join(f'{value}={text}' for value, text in declaration.values.items())
    low = '' if declaration.minimum is None else f'{declaration.minimum:g}'
    high = '' if declaration.maximum is None else f'{declaration.maximum:g}'
    return f'{low} … {high}' if low or high else ''


def _conversion_text(binding) -> str:
    if binding.table:
        return 'table ' + ' '.join(f'{x:g}:{y:g}' for x, y in binding.table)
    if binding.converts:
        return f'× {binding.scale:g} + {binding.offset:g}'
    return ''


def _format(value: Any, unit: str = '') -> str:
    if value is None:
        return '–'
    text = f'{value:g}' if isinstance(value, float) else str(value)
    return f'{text} {unit}' if unit else text


class Watch(QObject):
    """Live value of a signal or variable for QML bindings: `panel.signal('EngineData.EngineSpeed').value`."""

    changed = pyqtSignal()

    def __init__(self, key: str, unit: str = '', parent: Optional[QObject] = None):
        super().__init__(parent)
        self._key = key
        self._unit = unit
        self._value = None
        self._dirty = False

    def set_value(self, value: Any) -> None:
        if value != self._value:
            self._value = value
            self._dirty = True

    def flush(self) -> None:
        if self._dirty:
            self._dirty = False
            self.changed.emit()

    @pyqtProperty(str, constant=True)
    def key(self) -> str:
        return self._key

    @pyqtProperty(str, constant=True)
    def unit(self) -> str:
        return self._unit

    @pyqtProperty('QVariant', notify=changed)
    def value(self):
        return self._value

    @pyqtProperty(float, notify=changed)
    def number(self) -> float:
        """The value as a number (0 when unknown or not numeric), convenient for gauges and sliders."""
        try:
            return float(self._value)
        except (TypeError, ValueError):
            return 0.0

    @pyqtProperty(str, notify=changed)
    def text(self) -> str:
        return _format(self._value, self._unit)


class PanelBridge(QObject):
    """The `panel` object of QML panels: live signal values, shared variables, sending frames and logging."""

    def __init__(self, controller: 'SimulationController'):
        super().__init__(controller)
        self._controller = controller
        self._signals: Dict[str, Watch] = {}
        self._variables: Dict[str, Watch] = {}
        # Message name -> (signal, conditions on the other signals of the frame, watch) of the watches it updates
        self._watched_messages: Dict[str, List[Tuple[str, Dict[str, Any], Watch]]] = {}
        self._timer = QTimer(self)
        self._timer.setInterval(PANEL_REFRESH_INTERVAL_MS)
        self._timer.timeout.connect(self._flush)
        self._timer.start()

    @property
    def runtime(self) -> ScriptRuntime:
        return self._controller.runtime

    def _flush(self) -> None:
        for watch in (*self._signals.values(), *self._variables.values()):
            watch.flush()

    def on_message(self, msg: can.Message) -> None:
        """Update the watched signals carried by a frame."""
        if not self._watched_messages:
            return
        definition = self.runtime.definition_for(msg)
        if definition is None or definition.name not in self._watched_messages:
            return
        values = self.runtime.decode(msg, numeric=False) or {}
        for signal, where, watch in self._watched_messages[definition.name]:
            if signal in values and all(signal_value_matches(values.get(name), want) for name, want in where.items()):
                watch.set_value(values[signal])

    def on_variable(self, name: str, value: Any) -> None:
        if name in self._variables:
            self._variables[name].set_value(value)

    @pyqtSlot(str, result=QObject)
    @pyqtSlot(str, 'QVariantMap', result=QObject)
    def signal(self, key: str, where: Optional[Dict[str, Any]] = None) -> Watch:
        """Watch of a database signal, given as 'Message.Signal'. With `where`, only frames whose other signals have
        these values update it, e.g. {'instance': 'fresh water'} for one tank of an RV-C TANK_STATUS: a value-table
        name or a number."""
        where = dict(where or {})
        cache_key = key + ''.join(f'|{name}={where[name]!r}' for name in sorted(where))
        if cache_key not in self._signals:
            message, _, signal = key.partition('.')
            unit = ''
            database = self.runtime.database
            if database is not None:
                unit = next((info.unit for info in database.signals() if info.key == key), '')
            watch = Watch(key, unit, parent=self)
            self._signals[cache_key] = watch
            if signal:
                if not self._watched_messages:
                    # Only now: a listener for all frames needs a can.Message for each, on every connection
                    self._controller.connection.session.add_message_listener(self.on_message)
                self._watched_messages.setdefault(message, []).append((signal, where, watch))
        return self._signals[cache_key]

    @pyqtSlot(str, result=QObject)
    def variable(self, name: str) -> Watch:
        if name not in self._variables:
            declaration = self.runtime.variables.declaration(name)
            watch = Watch(name, declaration.unit if declaration is not None else '', parent=self)
            watch.set_value(self.runtime.variables.get(name))
            self._variables[name] = watch
        return self._variables[name]

    @pyqtSlot(str, 'QVariant')
    def set_variable(self, name: str, value: Any) -> None:
        """Set a variable from a panel; read-only variables and values a declaration refuses are logged."""
        try:
            self.runtime.variables.set_by_user(name, value)
        except VariableError as e:
            self._controller.log_line('error', 'panel', str(e))

    @pyqtSlot(str, 'QVariantMap', result=str)
    def send(self, message: str, values: Dict[str, Any]) -> str:
        """Send a database message with the given signal values. Returns an error, or ''."""
        try:
            buffer = self.runtime.message(message).update(values or {})
            frame = can.Message(
                arbitration_id=buffer.id,
                is_extended_id=buffer.is_extended,
                is_fd=buffer.is_fd,
                bitrate_switch=buffer.bitrate_switch,
                data=buffer.encode(),
            )
            self._controller.connection.session.send(frame)
        except Exception as e:
            self._controller.log_line('error', 'panel', str(e))
            return str(e)
        return ''

    @pyqtSlot(str, str, result=str)
    def send_raw(self, can_id: str, data: str) -> str:
        """Send raw hex data, e.g. send_raw('123', '01 02'). Returns an error, or ''."""
        try:
            frame_id = parse_can_id(can_id, extended=True)
            frame = can.Message(arbitration_id=frame_id, is_extended_id=frame_id > 0x7FF, data=parse_hex_bytes(data))
            self._controller.connection.session.send(frame)
        except Exception as e:
            self._controller.log_line('error', 'panel', str(e))
            return str(e)
        return ''

    @pyqtSlot(str)
    def log(self, text: str) -> None:
        self._controller.log_line('info', 'panel', text)


class SimulationController(QObject):
    """Simulation scripts, QML panels, shared variables and the console of a connection."""

    scripts_changed = pyqtSignal()
    panels_changed = pyqtSignal()
    state_changed = pyqtSignal()
    console_changed = pyqtSignal()
    variables_changed = pyqtSignal()
    bindings_changed = pyqtSignal()

    def __init__(self, connection, parent: Optional[QObject] = None):
        super().__init__(parent)
        self.connection = connection
        self._console: List[Dict[str, str]] = []
        self._console_rows = LogLinesModel(MAX_CONSOLE_LINES, parent=self)  # The console for the view
        # Variables changed by scripts reach the view at most this often: a script setting them every few
        # milliseconds rebuilt the view's list each time and saturated the window
        self._variables_timer = QTimer(self)
        self._variables_timer.setSingleShot(True)
        self._variables_timer.setInterval(VARIABLES_REFRESH_INTERVAL_MS)
        self._variables_timer.timeout.connect(self.variables_changed.emit)
        self._variable_rows = RowsModel(('namespace',), key=lambda row: row['name'], parent=self)
        self.variables_changed.connect(self._update_variable_rows)
        self._panels: List[str] = []
        self.runtime = ScriptRuntime(
            connection.session,
            lambda: connection.session.decoder.database,
            self.log_line,
            buses=self._other_buses,
        )
        self._panel = PanelBridge(self)
        self.runtime.add_variable_listener(self._on_variable)
        self.runtime.signal_writer = self._write_signal
        self._plotted: List[str] = []  # Variables plotted (as 'var:NAME' series of the signal tracker)
        self._binding_timer = QTimer(self)  # Binding counters change with every value: refresh the view slowly
        self._binding_timer.setInterval(500)
        self._binding_timer.timeout.connect(self.bindings_changed.emit)
        connection.session.add_state_listener(self._on_session_state)
        self._variable_rows.set_rows(self.variables)

    # Console

    def log_line(self, level: str, source: str, text: str) -> None:
        line = {'time': time.strftime('%H:%M:%S'), 'level': level, 'source': source, 'text': text}
        self._console.append(line)
        del self._console[:-MAX_CONSOLE_LINES]
        self._console_rows.append(line)
        self.console_changed.emit()

    def _other_buses(self):
        """The other connections of the application by name, for nodes using several buses (gateways)."""
        manager = self.connection.parent()
        buses = {}
        for connection in getattr(manager, 'connections', []):
            if connection is not self.connection and connection.name not in buses:
                buses[connection.name] = (connection.session, lambda c=connection: c.session.decoder.database)
        return buses

    @pyqtProperty('QVariantList', notify=console_changed)
    def console(self) -> List[Dict[str, str]]:
        return list(self._console)

    @pyqtProperty(QObject, constant=True)
    def console_rows(self) -> LogLinesModel:
        """The console as a list model, for the view."""
        return self._console_rows

    @pyqtSlot()
    def clear_console(self):
        self._console.clear()
        self._console_rows.clear()
        self.console_changed.emit()

    # Scripts

    @pyqtProperty('QVariantList', notify=scripts_changed)
    def scripts(self) -> List[Dict[str, Any]]:
        return [
            {
                'path': str(script.path),
                'name': script.path.name,
                'nodes': ', '.join(node.name for node in script.nodes),
                'error': script.error,
            }
            for script in self.runtime.scripts
        ]

    @pyqtSlot(QUrl, result=str)
    def load_script(self, url: QUrl) -> str:
        script = self.runtime.load(_local_path(url))
        self.scripts_changed.emit()
        return script.error

    @pyqtSlot(int, result=str)
    def reload_script(self, index: int) -> str:
        if not 0 <= index < len(self.runtime.scripts):
            return ''
        script = self.runtime.load(self.runtime.scripts[index].path)
        self.scripts_changed.emit()
        return script.error

    @pyqtSlot(int)
    def remove_script(self, index: int):
        if 0 <= index < len(self.runtime.scripts):
            self.runtime.unload(self.runtime.scripts[index].path)
            self.scripts_changed.emit()

    # Running

    @pyqtProperty(bool, notify=state_changed)
    def running(self) -> bool:
        return self.runtime.running

    @pyqtSlot(result=str)
    def start(self) -> str:
        self.runtime.io = self._io_manager()
        for problem in self.binding_problems:
            self.log_line('warning', 'bindings', problem)
        try:
            self.runtime.start()
        except ScriptError as e:
            return str(e)
        finally:
            self.state_changed.emit()
        if self.runtime.bindings.bindings:
            self._binding_timer.start()
        return ''

    @pyqtSlot()
    def stop(self):
        self.runtime.stop()
        self._binding_timer.stop()
        self.state_changed.emit()
        self.bindings_changed.emit()

    def database_changed(self) -> None:
        """Restart a running simulation with the new database: nodes look up their messages when they start (a
        database loaded after starting would otherwise leave them without, or with the old definitions)."""
        if not self.runtime.running:
            return
        self.runtime.stop()
        self.log_line('info', 'simulation', 'Signal database changed: restarting')
        try:
            self.runtime.start()
        except ScriptError as e:
            self.log_line('error', 'simulation', str(e))
        self.state_changed.emit()

    def _on_session_state(self, session) -> None:
        if not session.is_open and self.runtime.running:
            self.stop()

    # Variables

    def _on_variable(self, name: str, value: Any) -> None:
        self._panel.on_variable(name, value)
        if not self._variables_timer.isActive():
            self._variables_timer.start()
        key = f'var:{name}'
        declaration = self.runtime.variables.declaration(name)
        unit = declaration.unit if declaration is not None else ''
        now = time.time()
        self.connection.session.record_value(key, now, value, unit)  # Into running MF4 recordings
        if name in self._plotted and isinstance(value, (int, float)):
            self.connection.session.signals.append_external(key, now, float(value))

    @pyqtProperty('QStringList', constant=True)
    def variable_types(self) -> List[str]:
        return list(TYPES)

    @pyqtSlot()
    def _update_variable_rows(self) -> None:
        self._variable_rows.set_rows(self.variables)

    @pyqtProperty(QObject, constant=True)
    def variable_rows(self) -> RowsModel:
        """`variables` as a list model, for the view: rows update in place."""
        return self._variable_rows

    @pyqtProperty('QVariantList', notify=variables_changed)
    def variables(self) -> List[Dict[str, Any]]:
        """Declared variables (in declaration order, with their declaration) and the undeclared ones that were set."""
        variables = self.runtime.variables
        names = variables.declarations.names + sorted(
            name for name, _ in variables.items() if name not in variables.declarations
        )
        entries = []
        for name in names:
            declaration = variables.declaration(name)
            entry: Dict[str, Any] = {
                'name': name,
                'value': variables.text(name),
                'declared': declaration is not None,
                'plotted': name in self._plotted,
                'numeric': isinstance(variables.get(name), (int, float)),
            }
            if declaration is not None:
                entry.update(
                    {
                        'namespace': declaration.namespace,
                        'short_name': declaration.short_name,
                        'type': declaration.type,
                        'unit': declaration.unit,
                        'range': _range_text(declaration),
                        'read_only': declaration.read_only,
                        'description': declaration.description,
                        'declaration': declaration.to_dict(),
                    }
                )
            else:
                entry.update({'namespace': '', 'short_name': name, 'type': '', 'unit': '', 'range': ''})
                entry.update({'read_only': False, 'description': '', 'declaration': {}})
            entries.append(entry)
        return entries

    @pyqtSlot(str, str, result=str)
    def set_variable(self, name: str, text: str) -> str:
        """Set a variable from text: numbers (decimal or 0x hex), true/false, [lists], a value name of an enum, or a
        string. Returns an error, or ''."""
        name = name.strip()
        if not name:
            return 'Enter a variable name'
        value = parse_value_text(text)
        declaration = self.runtime.variables.declaration(name)
        if declaration is not None and declaration.type == 'string':
            value = text
        try:
            self.runtime.variables.set_by_user(name, value)
        except VariableError as e:
            return str(e)
        return ''

    @pyqtSlot('QVariantMap', result=str)
    def declare_variable(self, entry: Dict[str, Any]) -> str:
        """Declare (or change) a variable from the editor's fields; returns an error, or ''. Empty minimum, maximum
        and initial fields mean none; enum values are 'value=name' pairs separated by commas."""
        try:
            data = {key: value for key, value in dict(entry).items() if value not in ('', None)}
            for key in ('minimum', 'maximum'):
                if key in data:
                    data[key] = float(data[key])
            if 'initial' in data:
                data['initial'] = (
                    data['initial'] if data.get('type') == 'string' else parse_value_text(str(data['initial']))
                )
            if isinstance(data.get('values'), str):
                pairs = [item.partition('=') for item in data['values'].split(',') if item.strip()]
                data['values'] = {int(value.strip(), 0): text.strip() for value, _, text in pairs}
            declaration = VariableDeclaration.from_dict(data)
        except (VariableError, ValueError, TypeError) as e:
            return str(e)
        previous = entry.get('previous_name') or ''
        if previous and previous != declaration.name:
            self.runtime.variables.undeclare(previous)
        self.runtime.variables.declare(declaration, reset=False)
        self.variables_changed.emit()
        self.bindings_changed.emit()
        return ''

    @pyqtSlot(str)
    def remove_declaration(self, name: str) -> None:
        self.runtime.variables.undeclare(name)
        self.variables_changed.emit()
        self.bindings_changed.emit()

    @pyqtSlot(QUrl, result=str)
    def import_declarations(self, url: QUrl) -> str:
        """Declare the variables of a file (.json written by Export, or a CANoe .vsysvar); returns the problems."""
        try:
            declarations, problems = load_declarations(_local_path(url))
        except VariableError as e:
            return str(e)
        for declaration in declarations:
            self.runtime.variables.declare(declaration, reset=False)
        self.log_line('info', 'variables', f'Declared {len(declarations)} variables from {_local_path(url).name}')
        for problem in problems:
            self.log_line('warning', 'variables', problem)
        self.variables_changed.emit()
        self.bindings_changed.emit()
        return '\n'.join(problems)

    @pyqtSlot(QUrl, result=str)
    def export_declarations(self, url: QUrl) -> str:
        try:
            save_declarations(self.runtime.variables.declarations, _local_path(url))
        except OSError as e:
            return str(e)
        return ''

    @pyqtSlot(str, bool)
    def plot_variable(self, name: str, plotted: bool) -> None:
        """Show a variable as a 'var:NAME' series in the signal plots (numbers and Booleans)."""
        key = f'var:{name}'
        tracker = self.connection.session.signals
        if plotted and name not in self._plotted:
            declaration = self.runtime.variables.declaration(name)
            tracker.track_external(key, declaration.unit if declaration is not None else '')
            self._plotted.append(name)
            value = self.runtime.variables.get(name)
            if isinstance(value, (int, float)):
                tracker.append_external(key, time.time(), float(value))
        elif not plotted and name in self._plotted:
            tracker.untrack_key(key)
            self._plotted.remove(name)
        else:
            return
        self.variables_changed.emit()
        signal = getattr(self.connection, 'tracked_signals_changed', None)
        if signal is not None:
            signal.emit()

    # Bindings

    def _io_manager(self):
        manager = self.connection.parent()
        hil_io = getattr(manager, '_hil_io', None)
        return hil_io.manager if hil_io is not None else None

    def _write_signal(self, target, value: Any) -> bool:
        """Bound signal values go to the restbus when it sends their message; else the runtime sends them."""
        restbus = getattr(getattr(self.connection, 'restbus', None), '_sim', None)
        entry = restbus.by_name(target.message) if restbus is not None and restbus.running else None
        if entry is not None and entry.enabled:
            restbus.set_value(entry.key, target.signal, value)
            return True
        return False

    def _other_writers(self) -> List[Tuple[str, str]]:
        writers = fmu_writers(self.runtime.nodes)
        bench = getattr(self.connection, 'bench', None)
        for entry in getattr(bench, '_config', []):
            writers.append((str(entry.get('target', '')), f'generator {entry.get("name", "")}'))
        return [(target, writer) for target, writer in writers if target]

    @pyqtProperty('QVariantList', notify=bindings_changed)
    def bindings(self) -> List[Dict[str, Any]]:
        entries = []
        for binding, status in zip(self.runtime.bindings.bindings, self.runtime.bindings.status_list(), strict=True):
            entries.append(
                {
                    'source': binding.source,
                    'target': binding.target,
                    'name': binding.name,
                    'enabled': binding.enabled,
                    'conversion': _conversion_text(binding),
                    'writes': status['writes'],
                    'errors': status['errors'],
                    'error': status['error'],
                    'last_value': _format(status['last_value']),
                }
            )
        return entries

    @pyqtProperty('QStringList', notify=bindings_changed)
    def binding_problems(self) -> List[str]:
        io = self._io_manager()
        try:
            return check_bindings(
                self.runtime.bindings.bindings,
                self.runtime.variables.declarations,
                self.runtime.database,
                io.channel_infos() if io is not None and io.devices else None,
                self._other_writers(),
            )
        except Exception as e:  # noqa: BLE001 - a check must never break the view
            return [f'The bindings could not be checked: {e}']

    @pyqtProperty('QStringList', notify=bindings_changed)
    def binding_endpoints(self) -> List[str]:
        """Suggestions for sources and targets: variables, I/O channels and database signals."""
        variables = self.runtime.variables
        names = list(dict.fromkeys(variables.declarations.names + sorted(name for name, _ in variables.items())))
        endpoints = [f'var:{name}' for name in names]
        io = self._io_manager()
        if io is not None:
            endpoints += [f'io:{key}' for key in io.channel_infos()]
        database = self.runtime.database
        if database is not None and callable(getattr(database, 'messages', None)):
            endpoints += [
                f'{message.name}.{signal.name}' for message in database.messages() for signal in message.signals
            ]
        return endpoints

    @pyqtProperty('QVariantList', notify=bindings_changed)
    def value_flows(self) -> List[Dict[str, Any]]:
        """Every value flow of the simulation (bindings, FMU nodes, generators) for the overview."""
        bench = getattr(self.connection, 'bench', None)
        generators = [(str(e.get('name', '')), str(e.get('target', ''))) for e in getattr(bench, '_config', [])]
        edges = binding_edges(self.runtime.bindings.bindings, self.runtime.nodes, generators)
        return [{'source': e.source, 'target': e.target, 'via': e.via, 'active': e.active} for e in edges]

    @pyqtSlot(str, str, str, str, str, str, result=str)
    def add_binding(self, source: str, target: str, scale: str, offset: str, table: str, name: str) -> str:
        """Add a binding. `table` is 'x:y' points separated by commas or spaces (empty: none). Returns an error."""
        try:
            points = []
            for item in table.replace(';', ',').replace(' ', ',').split(','):
                if item.strip():
                    x, separator, y = item.partition(':')
                    if not separator:
                        return f'Table points are x:y, not {item!r}'
                    points.append((float(x), float(y)))
            binding = Binding(source, target, float(scale or 1), float(offset or 0), points, name.strip())
        except (BindingError, ValueError) as e:
            return str(e)
        engine = self.runtime.bindings
        engine.add(binding)
        if self.runtime.running and engine.running and binding.source_ref.kind != 'variable':
            self.log_line('info', 'bindings', 'Restart the simulation to receive the new source')
        elif self.runtime.running and not engine.running:
            self.log_line('info', 'bindings', 'Restart the simulation to run the bindings')
        self.bindings_changed.emit()
        return ''

    @pyqtSlot(int)
    def remove_binding(self, index: int) -> None:
        self.runtime.bindings.remove(index)
        self.bindings_changed.emit()

    @pyqtSlot(int, bool)
    def set_binding_enabled(self, index: int, enabled: bool) -> None:
        bindings = self.runtime.bindings.bindings
        if 0 <= index < len(bindings):
            bindings[index].enabled = enabled
            self.runtime.bindings.set_bindings(bindings)
            self.bindings_changed.emit()

    # Workspaces

    def variables_to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {}
        declarations = self.runtime.variables.declarations.to_list()
        if declarations:
            data['variables'] = declarations
        bindings = [binding.to_dict() for binding in self.runtime.bindings.bindings]
        if bindings:
            data['bindings'] = bindings
        if self._plotted:
            data['plotted_variables'] = list(self._plotted)
        return data

    def apply_variables(self, data: Dict[str, Any]) -> List[str]:
        """Restore declarations, bindings and plotted variables saved by `variables_to_dict`; returns problems."""
        declarations, problems = Declarations.from_list(data.get('variables', []))
        self.runtime.variables.set_declarations(declarations)
        bindings, binding_problems = bindings_from_list(data.get('bindings', []))
        self.runtime.bindings.set_bindings(bindings)
        for name in list(self._plotted):
            self.plot_variable(name, False)
        for name in data.get('plotted_variables', []):
            self.plot_variable(str(name), True)
        self.variables_changed.emit()
        self.bindings_changed.emit()
        return problems + binding_problems

    # Panels

    @pyqtProperty(QObject, constant=True)
    def panel(self) -> PanelBridge:
        return self._panel

    @pyqtProperty('QVariantList', notify=panels_changed)
    def panels(self) -> List[Dict[str, str]]:
        return [{'url': QUrl.fromLocalFile(path).toString(), 'name': Path(path).stem} for path in self._panels]

    @pyqtSlot(QUrl, result=str)
    def add_panel(self, url: QUrl) -> str:
        path = _local_path(url)
        if path.suffix.lower() != '.qml' or not path.is_file():
            return f'Not a QML file: {path.name}'
        if str(path) not in self._panels:
            self._panels.append(str(path))
            self.panels_changed.emit()
        return ''

    @pyqtSlot(int)
    def remove_panel(self, index: int):
        if 0 <= index < len(self._panels):
            del self._panels[index]
            self.panels_changed.emit()

    @pyqtSlot(QObject)
    def reload_panels(self, view: QObject):
        """Reload the panels from disk; `view` is any QML item of the engine showing them."""
        engine = qmlEngine(view)
        if engine is not None:
            engine.clearComponentCache()  # Otherwise the engine keeps serving the previously compiled files
        self.panels_changed.emit()

    @pyqtSlot(str, str)
    def panel_error(self, name: str, error: str):
        self.log_line('error', f'panel {name}', error)

    def shutdown(self):
        self.runtime.stop()
