"""Plugins: installable packages that extend CANExplorer through one versioned API (`PluginContext`).

A plugin is an object registered by a package in the entry point group `can_explorer.plugins` (the object, or a
class or factory returning it), or a `plugin.py` in a folder of the user's plugin directory (`<config>/plugins/
<name>/plugin.py`, defining `plugin` or `create_plugin()`). It has `name`, `version`, `api_version` ('MAJOR.MINOR')
and `description`, and a `register(ctx)` method that adds its contributions through the context — decoders, MCP
tools, log and database formats, receive listeners, views, actions, trace actions, translations, security add-ons —
never by patching module globals. Since API 1.1 it can also send diagnostic requests on the user's active connection
through `ctx.diagnostics` (core/app/plugin_diagnostics.py), after the user allowed it once. CANExplorer so knows who added what, withdraws it when the plugin is disabled, and shows it in the Plugins
dialog. Plugin authors import from the façade `can_explorer.plugins`, never from here.

Rules: a newly found plugin is disabled until the user enables it. A newer major API version is refused with the
reason; a newer minor version of the same major loads, with a note. Import errors, `register()` errors and API
mismatches are kept on the plugin's record (`PluginRecord`) and never stop the application or the other plugins.
Decoders and listeners run per frame: the context wraps them, so an exception disables that decoder or listener and
is recorded once, not per frame.

Not a sandbox: a plugin runs in-process with the user's permissions (out-of-process plugins would put every frame
through IPC, measured too slow in docs/roadmaps/performance/). Trust comes from opt-in and provenance: the
distribution and installer, and a `RECORD.jws` signature by a trusted package signer (core/security/
package_signature.py); with *Signed plugins only*, unsigned plugins are refused.

The enabled list, *Expose to MCP*, *Allow diagnostics*, the signature policy and each plugin's settings are kept in `plugins.json` in the
configuration directory, shared by the application and the `can-mcp` server.
"""

import importlib.metadata
import importlib.util
import inspect
import json
import logging
import os
import re
import sys
import weakref
import zipfile
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

from can_explorer.core.app import plugin_diagnostics
from can_explorer.core.app.plugin_diagnostics import MCP_TIERS, DiagnosticsAccess, DiagnosticsHost  # noqa: F401
from can_explorer.core.app.registry import Registry
from can_explorer.core.security import package_signature
from can_explorer.core.security.package_signature import PackageOrigin

logger = logging.getLogger(__name__)

API_VERSION = '1.1'  # 1.1: ctx.diagnostics, MCP tool tiers
ENTRY_POINT_GROUP = 'can_explorer.plugins'
CONFIG_FILE = 'plugins.json'
LOCAL_PLUGIN_FILE = 'plugin.py'
APP_DIR = 'CANExplorer'
CONFIG_DIR_VARIABLE = 'CANEXPLORER_CONFIG_DIR'
LOCAL_ORIGIN = 'local folder'

# PluginRecord.state
FOUND = 'found'  # Discovered, not looked at yet
DISABLED = 'disabled'  # Not enabled (or excluded on the command line)
REFUSED = 'refused'  # Incompatible API, missing metadata or signature policy
BROKEN = 'broken'  # Failed to import or to register
LOADED = 'loaded'

# Contribution kinds
DECODER = 'decoder'
MCP_TOOL = 'mcp_tool'
LOG_FORMAT = 'log_format'
DATABASE_FORMAT = 'database_format'
LISTENER = 'listener'
VIEW = 'view'
ACTION = 'action'
TRACE_ACTION = 'trace_action'
TRANSLATIONS = 'translations'
SECURITY_ADDON = 'security_addon'


class PluginError(Exception):
    pass


class Plugin:
    """The plugin API, version 1.1. Subclass it, or provide the same attributes and `register` on any object."""

    name: str = ''
    version: str = ''
    api_version: str = API_VERSION
    description: str = ''

    def register(self, ctx: 'PluginContext') -> None:
        raise NotImplementedError

    def unregister(self, ctx: 'PluginContext') -> None:
        """Optional: called when the plugin is disabled, before its contributions are withdrawn."""


# --- Registries for the kinds that have no home elsewhere (decoders, formats and add-ons live with their users) ---


@dataclass(frozen=True)
class McpTool:
    name: str  # The tool name an agent calls: plugin_<plugin>_<name>
    function: Callable
    description: str
    title: str
    plugin: str
    tier: str = ''  # The MCP permission tier it needs: '' (read-only), 'diagnostics', 'control' or 'send'


@dataclass(frozen=True)
class Listener:
    callback: Callable  # callback(msg: can.Message), on the event loop
    ids: Optional[frozenset]
    error_frames: bool
    plugin: str

    @property
    def unfiltered(self) -> bool:
        return self.ids is None and not self.error_frames


@dataclass(frozen=True)
class View:
    key: str  # '<plugin>:<key>', the tool page key in the window
    title: str
    qml: Path  # The QML file inside the plugin package
    controller: Optional[Callable[[], Any]]  # Factory of a QObject, built by the GUI
    icon: str
    plugin: str


@dataclass(frozen=True)
class Action:
    key: str  # '<plugin>:<id>'
    title: str
    callback: Callable[[], Any]
    shortcut: str
    plugin: str


@dataclass(frozen=True)
class TraceAction:
    key: str  # '<plugin>:<id>'
    title: str
    callback: Callable[[List[Any]], Any]  # callback(messages: list of can.Message) -> optional text for the user
    plugin: str


