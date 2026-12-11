"""Workspace files (.cxw): connections with their databases, filters, plots (charts, math channels, limit lines),
state tracker rows, transmit panel generator rows, recording blocks, gateway rules, pinned dashboard tiles, simulation and
test scripts, declared variables and bindings, the HIL I/O devices, and the security setup the project needs (key
servers, PKCS#11 keys, trusted certificates and add-ons by name, never a secret: core/security/security_setup.py).

Paths are stored relative to the workspace file, so a workspace can be moved or shared together with its files.
"""

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from PyQt6.QtCore import QUrl

from can_explorer.core.analysis.math_channels import PREFIX as MATH_PREFIX
from can_explorer.core.reverse.fields import BitField
from can_explorer.core.security import security_setup

if TYPE_CHECKING:
    from can_explorer.gui.connection_manager import CanConnection, ConnectionManager

FORMAT = 'canexplorer-workspace'
VERSION = 1
SUFFIX = '.cxw'


class WorkspaceError(ValueError):
    pass


def _relative(path: str, base: Path) -> str:
    """Relative to the workspace directory when possible (also across directories), else absolute."""
    if not path:
        return ''
    try:
        return Path(os.path.relpath(path, base)).as_posix()
    except ValueError:  # Another drive on Windows
        return str(path)


def _absolute(path: str, base: Path) -> Path:
    candidate = Path(path)
    return candidate if candidate.is_absolute() else (base / candidate).resolve()


def _multiplexer(tracker, key: str) -> Dict[str, Any]:
    if key not in tracker.multiplexers:
        return {}
    multiplexer, value = tracker.multiplexers[key]
    return {'multiplexer': multiplexer.to_dict(), 'mux_value': value}


def describe_connection(connection: 'CanConnection', base: Path) -> Optional[Dict[str, Any]]:
    origin = dict(connection.origin)
    if not origin:
        return None
    if origin['kind'] == 'replay':
        origin['path'] = _relative(origin['path'], base)
    entry: Dict[str, Any] = {'name': connection.name, **origin}
    entry['connected'] = bool(connection.connected) if origin['kind'] == 'bus' else True
    entry['database'] = _relative(connection.database_file, base)
    entry['database_bus'] = connection.database_bus
    entry['diagnostic_description'] = _relative(connection.diagnostics.description_file, base)
    entry['filter'] = connection.filter_text
    tracker = connection.session.signals
    entry['signals'] = [
        {'key': key, 'unit': series.unit}
        for key, series in tracker.series.items()
        if key not in tracker.fields and not key.startswith(MATH_PREFIX) and not key.startswith('var:')
    ]
    entry['fields'] = [
        {**field.to_dict(), 'unit': tracker.series[key].unit, **_multiplexer(tracker, key)}
        for key, field in tracker.fields.items()
    ]
    entry['math_channels'] = connection.math.to_list()
    entry['limits'] = connection.plot_view.limits_to_list()
    entry['tiles'] = connection.dashboard.tile_set.to_list()
    entry['charts'] = connection.plot_view.layout_to_list()
    blocks = connection.recording_blocks_to_list()
    if blocks:
        entry['recordings'] = [{**block, 'path': _relative(block['path'], base)} for block in blocks]
    generator = connection.generator.to_list()
    if generator:
        entry['generator'] = generator
    state_rows = connection.state_tracker.to_list()
    if state_rows:
        entry['state_tracker'] = state_rows
    simulation = connection.simulation
    entry['simulation'] = {
        'scripts': [_relative(str(script.path), base) for script in simulation.runtime.scripts],
        'panels': [_relative(path, base) for path in simulation._panels],
        'running': bool(simulation.running),
        **simulation.variables_to_dict(),  # Declared variables, bindings, plotted variables
    }
    entry['tests'] = [_relative(str(script.path), base) for script in connection.tests.runner.scripts]
    restbus = connection.restbus.to_dict()
    if restbus:
        entry['restbus'] = restbus
    bench = connection.bench.to_dict()
    if bench:
        entry['bench'] = bench
    return entry


