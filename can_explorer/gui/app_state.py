import json
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QObject, QSettings, QStandardPaths, pyqtProperty, pyqtSignal, pyqtSlot

from can_explorer.core.analysis.alerts import AlertMonitor
from can_explorer.core.trace.color_rules import ColorRules
from can_explorer.core.trace.timestamps import DEFAULT_TIME_FORMAT, normalize_time_format
from can_explorer.sys.log_handler import get_logger

DEFAULT_TILE_URL = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png'

logger = get_logger(__name__)

MAX_RECENT = 10
# Must match the palettes of Theme.qml (tests/unit/gui/test_theme.py checks it). Listed alphabetically; this is the
# order shown in the theme picker, after SYSTEM_THEME.
THEMES = (
    'Amethyst',
    'Aquarius',
    'Beach',
    'Beach Towels',
    'Beautiful Blues',
    'Blueberry',
    'Bumblebee',
    'Cappuccino',
    'Catppuccin Latte',
    'Catppuccin Mocha',
    'Colour-Safe Dark',
    'Colour-Safe Light',
    'Cyberpunk',
    'Dark',
    'Dracula',
    'Ember',
    'Forest',
    'Gruvbox Dark',
    'Gruvbox Light',
    'High Contrast',
    'High Contrast Light',
    'Light',
    'Lollipop',
    'Metro',
    'Midnight Plum',
    'Moonlight',
    'Night Vision',
    'Nord',
    'Nord Light',
    'Ocean',
    'One Dark',
    'Pastel Rainbow',
    'Phosphor',
    'Pink Gold',
    'Prism',
    'Purple',
    'Purple Skyline',
    'Rainbow',
    'Rosé',
    'Solarized Dark',
    'Solarized Light',
    'Space Gray',
    'Tokyo Night',
)
# Follows the light/dark colour scheme of the operating system, showing the chosen light or dark theme (by default
# Light and Dark; resolved in Theme.qml). Listed first.
SYSTEM_THEME = 'System'
DEFAULT_SYSTEM_LIGHT_THEME = 'Light'
DEFAULT_SYSTEM_DARK_THEME = 'Dark'
# Hidden themes: valid and persisted, but kept out of the theme list until unlocked. 'Spirit' (the red diamond)
# is unlocked by the seven havens easter egg in the About dialog (see awaken_spirit).
SECRET_THEMES = ('Spirit',)
DEFAULT_THEME = 'Dark'
DEFAULT_TRACE_MEMORY_MB = 256  # Per connection: the newest frames as rows, older ones compressed (trace_columns.py)
DEFAULT_REFRESH_INTERVAL_MS = 33
TRACE_MEMORY_RANGE = (16, 16_384)
REFRESH_INTERVAL_RANGE = (16, 1_000)
# Frames of the trace kept in total, those beyond the memory on disk (0: only what fits in memory)
DEFAULT_TRACE_HISTORY = 5_000_000
TRACE_HISTORY_RANGE = (0, 50_000_000)
# Width of the sidebar in pixels; the default must match Theme.sidebarWidth
DEFAULT_SIDEBAR_WIDTH = 232
SIDEBAR_WIDTH_RANGE = (180, 420)


def _is_palette(name: Any) -> bool:
    return name in THEMES or name in SECRET_THEMES


def _is_theme(name: Any) -> bool:
    return name == SYSTEM_THEME or _is_palette(name)