@dataclass(frozen=True)
class Translations:
    directory: Path  # Holds <anything>_<language>.ts (Qt Linguist source) or .qm (compiled) files
    plugin: str

    def files(self, language: str) -> List[Path]:
        """The translation files for a language code ('de'), .ts before .qm, sorted by name."""
        if not self.directory.is_dir():
            return []
        found = [
            path
            for path in self.directory.iterdir()
            if path.is_file() and path.suffix in ('.ts', '.qm') and path.stem.rsplit('_', 1)[-1] == language
        ]
        return sorted(found, key=lambda path: (path.suffix != '.ts', path.name))


MCP_TOOLS: Registry[McpTool] = Registry('MCP tool')
LISTENERS: Registry[Listener] = Registry('listener')
VIEWS: Registry[View] = Registry('view')
ACTIONS: Registry[Action] = Registry('action')
TRACE_ACTIONS: Registry[TraceAction] = Registry('trace action')
TRANSLATION_SETS: Registry[Translations] = Registry('translations')  # plugin name -> its translation folder
SECURITY_ADDONS: Registry[Any] = Registry('security add-on')  # name -> add-on object (core/security/security_addon.py)


def _registries() -> List[Registry]:
    from can_explorer.core.databases.database_io import DATABASE_FORMATS
    from can_explorer.core.logs.log_formats import LOG_FORMATS
    from can_explorer.core.protocols import DECODERS

    return [
        DECODERS,
        MCP_TOOLS,
        LOG_FORMATS,
        DATABASE_FORMATS,
        LISTENERS,
        VIEWS,
        ACTIONS,
        TRACE_ACTIONS,
        TRANSLATION_SETS,
        SECURITY_ADDONS,
    ]


# --- Configuration ---


def config_dir(
    environ: Mapping[str, str] = os.environ, platform_name: str = sys.platform, home: Optional[Path] = None
) -> Path:
    """The per-user configuration directory: `CANEXPLORER_CONFIG_DIR`, else the platform's place (as the key store)."""
    if environ.get(CONFIG_DIR_VARIABLE):
        return Path(environ[CONFIG_DIR_VARIABLE])
    home = Path.home() if home is None else home
    if platform_name == 'win32':
        base = Path(environ.get('APPDATA') or home / 'AppData' / 'Roaming')
    elif platform_name == 'darwin':
        base = home / 'Library' / 'Application Support'
    else:
        base = Path(environ.get('XDG_CONFIG_HOME') or home / '.config')
    return base / APP_DIR


class PluginConfig:
    """plugins.json: {"enabled": [...], "expose_mcp": [...], "allow_diagnostics": [...], "require_signature": false,
    "settings": {name: {...}}}.
    Saved on every change; a missing or unreadable file means the defaults (nothing enabled)."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path is not None else None
        self.enabled: set = set()
        self.expose_mcp: set = set()
        self.allow_diagnostics: set = set()  # Plugins the user allowed to send diagnostic requests
        self.require_signature = False
        self.settings: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as e:
            logger.warning(f'Cannot read {self.path}, plugins start disabled: {e}')
            return
        self.enabled = set(map(str, data.get('enabled', [])))
        self.expose_mcp = set(map(str, data.get('expose_mcp', [])))
        self.allow_diagnostics = set(map(str, data.get('allow_diagnostics', [])))
        self.require_signature = bool(data.get('require_signature', False))
        self.settings = {str(k): dict(v) for k, v in dict(data.get('settings', {})).items() if isinstance(v, dict)}

    def save(self) -> None:
        if self.path is None:
            return
        data = {
            'enabled': sorted(self.enabled),
            'expose_mcp': sorted(self.expose_mcp),
            'allow_diagnostics': sorted(self.allow_diagnostics),
            'require_signature': self.require_signature,
            'settings': self.settings,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix('.tmp')
            temporary.write_text(json.dumps(data, indent=2, sort_keys=True), encoding='utf-8')
            temporary.replace(self.path)
        except (OSError, TypeError, ValueError) as e:
            logger.error(f'Cannot save the plugin settings to {self.path}: {e}')


class PluginSettings(MutableMapping):
    """A plugin's own settings (`ctx.settings`): a dict of JSON values, persisted at once. Not for secrets."""

    def __init__(self, config: PluginConfig, plugin: str):
        self._config = config
        self._plugin = plugin

    @property
    def _data(self) -> Dict[str, Any]:
        return self._config.settings.get(self._plugin, {})

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __setitem__(self, key: str, value: Any) -> None:
        json.dumps(value)  # Raises TypeError for values that cannot be persisted
        self._config.settings.setdefault(self._plugin, {})[str(key)] = value
        self._config.save()

    def __delitem__(self, key: str) -> None:
        del self._config.settings[self._plugin][key]
        self._config.save()

    def __iter__(self) -> Iterator[str]:
        return iter(dict(self._data))

    def __len__(self) -> int:
        return len(self._data)


# --- Records ---


@dataclass
class Contribution:
    kind: str
    name: str
    detail: str = ''

    def as_dict(self) -> Dict[str, str]:
        return {'kind': self.kind, 'name': self.name, 'detail': self.detail}


