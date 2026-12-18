"""The conformance kit for plugins (core/app/plugins.py): checks a plugin the way CANExplorer will use it, so its
author knows it loads and behaves.

    from can_explorer.testing.plugin import check_plugin

    def test_conformance():
        report = check_plugin(create_plugin())
        assert report.ok, report.text()

As a pytest plug-in (`pytest_plugins = ['can_explorer.testing.plugin']` in conftest.py) it adds the fixture
`plugin_conformance` (= check_plugin). The checks:

- metadata: name, version, a supported api_version and a register(ctx) method;
- register() runs against a recording context without raising, and adds nothing behind the context's back (the
  protocol, format, tool, listener, view, action and translation registries are unchanged afterwards);
- every decoder has a name and answers a fuzzed frame set (classic, FD, extended, remote, error frames, empty and
  full payloads, random data) with a text or None, never raising; reset() works and the decoder answers again;
- every listener survives the frames it asked for;
- every MCP tool has a description, a known permission tier and a signature the MCP server can turn into an input
  schema;
- log formats have a suffix and python-can reader/writer classes when given; database formats a callable loader;
  views an existing QML file; actions a callable; trace actions a callable taking the list of messages (not run);
  translation folders .ts/.qm files named <anything>_<language>, .ts files well-formed.

register() gets no connection: `ctx.diagnostics.available` is False there, and a plugin must not send anything while
registering. To test what a plugin sends, use the simulated modules of `can_explorer.testing.diagnostics`.
"""

import inspect
import random
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import can

from can_explorer.core.app import plugin_diagnostics, plugins

PASSED, FAILED, SKIPPED = 'passed', 'failed', 'skipped'


@dataclass
class Check:
    name: str
    outcome: str
    detail: str = ''


