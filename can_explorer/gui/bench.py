"""The "Stimulus & faults" view of a connection (QML): signal generators, fault injection rules (with a persistent
warning while they are active), protection faults on restbus messages, and an AUTOSAR NM node. The logic lives in
core/bench (generators.py, manipulation.py, protection_faults.py, nm_node.py); this controller wires it to the
connection, its restbus and its simulation variables, and saves it in workspaces."""

import json
import time
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QObject, QTimer, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.bench.generators import (
    KINDS,
    Generator,
    GeneratorBank,
    GeneratorError,
    SignalSender,
    Target,
    Waveform,
    database_limits,
)
from can_explorer.core.bench.manipulation import ACTIONS, ManipulationError, ManipulationRule, Manipulator
from can_explorer.core.bench.nm_node import NmConfig, NmError, NmNode, NmRunner
from can_explorer.core.bench.protection_faults import FAULTS, ProtectionFault, ProtectionFaultError
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)
REFRESH_MS = 500
PREVIEW_POINTS = 60


class BenchController(QObject):
    changed = pyqtSignal()

    def __init__(self, connection, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._connection = connection
        self._bank: Optional[GeneratorBank] = None
        self._sender: Optional[SignalSender] = None
        self._manipulator: Optional[Manipulator] = None
        self._nm: Optional[NmRunner] = None
        self._faults: Dict[str, str] = {}  # Message name -> protection fault kind
        self._config: List[Dict[str, Any]] = []  # Generators kept while stopped (and for workspaces)
        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _tick(self) -> None:
        if self.generators_running or self.manipulation_active or self._nm is not None:
            self.changed.emit()

    # Context

    @property
    def _session(self):
        return self._connection.session

    def _database(self):
        decoder = self._session.decoder
        return getattr(decoder, 'database', None)

    def _restbus(self):
        restbus = getattr(self._connection, 'restbus', None)
        return getattr(restbus, '_sim', None)

    def _variables(self):
        simulation = getattr(self._connection, 'simulation', None)
        runtime = getattr(simulation, 'runtime', None) or getattr(simulation, '_runtime', None)
        return getattr(runtime, 'variables', None)

    def _sink(self, target: Target, value: float) -> None:
        if target.is_variable:
            variables = self._variables()
            if variables is None:
                raise GeneratorError('No simulation variables on this connection')
            variables.set(target.variable, value)
            return
        restbus = self._restbus()
        entry = restbus.by_name(target.message) if restbus is not None and restbus.running else None
        if entry is not None and entry.enabled:
            restbus.set_value(entry.key, target.signal, value)  # Sent by the restbus, with its timing
        else:
            self._sender(target, value)

    # Generators

    @pyqtProperty('QStringList', constant=True)
    def waveforms(self) -> List[str]:
        return list(KINDS)

    @pyqtProperty('QStringList', notify=changed)
    def signal_targets(self) -> List[str]:
        database = self._database()
        if database is None or not hasattr(database, 'messages'):
            return []
        return [f'{message.name}.{signal.name}' for message in database.messages() for signal in message.signals]

    @pyqtProperty(bool, notify=changed)
    def generators_running(self) -> bool:
        return self._bank is not None and self._bank.running

    @pyqtProperty('QVariantList', notify=changed)
    def generators(self) -> List[Dict[str, Any]]:
        live = {g.name: g for g in self._bank.generators} if self._bank is not None else {}
        rows = []
        for entry in self._config:
            generator = live.get(entry['name'])
            rows.append(
                {
                    'name': entry['name'],
                    'target': entry['target'],
                    'kind': entry['kind'],
                    'report': generator.report if generator is not None else '',
                    'clamped': generator.clamped if generator is not None else 0,
                    'value': generator.last_value if generator is not None and generator.last_value is not None else '',
                }
            )
        return rows

    @pyqtSlot(str, str, str, result=str)
    def add_generator(self, target: str, kind: str, parameters_json: str) -> str:
        """Add (or replace) a generator; parameters as a JSON object. Returns an error, or ''."""
        try:
            parameters = json.loads(parameters_json or '{}')
            generator = Generator(target, Waveform(kind=kind, **parameters))
        except (GeneratorError, TypeError, ValueError) as e:
            return str(e)
        entry = {**generator.to_dict()}
        self._config = [item for item in self._config if item['name'] != generator.name] + [entry]
        if self._bank is not None:
            for old in self._bank.find(generator.name):
                self._bank.remove(old)
            self._bank.add(Generator.from_dict(entry))
            self._bank.start_generator(self._bank.generators[-1])
        self.changed.emit()
        return ''

    @pyqtSlot(str)
    def remove_generator(self, name: str) -> None:
        self._config = [item for item in self._config if item['name'] != name]
        if self._bank is not None:
            for generator in self._bank.find(name):
                self._bank.remove(generator)
        self.changed.emit()

    @pyqtSlot(result=str)
    def start_generators(self) -> str:
        if not self._config:
            return 'Add a generator first'
        if not self._connection.connected or not self._connection.can_transmit:
            return 'Connect to a bus that can transmit first'
        database = self._database()
        self._sender = SignalSender(database, self._session.send, variables=self._variables())
        self._bank = GeneratorBank(self._sink, database_limits(database) if database is not None else None)
        problems = self._bank.apply({'generators': self._config})
        self._bank.start()
        self.changed.emit()
        return '\n'.join(problems)

    @pyqtSlot()
    def stop_generators(self) -> None:
        if self._bank is not None:
            self._bank.stop()
        if self._sender is not None:
            self._sender.stop()
        self._bank = self._sender = None
        self.changed.emit()

    @pyqtSlot(str, str, result='QVariantList')
    def preview(self, kind: str, parameters_json: str) -> List[float]:
        """Values of a waveform over two periods (or its duration), for the small preview."""
        try:
            waveform = Waveform(kind=kind, **json.loads(parameters_json or '{}'))
        except (GeneratorError, TypeError, ValueError):
            return []
        span = waveform.duration or (waveform.delay + 2 * (waveform.cycle or 1.0))
        values = [waveform.value_at(span * index / (PREVIEW_POINTS - 1)) for index in range(PREVIEW_POINTS)]
        return [value if value is not None else float('nan') for value in values]

    # Fault injection

    @pyqtProperty('QStringList', constant=True)
    def actions(self) -> List[str]:
        return list(ACTIONS)

    @pyqtProperty(bool, notify=changed)
    def manipulation_active(self) -> bool:
        manipulator = self._session.manipulator
        return manipulator is not None and manipulator.active

    @pyqtProperty('QVariantList', notify=changed)
    def rules(self) -> List[Dict[str, Any]]:
        manipulator = self._session.manipulator
        return manipulator.report() if manipulator is not None else []

    @pyqtSlot(str, result=str)
    def add_rule(self, rule_json: str) -> str:
        """Add a manipulation rule (JSON object: name, action, selector, … see the user guide). Returns an error."""
        try:
            data = json.loads(rule_json)
            seed = data.pop('seed', None)
            manipulator = self._session.manipulator
            if manipulator is None:
                manipulator = Manipulator(self._database, seed=seed)
            elif seed is not None:
                manipulator.reseed(seed)
            manipulator.add(ManipulationRule.from_dict(data))
        except (ManipulationError, TypeError, ValueError, KeyError) as e:
            return str(e)
        if self._session.manipulator is None:
            self._session.set_manipulator(manipulator)
            self._retime_restbus()
        self.changed.emit()
        return ''

    @pyqtSlot(str)
    def remove_rule(self, name: str) -> None:
        manipulator = self._session.manipulator
        if manipulator is None:
            return
        self._release(manipulator.remove(name))
        if not manipulator.rules:
            self._session.set_manipulator(None)
            self._retime_restbus()
        self.changed.emit()

    @pyqtSlot()
    def clear_rules(self) -> None:
        manipulator = self._session.manipulator
        if manipulator is None:
            return
        self._release(manipulator.clear())
        self._session.set_manipulator(None)
        self._retime_restbus()
        self.changed.emit()

    def _release(self, frames) -> None:
        for frame in frames:
            try:
                self._session._send_now(frame)
            except Exception as e:  # noqa: BLE001 - the bus may be closed
                logger.debug(f'Held frame not sent: {e}')

    def _retime_restbus(self) -> None:
        restbus = self._restbus()
        if restbus is not None and restbus.running:
            restbus.retime()

    # Protection faults (restbus messages with E2E or SecOC)

    @pyqtProperty('QStringList', constant=True)
    def fault_kinds(self) -> List[str]:
        return list(FAULTS)

    @pyqtProperty('QStringList', notify=changed)
    def protected_messages(self) -> List[str]:
        restbus = self._restbus()
        if restbus is None:
            return []
        return [entry.name for entry in restbus.messages() if entry.secured or (entry.e2e is not None)]

    @pyqtProperty('QVariantMap', notify=changed)
    def faults(self) -> Dict[str, str]:
        return dict(self._faults)

    @pyqtSlot(str, str, result=str)
    def set_protection_fault(self, message: str, kind: str) -> str:
        """Break the E2E or SecOC of a restbus message ('' to protect it correctly again). Returns an error."""
        restbus = self._restbus()
        entry = restbus.by_name(message) if restbus is not None else None
        if entry is None:
            return f'The restbus has no message {message!r}'
        try:
            fault = ProtectionFault(kind) if kind else None
        except ProtectionFaultError as e:
            return str(e)
        error = restbus.set_protection_fault(entry.key, fault)
        if not error:
            if kind:
                self._faults[message] = kind
            else:
                self._faults.pop(message, None)
            self.changed.emit()
        return error

    # Network management

    @pyqtProperty(str, notify=changed)
    def nm_state(self) -> str:
        return self._nm.node.state if self._nm is not None else ''

    @pyqtProperty('QStringList', notify=changed)
    def nm_events(self) -> List[str]:
        return [text for _, text in list(self._nm.node.events)[-8:]] if self._nm is not None else []

    @pyqtSlot(str, str, float, float, result=str)
    def nm_start(self, node_id: str, nm_id: str, cycle_time: float, timeout: float) -> str:
        if not self._connection.connected or not self._connection.can_transmit:
            return 'Connect to a bus that can transmit first'
        try:
            config = NmConfig(int(node_id, 16), int(nm_id, 16), cycle_time=cycle_time, timeout=timeout)
        except (NmError, ValueError) as e:
            return str(e)
        self.nm_stop()
        self._nm = NmRunner(self._session, NmNode(config, time.monotonic()))
        self._nm.start()
        self.changed.emit()
        return ''

    @pyqtSlot()
    def nm_request(self) -> None:
        if self._nm is not None:
            self._nm.request()
            self.changed.emit()

    @pyqtSlot()
    def nm_release(self) -> None:
        if self._nm is not None:
            self._nm.release()
            self.changed.emit()

    @pyqtSlot()
    def nm_stop(self) -> None:
        if self._nm is not None:
            self._nm.stop()
            self._nm = None
            self.changed.emit()

    # Lifetime and workspaces

    def shutdown(self) -> None:
        self.stop_generators()
        self.nm_stop()
        if self._session.manipulator is not None:
            self._session.set_manipulator(None)
        self._timer.stop()

    def to_dict(self) -> Dict[str, Any]:
        manipulator = self._session.manipulator
        config: Dict[str, Any] = {}
        if self._config:
            config['generators'] = list(self._config)
        if manipulator is not None and manipulator.rules:
            config['manipulation'] = manipulator.to_dict()
        if self._faults:
            config['protection_faults'] = dict(self._faults)
        return config

    def apply(self, config: Dict[str, Any]) -> List[str]:
        """Restore generators and rules from `to_dict`. Rules are restored disabled: fault injection must be started
        on purpose, not by opening a workspace."""
        problems = []
        self._config = []
        for entry in config.get('generators', []):
            try:
                self._config.append(Generator.from_dict(entry).to_dict())
            except (GeneratorError, KeyError, TypeError) as e:
                problems.append(f'generator {entry.get("name")}: {e}')
        rules = config.get('manipulation', {}).get('rules', [])
        if rules:
            manipulator = Manipulator(self._database, seed=config['manipulation'].get('seed'))
            for entry in rules:
                try:
                    manipulator.add(ManipulationRule.from_dict({**entry, 'enabled': False}))
                except (ManipulationError, TypeError) as e:
                    problems.append(f'rule {entry.get("name")}: {e}')
            self._session.set_manipulator(manipulator)
        for message, kind in config.get('protection_faults', {}).items():
            error = self.set_protection_fault(message, kind)
            if error:
                problems.append(f'protection fault {message}: {error}')
        self.changed.emit()
        return problems

    @pyqtSlot(str, bool)
    def set_rule_enabled(self, name: str, enabled: bool) -> None:
        manipulator = self._session.manipulator
        if manipulator is None:
            return
        for rule in manipulator.rules:
            if rule.name == name:
                rule.enabled = enabled
                if enabled:
                    rule.arm(manipulator.clock(), manipulator.database)
        self.changed.emit()