@dataclass
class PluginRecord:
    """What CANExplorer knows about one plugin, loaded or not: shown in the dialog and the system report."""

    name: str  # The entry point name or folder name: the key in the settings
    source: str  # 'module:attribute' of the entry point, or the path of plugin.py
    origin: PackageOrigin = field(default_factory=PackageOrigin)
    entry_point: Any = None
    local_path: Optional[Path] = None
    plugin: Any = None
    state: str = FOUND
    reason: str = ''
    notes: List[str] = field(default_factory=list)  # Contributions refused, API notes
    errors: List[str] = field(default_factory=list)  # Runtime errors (each recorded once)
    contributions: List[Contribution] = field(default_factory=list)
    enabled: bool = False
    expose_mcp: bool = False
    allow_diagnostics: bool = False

    @property
    def version(self) -> str:
        return str(getattr(self.plugin, 'version', '') or self.origin.version or '')

    @property
    def description(self) -> str:
        if self.plugin is not None:
            return str(getattr(self.plugin, 'description', '') or '')
        return self._summary()

    def _summary(self) -> str:
        distribution = getattr(self.entry_point, 'dist', None)
        try:
            return str(distribution.metadata['Summary'] or '') if distribution is not None else ''
        except Exception:  # noqa: BLE001
            return ''

    @property
    def title(self) -> str:
        return str(getattr(self.plugin, 'name', '') or self.name)

    @property
    def origin_text(self) -> str:
        if self.local_path is not None:
            return f'{LOCAL_ORIGIN} {self.local_path.parent}'
        text = f'{self.origin.distribution} {self.origin.version}'.strip()
        return f'{text} (installed by {self.origin.installer})' if self.origin.installer else text

    def record_error(self, error: str) -> None:
        if error not in self.errors:
            self.errors.append(error)
            logger.error(f'Plugin {self.name}: {error}')

    def as_dict(self) -> Dict[str, Any]:
        return {
            'name': self.name,
            'title': self.title,
            'version': self.version,
            'description': self.description,
            'api_version': str(getattr(self.plugin, 'api_version', '') or ''),
            'source': self.source,
            'origin': self.origin_text,
            'distribution': self.origin.distribution,
            'installer': LOCAL_ORIGIN if self.local_path is not None else self.origin.installer,
            'signature': self.origin.signature,
            'signature_detail': self.origin.signature_detail,
            'state': self.state,
            'reason': self.reason,
            'notes': list(self.notes),
            'errors': list(self.errors),
            'contributions': [contribution.as_dict() for contribution in self.contributions],
            'unfiltered_listeners': sum(
                1 for c in self.contributions if c.kind == LISTENER and c.detail == 'receives every frame'
            ),
            'enabled': self.enabled,
            'expose_mcp': self.expose_mcp,
            'allow_diagnostics': self.allow_diagnostics,
            'diagnostics_tools': [c.name for c in self.contributions if c.kind == MCP_TOOL and c.detail],
        }

    def summary(self) -> str:
        """One line for the system report."""
        signature = f', {self.origin.signature}' if self.origin.signature != 'not checked' else ''
        reason = f' ({self.reason})' if self.reason and self.state != LOADED else ''
        return f'{self.name} {self.version or "?"} [{self.origin_text or "unknown origin"}{signature}]: {self.state}{reason}'


# --- Guards for code that runs per frame ---


class GuardedDecoder:
    """A plugin's protocol decoder: the first exception disables it for the session and is recorded on the plugin."""

    def __init__(self, decoder: Any, name: str, report: Callable[[str], None]):
        self._decoder = decoder
        self.name = name
        self._report = report
        self.failed = decoder is None

    def describe(self, msg) -> Optional[str]:
        if self.failed:
            return None
        try:
            return self._decoder.describe(msg)
        except Exception as e:  # noqa: BLE001
            self.failed = True
            self._report(f'decoder {self.name!r} raised {type(e).__name__}: {e}; disabled for this session')
            return None

    def reset(self) -> None:
        if self._decoder is None:
            return
        try:
            self._decoder.reset()
        except Exception as e:  # noqa: BLE001
            self.failed = True
            self._report(f'decoder {self.name!r} reset() raised {type(e).__name__}: {e}; disabled for this session')

    def __getattr__(self, attribute: str) -> Any:
        if attribute.startswith('__'):
            raise AttributeError(attribute)
        return getattr(self.__dict__['_decoder'], attribute)

    def __repr__(self) -> str:
        return f'GuardedDecoder({self._decoder!r})'


class _DecoderFactory:
    def __init__(self, factory: Callable[[], Any], name: str, plugin: str, report: Callable[[str], None]):
        self.factory = factory
        self.name = name
        self.plugin = plugin
        self._report = report

    def __call__(self) -> GuardedDecoder:
        try:
            decoder = self.factory()
        except Exception as e:  # noqa: BLE001
            self._report(f'decoder {self.name!r} could not be created: {type(e).__name__}: {e}')
            decoder = None
        return GuardedDecoder(decoder, self.name, self._report)


def _guarded_listener(callback: Callable, name: str, report: Callable[[str], None]) -> Callable:
    state = {'failed': False}

    def listener(msg) -> None:
        if state['failed']:
            return
        try:
            callback(msg)
        except Exception as e:  # noqa: BLE001
            state['failed'] = True
            report(f'listener {name!r} raised {type(e).__name__}: {e}; disabled')

    return listener


def _identifier(text: str) -> str:
    return re.sub(r'\W+', '_', str(text)).strip('_').lower()


# --- The context ---


