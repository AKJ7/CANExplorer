"""Log file formats. Recording, export, replay and replaying on a bus all use this one list, so every format that
can be recorded can be replayed and vice versa.

The formats are python-can's, chosen by the file extension. MF4 needs the optional asammdf package
(`uv sync --extra mf4`); the text formats can also be gzip compressed (e.g. `trace.asc.gz`).

Plugins add formats with `PluginContext.add_log_format` (core/app/plugins.py): a display name, and optionally the
python-can reader and writer classes, which are put into python-can's tables. A package may instead declare
python-can's own `can.io.message_reader` / `can.io.message_writer` entry points; such a suffix is listed too, as
"<suffix> (plugin)", until a plugin gives it a name.
"""

import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from can_explorer.core.app.registry import LiveMapping, LiveTuple, Registry

BUILTIN_FORMAT_NAMES: Dict[str, str] = {
    '.asc': 'Vector ASCII',
    '.blf': 'Vector binary logging format',
    '.csv': 'Comma separated values',
    '.log': 'can-utils candump log',
    '.trc': 'PEAK trace',
    '.db': 'SQLite',
    '.mf4': 'ASAM MDF 4',
}
# python-can compresses the text formats only (not BLF, SQLite or MF4, which compresses itself)
BUILTIN_COMPRESSIBLE: Tuple[str, ...] = ('.asc', '.csv', '.log', '.trc')
GZIP = '.gz'


@dataclass(frozen=True)
class LogFormat:
    """A log format a plugin adds (by suffix, e.g. '.xyz')."""

    name: str
    compressible: bool = False  # Text format that python-can may gzip ('.xyz.gz')
    reader: Optional[Any] = None  # A can.io.MessageReader subclass, or None when the package declares the entry point
    writer: Optional[Any] = None  # A can.io.MessageWriter subclass, likewise


LOG_FORMATS: Registry[LogFormat] = Registry('log format')
_entry_points_read = False


def _python_can_suffixes() -> List[str]:
    """Suffixes python-can can read that have no name here (formats from python-can entry points, read once)."""
    global _entry_points_read
    try:
        from can.io import player

        if not _entry_points_read:
            _entry_points_read = True
            update = getattr(player, '_update_reader_plugins', None)
            if callable(update):
                update()
        return [suffix for suffix in player.MESSAGE_READERS if suffix not in BUILTIN_FORMAT_NAMES]
    except Exception:  # noqa: BLE001 - a broken entry point in another package must not hide the log formats
        return []


def _format_names() -> Dict[str, str]:
    names = dict(BUILTIN_FORMAT_NAMES)
    names.update((suffix, log_format.name) for suffix, log_format in LOG_FORMATS.items())
    for suffix in _python_can_suffixes():
        names.setdefault(suffix, f'{suffix} (plugin)')
    return names


# suffix -> display name: the built-in formats, then the plugin ones
FORMAT_NAMES: LiveMapping = LiveMapping(_format_names)
COMPRESSIBLE: LiveTuple = LiveTuple(
    lambda: BUILTIN_COMPRESSIBLE + tuple(suffix for suffix, item in LOG_FORMATS.items() if item.compressible)
)


def add_python_can_classes(suffix: str, log_format: LogFormat) -> None:
    """Put a plugin format's reader and writer classes into python-can's tables (where the suffix is free)."""
    from can.io import logger, player

    if log_format.reader is not None:
        player.MESSAGE_READERS.setdefault(suffix, log_format.reader)
    if log_format.writer is not None:
        logger.MESSAGE_WRITERS.setdefault(suffix, log_format.writer)


def remove_python_can_classes(suffix: str, log_format: LogFormat) -> None:
    from can.io import logger, player

    if log_format.reader is not None and player.MESSAGE_READERS.get(suffix) is log_format.reader:
        del player.MESSAGE_READERS[suffix]
    if log_format.writer is not None and logger.MESSAGE_WRITERS.get(suffix) is log_format.writer:
        del logger.MESSAGE_WRITERS[suffix]


def mf4_available() -> bool:
    """Whether asammdf is installed (checked without importing it: it pulls in numpy and pandas)."""
    return importlib.util.find_spec('asammdf') is not None


def _suffixes() -> Tuple[str, ...]:
    plain = tuple(suffix for suffix in FORMAT_NAMES if suffix != '.mf4' or mf4_available())
    return plain + tuple(suffix + GZIP for suffix in COMPRESSIBLE)


# Every suffix that can be recorded and replayed, following the plugins
LOG_FILE_SUFFIXES: LiveTuple = LiveTuple(_suffixes)


def log_suffix(path: str | Path) -> str:
    """The log format suffix of a file name, including '.gz' for compressed files: 'trace.asc.gz' -> '.asc.gz'."""
    name = Path(path).name.lower()
    for suffix in sorted(tuple(LOG_FILE_SUFFIXES), key=len, reverse=True):
        if name.endswith(suffix):
            return suffix
    suffixes = Path(name).suffixes
    return ''.join(suffixes[-2:]) if suffixes[-1:] == [GZIP] else Path(name).suffix


def is_log_file(path: str | Path) -> bool:
    return log_suffix(path) in LOG_FILE_SUFFIXES


def unsupported_message(path: str | Path) -> str:
    suffix = log_suffix(path) or Path(path).name
    if suffix == '.mf4':
        return 'MF4 log files need the asammdf package: install CANExplorer with the "mf4" extra'
    return f'Unsupported log format {suffix!r}, use one of {", ".join(LOG_FILE_SUFFIXES)}'


def format_name(suffix: str) -> str:
    names = FORMAT_NAMES
    if suffix.endswith(GZIP):
        return f'{names[suffix[: -len(GZIP)]]}, gzip compressed'
    return names[suffix]


def file_filters() -> List[str]:
    """Name filters for file dialogs: all log files first, then one per format."""
    suffixes = tuple(LOG_FILE_SUFFIXES)
    patterns = ' '.join(f'*{suffix}' for suffix in suffixes)
    return [f'CAN log files ({patterns})', *(f'{format_name(suffix)} (*{suffix})' for suffix in suffixes)]