@dataclass
class Report:
    plugin: str
    checks: List[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(check.outcome != FAILED for check in self.checks)

    @property
    def failed(self) -> List[Check]:
        return [check for check in self.checks if check.outcome == FAILED]

    def text(self) -> str:
        lines = [f'Conformance of plugin {self.plugin}:']
        for check in self.checks:
            detail = f': {check.detail}' if check.detail else ''
            lines.append(f'  [{check.outcome}] {check.name}{detail}')
        return '\n'.join(lines)

    def add(self, name: str, outcome: str, detail: str = '') -> None:
        self.checks.append(Check(name, outcome, detail))


class RecordingContext:
    """A stand-in for PluginContext that only records what the plugin adds."""

    def __init__(self, name: str):
        self.plugin_name = name
        self.decoders: List[tuple] = []  # (name, factory)
        self.mcp_tools: List[tuple] = []  # (name, function, description, title, tier)
        self.log_formats: List[tuple] = []  # (suffix, name, compressible, reader, writer)
        self.database_formats: List[tuple] = []  # (suffix, name, load, dump)
        self.listeners: List[tuple] = []  # (callback, ids, error_frames)
        self.views: List[tuple] = []  # (key, title, qml, controller, icon)
        self.actions: List[tuple] = []  # (id, title, callback, shortcut)
        self.trace_actions: List[tuple] = []  # (id, title, callback)
        self.translations: List[Any] = []  # Folders
        self.security_addons: List[Any] = []
        self.errors: List[str] = []
        self.settings: Dict[str, Any] = {}
        self._data_dir: Optional[Path] = None
        # No connection while registering: requests fail with DiagnosticsUnavailable
        self.diagnostics = plugin_diagnostics.DiagnosticsAccess(name, lambda: plugin_diagnostics.NO_HOST)

    @property
    def data_dir(self) -> Path:
        if self._data_dir is None:
            self._data_dir = Path(tempfile.mkdtemp(prefix='canexplorer-plugin-'))
        return self._data_dir

    def report_error(self, error: str) -> None:
        self.errors.append(str(error))

    def add_decoder(self, factory, name=None):
        self.decoders.append((str(name or getattr(factory, 'name', '') or ''), factory))
        return True

    def add_mcp_tool(self, name, function, description, title=None, tier=''):
        self.mcp_tools.append((name, function, description, title, tier))
        return True

    def add_log_format(self, suffix, name, compressible=False, reader=None, writer=None):
        self.log_formats.append((suffix, name, compressible, reader, writer))
        return True

    def add_database_format(self, suffix, name, load, dump=None):
        self.database_formats.append((suffix, name, load, dump))
        return True

    def add_listener(self, callback, ids=None, error_frames=False):
        self.listeners.append((callback, ids, error_frames))
        return True

    def add_view(self, key, title, qml, controller=None, icon=''):
        self.views.append((key, title, qml, controller, icon))
        return True

    def add_action(self, id, title, callback, shortcut=''):
        self.actions.append((id, title, callback, shortcut))
        return True

    def add_trace_action(self, id, title, callback):
        self.trace_actions.append((id, title, callback))
        return True

    def add_translations(self, directory):
        self.translations.append(directory)
        return True

    def add_security_addon(self, addon):
        self.security_addons.append(addon)
        return True


def fuzz_frames(seed: int = 1, count: int = 200) -> List[can.Message]:
    """Frames a decoder meets on a real bus, including the awkward ones."""
    rng = random.Random(seed)
    frames = [
        can.Message(arbitration_id=0x000, data=b'', is_extended_id=False),
        can.Message(arbitration_id=0x7FF, data=bytes(8), is_extended_id=False),
        can.Message(arbitration_id=0x1FFFFFFF, data=b'\xff' * 8, is_extended_id=True),
        can.Message(arbitration_id=0x18FEF100, data=bytes(range(8)), is_extended_id=True),
        can.Message(arbitration_id=0x123, is_remote_frame=True, dlc=8, is_extended_id=False),
        can.Message(arbitration_id=0x18DA00F1, is_remote_frame=True, dlc=0, is_extended_id=True),
        can.Message(is_error_frame=True, data=bytes(8)),
        can.Message(arbitration_id=0x7E8, data=bytes(64), is_fd=True, is_extended_id=False),
        can.Message(arbitration_id=0x1ABCDE, data=b'\x5a' * 12, is_fd=True, bitrate_switch=True, is_extended_id=True),
        can.Message(arbitration_id=0x100, data=b'\x10\x14\x62\xf1\x90', is_extended_id=False, is_rx=False),
    ]
    for _ in range(count):
        extended = rng.random() < 0.5
        fd = rng.random() < 0.3
        length = rng.choice([0, 1, 2, 3, 4, 5, 6, 7, 8] + ([12, 16, 20, 24, 32, 48, 64] if fd else []))
        frames.append(
            can.Message(
                arbitration_id=rng.getrandbits(29 if extended else 11),
                data=bytes(rng.getrandbits(8) for _ in range(length)),
                is_extended_id=extended,
                is_fd=fd,
                timestamp=rng.random() * 100,
            )
        )
    return frames


def _registry_snapshot() -> Dict[str, List[str]]:
    return {registry.kind: registry.names() for registry in plugins._registries()}


def _check_decoder(report: Report, name: str, factory: Callable, frames: List[can.Message]) -> None:
    label = f'decoder {name or "?"}'
    if not name:
        report.add(label, FAILED, 'no name: give the factory a name attribute or pass name=')
        return
    try:
        decoder = factory()
    except Exception as e:  # noqa: BLE001
        report.add(label, FAILED, f'factory() raised {type(e).__name__}: {e}')
        return
    for method in ('describe', 'reset'):
        if not callable(getattr(decoder, method, None)):
            report.add(label, FAILED, f'has no {method}() method')
            return
    for round_ in ('first pass', 'after reset()'):
        for msg in frames:
            try:
                text = decoder.describe(msg)
            except Exception as e:  # noqa: BLE001
                report.add(label, FAILED, f'describe() raised {type(e).__name__}: {e} ({round_}) on {msg}')
                return
            if text is not None and not isinstance(text, str):
                report.add(label, FAILED, f'describe() returned {type(text).__name__}, not str or None, on {msg}')
                return
        try:
            decoder.reset()
        except Exception as e:  # noqa: BLE001
            report.add(label, FAILED, f'reset() raised {type(e).__name__}: {e}')
            return
    report.add(label, PASSED, f'{len(frames)} frames twice, reset() in between')


def _check_listener(report: Report, index: int, callback, ids, error_frames, frames: List[can.Message]) -> None:
    label = f'listener {getattr(callback, "__name__", index)}'
    if not callable(callback):
        report.add(label, FAILED, 'not callable')
        return
    if ids is not None:
        try:
            wanted = {int(identifier) for identifier in ids}
        except (TypeError, ValueError):
            report.add(label, FAILED, 'ids must be integers')
            return
        frames = [can.Message(arbitration_id=i, data=bytes(8), is_extended_id=i > 0x7FF) for i in sorted(wanted)] + [
            can.Message(arbitration_id=i, data=b'', is_extended_id=i > 0x7FF) for i in sorted(wanted)
        ]
    elif error_frames:
        frames = [msg for msg in frames if msg.is_error_frame]
    try:
        for msg in frames:
            callback(msg)
    except Exception as e:  # noqa: BLE001
        report.add(label, FAILED, f'raised {type(e).__name__}: {e}')
        return
    unfiltered = ids is None and not error_frames
    report.add(label, PASSED, 'unfiltered: receives every frame (pass ids= when possible)' if unfiltered else '')


def _check_mcp_tool(report: Report, name, function, description, title, tier='') -> None:
    label = f'MCP tool {name}'
    if not callable(function):
        report.add(label, FAILED, 'not callable')
        return
    if str(tier or '').strip().lower() not in plugin_diagnostics.MCP_TIERS:
        report.add(label, FAILED, f'unknown tier {tier!r}: use diagnostics, control or send (or none: read-only)')
        return
    if not str(description or '').strip():
        report.add(label, FAILED, 'no description: the agent reads it to decide when to call the tool')
        return
    for parameter in inspect.signature(function).parameters.values():
        if parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD):
            report.add(label, FAILED, f'*{parameter.name}: MCP tools need named parameters')
            return
        if parameter.annotation is inspect.Parameter.empty and parameter.default is inspect.Parameter.empty:
            report.add(label, FAILED, f'parameter {parameter.name} has neither a type hint nor a default')
            return
    try:
        from mcp.server import MCPServer

        MCPServer('conformance').tool(name=f'plugin_check_{name}', title=str(title or name), description=description)(
            function
        )
    except Exception as e:  # noqa: BLE001
        report.add(label, FAILED, f'the MCP server cannot register it: {type(e).__name__}: {e}')
        return
    report.add(label, PASSED, f'{tier} tier' if tier else '')