class PluginContext:
    """What a plugin's `register(ctx)` talks to. Every `add_*` call is recorded on the plugin's record; a contribution
    that cannot be added (its name is taken) is refused with the reason, and the others still are added."""

    def __init__(self, manager: 'PluginManager', record: PluginRecord):
        self._manager = manager
        self._record = record

    @property
    def plugin_name(self) -> str:
        return self._record.name

    @property
    def settings(self) -> PluginSettings:
        """This plugin's settings, persisted with CANExplorer's plugin settings. Not for secrets: use the key store."""
        return PluginSettings(self._manager.config, self._record.name)

    @property
    def data_dir(self) -> Path:
        """A folder of this plugin's own, for caches and downloads (created on first use)."""
        path = self._manager.data_root / _identifier(self._record.name)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def diagnostics(self) -> DiagnosticsAccess:
        """Diagnostic requests on the user's active connection (API 1.1): `ctx.diagnostics.uds(request, response)` and
        `ctx.diagnostics.kwp(link)` give clients; `available` says whether a request can be sent now. See
        core/app/plugin_diagnostics.py."""
        return self._manager.diagnostics_for(self._record.name)

    def report_error(self, error: str) -> None:
        """Record an error on this plugin, shown in the Plugins dialog (each distinct text once)."""
        self._record.record_error(str(error))

    def _add(self, registry: Registry, kind: str, name: str, item: Any, detail: str = '') -> bool:
        problem = registry.add(name, item, self._record.name)
        if problem:
            self._record.notes.append(f'not added: {problem}')
            return False
        self._record.contributions.append(Contribution(kind, name, detail))
        return True

    def add_decoder(self, factory: Callable[[], Any], name: Optional[str] = None) -> bool:
        """A protocol decoder (core/databases/decoding.py:ProtocolDecoder): `factory()` returns one; `name`, by default
        `factory.name`, is the name in the protocol list and in the MCP decode_protocol tool."""
        from can_explorer.core.protocols import DECODERS

        name = str(name or getattr(factory, 'name', '') or '')
        if not name:
            self._record.notes.append('not added: a decoder needs a name (a name attribute or name=)')
            return False
        return self._add(DECODERS, DECODER, name, _DecoderFactory(factory, name, self._record.name, self.report_error))

    def add_mcp_tool(
        self, name: str, function: Callable, description: str, title: Optional[str] = None, tier: str = ''
    ) -> bool:
        """An MCP tool, offered as `plugin_<plugin>_<name>` when the user turns on *Expose to MCP* for this plugin.
        Its parameters (with type hints) become the tool's input schema; it returns JSON-like data. A tool that puts
        requests on the bus declares its permission `tier` (API 1.1), like the built-in tools: 'diagnostics' (reads),
        'control' (changes the ECU) or 'send'; it is then only offered by a server started with that tier or higher.
        '' (the default) is a read-only tool, which must not send anything."""
        if not callable(function) or not str(description or '').strip():
            self._record.notes.append(f'not added: MCP tool {name!r} needs a function and a description')
            return False
        tier = str(tier or '').strip().lower()
        if tier not in MCP_TIERS:
            self._record.notes.append(
                f'not added: MCP tool {name!r}: unknown tier {tier!r}; use diagnostics, control or send'
            )
            return False
        full = f'plugin_{_identifier(self._record.name)}_{_identifier(name)}'
        tool = McpTool(full, function, str(description), str(title or name), self._record.name, tier)
        return self._add(MCP_TOOLS, MCP_TOOL, full, tool, f'{tier} tier' if tier else '')

    def add_log_format(
        self, suffix: str, name: str, compressible: bool = False, reader: Any = None, writer: Any = None
    ) -> bool:
        """A log format by suffix ('.xyz'): its name in recording, export, replay and the file dialogs. `reader` and
        `writer` are python-can MessageReader / MessageWriter classes, unless the package declares python-can's
        `can.io.message_reader` / `can.io.message_writer` entry points itself."""
        from can_explorer.core.logs import log_formats

        suffix = _suffix(suffix)
        if suffix in log_formats.BUILTIN_FORMAT_NAMES:
            self._record.notes.append(f'not added: log format {suffix!r} is already provided by a built-in')
            return False
        item = log_formats.LogFormat(str(name), bool(compressible), reader, writer)
        if not self._add(log_formats.LOG_FORMATS, LOG_FORMAT, suffix, item, str(name)):
            return False
        log_formats.add_python_can_classes(suffix, item)
        return True

    def add_database_format(self, suffix: str, name: str, load: Callable, dump: Optional[Callable] = None) -> bool:
        """A signal database format by suffix: `load(path)` returns a cantools Database (or (database, warnings));
        `dump(database, path)` writes one and returns warnings. Without `dump` the format is read-only."""
        from can_explorer.core.databases import database_io

        suffix = _suffix(suffix)
        if suffix in database_io.BUILTIN_READ_SUFFIXES or suffix in ('.ldf',):
            self._record.notes.append(f'not added: database format {suffix!r} is already provided by a built-in')
            return False
        item = database_io.DatabaseFormat(str(name), load, dump)
        detail = f'{name}' + ('' if dump is not None else ', read-only')
        return self._add(database_io.DATABASE_FORMATS, DATABASE_FORMAT, suffix, item, detail)

    def add_listener(self, callback: Callable, ids: Optional[Iterable[int]] = None, error_frames: bool = False) -> bool:
        """`callback(msg)` for the received and transmitted frames of every connection, on the event loop. Pass `ids`
        (or `error_frames=True`) when only some frames matter: the others then cost nothing. An unfiltered listener
        needs a can.Message for every frame and is marked in the Plugins dialog."""
        key = f'{self._record.name}:{len(self._record.contributions)}:{getattr(callback, "__name__", "listener")}'
        report = self.report_error
        listener = Listener(
            _guarded_listener(callback, getattr(callback, '__name__', 'listener'), report),
            frozenset(int(i) for i in ids) if ids is not None else None,
            bool(error_frames),
            self._record.name,
        )
        detail = (
            'receives every frame'
            if listener.unfiltered
            else ('error frames' if error_frames and ids is None else f'{len(listener.ids or ())} identifiers')
        )
        return self._add(LISTENERS, LISTENER, key, listener, detail)

    def add_view(
        self, key: str, title: str, qml: str | Path, controller: Optional[Callable[[], Any]] = None, icon: str = ''
    ) -> bool:
        """A page in the PLUGINS section of the sidebar. `qml` is a QML file inside the plugin package; `controller`
        a factory of a QObject, built by the GUI and set as the view's `controller` property. The core only keeps
        the path and the factory, so the MCP server loads the same plugin without Qt."""
        path = Path(qml)
        if not path.is_absolute() and self._record.local_path is not None:
            path = self._record.local_path.parent / path
        if not path.exists():
            self._record.notes.append(f'not added: view {key!r}: {path} does not exist')
            return False
        full = f'{self._record.name}:{key}'
        view = View(full, str(title), path, controller, str(icon or '◇'), self._record.name)
        return self._add(VIEWS, VIEW, full, view, str(title))

    def add_action(self, id: str, title: str, callback: Callable[[], Any], shortcut: str = '') -> bool:
        """A command in the command palette (Ctrl+K), listed under "Plugin"."""
        full = f'{self._record.name}:{id}'
        action = Action(full, str(title), callback, str(shortcut or ''), self._record.name)
        return self._add(ACTIONS, ACTION, full, action, str(title))

    def add_trace_action(self, id: str, title: str, callback: Callable[[List[Any]], Any]) -> bool:
        """An entry in the trace's context menu: `callback(messages)` gets the selected frames as a list of
        can.Message (every displayed frame without a selection), on the event loop. A returned string is shown to
        the user in the trace's status line."""
        if not callable(callback) or not str(title or '').strip():
            self._record.notes.append(f'not added: trace action {id!r} needs a title and a callable')
            return False
        full = f'{self._record.name}:{id}'
        action = TraceAction(full, str(title), callback, self._record.name)
        return self._add(TRACE_ACTIONS, TRACE_ACTION, full, action, str(title))

    def add_translations(self, directory: str | Path) -> bool:
        """A folder of translations of the plugin's QML texts: `<anything>_<language>.ts` (Qt Linguist files, read
        directly) or `.qm` (compiled), e.g. `i18n/acme_de.ts`. They are installed with CANExplorer's own and follow
        its language setting. Use your own `qsTr` contexts (QML file names) so they do not clash with the app's."""
        path = Path(directory)
        if not path.is_absolute() and self._record.local_path is not None:
            path = self._record.local_path.parent / path
        if not path.is_dir():
            self._record.notes.append(f'not added: translations: {path} is not a folder')
            return False
        languages = sorted(
            {file.stem.rsplit('_', 1)[-1] for file in path.glob('*_*.ts')}
            | {file.stem.rsplit('_', 1)[-1] for file in path.glob('*_*.qm')}
        )
        detail = ', '.join(languages) or 'no translation files yet'
        return self._add(
            TRANSLATION_SETS, TRANSLATIONS, self._record.name, Translations(path, self._record.name), detail
        )

    def add_security_addon(self, addon: Any) -> bool:
        """A security add-on (core/security/security_addon.py) carried by this plugin, e.g. the SecOC freshness
        manager matching its decoder. Its add-on API version is checked separately from the plugin API."""
        from can_explorer.core.security import security_addon

        problem = security_addon.compatibility(addon)
        if problem:
            self._record.notes.append(f'not added: security add-on: {problem}')
            return False
        return self._add(SECURITY_ADDONS, SECURITY_ADDON, str(addon.name), addon, str(getattr(addon, 'vendor', '')))