def save_workspace(manager: 'ConnectionManager', path: Path, current: int = -1) -> None:
    base = path.parent.resolve()
    connections = [describe_connection(connection, base) for connection in manager._connections]
    data = {
        'format': FORMAT,
        'version': VERSION,
        'current': current,
        'connections': [entry for entry in connections if entry is not None],
    }
    gateway = getattr(manager, '_gateway', None)
    if gateway is not None and gateway.to_dict():
        data['gateway'] = gateway.to_dict()
    hil_io = getattr(manager, '_hil_io', None)
    if hil_io is not None and hil_io.manager.devices:
        data['io'] = hil_io.manager.to_list()
    security = getattr(manager, '_security', None)
    if security is not None:
        setup = security_setup.describe(security.store, security.addons)
        if setup:
            data['security'] = setup
    path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')


def read_workspace(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except OSError as e:
        raise WorkspaceError(f'Cannot read {path.name}: {e}') from e
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise WorkspaceError(f'{path.name} is not a CANExplorer workspace') from None
    if not isinstance(data, dict) or data.get('format') != FORMAT:
        raise WorkspaceError(f'{path.name} is not a CANExplorer workspace')
    if int(data.get('version', 0)) > VERSION:
        raise WorkspaceError(f'{path.name} was written by a newer CANExplorer (version {data["version"]})')
    return data


def open_workspace(manager: 'ConnectionManager', path: Path) -> List[str]:
    """Replace the connections with those of the workspace. Returns problems (e.g. missing files); the rest of
    the workspace is opened nevertheless."""
    data = read_workspace(path)
    base = path.parent.resolve()
    problems: List[str] = []
    while manager._connections:
        manager.remove_connection(0)
    security = getattr(manager, '_security', None)
    if data.get('security') and security is not None:
        problems += [
            f'Security: {problem}'
            for problem in security_setup.check(data['security'], security.store, security.addons)
        ]
    hil_io = getattr(manager, '_hil_io', None)
    if hil_io is not None:  # Before the connections: their bindings and simulations use the devices
        problems += [f'I/O: {problem}' for problem in hil_io.apply(data.get('io') or [])]

    for entry in data.get('connections', []):
        name = entry.get('name', '?')
        before = len(manager._connections)
        if entry.get('kind') == 'replay':
            log_path = _absolute(entry.get('path', ''), base)
            if not log_path.is_file():
                problems.append(f'{name}: log file {log_path} not found')
                continue
            manager.open_log_file(
                QUrl.fromLocalFile(str(log_path)), entry.get('protocol', 'Raw'), float(entry.get('speed', 1.0))
            )
        elif entry.get('kind') == 'bus':
            manager.add_connection({**entry.get('settings', {}), 'name': name})
        else:
            problems.append(f'{name}: unknown connection type {entry.get("kind")!r}')
            continue
        if len(manager._connections) == before:
            problems.append(f'{name}: could not be created')
            continue
        connection = manager._connections[-1]
        problems += _restore(connection, entry, base)

    gateway = getattr(manager, '_gateway', None)
    if gateway is not None:  # After the connections: the rules name them
        problems += [f'Gateway: {problem}' for problem in gateway.apply(data.get('gateway') or {})]
    return problems


def _restore(connection: 'CanConnection', entry: Dict[str, Any], base: Path) -> List[str]:
    name = connection.name
    problems: List[str] = []

    def existing(relative: str, what: str) -> Optional[Path]:
        if not relative:
            return None
        resolved = _absolute(relative, base)
        if not resolved.is_file():
            problems.append(f'{name}: {what} {resolved} not found')
            return None
        return resolved

    errors: List[str] = []
    connection.error_occurred.connect(errors.append)
    try:
        for key, what in (('database', 'database'), ('diagnostic_description', 'diagnostic description')):
            path = existing(entry.get(key, ''), what)
            if path is not None:
                connection.load_database(QUrl.fromLocalFile(str(path)))
        if entry.get('database_bus'):
            connection.set_database_bus(entry['database_bus'])
        if entry.get('filter'):
            connection.set_filter(entry['filter'])
        for signal in entry.get('signals', []):
            message, _, signal_name = signal.get('key', '').partition('.')
            if message and signal_name:
                connection.track_signal(message, signal_name, signal.get('unit', ''))
        for field in entry.get('fields', []):
            try:
                multiplexer = field.get('multiplexer')
                connection.session.signals.track_field(
                    BitField.from_dict(field),
                    str(field.get('unit', '')),
                    BitField.from_dict(multiplexer) if multiplexer else None,
                    int(field['mux_value']) if multiplexer else None,
                )
            except (KeyError, TypeError, ValueError) as e:
                problems.append(f'{name}: bit field {field}: {e}')
        if entry.get('fields'):
            connection.tracked_signals_changed.emit()
        # After the signals: math channels use them (and earlier channels), tiles and limits may name any of them
        for channel in entry.get('math_channels', []):
            try:
                channel_name, expression = str(channel['name']), str(channel['expression'])
                error = connection.plot_view.add_math_channel(channel_name, expression, str(channel.get('unit', '')))
            except (KeyError, TypeError, AttributeError):
                channel_name, error = '?', f'not a math channel: {channel!r}'
            if error:
                problems.append(f'{name}: math channel {channel_name}: {error}')
        problems += [f'{name}: {problem}' for problem in connection.plot_view.restore_limits(entry.get('limits', []))]
        problems += [f'{name}: {problem}' for problem in connection.dashboard.restore(entry.get('tiles', []))]
        if 'charts' in entry:  # Last: every signal of the charts is tracked by now
            connection.plot_view.restore_layout(entry['charts'])
        if entry.get('recordings'):
            blocks = [
                {**block, 'path': str(_absolute(str(block.get('path', '')), base))}
                if isinstance(block, dict)
                else block
                for block in entry['recordings']
            ]
            problems += [f'{name}: {problem}' for problem in connection.restore_recording_blocks(blocks)]
        if entry.get('generator'):
            problems += [f'{name}: {problem}' for problem in connection.generator.restore(entry['generator'])]
        if entry.get('state_tracker'):
            problems += [f'{name}: {problem}' for problem in connection.state_tracker.restore(entry['state_tracker'])]
        restbus = entry.get('restbus') or {}
        problems += [f'{name}: {problem}' for problem in connection.restbus.apply(restbus)]
        problems += [f'{name}: {problem}' for problem in connection.bench.apply(entry.get('bench') or {})]

        simulation = entry.get('simulation', {})
        problems += [f'{name}: {problem}' for problem in connection.simulation.apply_variables(simulation)]
        for relative in simulation.get('scripts', []):
            path = existing(relative, 'simulation script')
            if path is not None:
                error = connection.simulation.load_script(QUrl.fromLocalFile(str(path)))
                if error:
                    problems.append(f'{name}: {path.name}: {error}')
        for relative in simulation.get('panels', []):
            path = existing(relative, 'panel')
            if path is not None:
                connection.simulation.add_panel(QUrl.fromLocalFile(str(path)))
        for relative in entry.get('tests', []):
            path = existing(relative, 'test script')
            if path is not None:
                error = connection.tests.load_script(QUrl.fromLocalFile(str(path)))
                if error:
                    problems.append(f'{name}: {path.name}: {error}')

        if entry.get('kind') == 'bus' and entry.get('connected'):
            connection.open()
            if connection.connected and simulation.get('running'):
                error = connection.simulation.start()
                if error:
                    problems.append(f'{name}: simulation: {error}')
            if connection.connected and restbus.get('running'):
                error = connection.restbus.start()
                if error:
                    problems.append(f'{name}: restbus: {error}')
    finally:
        connection.error_occurred.disconnect(errors.append)
    problems += [f'{name}: {error}' for error in errors]
    return problems