def _check_trace_action(report: Report, action_id, title, callback) -> None:
    """Not run: a trace action may write files or send frames. Its callback must take the list of messages."""
    label = f'trace action {action_id}'
    if not callable(callback) or not str(title).strip():
        report.add(label, FAILED, 'needs a title and a callable')
        return
    try:
        inspect.signature(callback).bind([])
    except TypeError as e:
        report.add(label, FAILED, f'callback(messages) cannot be called with one list: {e}')
        return
    except ValueError:  # No signature (a builtin): accept it
        pass
    report.add(label, PASSED)


def _check_translations(report: Report, directory: Path) -> None:
    label = f'translations {directory.name}'
    if not directory.is_dir():
        report.add(label, FAILED, f'{directory} is not a folder')
        return
    files = [path for path in directory.iterdir() if path.suffix in ('.ts', '.qm')]
    if not files:
        report.add(label, SKIPPED, 'no .ts or .qm files')
        return
    for path in files:
        if '_' not in path.stem:
            report.add(label, FAILED, f'{path.name}: name it <anything>_<language>{path.suffix}, e.g. acme_de.ts')
            return
        if path.suffix == '.ts':
            from xml.etree import ElementTree

            try:
                ElementTree.parse(path)
            except ElementTree.ParseError as e:
                report.add(label, FAILED, f'{path.name}: {e}')
                return
    report.add(label, PASSED, f'{len(files)} files')