def _suffix(suffix: str) -> str:
    suffix = str(suffix).strip().lower()
    return suffix if suffix.startswith('.') else f'.{suffix}'


# --- Discovery and loading ---


def _instantiate(factory: Any) -> Any:
    """The plugin object from what an entry point names: the object, a class, or a factory function."""
    if inspect.isclass(factory) or (callable(factory) and not hasattr(factory, 'register')):
        return factory()
    return factory


def metadata_problem(plugin: Any) -> str:
    """'' when the plugin's metadata is complete and its API version loadable, else why not."""
    for attribute in ('name', 'version', 'api_version'):
        if not str(getattr(plugin, attribute, '') or '').strip():
            return f'the plugin has no {attribute}'
    if not callable(getattr(plugin, 'register', None)):
        return 'the plugin has no register(ctx) method'
    return package_signature.api_problem(str(plugin.name), str(plugin.api_version), API_VERSION, 'plugin')


def load_local_file(path: Path, name: str) -> Any:
    """The plugin of a local folder's plugin.py: its `plugin` object, or what `create_plugin()` returns. The folder
    is a package, so plugin.py may import its sibling modules relatively."""
    module_name = f'canexplorer_local_plugin_{_identifier(name)}'
    spec = importlib.util.spec_from_file_location(module_name, path, submodule_search_locations=[str(path.parent)])
    if spec is None or spec.loader is None:
        raise PluginError(f'cannot load {path}')
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    if callable(getattr(module, 'create_plugin', None)):
        return module.create_plugin()
    if getattr(module, 'plugin', None) is None:
        raise PluginError(f'{path.name} defines neither plugin nor create_plugin()')
    return module.plugin


