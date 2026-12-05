"""The interactive generator: rows of database messages to send by hand, edited by signal instead of by byte.

Each row is one database message. Its signals are edited by physical value or by value-table text; a multiplexed
message is edited one page at a time (the page is the multiplexer value sent). Frames are built by the restbus code
(core/bench/restbus.py `RestbusMessage`), so counter signals count from frame to frame and checksum signals, AUTOSAR
E2E and SecOC (by the caller's `secure`) are computed for every frame, exactly as the restbus sends them.

A row is sent once, every `cycle_ms`, in a burst of `burst` frames, or on a key (`key`, a key sequence text such as
'F5' or 'Ctrl+1', bound by the GUI while the main window has focus).

Qt-free.
"""

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import can

from can_explorer.core.bench.restbus import CHECKSUM, CHECKSUMS, COUNTER, ROLES, VALUE, RestbusMessage, SignalRole

MAX_BURST = 10_000
MIN_CYCLE_MS = 1


class GeneratorRowError(ValueError):
    pass


def _number(text: str) -> Optional[float]:
    try:
        return float(int(text, 0)) if text.strip().lower().startswith(('0x', '0b')) else float(text)
    except ValueError:
        return None


@dataclass(frozen=True)
class SignalField:
    """What the generator shows of one signal of a row."""

    name: str
    value: str  # The value as shown: a value-table text or a number
    unit: str
    choices: List[str]
    minimum: Optional[float]
    maximum: Optional[float]
    role: str  # value, counter, checksum
    computed: bool  # Set for every frame (counter, checksum, multiplexer, SecOC): not edited
    comment: str = ''