class AppState(QObject):
    """Persistent user state: recent connections and log files, preferences and window geometry."""

    recent_connections_changed = pyqtSignal()
    recent_log_files_changed = pyqtSignal()
    recent_workspaces_changed = pyqtSignal()
    preferences_changed = pyqtSignal()
    language_changed = pyqtSignal()

    def __init__(self, settings: Optional[QSettings] = None, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._settings = settings if settings is not None else QSettings('AKJ7', 'CANExplorer')

    def _load_list(self, key: str) -> List[Dict[str, Any]]:
        raw = self._settings.value(key, '[]')
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning(f'Ignoring invalid {key!r} in settings')
            return []
        return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []

    def _store_list(self, key: str, entries: List[Dict[str, Any]]) -> None:
        self._settings.setValue(key, json.dumps(entries))
        self._settings.sync()

    @property
    def settings(self) -> QSettings:
        """The settings storage, for controllers keeping their own settings (e.g. updates)."""
        return self._settings

    @staticmethod
    def _push(entries: List[Dict[str, Any]], entry: Dict[str, Any], identity: str) -> List[Dict[str, Any]]:
        entries = [existing for existing in entries if existing.get(identity) != entry[identity]]
        return [entry, *entries][:MAX_RECENT]

    # Recent connections

    @pyqtProperty('QVariantList', notify=recent_connections_changed)
    def recent_connections(self) -> List[Dict[str, Any]]:
        return self._load_list('recent/connections')

    def add_recent_connection(self, connection: Dict[str, Any]) -> None:
        entry = dict(connection)
        endpoint = entry['channel']
        if entry.get('host'):
            endpoint = (
                f'{entry["host"]}:{entry["port"]}/{endpoint}' if entry.get('port') else f'{entry["host"]}/{endpoint}'
            )
        entry['label'] = f'{entry["name"]} ({entry["interface"]}:{endpoint})'
        entry['identity'] = f'{entry["name"]}|{entry["interface"]}|{endpoint}'
        self._store_list('recent/connections', self._push(self.recent_connections, entry, 'identity'))
        self.recent_connections_changed.emit()

    # Recent log files

    @pyqtProperty('QVariantList', notify=recent_log_files_changed)
    def recent_log_files(self) -> List[Dict[str, Any]]:
        return self._load_list('recent/log_files')

    def add_recent_log_file(self, path: str, protocol: str, speed: float) -> None:
        entry = {'path': path, 'protocol': protocol, 'speed': speed}
        self._store_list('recent/log_files', self._push(self.recent_log_files, entry, 'path'))
        self.recent_log_files_changed.emit()

    # Recent workspaces

    @pyqtProperty('QVariantList', notify=recent_workspaces_changed)
    def recent_workspaces(self) -> List[Dict[str, Any]]:
        return self._load_list('recent/workspaces')

    def add_recent_workspace(self, path: str) -> None:
        entry = {'path': path, 'name': Path(path).stem}
        self._store_list('recent/workspaces', self._push(self.recent_workspaces, entry, 'path'))
        self.recent_workspaces_changed.emit()

    @pyqtSlot()
    def clear_recent(self) -> None:
        self._store_list('recent/connections', [])
        self._store_list('recent/log_files', [])
        self._store_list('recent/workspaces', [])
        self.recent_workspaces_changed.emit()
        self.recent_connections_changed.emit()
        self.recent_log_files_changed.emit()

    # Preferences

    def _int(self, key: str, default: int, bounds: tuple[int, int]) -> int:
        try:
            value = int(self._settings.value(key, default))
        except (TypeError, ValueError):
            return default
        return min(max(value, bounds[0]), bounds[1])

    @pyqtProperty(int, notify=preferences_changed)
    def trace_memory_mb(self) -> int:
        """Memory for the trace of each connection, in MB."""
        return self._int('preferences/trace_memory_mb', DEFAULT_TRACE_MEMORY_MB, TRACE_MEMORY_RANGE)

    @pyqtProperty(int, notify=preferences_changed)
    def refresh_interval_ms(self) -> int:
        return self._int('preferences/refresh_interval_ms', DEFAULT_REFRESH_INTERVAL_MS, REFRESH_INTERVAL_RANGE)

    @pyqtProperty(int, constant=True)
    def min_trace_memory_mb(self) -> int:
        return TRACE_MEMORY_RANGE[0]

    @pyqtProperty(int, constant=True)
    def max_trace_memory_mb(self) -> int:
        return TRACE_MEMORY_RANGE[1]

    @pyqtProperty(int, notify=preferences_changed)
    def trace_history(self) -> int:
        return self._int('preferences/trace_history', DEFAULT_TRACE_HISTORY, TRACE_HISTORY_RANGE)

    @pyqtProperty(int, constant=True)
    def max_trace_history(self) -> int:
        return TRACE_HISTORY_RANGE[1]

    @staticmethod
    def default_trace_directory() -> str:
        """In the user's cache directory: the system's temporary directory is often in memory."""
        cache = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation)
        return str(Path(cache or tempfile.gettempdir()) / 'trace')

    @pyqtProperty(str, notify=preferences_changed)
    def trace_directory(self) -> str:
        return str(self._settings.value('preferences/trace_directory', '') or self.default_trace_directory())

    @pyqtSlot(int, str)
    def set_trace_history(self, frames: int, directory: str) -> None:
        frames = min(max(int(frames), TRACE_HISTORY_RANGE[0]), TRACE_HISTORY_RANGE[1])
        self._settings.setValue('preferences/trace_history', frames)
        directory = directory.strip()
        self._settings.setValue(
            'preferences/trace_directory', '' if directory == self.default_trace_directory() else directory
        )
        self._settings.sync()
        self.preferences_changed.emit()

    @pyqtSlot(int, int)
    def set_preferences(self, trace_memory_mb: int, refresh_interval_ms: int) -> None:
        memory = min(max(trace_memory_mb, TRACE_MEMORY_RANGE[0]), TRACE_MEMORY_RANGE[1])
        interval = min(max(refresh_interval_ms, REFRESH_INTERVAL_RANGE[0]), REFRESH_INTERVAL_RANGE[1])
        self._settings.setValue('preferences/trace_memory_mb', memory)
        self._settings.setValue('preferences/refresh_interval_ms', interval)
        self._settings.sync()
        self.preferences_changed.emit()

    @pyqtProperty(str, notify=preferences_changed)
    def trace_time_format(self) -> str:
        """How the trace shows frame times: 'relative', 'delta', 'absolute' or 'unix'."""
        return normalize_time_format(self._settings.value('preferences/trace_time_format', DEFAULT_TIME_FORMAT))

    @pyqtSlot(str)
    def set_trace_time_format(self, time_format: str) -> None:
        time_format = normalize_time_format(time_format)
        if time_format == self.trace_time_format:
            return
        self._settings.setValue('preferences/trace_time_format', time_format)
        self._settings.sync()
        self.preferences_changed.emit()

    # Trace colour rules, hidden table columns and bus health alerts (JSON in the settings)

    def _json(self, key: str, default: Any) -> Any:
        try:
            return json.loads(str(self._settings.value(key, '') or 'null')) or default
        except ValueError:
            return default

    def _store_json(self, key: str, value: Any) -> None:
        self._settings.setValue(key, json.dumps(value))
        self._settings.sync()
        self.preferences_changed.emit()

    @pyqtProperty('QVariantList', notify=preferences_changed)
    def color_rules(self) -> List[Dict[str, Any]]:
        """The trace's colour rules: {condition, color, enabled, error} (see core/trace/color_rules.py)."""
        rules = ColorRules.from_list(self._json('trace/color_rules', []))
        return [{**rule.to_dict(), 'error': rule.error} for rule in rules.rules]

    @pyqtSlot('QVariantList')
    def set_color_rules(self, rules: List[Dict[str, Any]]) -> None:
        self._store_json('trace/color_rules', ColorRules.from_list([dict(rule) for rule in rules]).to_list())

    @pyqtProperty('QVariantMap', notify=preferences_changed)
    def hidden_columns(self) -> Dict[str, List[int]]:
        """Columns hidden with the column chooser, by table ('trace', 'overview'): their indices."""
        value = self._json('tables/hidden_columns', {})
        if not isinstance(value, dict):
            return {}
        return {
            str(table): sorted({int(column) for column in columns if isinstance(column, int) and column >= 0})
            for table, columns in value.items()
            if isinstance(columns, list)
        }

    @pyqtSlot(str, 'QVariantList')
    def set_hidden_columns(self, table: str, columns: List[int]) -> None:
        hidden = self.hidden_columns
        hidden[table] = sorted({int(column) for column in columns})
        self._store_json('tables/hidden_columns', hidden)

    @pyqtProperty('QVariantList', notify=preferences_changed)
    def alert_rules(self) -> List[Dict[str, Any]]:
        """Bus health alerts: {kind, threshold, state, action, enabled} (see core/analysis/alerts.py)."""
        return AlertMonitor.from_list(self._json('health/alert_rules', [])).to_list()

    @pyqtSlot('QVariantList')
    def set_alert_rules(self, rules: List[Dict[str, Any]]) -> None:
        self._store_json('health/alert_rules', AlertMonitor.from_list([dict(rule) for rule in rules]).to_list())

    # Map tiles of the GPS map: off until enabled, since showing a map sends its area to the tile server

    @pyqtProperty(bool, notify=preferences_changed)
    def map_tiles(self) -> bool:
        return str(self._settings.value('map/tiles', 'false')).lower() == 'true'

    @pyqtProperty(str, notify=preferences_changed)
    def map_tile_url(self) -> str:
        return str(self._settings.value('map/tile_url', '') or DEFAULT_TILE_URL)

    @pyqtProperty(str, constant=True)
    def default_map_tile_url(self) -> str:
        return DEFAULT_TILE_URL

    @pyqtSlot(bool, str)
    def set_map_tiles(self, enabled: bool, url: str) -> None:
        url = url.strip()
        valid = url.startswith(('https://', 'http://')) and all(part in url for part in ('{z}', '{x}', '{y}'))
        self._settings.setValue('map/tiles', 'true' if enabled else 'false')
        self._settings.setValue('map/tile_url', url if valid and url != DEFAULT_TILE_URL else '')
        self._settings.sync()
        self.preferences_changed.emit()

    # Appearance

    @pyqtProperty(str, notify=preferences_changed)
    def theme(self) -> str:
        value = self._settings.value('appearance/theme', DEFAULT_THEME)
        return value if _is_theme(value) else DEFAULT_THEME

    @pyqtProperty('QStringList', notify=preferences_changed)
    def themes(self) -> List[str]:
        names = [SYSTEM_THEME, *THEMES]
        if self.spirit_unlocked:
            names.extend(SECRET_THEMES)
        return names

    @pyqtProperty(str, notify=preferences_changed)
    def system_light_theme(self) -> str:
        """The theme 'System' shows while the operating system is in light mode."""
        value = self._settings.value('appearance/system_light_theme', DEFAULT_SYSTEM_LIGHT_THEME)
        return value if _is_palette(value) else DEFAULT_SYSTEM_LIGHT_THEME

    @pyqtProperty(str, notify=preferences_changed)
    def system_dark_theme(self) -> str:
        """The theme 'System' shows while the operating system is in dark mode."""
        value = self._settings.value('appearance/system_dark_theme', DEFAULT_SYSTEM_DARK_THEME)
        return value if _is_palette(value) else DEFAULT_SYSTEM_DARK_THEME

    @pyqtSlot(str, str)
    def set_system_themes(self, light: str, dark: str) -> None:
        """Choose the themes of 'System'; an unknown name (or 'System' itself) leaves that one unchanged."""
        changed = False
        for key, value, current in (
            ('appearance/system_light_theme', light, self.system_light_theme),
            ('appearance/system_dark_theme', dark, self.system_dark_theme),
        ):
            if _is_palette(value) and value != current:
                self._settings.setValue(key, value)
                changed = True
        if changed:
            self._settings.sync()
            self.preferences_changed.emit()

    @pyqtProperty(bool, notify=preferences_changed)
    def spirit_unlocked(self) -> bool:
        """Whether the hidden 'Spirit' theme has been unlocked (the seven havens easter egg)."""
        return str(self._settings.value('appearance/spirit_unlocked', False)).lower() in ('true', '1')

    @pyqtSlot(str)
    def set_theme(self, theme: str) -> None:
        if _is_theme(theme) and theme != self.theme:
            self._settings.setValue('appearance/theme', theme)
            self._settings.sync()
            self.preferences_changed.emit()

    @pyqtSlot()
    def awaken_spirit(self) -> None:
        """Easter egg: unlock the hidden 'Spirit' theme (the red diamond spirit) and switch to it."""
        self._settings.setValue('appearance/spirit_unlocked', True)
        self._settings.setValue('appearance/theme', 'Spirit')
        self._settings.sync()
        self.preferences_changed.emit()

    # Language

    @pyqtProperty(str, notify=language_changed)
    def language(self) -> str:
        """Language code of the interface; '' follows the system language."""
        return str(self._settings.value('appearance/language', '') or '')

    @pyqtProperty('QVariantList', constant=True)
    def languages(self) -> List[Dict[str, str]]:
        from can_explorer.gui.translations import available_languages

        return [{'code': code, 'name': name} for code, name in available_languages()]

    @pyqtSlot(str)
    def set_language(self, code: str) -> None:
        if code != self.language:
            self._settings.setValue('appearance/language', code)
            self._settings.sync()
            self.language_changed.emit()

    # Layout

    @pyqtProperty(int, constant=True)
    def min_sidebar_width(self) -> int:
        return SIDEBAR_WIDTH_RANGE[0]

    @pyqtProperty(int, constant=True)
    def max_sidebar_width(self) -> int:
        return SIDEBAR_WIDTH_RANGE[1]

    @pyqtSlot(result=int)
    def sidebar_width(self) -> int:
        """Stored width of the sidebar (read when the window opens)."""
        return self._int('window/sidebar_width', DEFAULT_SIDEBAR_WIDTH, SIDEBAR_WIDTH_RANGE)

    @pyqtSlot(int)
    def set_sidebar_width(self, width: int) -> None:
        low, high = SIDEBAR_WIDTH_RANGE
        self._settings.setValue('window/sidebar_width', max(low, min(high, int(width))))
        self._settings.sync()

    @pyqtSlot(result=bool)
    def sidebar_collapsed(self) -> bool:
        """Whether the sidebar is collapsed (read when the window opens)."""
        return str(self._settings.value('window/sidebar_collapsed', False)).lower() in ('true', '1')

    @pyqtSlot(bool)
    def set_sidebar_collapsed(self, collapsed: bool) -> None:
        self._settings.setValue('window/sidebar_collapsed', bool(collapsed))
        self._settings.sync()

    # MQTT

    def mqtt_options(self) -> Dict[str, Any]:
        """The MQTT options last used (broker, user, topic prefix, what to publish …; never the password)."""
        try:
            options = json.loads(self._settings.value('mqtt/options', '{}'))
        except (TypeError, ValueError):
            return {}
        return options if isinstance(options, dict) else {}

    def set_mqtt_options(self, options: Dict[str, Any]) -> None:
        self._settings.setValue('mqtt/options', json.dumps({k: v for k, v in options.items() if k != 'password'}))
        self._settings.sync()

    # Window geometry

    @pyqtSlot(result='QVariantList')
    def window_geometry(self) -> List[int]:
        geometry = self._settings.value('window/geometry')
        try:
            values = [int(value) for value in json.loads(geometry)]
        except (TypeError, ValueError):
            return []
        return values if len(values) == 4 and values[2] > 100 and values[3] > 100 else []

    @pyqtSlot(int, int, int, int)
    def save_window_geometry(self, x: int, y: int, width: int, height: int) -> None:
        self._settings.setValue('window/geometry', json.dumps([x, y, width, height]))
        self._settings.sync()