class PluginManager:
    """Finds, loads, enables and disables plugins, and keeps their records.

    `entry_points`: the entry points to consider (default: the installed ones); `local_dir`: the folder of local
    plugins; `signers`: a callable returning {name: PEM} of the trusted package signers (checked when given);
    `only`: load only these plugins, enabled or not (--plugins-only); `none`: load none (--no-plugins)."""

    def __init__(
        self,
        config: Optional[PluginConfig] = None,
        entry_points: Optional[Sequence[Any]] = None,
        local_dir: Optional[Path] = None,
        data_root: Optional[Path] = None,
        signers: Optional[Callable[[], Mapping[str, str]]] = None,
        only: Optional[Iterable[str]] = None,
        none: bool = False,
    ):
        self.config = config if config is not None else PluginConfig()
        self._entry_points = entry_points
        self.local_dir = local_dir
        self.data_root = data_root or (config_dir() / 'plugin-data')
        self._signers = signers
        self.only = set(only) if only is not None else None
        self.none = none
        self.records: Dict[str, PluginRecord] = {}
        self._observers: List[Callable[[], None]] = []
        self._sessions: 'weakref.WeakKeyDictionary[Any, Dict[str, Callable]]' = weakref.WeakKeyDictionary()
        self.diagnostics_host: DiagnosticsHost = plugin_diagnostics.NO_HOST
        self._diagnostics: Dict[str, DiagnosticsAccess] = {}
        LISTENERS.on_change(self._sync_sessions)

    def close(self) -> None:
        """Stop following the listener registry (when another manager replaces this one)."""
        LISTENERS.remove_observer(self._sync_sessions)

    # Observers (the Plugins dialog)

    def on_change(self, callback: Callable[[], None]) -> None:
        self._observers.append(callback)

    def _changed(self) -> None:
        for callback in list(self._observers):
            callback()

    # Discovery

    def discover(self) -> List[PluginRecord]:
        """Find the installed and local plugins (without running their code)."""
        signers = self._trusted_signers()
        entry_points = self._entry_points
        if entry_points is None:
            entry_points = list(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))
        for entry_point in entry_points:
            if entry_point.name in self.records:
                self.records[entry_point.name].notes.append(f'another package also provides {entry_point.name!r}')
                continue
            origin = package_signature.origin_of(entry_point, signers)
            if signers is None and self.config.require_signature:
                origin.signature = 'unsigned' if origin.signature == 'not checked' else origin.signature
            self.records[entry_point.name] = PluginRecord(
                entry_point.name, str(getattr(entry_point, 'value', '')), origin, entry_point=entry_point
            )
        if self.local_dir is not None and self.local_dir.is_dir():
            for folder in sorted(self.local_dir.iterdir()):
                path = folder / LOCAL_PLUGIN_FILE
                if folder.name.startswith(('.', '_')) or folder.name == 'site-packages' or not path.is_file():
                    continue
                if folder.name in self.records:
                    self.records[folder.name].notes.append(f'a local folder {folder} has the same name, ignored')
                    continue
                origin = PackageOrigin(installer=LOCAL_ORIGIN, signature='unsigned')
                self.records[folder.name] = PluginRecord(folder.name, str(path), origin, local_path=path)
        for record in self.records.values():
            record.enabled = record.name in self.config.enabled
            record.expose_mcp = record.name in self.config.expose_mcp
            record.allow_diagnostics = record.name in self.config.allow_diagnostics
        self._changed()
        return list(self.records.values())

    def _trusted_signers(self) -> Optional[Mapping[str, str]]:
        if self._signers is None:
            return None
        try:
            return dict(self._signers())
        except Exception as e:  # noqa: BLE001 - no signers means every signature is untrusted, not a crash
            logger.warning(f'Cannot read the trusted package signers: {e}')
            return {}

    # Loading

    def load_enabled(self) -> None:
        """Load every plugin that should run: the enabled ones, or those named with --plugins-only."""
        for record in self.records.values():
            if record.state == LOADED:
                continue
            if self.none:
                record.state, record.reason = DISABLED, 'started with --no-plugins'
            elif self.only is not None and record.name not in self.only:
                record.state, record.reason = DISABLED, 'not in --plugins-only'
            elif self.only is None and not record.enabled:
                record.state, record.reason = DISABLED, 'not enabled'
            else:
                self._load(record)
        self._changed()

    def _load(self, record: PluginRecord) -> None:
        record.notes = [note for note in record.notes if note.startswith('another package')]
        record.errors.clear()
        if self.config.require_signature and record.origin.signature != 'signed':
            detail = f' ({record.origin.signature_detail})' if record.origin.signature_detail else ''
            record.state = REFUSED
            record.reason = f'signed plugins only: signature {record.origin.signature}{detail}'
            return
        if record.plugin is None:
            try:
                if record.local_path is not None:
                    record.plugin = load_local_file(record.local_path, record.name)
                else:
                    record.plugin = _instantiate(record.entry_point.load())
            except Exception as e:  # noqa: BLE001 - one broken plugin never stops the others
                record.state, record.reason = BROKEN, f'failed to import: {type(e).__name__}: {e}'
                logger.error(f'Plugin {record.name} {record.reason}')
                return
        problem = metadata_problem(record.plugin)
        if problem:
            record.state, record.reason = REFUSED, problem
            return
        note = package_signature.minor_note(str(record.plugin.api_version), API_VERSION)
        if note:
            record.notes.append(note)
        record.contributions.clear()
        try:
            record.plugin.register(PluginContext(self, record))
        except Exception as e:  # noqa: BLE001
            self._withdraw(record)
            record.state, record.reason = BROKEN, f'register() failed: {type(e).__name__}: {e}'
            logger.error(f'Plugin {record.name} {record.reason}')
            return
        record.state, record.reason = LOADED, ''
        logger.info(f'Plugin {record.name} {record.version} loaded: {len(record.contributions)} contributions')

    def _withdraw(self, record: PluginRecord) -> None:
        from can_explorer.core.logs import log_formats

        for suffix in log_formats.LOG_FORMATS.names(record.name):
            log_formats.remove_python_can_classes(suffix, log_formats.LOG_FORMATS[suffix])
        for registry in _registries():
            registry.remove_owner(record.name)
        access = self._diagnostics.get(record.name)
        if access is not None:
            access.close()  # TP 2.0 channels disconnected, keep-alives stopped, addresses released
        record.contributions.clear()

    def unload(self, record: PluginRecord, reason: str) -> None:
        if record.state == LOADED:
            unregister = getattr(record.plugin, 'unregister', None)
            if callable(unregister):
                try:
                    unregister(PluginContext(self, record))
                except Exception as e:  # noqa: BLE001
                    record.record_error(f'unregister() failed: {type(e).__name__}: {e}')
            self._withdraw(record)
        record.state, record.reason = DISABLED, reason

    # The user's choices

    def _record(self, name: str) -> PluginRecord:
        try:
            return self.records[name]
        except KeyError:
            raise PluginError(f'No plugin {name!r}') from None

    def set_enabled(self, name: str, enabled: bool) -> PluginRecord:
        """Enable (load at once) or disable (withdraw at once) a plugin, and remember the choice."""
        record = self._record(name)
        record.enabled = enabled
        (self.config.enabled.add if enabled else self.config.enabled.discard)(name)
        self.config.save()
        if enabled and record.state != LOADED:
            self._load(record)
        elif not enabled:
            note = 'its code stays in memory until the next start' if record.plugin is not None else ''
            self.unload(record, 'disabled' + (f'; {note}' if note else ''))
        self._changed()
        return record

    def set_expose_mcp(self, name: str, expose: bool) -> PluginRecord:
        record = self._record(name)
        record.expose_mcp = expose
        (self.config.expose_mcp.add if expose else self.config.expose_mcp.discard)(name)
        self.config.save()
        self._changed()
        return record

    def set_allow_diagnostics(self, name: str, allow: bool) -> PluginRecord:
        """*Allow diagnostics*: whether the plugin may send diagnostic requests (`ctx.diagnostics`) without asking.
        Turning it off closes the plugin's open channels."""
        record = self._record(name)
        record.allow_diagnostics = allow
        (self.config.allow_diagnostics.add if allow else self.config.allow_diagnostics.discard)(name)
        self.config.save()
        if not allow and name in self._diagnostics:
            self._diagnostics[name].close()
        self._changed()
        return record

    # Diagnostics for plugins

    def set_diagnostics_host(self, host: Optional[DiagnosticsHost]) -> None:
        """Where plugin diagnostics go (the active session) and how the user is asked: set by the GUI and can-mcp."""
        self.diagnostics_host = host or plugin_diagnostics.NO_HOST

    def diagnostics_for(self, name: str) -> DiagnosticsAccess:
        """The plugin's `ctx.diagnostics`, one per plugin for the manager's lifetime."""
        access = self._diagnostics.get(name)
        if access is None:
            access = DiagnosticsAccess(
                name,
                lambda: self.diagnostics_host,
                lambda: name in self.config.allow_diagnostics,
            )
            self._diagnostics[name] = access
        return access

    def set_require_signature(self, required: bool) -> None:
        """*Signed plugins only*: takes effect for plugins loaded from now on (and at the next start)."""
        self.config.require_signature = bool(required)
        self.config.save()
        self._changed()

    # What other parts read

    def mcp_tools(self, can_diagnose: bool = True, can_control: bool = True, can_send: bool = True) -> List[McpTool]:
        """The MCP tools of the loaded plugins whose *Expose to MCP* is on, and whose tier the server's permissions
        grant (by default every tier)."""
        exposed = {name for name, record in self.records.items() if record.expose_mcp and record.state == LOADED}
        return [
            tool
            for _name, tool in MCP_TOOLS.items()
            if tool.plugin in exposed
            and plugin_diagnostics.tier_allowed(tool.tier, can_diagnose, can_control, can_send)
        ]

    def report_lines(self) -> List[str]:
        if not self.records:
            return ['Plugins: none installed']
        return ['Plugins:', *(f'  {record.summary()}' for record in self.records.values())]

    def as_list(self) -> List[Dict[str, Any]]:
        return [record.as_dict() for record in self.records.values()]

    # Receive listeners on the bus sessions

    def attach_session(self, session: Any) -> None:
        """Give a new bus session (core/bus/session.py) the plugin listeners; it keeps following them."""
        self._sessions[session] = {}
        self._sync_session(session)

    def _sync_sessions(self) -> None:
        for session in list(self._sessions.keys()):
            self._sync_session(session)

    def _sync_session(self, session: Any) -> None:
        attached = self._sessions.get(session)
        if attached is None:
            return
        current = dict(LISTENERS.items())
        for key in [key for key in attached if key not in current]:
            session.remove_message_listener(attached.pop(key))
        for key, listener in current.items():
            if key not in attached:
                session.add_message_listener(listener.callback, ids=listener.ids, error_frames=listener.error_frames)
                attached[key] = listener.callback


