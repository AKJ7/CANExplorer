"""The signal mode of the transmit panel (the interactive generator): rows of database messages edited by signal,
sent once, cyclically, in bursts or on a key. The rows live in core/bench/interactive_generator.py; this controller
sends their frames on the connection (SecOC secured PDUs through the Security Manager's keys, like the raw transmit
panel) and saves the rows in workspaces."""

from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QObject, QTimer, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QKeySequence

from can_explorer.core.bench.interactive_generator import GeneratorRow, GeneratorRowError, database_messages
from can_explorer.core.bus.session import PeriodicTransmit, SessionError
from can_explorer.core.security.secoc_check import SecOcError

REFRESH_MS = 500  # The preview of cycling rows (their counters) is refreshed this often


class GeneratorController(QObject):
    changed = pyqtSignal()
    keys_changed = pyqtSignal()

    def __init__(self, connection, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._connection = connection
        self._rows: List[GeneratorRow] = []
        self._cycles: Dict[int, PeriodicTransmit] = {}  # id(row) -> its periodic transmission
        self._problems: List[str] = []
        self._pending: List[Dict[str, Any]] = []  # Saved rows whose message is not in the current database
        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        connection.database_changed.connect(self._database_changed)

    def _tick(self) -> None:
        finished = [key for key, periodic in self._cycles.items() if periodic.finished]
        for key in finished:
            del self._cycles[key]
        if self._cycles or finished:
            self.changed.emit()

    @property
    def _session(self):
        return self._connection.session

    def _messages(self) -> List[Any]:
        return database_messages(self._session.decoder.database)

    # Rows

    @pyqtProperty('QStringList', notify=changed)
    def messages(self) -> List[str]:
        return [message.name for message in self._messages()]

    @pyqtProperty('QStringList', notify=changed)
    def problems(self) -> List[str]:
        """Rows of a workspace or an earlier database that could not be made from the current database."""
        return list(self._problems)

    def _row(self, index: int) -> GeneratorRow:
        if not 0 <= index < len(self._rows):
            raise GeneratorRowError('No such row')
        return self._rows[index]

    @pyqtProperty('QVariantList', notify=changed)
    def rows(self) -> List[Dict[str, Any]]:
        result = []
        for index, row in enumerate(self._rows):
            result.append(
                {
                    'index': index,
                    'title': row.title,
                    'message': row.name,
                    'identifier': row.identifier,
                    'multiplexer': row.multiplexer or '',
                    'pages': row.pages,
                    'page': row.page if row.page is not None else -1,
                    'cycle_ms': row.cycle_ms,
                    'cycling': id(row) in self._cycles,
                    'burst': row.burst,
                    'key': row.key,
                    'data': row.preview().hex(' ').upper(),
                    'note': row.note,
                    'fields': [
                        {
                            'name': field.name,
                            'value': field.value,
                            'unit': field.unit,
                            'choices': field.choices,
                            'range': ''
                            if field.minimum is None and field.maximum is None
                            else f'{field.minimum} … {field.maximum}',
                            'role': field.role,
                            'computed': field.computed,
                            'comment': field.comment,
                        }
                        for field in row.fields()
                    ],
                }
            )
        return result

    @pyqtSlot(str, result=str)
    def add_row(self, message_name: str) -> str:
        message = next((message for message in self._messages() if message.name == message_name.strip()), None)
        if message is None:
            return f'No message {message_name} in the database' if self._messages() else 'Load a signal database first'
        self._rows.append(GeneratorRow(message))
        self.changed.emit()
        return ''

    @pyqtSlot(int)
    def remove_row(self, index: int):
        if 0 <= index < len(self._rows):
            self.stop_cycle(index)
            del self._rows[index]
            self.changed.emit()
            self.keys_changed.emit()

    def _edit(self, index: int, edit) -> str:
        try:
            edit(self._row(index))
        except (GeneratorRowError, ValueError, TypeError) as e:
            return str(e)
        finally:
            self.changed.emit()
        return ''

    @pyqtSlot(int, str, str, result=str)
    def set_value(self, index: int, signal: str, text: str) -> str:
        """A signal by physical value or value-table text. Returns an error, or ''."""
        return self._edit(index, lambda row: row.set_value(signal, text))

    @pyqtSlot(int, int, result=str)
    def set_page(self, index: int, page: int) -> str:
        return self._edit(index, lambda row: row.set_page(page))

    @pyqtSlot(int, str, str, result=str)
    def set_role(self, index: int, signal: str, role: str) -> str:
        """'value', 'counter', or 'checksum' (CRC-8 SAE J1850), as the restbus computes them."""
        return self._edit(index, lambda row: row.set_role(signal, role))

    @pyqtSlot(int, str, result=str)
    def set_label(self, index: int, label: str) -> str:
        def apply(row: GeneratorRow) -> None:
            row.label = label.strip()

        return self._edit(index, apply)

    @pyqtSlot(int, int, result=str)
    def set_cycle(self, index: int, cycle_ms: int) -> str:
        error = self._edit(index, lambda row: row.set_cycle(cycle_ms))
        if not error and index in self._cycling_indices():
            self.stop_cycle(index)
            error = self.start_cycle(index)  # At the new period
        return error

    @pyqtSlot(int, int, result=str)
    def set_burst(self, index: int, count: int) -> str:
        return self._edit(index, lambda row: row.set_burst(count))

    @pyqtSlot(int, str, result=str)
    def set_key(self, index: int, text: str) -> str:
        """The key that sends the row while the main window has focus ('' for none), e.g. 'F5' or 'Ctrl+1'."""
        text = text.strip()
        if text:
            sequence = QKeySequence.fromString(text)
            if sequence.count() != 1 or not sequence.toString():
                return f'{text!r} is not a key; e.g. F5, Ctrl+1 or Shift+F2'
            text = sequence.toString()

        def apply(row: GeneratorRow) -> None:
            row.key = text

        error = self._edit(index, apply)
        self.keys_changed.emit()
        return error

    @pyqtProperty('QStringList', notify=keys_changed)
    def keys(self) -> List[str]:
        """The keys bound to rows, each once."""
        return sorted({row.key for row in self._rows if row.key})

    # Sending

    def _frame(self, row: GeneratorRow):
        frame = row.next_frame()
        decoder = self._session.decoder
        if self._connection.secure_transmit and decoder.is_secured(frame.arbitration_id, frame.is_extended_id):
            frame = decoder.secure(frame)  # Fails without a key
        return frame

    def _send(self, index: int, count: int) -> str:
        if not self._connection.connected:
            return 'Connect first'
        try:
            row = self._row(index)
            for _ in range(count):
                self._session.send(self._frame(row))
        except (GeneratorRowError, SessionError, SecOcError, ValueError) as e:
            return str(e)
        finally:
            self.changed.emit()
        return ''

    @pyqtSlot(int, result=str)
    def send_once(self, index: int) -> str:
        return self._send(index, 1)

    @pyqtSlot(int, result=str)
    def send_burst(self, index: int) -> str:
        """`burst` frames back to back, each built afresh (counters count)."""
        if not 0 <= index < len(self._rows):
            return 'No such row'
        return self._send(index, self._rows[index].burst)

    @pyqtSlot(str, result=str)
    def send_key(self, key: str) -> str:
        """Send every row bound to `key` once. Returns the errors, or ''."""
        errors = [self.send_once(index) for index, row in enumerate(self._rows) if row.key == key]
        return '; '.join(error for error in errors if error)

    def _cycling_indices(self) -> List[int]:
        return [index for index, row in enumerate(self._rows) if id(row) in self._cycles]

    @pyqtSlot(int, result=str)
    def start_cycle(self, index: int) -> str:
        """Send the row every `cycle_ms`; edits apply to the next frame."""
        if not self._connection.connected:
            return 'Connect first'
        try:
            row = self._row(index)
            if id(row) in self._cycles:
                return ''
            first = self._frame(row)
            self._cycles[id(row)] = self._session.start_periodic(
                first, row.cycle_ms / 1000, prepare=lambda _msg, row=row: self._frame(row)
            )
        except (GeneratorRowError, SessionError, SecOcError, ValueError) as e:
            return str(e)
        finally:
            self.changed.emit()
        return ''

    @pyqtSlot(int)
    def stop_cycle(self, index: int):
        if 0 <= index < len(self._rows):
            periodic = self._cycles.pop(id(self._rows[index]), None)
            if periodic is not None:
                periodic.stop()
            self.changed.emit()

    @pyqtSlot()
    def stop_all(self) -> None:
        for periodic in self._cycles.values():
            periodic.stop()
        self._cycles.clear()
        self.changed.emit()

    # Database changes and workspaces

    def _database_changed(self) -> None:
        self.restore(self.to_list() + self._pending)

    def to_list(self) -> List[Dict[str, Any]]:
        return [row.to_dict() for row in self._rows]

    def restore(self, entries: Any) -> List[str]:
        """Rows from their saved form, replacing the current ones (stopped). Rows whose message is not in the
        current database are kept aside and made again when a database that has it is loaded."""
        self.stop_all()
        messages = self._messages()
        self._rows, self._problems, pending = [], [], []
        for entry in entries if isinstance(entries, list) else []:
            try:
                self._rows.append(GeneratorRow.from_dict(messages, entry))
            except GeneratorRowError as e:
                self._problems.append(f'generator: {e}')
                if isinstance(entry, dict):
                    pending.append(entry)
        self._pending = pending
        self.changed.emit()
        self.keys_changed.emit()
        return list(self._problems)
