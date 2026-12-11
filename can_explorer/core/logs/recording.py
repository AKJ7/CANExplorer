"""Recording frames to log files: split into numbered files by size or duration, and triggered by conditions."""

import os
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional

import can

from can_explorer.core.trace.conditions import Condition, ConditionError, parse_condition
from can_explorer.core.trace.filters import MessageFilter
from can_explorer.core.logs.canxl_logs import open_log_writer
from can_explorer.core.logs.log_formats import log_suffix

SIZE_CHECK_INTERVAL = 512  # Frames between checks of the file size


def numbered_path(path: Path, number: int) -> Path:
    """'trace.asc.gz', 3 -> 'trace_003.asc.gz'."""
    suffix = log_suffix(path) or path.suffix
    stem = path.name[: len(path.name) - len(suffix)] if suffix else path.name
    return path.with_name(f'{stem}_{number:03d}{suffix}')


def free_path(path: Path) -> Path:
    """`path`, or when that file exists the first free 'trace_2.blf', 'trace_3.blf', … next to it, so that starting
    a recording block again does not overwrite the previous recording."""
    if not path.exists():
        return path
    suffix = log_suffix(path) or path.suffix
    stem = path.name[: len(path.name) - len(suffix)] if suffix else path.name
    number = 2
    while (candidate := path.with_name(f'{stem}_{number}{suffix}')).exists():
        number += 1
    return candidate


class Recorder:
    """Writes frames to a log file. With `split_bytes` or `split_seconds` the recording is split into numbered
    files (trace_001.blf, trace_002.blf, ...); the duration counts in frame timestamps, so replays split the same
    way as live recordings.
    """

    def __init__(self, path: str | Path, split_bytes: int = 0, split_seconds: float = 0.0, first_number: int = 1):
        self.path = Path(path)
        self.split_bytes = max(0, int(split_bytes))
        self.split_seconds = max(0.0, float(split_seconds))
        self.files: List[Path] = []
        self._number = first_number
        self._writer: Optional[can.Listener] = None
        self._file_start: Optional[float] = None
        self._since_size_check = 0
        self.frames = 0
        self.file_starts: Dict[str, float] = {}  # File name -> timestamp of its first frame
        # Variables and I/O values recorded next to the frames (MF4 files only; core/logs/mf4_channels.py)
        self._values = None
        self.value_errors: List[str] = []

    @property
    def splits(self) -> bool:
        return bool(self.split_bytes or self.split_seconds)

    @property
    def current_path(self) -> Optional[Path]:
        return self.files[-1] if self._writer is not None and self.files else None

    def _open(self) -> None:
        path = numbered_path(self.path, self._number) if self.splits else self.path
        self._number += 1
        self._writer = open_log_writer(path)
        self.files.append(path)
        self._file_start = None
        self._since_size_check = 0

    def _full(self, msg: can.Message) -> bool:
        if (
            self.split_seconds
            and self._file_start is not None
            and msg.timestamp - self._file_start >= self.split_seconds
        ):
            return True
        if self.split_bytes:
            self._since_size_check += 1
            if self._since_size_check >= SIZE_CHECK_INTERVAL:
                self._since_size_check = 0
                return self._size() >= self.split_bytes
        return False

    def _size(self) -> int:
        """Bytes written so far, including those still buffered (the size on disk lags behind the buffer).
        Approximate for formats that collect frames before writing them (BLF) or compress them (.gz)."""
        file = getattr(self._writer, 'file', None)
        try:
            return file.tell() if file is not None else os.path.getsize(self.files[-1])
        except (OSError, ValueError, AttributeError):
            try:
                return os.path.getsize(self.files[-1])
            except OSError:
                return 0

    def on_message_received(self, msg: can.Message) -> None:
        if self._writer is not None and self.splits and self._full(msg):
            self._close_file()
        if self._writer is None:
            self._open()
        if self._file_start is None:
            self._file_start = msg.timestamp
            self.file_starts[self.files[-1].name] = msg.timestamp
        self._writer.on_message_received(msg)
        self.frames += 1

    @property
    def records_values(self) -> bool:
        """Whether value channels (`record_value`) go into the files: MF4 recordings only."""
        return log_suffix(self.path) == '.mf4'

    def record_value(self, name: str, timestamp: float, value: Any, unit: str = '', comment: str = '') -> None:
        """Record a variable or I/O value next to the frames (any thread). Ignored unless `records_values`."""
        if not self.records_values:
            return
        if self._values is None:
            from can_explorer.core.logs.mf4_channels import ValueCollector

            self._values = ValueCollector()
        self._values.add(name, timestamp, value, unit, comment)

    def _close_file(self) -> None:
        if self._writer is not None:
            self._writer.stop()
            self._writer = None
            if self._values is not None and self.files:
                self._write_values(self.files[-1])

    def _write_values(self, path: Path) -> None:
        from can_explorer.core.logs.mf4_channels import append_channels

        series = self._values.take()
        if not series:
            return
        try:
            append_channels(path, series)
        except Exception as e:  # noqa: BLE001 - the frames are written; report the values that are not
            self.value_errors.append(f'{path.name}: value channels not written: {e}')

    def stop(self) -> None:
        self._close_file()

    def describe(self) -> str:
        if not self.files:
            return f'recording to {self.path.name}'
        if len(self.files) == 1:
            return f'recording to {self.files[0].name}'
        return f'recording to {self.files[-1].name} ({len(self.files)} files)'