# --- Wheels for packaged builds (which cannot pip install into themselves) ---


def site_packages_dir(base: Optional[Path] = None) -> Path:
    return (base or config_dir()) / 'plugins' / 'site-packages'


def install_wheel(wheel: str | Path, target: Path) -> str:
    """Unpack a pure-Python wheel into `target` (the user plugin site-packages); returns the distribution name.
    Refuses wheels with compiled code, which a packaged build cannot rely on matching its Python."""
    wheel = Path(wheel)
    if wheel.suffix != '.whl':
        raise PluginError(f'{wheel.name} is not a wheel (.whl)')
    try:
        archive = zipfile.ZipFile(wheel)
    except (OSError, zipfile.BadZipFile) as e:
        raise PluginError(f'Cannot open {wheel.name}: {e}') from e
    with archive:
        names = archive.namelist()
        info = next((n.split('/')[0] for n in names if n.endswith('.dist-info/WHEEL') and n.count('/') == 1), None)
        if info is None:
            raise PluginError(f'{wheel.name} has no .dist-info/WHEEL')
        wheel_text = archive.read(f'{info}/WHEEL').decode('utf-8', 'replace')
        tags = [line.split(':', 1)[1].strip() for line in wheel_text.splitlines() if line.startswith('Tag:')]
        pure = 'Root-Is-Purelib: true' in wheel_text and all(tag.endswith('-none-any') for tag in tags)
        if not pure:
            raise PluginError(
                f'{wheel.name} contains compiled code (tags {", ".join(tags) or "?"}): only pure-Python '
                'wheels can be installed into a packaged build'
            )
        if not any(n.startswith(f'{info}/entry_points.txt') for n in names):
            raise PluginError(f'{wheel.name} declares no entry points, so it is not a CANExplorer plugin')
        if f'[{ENTRY_POINT_GROUP}]' not in archive.read(f'{info}/entry_points.txt').decode('utf-8', 'replace'):
            raise PluginError(f'{wheel.name} declares no {ENTRY_POINT_GROUP} entry point')
        target = Path(target).resolve()
        for name in names:
            destination = (target / name).resolve()
            if target not in destination.parents and destination != target:
                raise PluginError(f'{wheel.name} has a file outside the package: {name}')
            if '.data/' in name.split('/', 1)[0] + '/':
                raise PluginError(f'{wheel.name} installs data or scripts outside site-packages ({name})')
        target.mkdir(parents=True, exist_ok=True)
        archive.extractall(target)
        (target / info / 'INSTALLER').write_text('CANExplorer\n', encoding='utf-8')
    importlib.invalidate_caches()
    return info.split('-')[0]


