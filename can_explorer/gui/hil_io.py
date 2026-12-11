"""The HIL I/O tool: I/O devices for a HIL bench (core/hil/io.py), opened under aliases and polled by the
application's IoManager (core/hil/io_manager.py). Bindings of every connection's simulation read and write their
channels (`io:ALIAS/CHANNEL`), and their values go into the connections' running MF4 recordings."""

import asyncio
import json
import time
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QObject, QTimer, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.hil import io
from can_explorer.core.hil.io import IoError
from can_explorer.core.hil.io_manager import IoManager
from can_explorer.core.hil.variables import parse_value_text
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

REFRESH_MS = 200
MAX_LOG = 100


def _value_text(value: Any, unit: str) -> str:
    if value is None:
        return '–'
    if isinstance(value, bool):
        return 'high' if value else 'low'
    if isinstance(value, float):
        return f'{value:.4g} {unit}'.strip()
    return f'{value} {unit}'.strip()


class HilIoController(QObject):
    changed = pyqtSignal()
    devices_changed = pyqtSignal()
    busy_changed = pyqtSignal()
    log_changed = pyqtSignal()

    def __init__(self, parent: Optional[QObject] = None, manager: Optional[IoManager] = None):
        super().__init__(parent)
        self.manager = manager or IoManager(on_error=lambda text: self._log(text, error=True))
        self.manager.add_listener(self._on_value)
        self._found: List[Dict[str, str]] = []
        self._busy = False
        self._log_entries: List[Dict[str, Any]] = []
        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self.changed.emit)

    def _log(self, text: str, error: bool = False) -> None:
        self._log_entries.append({'time': time.strftime('%H:%M:%S'), 'text': text, 'error': error})
        del self._log_entries[:-MAX_LOG]
        self.log_changed.emit()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.busy_changed.emit()

    def _connections(self):
        return getattr(self.parent(), 'connections', []) or []

    def _on_value(self, alias: str, channel: str, value: Any, timestamp: float) -> None:
        """Every I/O value goes into the running MF4 recordings of the connections."""
        try:
            unit = self.manager.device(alias).channel(channel).unit
        except IoError:
            return
        for connection in self._connections():
            connection.session.record_value(f'io:{alias}/{channel}', timestamp, value, unit)

    # Drivers and devices

    @pyqtProperty('QVariantList', constant=True)
    def drivers(self) -> List[Dict[str, Any]]:
        return [
            {
                'name': name,
                'description': driver.description,
                'available': driver.available(),
                'missing': driver.missing,
                'experimental': driver.experimental,
            }
            for name, driver in io.drivers().items()
        ]

    @pyqtProperty('QVariantList', notify=devices_changed)
    def found(self) -> List[Dict[str, str]]:
        if not self._found:
            self._found = io.find_devices()
        return list(self._found)

    @pyqtSlot()
    def refresh_devices(self) -> None:
        self._found = io.find_devices()
        self.devices_changed.emit()

    @pyqtProperty(bool, notify=busy_changed)
    def busy(self) -> bool:
        return self._busy

    @pyqtProperty('QVariantList', notify=changed)
    def devices(self) -> List[Dict[str, Any]]:
        devices = self.manager.describe()
        for device in devices:
            for channel in device['channels']:
                channel['text'] = _value_text(channel['value'], channel['unit'])
                channel['range'] = (
                    ''
                    if channel['minimum'] is None and channel['maximum'] is None
                    else f'{channel["minimum"] if channel["minimum"] is not None else ""} … '
                    f'{channel["maximum"] if channel["maximum"] is not None else ""}'
                )
        return devices

    @pyqtProperty(int, notify=changed)
    def forced_count(self) -> int:
        return len(self.manager.forced)

    @pyqtProperty(bool, notify=changed)
    def is_open(self) -> bool:
        return bool(self.manager.devices)

    @pyqtProperty(str, notify=changed)
    def summary(self) -> str:
        count = len(self.manager.devices)
        if not count:
            return ''
        return f'{count} device{"s" if count != 1 else ""}: {", ".join(self.manager.devices)}'

    @pyqtProperty('QVariantList', notify=log_changed)
    def log(self) -> List[Dict[str, Any]]:
        return list(self._log_entries)

    @pyqtSlot(str, str, str, str, result=str)
    def open_device(self, alias: str, driver: str, device_id: str, options: str) -> str:
        """Open a device on a worker thread (drivers may block while connecting). `options` is a JSON object, e.g.
        {"channels": [...]}. Returns an error or ''."""
        if self._busy:
            return 'An operation is in progress'
        try:
            parsed = json.loads(options) if options.strip() else {}
        except json.JSONDecodeError as e:
            return f'The options are not JSON: {e}'
        if not isinstance(parsed, dict):
            return 'The options are a JSON object, e.g. {"channels": [...]}'
        self._set_busy(True)
        asyncio.ensure_future(self._open(alias.strip(), driver, device_id, parsed))
        return ''

    async def _open(self, alias: str, driver: str, device_id: str, options: Dict[str, Any]) -> None:
        try:
            entry = await self.manager.open_async(alias, driver, device_id, **options)
        except Exception as e:  # noqa: BLE001 - shown to the user
            self._log(f'{alias}: {e}', error=True)
        else:
            channels = len(entry.device.channels())
            experimental = io.driver(driver).experimental
            note = ' (experimental driver: not yet checked on real hardware)' if experimental else ''
            where = f'{driver} {device_id}' if device_id else driver
            self._log(f'Opened {alias} ({where}): {channels} channels{note}')
            self._start()
        finally:
            self._set_busy(False)
            self.changed.emit()

    def _start(self) -> None:
        try:
            self.manager.start()
        except RuntimeError:  # No running event loop (e.g. some tests): values are read on demand
            pass
        self._timer.start()

    @pyqtSlot(str)
    def close_device(self, alias: str) -> None:
        errors = self.manager.close(alias)
        self._log(f'Closed {alias}' + (f': {"; ".join(errors)}' if errors else ''), error=bool(errors))
        if not self.manager.devices:
            self.manager.stop()
            self._timer.stop()
        self.changed.emit()

    # Channels

    @pyqtSlot(str, str, str, result=str)
    def write(self, alias: str, channel: str, text: str) -> str:
        try:
            self.manager.write(alias, channel, parse_value_text(text) if isinstance(text, str) else text)
        except IoError as e:
            return str(e)
        self.changed.emit()
        return ''

    @pyqtSlot(str, str, bool, result=str)
    def write_level(self, alias: str, channel: str, level: bool) -> str:
        try:
            self.manager.write(alias, channel, bool(level))
        except IoError as e:
            return str(e)
        self.changed.emit()
        return ''

    @pyqtSlot(str, str, str, result=str)
    def force(self, alias: str, channel: str, text: str) -> str:
        """Override a channel (an output keeps the value, an input reports it). Returns an error or ''."""
        try:
            value = parse_value_text(text)
            self.manager.force(alias, channel, value)
        except IoError as e:
            return str(e)
        self._log(f'Forced {alias}/{channel} = {text}')
        self.changed.emit()
        return ''

    @pyqtSlot(str, str)
    def release(self, alias: str, channel: str) -> None:
        self.manager.release(alias, channel)
        self._log(f'Released {alias}/{channel}')
        self.changed.emit()

    @pyqtSlot(str, str, float, result=str)
    def set_frequency(self, alias: str, channel: str, frequency: float) -> str:
        try:
            self.manager.configure(alias, channel, frequency=frequency)
        except IoError as e:
            return str(e)
        self.changed.emit()
        return ''

    @pyqtSlot(result=str)
    def safe_state(self) -> str:
        """Release every force and write every output's safe value. Returns the errors, or ''."""
        errors = self.manager.safe_state()
        self._log('All outputs set to their safe values' + (f': {"; ".join(errors)}' if errors else ''), bool(errors))
        self.changed.emit()
        return '\n'.join(errors)

    # Workspaces

    def apply(self, entries: List[Dict[str, Any]]) -> List[str]:
        """Open the devices of a workspace (closing the open ones); returns the problems."""
        problems = self.manager.apply(entries)
        if self.manager.devices:
            self._start()
        else:
            self._timer.stop()
        self.changed.emit()
        return problems

    def shutdown(self) -> None:
        errors = self.manager.close_all()
        for error in errors:
            logger.warning(f'Closing I/O: {error}')
        self._timer.stop()