@dataclass
class Trigger:
    """When a triggered recording records: from `pre` seconds before the start condition matches until `post`
    seconds after the stop condition matches (or after the start, without a stop condition)."""

    start: str
    stop: str = ''
    pre: float = 1.0
    post: float = 1.0
    repeat: bool = False  # Arm again after each recording, writing numbered files

    def conditions(self) -> tuple:
        return parse_condition(self.start), (parse_condition(self.stop) if self.stop.strip() else None)


class TriggeredRecorder:
    """Records around trigger events. States: 'armed', 'recording', 'stopping' (the post-trigger time), 'done'."""

    def __init__(
        self,
        path: str | Path,
        trigger: Trigger,
        database: Callable[[], Any],
        split_bytes: int = 0,
        split_seconds: float = 0.0,
        on_event: Optional[Callable[[str], None]] = None,
    ):
        self.path = Path(path)
        self.trigger = trigger
        self._start: Condition
        self._stop: Optional[Condition]
        self._start, self._stop = trigger.conditions()
        self._database = database
        self._split = (split_bytes, split_seconds)
        self._on_event = on_event or (lambda text: None)
        self._buffer: Deque[can.Message] = deque()
        self._recorder: Optional[Recorder] = None
        self._deadline: Optional[float] = None
        self._number = 1
        self.files: List[Path] = []
        self._file_starts: Dict[str, float] = {}
        self.events = 0
        self.state = 'armed'

    def on_message_received(self, msg: can.Message) -> None:
        if self.state == 'armed':
            self._buffer.append(msg)
            while self._buffer and self._buffer[0].timestamp < msg.timestamp - self.trigger.pre:
                self._buffer.popleft()
            if self._start.matches(msg, self._database()):
                self._begin(msg)
        elif self.state == 'recording':
            if self._stop is None and msg.timestamp > self._deadline:
                self._end()  # Frames up to `post` seconds after the start are recorded, this one is later
                return
            self._write(msg)
            if self._stop is not None and self._stop.matches(msg, self._database()):
                self._deadline = msg.timestamp + self.trigger.post
                self.state = 'stopping'
                self._on_event(f'Stop condition met; recording {self.trigger.post:g} s more')
        elif self.state == 'stopping':
            if msg.timestamp > self._deadline:
                self._end()
                return
            self._write(msg)

    def _begin(self, msg: can.Message) -> None:
        self.events += 1
        path = numbered_path(self.path, self._number) if self.trigger.repeat else self.path
        self._number += 1
        split_bytes, split_seconds = self._split
        self._recorder = Recorder(path, split_bytes, split_seconds)
        for buffered in self._buffer:
            self._recorder.on_message_received(buffered)
        self._buffer.clear()
        self.state = 'recording'
        self._deadline = msg.timestamp + self.trigger.post if self._stop is None else None
        self._on_event(f'Trigger: {self.trigger.start} — recording to {path.name}')

    def _write(self, msg: can.Message) -> None:
        self._recorder.on_message_received(msg)

    def _end(self) -> None:
        self._close()
        if self.trigger.repeat:
            self.state = 'armed'
            self._on_event(f'Recording {self.events} finished; armed again')
        else:
            self.state = 'done'
            self._on_event(f'Triggered recording finished: {", ".join(path.name for path in self.files[-1:])}')

    def _close(self) -> None:
        if self._recorder is not None:
            self._recorder.stop()
            self.files += self._recorder.files
            self._file_starts.update(self._recorder.file_starts)
            self._recorder = None

    def stop(self) -> None:
        self._close()

    @property
    def current_path(self) -> Optional[Path]:
        return self._recorder.current_path if self._recorder else None

    @property
    def file_starts(self) -> Dict[str, float]:
        """File name -> timestamp of its first frame, of the files written so far."""
        return {**self._file_starts, **(self._recorder.file_starts if self._recorder else {})}

    def describe(self) -> str:
        if self.state == 'armed':
            done = f', {self.events} recorded' if self.events else ''
            return f'armed: {self.trigger.start}{done}'
        if self.state in ('recording', 'stopping'):
            return f'triggered, recording to {self.current_path.name if self.current_path else self.path.name}'
        return f'trigger recorded {", ".join(path.name for path in self.files)}'