class GeneratorRow:
    """One message of the generator, with its values and how it is sent."""

    def __init__(self, message, label: str = ''):
        self.message = message  # cantools Message
        self.entry = RestbusMessage(message, period=0.1, enabled=True)
        self.label = label
        self.cycle_ms = 100
        self.key = ''
        self.burst = 10
        self.page: Optional[int] = self.entry.pages[0] if self.entry.pages else None
        if self.page is not None:
            self.entry.set_pages([self.page])

    @property
    def name(self) -> str:
        return self.message.name

    @property
    def title(self) -> str:
        return self.label or self.message.name

    @property
    def identifier(self) -> str:
        frame_id = self.message.frame_id
        return f'{frame_id:08X}' if self.message.is_extended_frame else f'{frame_id:03X}'

    @property
    def multiplexer(self) -> Optional[str]:
        return self.entry.multiplexer.name if self.entry.multiplexer is not None else None

    @property
    def pages(self) -> List[int]:
        return list(self.entry.pages)

    def set_page(self, page: int) -> None:
        """Edit and send the page `page` of a multiplexed message (its multiplexer value)."""
        if self.entry.multiplexer is None:
            raise GeneratorRowError(f'{self.name} is not multiplexed')
        if page not in self.entry.pages:
            raise GeneratorRowError(f'{self.name} has no page {page}; its pages are {self.entry.pages}')
        self.page = page
        self.entry.set_pages([page])

    def _on_page(self, signal) -> bool:
        """Whether a signal is sent on the current page (always for signals outside the multiplexing)."""
        if signal.multiplexer_signal is None or self.page is None:
            return True
        return self.page in (signal.multiplexer_ids or [])

    def fields(self) -> List[SignalField]:
        """The signals of the current page, in their order."""
        computed = self.entry.computed_signals
        result = []
        for signal in self.message.signals:
            if not self._on_page(signal):
                continue
            role = self.entry.roles.get(signal.name, SignalRole()).role
            value = self.entry.values.get(signal.name)
            if signal.is_multiplexer and signal.multiplexer_signal is None and self.page is not None:
                value = self.page
            if isinstance(value, (int, float)) and signal.choices and int(value) in signal.choices:
                shown = str(signal.choices[int(value)])
            elif isinstance(value, float) and value.is_integer():
                shown = str(int(value))
            else:
                shown = str(value)
            result.append(
                SignalField(
                    signal.name,
                    shown,
                    signal.unit or '',
                    [str(name) for name in (signal.choices or {}).values()],
                    signal.minimum,
                    signal.maximum,
                    role,
                    role != VALUE or signal.is_multiplexer or signal.name in computed,
                    signal.comment or '',
                )
            )
        return result

    def set_value(self, signal_name: str, text: str) -> None:
        """Set a signal from a physical value or a value-table text; GeneratorRowError when it does not fit."""
        try:
            signal = self.message.get_signal_by_name(signal_name)
        except KeyError:
            raise GeneratorRowError(f'{self.name} has no signal {signal_name}') from None
        if signal.is_multiplexer and signal.multiplexer_signal is None:
            raise GeneratorRowError(f'{signal_name} is the multiplexer: choose the page instead')
        text = text.strip()
        choices = {str(name): number for number, name in (signal.choices or {}).items()}
        if text in choices:
            self.entry.set_value(signal_name, int(choices[text]))
            return
        value = _number(text)
        if value is None or not math.isfinite(value):
            names = f' or one of {", ".join(choices)}' if choices else ''
            raise GeneratorRowError(f'{signal_name}: enter a number{names}')
        if (signal.minimum is not None and value < signal.minimum) or (
            signal.maximum is not None and value > signal.maximum
        ):
            raise GeneratorRowError(f'{signal_name}: {text} is outside {signal.minimum} … {signal.maximum}')
        try:
            raw = signal.conversion.scaled_to_raw(value)
        except (TypeError, ValueError, ArithmeticError) as e:
            raise GeneratorRowError(f'{signal_name}: {e}') from None
        low = -(1 << (signal.length - 1)) if signal.is_signed else 0
        high = (1 << (signal.length - 1)) - 1 if signal.is_signed else (1 << signal.length) - 1
        if not low <= round(raw) <= high:
            raise GeneratorRowError(f'{signal_name}: {text} does not fit into {signal.length} bits')
        self.entry.set_value(signal_name, int(value) if value.is_integer() and signal.scale == 1 else value)

    def set_role(self, signal_name: str, role: str, algorithm: str = 'crc8_sae_j1850', constant: int = 0) -> None:
        if role not in ROLES:
            raise GeneratorRowError(f'Unknown role {role!r}; one of {", ".join(ROLES)}')
        if role == CHECKSUM and algorithm not in CHECKSUMS:
            raise GeneratorRowError(f'Unknown checksum {algorithm!r}; one of {", ".join(CHECKSUMS)}')
        problem = self.entry.set_role(signal_name, SignalRole(role, algorithm, constant))
        if problem:
            raise GeneratorRowError(problem)

    def set_cycle(self, cycle_ms: int) -> None:
        if not MIN_CYCLE_MS <= int(cycle_ms) <= 3_600_000:
            raise GeneratorRowError(f'The cycle time is {MIN_CYCLE_MS} ms to one hour')
        self.cycle_ms = int(cycle_ms)

    def set_burst(self, count: int) -> None:
        if not 1 <= int(count) <= MAX_BURST:
            raise GeneratorRowError(f'A burst has 1 to {MAX_BURST} frames')
        self.burst = int(count)

    @property
    def counters(self) -> List[str]:
        return [name for name, role in self.entry.roles.items() if role.role == COUNTER]

    def next_frame(self) -> can.Message:
        """The frame to send now: counters counted, checksums and E2E computed (SecOC is up to the caller)."""
        return self.entry.next_frame()

    @property
    def note(self) -> str:
        """What is computed for every frame besides the signals (E2E, SecOC), or why it is not."""
        notes = [self.entry.note] if self.entry.note else []
        if self.entry.e2e is not None and not self.entry.note:
            notes.append(f'{self.entry.e2e.label} counter and CRC computed for every frame')
        if self.entry.secured:
            notes.append('SecOC freshness and MAC computed for every frame')
        return '; '.join(notes)

    def preview(self) -> bytes:
        """The payload of the current values, without counting."""
        return self.entry.static_frame().data

    # Saved form

    def to_dict(self) -> Dict[str, Any]:
        config = self.entry.to_dict()
        entry: Dict[str, Any] = {'message': self.name}
        if self.label:
            entry['label'] = self.label
        if config.get('values'):
            entry['values'] = config['values']
        if config.get('roles'):
            entry['roles'] = config['roles']
        if self.page is not None:
            entry['page'] = self.page
        entry['cycle_ms'] = self.cycle_ms
        if self.key:
            entry['key'] = self.key
        entry['burst'] = self.burst
        return entry

    @classmethod
    def from_dict(cls, database_messages, entry: Any) -> 'GeneratorRow':
        if not isinstance(entry, dict):
            raise GeneratorRowError(f'not a generator row: {entry!r}')
        name = str(entry.get('message', ''))
        message = next((message for message in database_messages if message.name == name), None)
        if message is None:
            raise GeneratorRowError(f'No message {name} in the database')
        row = cls(message, str(entry.get('label', '')))
        problems = row.entry.apply({'values': entry.get('values') or {}, 'roles': entry.get('roles') or {}})
        if problems:
            raise GeneratorRowError('; '.join(problems))
        try:
            if entry.get('page') is not None:
                row.set_page(int(entry['page']))
            row.set_cycle(int(entry.get('cycle_ms', 100)))
            row.set_burst(int(entry.get('burst', 10)))
        except (TypeError, ValueError) as e:
            raise GeneratorRowError(f'{name}: {e}') from None
        row.key = str(entry.get('key', ''))
        return row


def database_messages(database) -> List[Any]:
    """The messages of a database that can be sent by signal (not container messages)."""
    if database is None or not hasattr(database, 'messages'):
        return []
    return [message for message in database.messages() if not getattr(message, 'is_container', False)]