def check_plugin(plugin: Any, seed: int = 1) -> Report:
    """Run the conformance checks against a plugin object (not registered with CANExplorer)."""
    report = Report(str(getattr(plugin, 'name', '') or repr(plugin)))
    problem = plugins.metadata_problem(plugin)
    if problem:
        report.add('metadata', FAILED, problem)
        return report
    note = plugins.package_signature.minor_note(str(plugin.api_version), plugins.API_VERSION)
    report.add('metadata', PASSED, note)
    ctx = RecordingContext(str(plugin.name))
    before = _registry_snapshot()
    try:
        plugin.register(ctx)
    except Exception as e:  # noqa: BLE001
        report.add('register()', FAILED, f'raised {type(e).__name__}: {e}')
        return report
    after = _registry_snapshot()
    changed = [kind for kind in before if before[kind] != after[kind]]
    if changed:
        report.add('register()', FAILED, f'changed the {", ".join(changed)} registry outside the context')
    else:
        added = sum(
            len(items)
            for items in (
                ctx.decoders,
                ctx.mcp_tools,
                ctx.log_formats,
                ctx.database_formats,
                ctx.listeners,
                ctx.views,
                ctx.actions,
                ctx.trace_actions,
                ctx.translations,
                ctx.security_addons,
            )
        )
        report.add('register()', PASSED if added else SKIPPED, f'{added} contributions' if added else 'adds nothing')
    frames = fuzz_frames(seed)
    for name, factory in ctx.decoders:
        _check_decoder(report, name, factory, frames)
    for index, (callback, ids, error_frames) in enumerate(ctx.listeners):
        _check_listener(report, index, callback, ids, error_frames, frames)
    for name, function, description, title, tier in ctx.mcp_tools:
        _check_mcp_tool(report, name, function, description, title, tier)
    for suffix, name, _compressible, reader, writer in ctx.log_formats:
        label = f'log format {suffix}'
        if not str(suffix).strip('.') or not str(name).strip():
            report.add(label, FAILED, 'needs a suffix and a name')
        elif reader is not None and not (inspect.isclass(reader) and issubclass(reader, can.io.generic.MessageReader)):
            report.add(label, FAILED, 'reader is not a can.io MessageReader subclass')
        elif writer is not None and not (inspect.isclass(writer) and issubclass(writer, can.io.generic.MessageWriter)):
            report.add(label, FAILED, 'writer is not a can.io MessageWriter subclass')
        else:
            report.add(label, PASSED)
    for suffix, name, load, dump in ctx.database_formats:
        ok = callable(load) and (dump is None or callable(dump)) and str(name).strip()
        report.add(
            f'database format {suffix}', PASSED if ok else FAILED, '' if ok else 'needs a name and a callable load'
        )
    for key, _title, qml, controller, _icon in ctx.views:
        path = Path(qml)
        ok = path.is_file() and path.suffix == '.qml' and (controller is None or callable(controller))
        report.add(
            f'view {key}', PASSED if ok else FAILED, '' if ok else f'{path} is not a QML file, or bad controller'
        )
    for action_id, title, callback, _shortcut in ctx.actions:
        ok = callable(callback) and str(title).strip()
        report.add(f'action {action_id}', PASSED if ok else FAILED, '' if ok else 'needs a title and a callable')
    for action_id, title, callback in ctx.trace_actions:
        _check_trace_action(report, action_id, title, callback)
    for directory in ctx.translations:
        _check_translations(report, Path(directory))
    for addon in ctx.security_addons:
        from can_explorer.core.security import security_addon

        problem = security_addon.compatibility(addon)
        report.add(f'security add-on {getattr(addon, "name", "?")}', FAILED if problem else PASSED, problem)
    if ctx.errors:
        report.add('errors reported', FAILED, '; '.join(ctx.errors))
    return report


try:
    import pytest

    @pytest.fixture
    def plugin_conformance() -> Callable[..., Report]:
        return check_plugin

except ImportError:  # pragma: no cover - pytest is only needed to use the fixture
    pass