class RecordingBlockError(ValueError):
    pass


@dataclass
class RecordingBlock:
    """A recording of its own next to the main one: a file, a display-filter of the frames it keeps, and optionally
    a trigger and splitting. Several blocks record at the same time, each with its own filter and trigger."""

    name: str
    path: str
    filter: str = ''  # Display filter syntax (core/trace/filters.py); '' records every frame
    trigger: Optional[Trigger] = None
    split_bytes: int = 0
    split_seconds: float = 0.0

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise RecordingBlockError('A recording needs a name')
        if not str(self.path).strip():
            raise RecordingBlockError(f'Recording {self.name}: choose a file')
        _ = self.message_filter  # Raises for an invalid filter
        if self.trigger is not None:
            try:
                self.trigger.conditions()
            except ConditionError as e:
                raise RecordingBlockError(f'Recording {self.name}: invalid trigger condition: {e}') from None

    @property
    def message_filter(self) -> MessageFilter:
        try:
            return MessageFilter.parse(self.filter)
        except ValueError as e:
            raise RecordingBlockError(f'Recording {self.name}: {e}') from None

    def to_dict(self) -> Dict[str, Any]:
        entry: Dict[str, Any] = {'name': self.name, 'path': str(self.path)}
        if self.filter:
            entry['filter'] = self.filter
        if self.trigger is not None:
            trigger = self.trigger
            entry['trigger'] = {
                'start': trigger.start,
                'stop': trigger.stop,
                'pre': trigger.pre,
                'post': trigger.post,
                'repeat': trigger.repeat,
            }
        if self.split_bytes:
            entry['split_bytes'] = self.split_bytes
        if self.split_seconds:
            entry['split_seconds'] = self.split_seconds
        return entry

    @classmethod
    def from_dict(cls, entry: Any) -> 'RecordingBlock':
        if not isinstance(entry, dict):
            raise RecordingBlockError(f'not a recording: {entry!r}')
        try:
            trigger = entry.get('trigger')
            return cls(
                str(entry.get('name', '')),
                str(entry.get('path', '')),
                str(entry.get('filter', '')),
                Trigger(
                    str(trigger.get('start', '')),
                    str(trigger.get('stop', '')),
                    max(0.0, float(trigger.get('pre', 1.0))),
                    max(0.0, float(trigger.get('post', 1.0))),
                    bool(trigger.get('repeat', False)),
                )
                if isinstance(trigger, dict)
                else None,
                max(0, int(entry.get('split_bytes', 0))),
                max(0.0, float(entry.get('split_seconds', 0.0))),
            )
        except (TypeError, ValueError, AttributeError) as e:
            if isinstance(e, RecordingBlockError):
                raise
            raise RecordingBlockError(f'recording {entry!r}: {e}') from None