def add_site_packages(path: Optional[Path] = None) -> Optional[Path]:
    """Put the user plugin site-packages on sys.path (when it exists), so wheels installed there are found."""
    path = path or site_packages_dir()
    if path.is_dir() and str(path) not in sys.path:
        sys.path.append(str(path))
        importlib.invalidate_caches()
        return path
    return None


# --- The process-wide manager ---

_manager: Optional[PluginManager] = None


def manager() -> PluginManager:
    """The application's plugin manager (an empty one before `start`)."""
    global _manager
    if _manager is None:
        _manager = PluginManager(PluginConfig(), entry_points=[])
    return _manager


def set_manager(new: Optional[PluginManager]) -> None:
    global _manager
    _manager = new


def run_trace_action(key: str, messages: Iterable[Any], plugin_manager: Optional[PluginManager] = None) -> str:
    """Run a plugin trace action on frames (can.Message). Returns the text for the user: what the action returned,
    or why it failed (also recorded once on its plugin). Never raises."""
    action = TRACE_ACTIONS.get(key)
    if action is None:
        return f'The trace action {key} is gone (its plugin was disabled)'
    try:
        result = action.callback(list(messages))
    except Exception as e:  # noqa: BLE001 - a plugin must not break the trace
        error = f'{action.title}: {type(e).__name__}: {e}'
        record = (plugin_manager or manager()).records.get(action.plugin)
        if record is not None:
            record.record_error(f'trace action {error}')
        return error
    return result if isinstance(result, str) else ''


def translation_files(language: str) -> List[Path]:
    """Every plugin translation file for a language code, in plugin order."""
    if not language or language == 'en':
        return []
    return [path for _name, translations in TRANSLATION_SETS.items() for path in translations.files(language)]


def parse_only(text: Optional[str]) -> Optional[List[str]]:
    """The names of --plugins-only=a,b (None when not given)."""
    if text is None:
        return None
    return [name.strip() for name in str(text).split(',') if name.strip()]


def start(
    none: bool = False,
    only: Optional[Iterable[str]] = None,
    base: Optional[Path] = None,
    signers: Optional[Callable[[], Mapping[str, str]]] = None,
) -> PluginManager:
    """Find and load the plugins at application (or can-mcp) start, before the protocol list and MCP tools are
    built, and make every new bus session receive the plugin listeners."""
    from can_explorer.core.bus import session as bus_session

    base = base or config_dir()
    add_site_packages(site_packages_dir(base))
    new = PluginManager(
        PluginConfig(base / CONFIG_FILE),
        local_dir=base / 'plugins',
        data_root=base / 'plugin-data',
        signers=signers,
        only=only,
        none=none,
    )
    previous = _manager
    if previous is not None:
        previous.close()
        if previous.attach_session in bus_session.SESSION_HOOKS:
            bus_session.SESSION_HOOKS.remove(previous.attach_session)
    set_manager(new)
    try:
        new.discover()
        new.load_enabled()
    except Exception as e:  # noqa: BLE001 - discovery itself failing (a broken installation) must not stop the app
        logger.error(f'Plugin discovery failed: {e}')
    bus_session.SESSION_HOOKS.append(new.attach_session)
    return new


def default_signers() -> Mapping[str, str]:
    """The trusted package signers of the application's key store (readable while it is locked)."""
    from can_explorer.core.security import keystore, security_addon

    return security_addon.trusted_signers(keystore.default_store())
