import base64
import hashlib
import importlib
import importlib.metadata
import shutil
import sys
import zipfile
from pathlib import Path

import can
import cantools
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from can_explorer.core.app import plugin_scaffold, plugins
from can_explorer.core.app.registry import BUILTIN, LiveMapping, LiveTuple, Registry
from can_explorer.core.bus import session as bus_session
from can_explorer.core.databases import database_io
from can_explorer.core.logs import log_formats
from can_explorer.core.protocols import DECODERS, PROTOCOL_DECODERS, create_protocol_decoder
from can_explorer.core.security import package_signature, security_addon
from can_explorer.testing.plugin import check_plugin

ROOT = Path(__file__).parents[4]
TEMPLATE = ROOT / 'examples' / 'plugin-template'
PACKAGE = 'canexplorer_example'
EXAMPLE_DBC = ROOT / 'tests' / 'data' / 'example.dbc'


def _hash(data: bytes) -> str:
    return 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()


def install_template(site: Path, signer_key=None, api_version: str = '') -> Path:
    """The template plugin as pip leaves an installed wheel: package plus .dist-info (entry point, RECORD, …)."""
    package = site / PACKAGE
    shutil.copytree(TEMPLATE / 'src' / PACKAGE, package, ignore=shutil.ignore_patterns('__pycache__'))
    if api_version:
        init = package / '__init__.py'
        init.write_text(init.read_text().replace("api_version = '1.0'", f"api_version = '{api_version}'"))
    info = site / 'canexplorer_example-0.1.0.dist-info'
    info.mkdir()
    (info / 'METADATA').write_text('Metadata-Version: 2.1\nName: canexplorer-example\nVersion: 0.1.0\nSummary: Test\n')
    (info / 'entry_points.txt').write_text(f'[can_explorer.plugins]\nexample = {PACKAGE}:plugin\n')
    (info / 'INSTALLER').write_text('uv\n')
    rows = []
    for path in sorted(package.rglob('*')):
        if path.is_file():
            data = path.read_bytes()
            rows.append(f'{path.relative_to(site).as_posix()},{_hash(data)},{len(data)}')
    rows += [f'{info.name}/{name},,' for name in ('METADATA', 'entry_points.txt', 'INSTALLER', 'RECORD')]
    record = '\n'.join(rows) + '\n'
    (info / 'RECORD').write_text(record)
    if signer_key is not None:
        (info / package_signature.SIGNATURE_FILE).write_text(package_signature.sign_manifest(signer_key, record, 'Us'))
    return package


@pytest.fixture
def site(tmp_path, monkeypatch):
    site = tmp_path / 'site-packages'
    site.mkdir()
    monkeypatch.syspath_prepend(str(site))
    yield site
    for name in [name for name in sys.modules if name == PACKAGE or name.startswith(PACKAGE + '.')]:
        sys.modules.pop(name)
    importlib.invalidate_caches()


@pytest.fixture
def make_manager(tmp_path):
    """A PluginManager on a temporary configuration; every plugin it loaded is withdrawn afterwards."""
    managers = []

    def make(entry_points=None, **kwargs):
        config = kwargs.pop('config', None) or plugins.PluginConfig(tmp_path / 'config' / plugins.CONFIG_FILE)
        manager = plugins.PluginManager(
            config,
            entry_points=entry_points,
            local_dir=kwargs.pop('local_dir', tmp_path / 'config' / 'plugins'),
            data_root=tmp_path / 'data',
            **kwargs,
        )
        managers.append(manager)
        return manager

    previous = plugins._manager
    yield make
    for manager in managers:
        for record in manager.records.values():
            manager.unload(record, 'test over')
        manager.close()
    plugins.set_manager(previous)


def _entry_points():
    return list(importlib.metadata.entry_points(group=plugins.ENTRY_POINT_GROUP))


class FakeEntryPoint:
    def __init__(self, name, target):
        self.name = name
        self.value = f'tests:{name}'
        self.dist = None
        self._target = target

    def load(self):
        if isinstance(self._target, Exception):
            raise self._target
        return self._target


class SimpleDecoder:
    name = 'Test protocol'

    def describe(self, msg):
        return 'test frame' if msg.arbitration_id == 0x321 else None

    def reset(self):
        pass


class SamplePlugin(plugins.Plugin):
    name = 'tester'
    version = '1.2.3'
    description = 'For the tests'

    def __init__(self, register=None):
        self._register = register

    def register(self, ctx):
        if self._register:
            self._register(ctx)


def _manager_with(make_manager, register, name='tester', **kwargs):
    manager = make_manager([FakeEntryPoint(name, SamplePlugin(register))], only=[name], **kwargs)
    manager.discover()
    manager.load_enabled()
    return manager, manager.records[name]


# --- Registry ---


def test_registry_builtins_win_and_owners_are_withdrawn():
    registry = Registry('thing')
    changes = []
    registry.on_change(lambda: changes.append(1))
    assert registry.add('a', 1) == '' and registry.add('b', 2, 'p') == ''
    assert 'already provided by a built-in' in registry.add('a', 3, 'p')
    assert "already provided by plugin 'p'" in registry.add('b', 3, 'q')
    assert registry.names('p') == ['b'] and registry.owner_of('a') == BUILTIN
    assert registry.remove_owner('p') == ['b'] and 'b' not in registry
    assert len(changes) == 3


def test_registry_observers_are_weak_and_failures_contained():
    registry = Registry('thing')

    class Observer:
        calls = 0

        def changed(self):
            Observer.calls += 1

        def broken(self):
            raise ValueError('no')

    observer = Observer()
    registry.on_change(observer.changed)
    registry.on_change(observer.broken)
    registry.add('a', 1)
    assert Observer.calls == 1
    del observer
    registry.add('b', 2)
    assert Observer.calls == 1  # Gone with its object


def test_live_views_follow_their_source():
    items = {'a': 1}
    mapping = LiveMapping(lambda: items)
    suffixes = LiveTuple(lambda: tuple(items))
    combined = suffixes + ('z',)
    items['b'] = 2
    assert list(mapping) == ['a', 'b'] and mapping['b'] == 2
    assert tuple(combined) == ('a', 'b', 'z') and 'b' in suffixes and suffixes == ('a', 'b')


def test_builtin_decoders_register_through_the_registry():
    assert DECODERS.owner_of('UDS') == BUILTIN and PROTOCOL_DECODERS['Raw'] is None
    assert list(PROTOCOL_DECODERS)[0] == 'Raw'


# --- Discovery and loading of an installed package ---


def test_an_installed_plugin_is_found_disabled_then_loads_when_enabled(site, make_manager):
    install_template(site)
    manager = make_manager(_entry_points())
    (record,) = manager.discover()
    manager.load_enabled()
    assert record.name == 'example' and record.state == plugins.DISABLED and record.reason == 'not enabled'
    assert record.origin.distribution == 'canexplorer-example' and record.origin.installer == 'uv'
    assert record.description == 'Test'  # From the distribution metadata, without importing it
    assert 'Example heartbeat' not in PROTOCOL_DECODERS

    manager.set_enabled('example', True)
    assert record.state == plugins.LOADED, record.reason
    kinds = sorted(contribution.kind for contribution in record.contributions)
    assert kinds == ['action', 'decoder', 'listener', 'mcp_tool', 'trace_action', 'translations', 'view']
    assert 'Example heartbeat' in PROTOCOL_DECODERS
    decoder = create_protocol_decoder('Example heartbeat')
    assert (
        decoder.describe(can.Message(arbitration_id=0x7F0, data=[1, 2], is_extended_id=False)) == 'Heartbeat node 1 #2'
    )
    assert manager.mcp_tools() == []  # Not exposed yet
    manager.set_expose_mcp('example', True)
    assert [tool.name for tool in manager.mcp_tools()] == ['plugin_example_heartbeat_count']
    assert plugins.VIEWS.names() == ['example:heartbeats'] and plugins.ACTIONS.names() == ['example:reset']
    assert plugins.PluginConfig(manager.config.path).enabled == {'example'}  # Remembered

    manager.set_enabled('example', False)
    assert record.state == plugins.DISABLED and 'stays in memory' in record.reason
    assert 'Example heartbeat' not in PROTOCOL_DECODERS and not plugins.VIEWS.names() and not plugins.LISTENERS.names()
    assert manager.mcp_tools() == []


def test_the_template_passes_the_conformance_kit(site):
    install_template(site)
    from canexplorer_example import ExamplePlugin

    report = check_plugin(ExamplePlugin())
    assert report.ok, report.text()
    assert {check.name for check in report.checks} >= {'decoder Example heartbeat', 'MCP tool heartbeat_count'}


def test_signed_plugins_only(site, make_manager):
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    install_template(site, signer_key=key)
    config = plugins.PluginConfig()
    config.require_signature = True
    config.enabled = {'example'}
    manager = make_manager(_entry_points(), config=config, signers=lambda: {'Us': pem.decode()})
    (record,) = manager.discover()
    manager.load_enabled()
    assert record.origin.signature == 'signed' and record.state == plugins.LOADED

    other = make_manager(_entry_points(), config=config, signers=lambda: {})
    (refused,) = other.discover()
    other.load_enabled()
    assert refused.state == plugins.REFUSED and 'signed plugins only: signature untrusted' in refused.reason


def test_unsigned_plugins_are_refused_when_signatures_are_required(site, make_manager):
    install_template(site)
    config = plugins.PluginConfig()
    config.require_signature = True
    manager = make_manager(_entry_points(), config=config, only=['example'])
    manager.discover()
    manager.load_enabled()
    assert manager.records['example'].state == plugins.REFUSED and 'unsigned' in manager.records['example'].reason


@pytest.mark.parametrize(
    ('api', 'state', 'text'),
    [('2.0', plugins.REFUSED, 'needs plugin API 2.0'), ('1.9', plugins.LOADED, 'built for API 1.9')],
)
def test_api_version_rule(site, make_manager, api, state, text):
    install_template(site, api_version=api)
    manager = make_manager(_entry_points(), only=['example'])
    manager.discover()
    manager.load_enabled()
    record = manager.records['example']
    assert record.state == state and text in record.reason + ' '.join(record.notes)


def test_no_plugins_and_plugins_only(make_manager):
    entry_points = [FakeEntryPoint('a', SamplePlugin()), FakeEntryPoint('b', SamplePlugin())]
    manager = make_manager(entry_points, none=True)
    manager.config.enabled = {'a', 'b'}
    manager.discover()
    manager.load_enabled()
    assert {record.reason for record in manager.records.values()} == {'started with --no-plugins'}
    only = make_manager(entry_points, only=['b'])
    only.discover()
    only.load_enabled()
    assert only.records['a'].reason == 'not in --plugins-only' and only.records['b'].state == plugins.LOADED
    assert plugins.parse_only(' a, b ,') == ['a', 'b'] and plugins.parse_only(None) is None


# --- Failures are contained ---


def test_import_error_and_register_error_mark_the_plugin_broken(make_manager):
    def register(ctx):
        ctx.add_decoder(SimpleDecoder)
        raise RuntimeError('boom')

    entry_points = [
        FakeEntryPoint('imports', ImportError('no module x')),
        FakeEntryPoint('registers', SamplePlugin(register)),
    ]
    manager = make_manager(entry_points, only=['imports', 'registers'])
    manager.discover()
    manager.load_enabled()
    assert manager.records['imports'].state == plugins.BROKEN and 'no module x' in manager.records['imports'].reason
    record = manager.records['registers']
    assert record.state == plugins.BROKEN and 'register() failed: RuntimeError: boom' in record.reason
    assert 'Test protocol' not in PROTOCOL_DECODERS and not record.contributions  # Partial work withdrawn


def test_missing_metadata_is_refused(make_manager):
    class Nameless:
        version = '1'
        api_version = '1.0'

        def register(self, ctx):
            pass

    Nameless.name = ''
    manager = make_manager([FakeEntryPoint('x', Nameless())], only=['x'])
    manager.discover()
    manager.load_enabled()
    assert manager.records['x'].state == plugins.REFUSED and 'no name' in manager.records['x'].reason


def test_a_raising_decoder_is_disabled_and_recorded_once(make_manager):
    class Raising(SimpleDecoder):
        name = 'Raising'

        def describe(self, msg):
            raise ValueError('bad frame')

    _manager, record = _manager_with(make_manager, lambda ctx: ctx.add_decoder(Raising))
    decoder = create_protocol_decoder('Raising')
    msg = can.Message(arbitration_id=1, data=b'')
    assert decoder.describe(msg) is None and decoder.describe(msg) is None and decoder.failed
    assert len(record.errors) == 1 and 'bad frame' in record.errors[0]
    assert create_protocol_decoder('Raising').describe(msg) is None  # A new session's instance fails again…
    assert len(record.errors) == 1  # …but the error text is recorded once


def test_name_clashes_refuse_only_that_contribution(make_manager):
    def register(ctx):
        class Uds(SimpleDecoder):
            name = 'UDS'

        ctx.add_decoder(Uds)
        ctx.add_decoder(SimpleDecoder)
        ctx.add_log_format('.asc', 'Mine')
        ctx.add_database_format('.dbc', 'Mine', lambda path: None)

    _manager, record = _manager_with(make_manager, register)
    assert record.state == plugins.LOADED
    assert [c.name for c in record.contributions] == ['Test protocol']
    assert len(record.notes) == 3 and all('already provided by a built-in' in note for note in record.notes)
    assert DECODERS.owner_of('UDS') == BUILTIN


# --- Extension kinds ---


def test_listeners_follow_sessions_and_contain_errors(make_manager):
    received, calls = [], []

    class FakeSession:
        def __init__(self):
            self.listeners = {}

        def add_message_listener(self, callback, ids=None, error_frames=False):
            self.listeners[callback] = (ids, error_frames)

        def remove_message_listener(self, callback):
            del self.listeners[callback]

    def broken(msg):
        calls.append(msg)
        raise KeyError('x')

    def register(ctx):
        ctx.add_listener(received.append, ids=[0x100])
        ctx.add_listener(broken)

    session = FakeSession()
    manager, record = _manager_with(make_manager, register)
    manager.attach_session(session)
    assert sorted(ids is None for ids, _ in session.listeners.values()) == [False, True]
    assert [c.detail for c in record.contributions] == ['1 identifiers', 'receives every frame']
    assert record.as_dict()['unfiltered_listeners'] == 1
    for callback in list(session.listeners):
        callback(can.Message(arbitration_id=0x100))
        callback(can.Message(arbitration_id=0x100))
    assert len(received) == 2 and len(calls) == 1 and "listener 'broken' raised KeyError" in record.errors[0]
    manager.set_enabled('tester', False)
    assert session.listeners == {}


def test_new_bus_sessions_get_the_plugin_listeners(make_manager):
    from can_explorer.core.bus.sources import BusConfig, LiveSource

    manager, _record = _manager_with(make_manager, lambda ctx: ctx.add_listener(lambda msg: None, ids=[1]))
    bus_session.SESSION_HOOKS.append(manager.attach_session)
    try:
        session = bus_session.BusSession(LiveSource(BusConfig('virtual', 'plugin-hook')))
        assert len(session._listeners) == 1 and session._listeners[0].id_set == {1}
    finally:
        bus_session.SESSION_HOOKS.remove(manager.attach_session)


def test_log_format_names_and_python_can_classes(make_manager, tmp_path):
    class Reader(can.io.generic.MessageReader):
        def __init__(self, file, **kwargs):
            self.file = file

        def __iter__(self):
            yield can.Message(arbitration_id=0x55, data=b'\x01')

        def stop(self):
            pass

    manager, record = _manager_with(make_manager, lambda ctx: ctx.add_log_format('XYZ', 'XYZ trace', reader=Reader))
    assert log_formats.FORMAT_NAMES['.xyz'] == 'XYZ trace' and '.xyz' in log_formats.LOG_FILE_SUFFIXES
    assert 'XYZ trace (*.xyz)' in log_formats.file_filters() and log_formats.is_log_file('run.xyz')
    path = tmp_path / 'run.xyz'
    path.write_text('')
    assert [msg.arbitration_id for msg in can.LogReader(str(path))] == [0x55]
    manager.set_enabled('tester', False)
    assert '.xyz' not in log_formats.FORMAT_NAMES and '.xyz' not in can.io.player.MESSAGE_READERS


def test_database_formats(make_manager, tmp_path):
    def load(path):
        return cantools.database.load_file(str(EXAMPLE_DBC))

    def register(ctx):
        ctx.add_database_format('.ro', 'Read only', load)
        ctx.add_database_format('.rw', 'Read write', load, dump=lambda db, path: path.write_text(db.as_dbc_string()))

    manager, record = _manager_with(make_manager, register)
    source = tmp_path / 'vehicle.ro'
    source.write_text('anything')
    database, warnings = database_io.load_database(source)
    assert database.messages and warnings == []
    assert '.ro' in database_io.READ_SUFFIXES and '.ro' not in database_io.WRITE_SUFFIXES
    assert not database_io.can_write_back(source) and database_io.output_suffix('.ro') == '.dbc'
    report = database_io.convert_database(source, tmp_path / 'out.rw')
    assert report.messages == len(database.messages) and (tmp_path / 'out.rw').read_text().startswith('VERSION')
    assert database_io.plugin_format_names() == {'.ro': 'Read only', '.rw': 'Read write'}
    manager.set_enabled('tester', False)
    with pytest.raises(database_io.DatabaseFormatError):
        database_io.load_database(source)


def test_a_failing_database_loader_is_a_format_error(make_manager, tmp_path):
    def load(path):
        raise OSError('corrupt')

    _manager_with(make_manager, lambda ctx: ctx.add_database_format('.bad', 'Bad', load))
    (tmp_path / 'x.bad').write_text('')
    with pytest.raises(database_io.DatabaseFormatError, match='Bad loader failed on x.bad: corrupt'):
        database_io.load_database(tmp_path / 'x.bad')


def test_settings_and_data_dir(make_manager, tmp_path):
    seen = {}

    def register(ctx):
        ctx.settings['threshold'] = 3
        seen['dir'] = ctx.data_dir
        with pytest.raises(TypeError):
            ctx.settings['bad'] = object()

    manager, _record = _manager_with(make_manager, register)
    assert plugins.PluginConfig(manager.config.path).settings == {'tester': {'threshold': 3}}
    assert seen['dir'] == tmp_path / 'data' / 'tester' and seen['dir'].is_dir()


def test_security_addon_carried_by_a_plugin(make_manager):
    class Addon:
        name = 'carried'
        vendor = 'Us'
        version = '1'
        api_version = '1.0'

        def compute_key(self, level, seed):
            return bytes(seed)

    manager, record = _manager_with(make_manager, lambda ctx: ctx.add_security_addon(Addon()))
    plugins.set_manager(manager)
    (loaded,) = security_addon.plugin_addons()
    assert loaded.name == 'carried' and loaded.entry_point == 'plugin tester'
    assert security_addon.plugin_addons(require_signature=True) == []


def test_views_need_an_existing_file(make_manager, tmp_path):
    qml = tmp_path / 'View.qml'
    qml.write_text('import QtQuick 2.15\nItem {}\n')

    def register(ctx):
        ctx.add_view('main', 'Main', qml, icon='★')
        ctx.add_view('gone', 'Gone', tmp_path / 'missing.qml')

    _manager, record = _manager_with(make_manager, register)
    assert plugins.VIEWS['tester:main'].icon == '★' and 'does not exist' in record.notes[0]


def test_local_folder_plugin(make_manager, tmp_path):
    folder = tmp_path / 'config' / 'plugins' / 'mine'
    folder.mkdir(parents=True)
    (folder / 'helpers.py').write_text('NAME = "Local protocol"\n')
    (folder / 'plugin.py').write_text(
        'from can_explorer.plugins import Plugin\n'
        'from .helpers import NAME\n'
        'class Decoder:\n'
        '    name = NAME\n'
        '    def describe(self, msg):\n'
        '        return None\n'
        '    def reset(self):\n'
        '        pass\n'
        'class Mine(Plugin):\n'
        '    name = "mine"\n'
        '    version = "0.1"\n'
        '    def register(self, ctx):\n'
        '        ctx.add_decoder(Decoder)\n'
        'plugin = Mine()\n'
    )
    manager = make_manager([], only=['mine'])
    manager.discover()
    manager.load_enabled()
    record = manager.records['mine']
    assert record.state == plugins.LOADED, record.reason
    assert record.origin.installer == plugins.LOCAL_ORIGIN and 'Local protocol' in PROTOCOL_DECODERS
    assert record.as_dict()['installer'] == 'local folder'


# --- MCP ---


def test_decode_protocol_description_is_generated(make_manager):
    from can_explorer.mcp.server import decode_protocol_description

    _manager_with(make_manager, lambda ctx: ctx.add_decoder(SimpleDecoder))
    text = decode_protocol_description()
    for name in DECODERS.names():
        if name != 'Raw':
            assert name in text
    assert '"NMEA 2000"' in text and ', J1939-22,' in text and '"Test protocol"' in text


async def test_plugin_tools_are_added_to_the_mcp_server_when_exposed(make_manager):
    from mcp.server import MCPServer

    from can_explorer.mcp.server import add_plugin_tools

    def count(limit: int = 3) -> dict:
        return {'count': limit}

    manager, _record = _manager_with(
        make_manager, lambda ctx: ctx.add_mcp_tool('count', count, description='Count things.')
    )
    plugins.set_manager(manager)
    assert add_plugin_tools(MCPServer('t')) == []
    manager.set_expose_mcp('tester', True)
    server = MCPServer('t')
    assert add_plugin_tools(server) == ['plugin_tester_count']


# --- Start-up, report, wheels, scaffold ---


def test_start_installs_the_session_hook_and_replaces_the_previous_manager(tmp_path):
    previous = plugins._manager
    try:
        first = plugins.start(base=tmp_path)
        second = plugins.start(base=tmp_path, none=True)
        assert plugins.manager() is second
        assert second.attach_session in bus_session.SESSION_HOOKS
        assert first.attach_session not in bus_session.SESSION_HOOKS
        assert plugins.manager().report_lines() == ['Plugins: none installed']
    finally:
        bus_session.SESSION_HOOKS.remove(plugins.manager().attach_session)
        plugins.manager().close()
        plugins.set_manager(previous)


def test_report_lines(make_manager):
    manager, _record = _manager_with(make_manager, None)
    assert manager.report_lines() == ['Plugins:', '  tester 1.2.3 [unknown origin]: loaded']


def test_system_report_lists_plugins(tmp_path):
    from can_explorer.sys.system_report import system_report

    text = system_report(['CANExplorer'], [], crash_dir=tmp_path, plugin_lines=['Plugins:', '  a 1 [x]: loaded'])
    assert '  a 1 [x]: loaded' in text


def _wheel(path: Path, tag: str = 'py3-none-any', entry_points: str = '[can_explorer.plugins]\nw = w:plugin\n'):
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('w/__init__.py', 'plugin = None\n')
        archive.writestr('w-1.0.dist-info/METADATA', 'Metadata-Version: 2.1\nName: w\nVersion: 1.0\n')
        archive.writestr('w-1.0.dist-info/WHEEL', f'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: {tag}\n')
        archive.writestr('w-1.0.dist-info/entry_points.txt', entry_points)
        archive.writestr('w-1.0.dist-info/RECORD', '')
    return path


def test_install_wheel(tmp_path):
    target = tmp_path / 'site'
    assert plugins.install_wheel(_wheel(tmp_path / 'w-1.0-py3-none-any.whl'), target) == 'w'
    assert (target / 'w' / '__init__.py').exists() and (target / 'w-1.0.dist-info' / 'INSTALLER').exists()
    with pytest.raises(plugins.PluginError, match='compiled code'):
        plugins.install_wheel(
            _wheel(tmp_path / 'c-1.0-cp312-cp312-linux_x86_64.whl', 'cp312-cp312-linux_x86_64'), target
        )
    with pytest.raises(plugins.PluginError, match='no can_explorer.plugins entry point'):
        plugins.install_wheel(_wheel(tmp_path / 'n-1.0-py3-none-any.whl', entry_points='[x]\n'), target)
    with pytest.raises(plugins.PluginError, match='not a wheel'):
        plugins.install_wheel(tmp_path / 'thing.zip', target)


def test_add_site_packages(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'path', list(sys.path))
    assert plugins.add_site_packages(tmp_path / 'missing') is None
    assert plugins.add_site_packages(tmp_path) == tmp_path and str(tmp_path) in sys.path


def test_config_dir(tmp_path):
    assert plugins.config_dir({'CANEXPLORER_CONFIG_DIR': str(tmp_path)}) == tmp_path
    assert plugins.config_dir({}, 'linux', Path('/home/u')) == Path('/home/u/.config/CANExplorer')
    assert plugins.config_dir({'APPDATA': 'C:/R'}, 'win32', Path('/h')) == Path('C:/R/CANExplorer')


def test_unreadable_config_means_defaults(tmp_path):
    path = tmp_path / 'plugins.json'
    path.write_text('{not json')
    assert plugins.PluginConfig(path).enabled == set()


def test_take_plugin_options():
    from can_explorer.__main__ import take_plugin_options

    argv = ['canexplorer', '--no-plugins', '--log_level', 'DEBUG', '--plugins-only=a,b']
    assert take_plugin_options(argv) == {'none': True, 'only': ['a', 'b']}
    assert argv == ['canexplorer', '--log_level', 'DEBUG']
    argv = ['canexplorer', '--plugins-only', 'c']
    assert take_plugin_options(argv) == {'none': False, 'only': ['c']} and argv == ['canexplorer']


def test_the_template_in_examples_is_the_scaffold_output():
    files = plugin_scaffold.render('example')
    on_disk = {
        path.relative_to(TEMPLATE).as_posix(): path.read_text(encoding='utf-8')
        for path in TEMPLATE.rglob('*')
        if path.is_file() and '__pycache__' not in path.parts and '.pytest_cache' not in path.parts
    }
    assert on_disk == files, 'Regenerate examples/plugin-template: python -m can_explorer.plugins new example'


def test_scaffold_new_project(tmp_path):
    from can_explorer.plugins import main

    assert main(['new', 'acme-bus', '--directory', str(tmp_path)]) == 0
    project = tmp_path / 'canexplorer-acme-bus'
    init = (project / 'src' / 'canexplorer_acme_bus' / '__init__.py').read_text()
    assert 'class AcmeBusPlugin(Plugin)' in init and "name = 'acme-bus'" in init
    assert 'acme-bus = "canexplorer_acme_bus:plugin"' in (project / 'pyproject.toml').read_text()
    assert 'plugin_acme_bus_heartbeat_count' in (project / 'README.md').read_text()
    with pytest.raises(plugin_scaffold.ScaffoldError, match='not empty'):
        plugin_scaffold.create('acme-bus', tmp_path)
    with pytest.raises(plugin_scaffold.ScaffoldError, match='not a plugin name'):
        plugin_scaffold.names('9 lives')


# --- The conformance kit catches problems ---


def test_conformance_kit_reports_problems():
    class Fragile(SimpleDecoder):
        name = 'Fragile'

        def describe(self, msg):
            return msg.data[3]  # IndexError on short frames, and not a str

    def untyped(x):
        return x

    def register(ctx):
        ctx.add_decoder(Fragile)
        ctx.add_mcp_tool('untyped', untyped, description='x')
        DECODERS.add('Sneaky', SimpleDecoder, 'tester')  # Behind the context's back

    try:
        report = check_plugin(SamplePlugin(register))
    finally:
        DECODERS.remove_owner('tester')
    failed = {check.name: check.detail for check in report.failed}
    assert not report.ok
    assert 'protocol decoder registry' in failed['register()']
    assert 'raised IndexError' in failed['decoder Fragile'] or 'not str' in failed['decoder Fragile']
    assert 'neither a type hint nor a default' in failed['MCP tool untyped']
    assert check_plugin(object()).failed[0].name == 'metadata'


# --- Trace actions and translations ---


def test_trace_actions_run_contain_errors_and_go_away(make_manager):
    seen = []

    def count(messages):
        seen.append(messages)
        return f'{len(messages)} frames'

    def fail(messages):
        raise ValueError('no')

    def register(ctx):
        ctx.add_trace_action('count', 'Count', count)
        ctx.add_trace_action('fail', 'Fail', fail)
        ctx.add_trace_action('silent', 'Silent', lambda messages: None)
        ctx.add_trace_action('bad', '', count)  # No title

    manager, record = _manager_with(make_manager, register)
    assert plugins.TRACE_ACTIONS.names(owner='tester') == ['tester:count', 'tester:fail', 'tester:silent']
    assert "trace action 'bad' needs a title" in record.notes[0]
    frames = (can.Message(arbitration_id=i) for i in range(3))  # Any iterable: it becomes a list
    assert plugins.run_trace_action('tester:count', frames, manager) == '3 frames'
    assert isinstance(seen[0], list) and len(seen[0]) == 3
    assert plugins.run_trace_action('tester:silent', [], manager) == ''
    assert plugins.run_trace_action('tester:fail', [], manager) == 'Fail: ValueError: no'
    assert plugins.run_trace_action('tester:fail', [], manager) == 'Fail: ValueError: no'
    assert record.errors == ['trace action Fail: ValueError: no']  # Recorded once
    assert [c.kind for c in record.contributions].count(plugins.TRACE_ACTION) == 3
    manager.set_enabled('tester', False)
    assert plugins.TRACE_ACTIONS.names(owner='tester') == []
    assert 'is gone' in plugins.run_trace_action('tester:count', [], manager)


def test_translations_follow_the_plugin(make_manager, tmp_path):
    folder = tmp_path / 'i18n'
    folder.mkdir()
    for name in ('acme_de.ts', 'acme_de.qm', 'acme_fr.ts', 'notes.txt', 'acme_de.ts.bak'):
        (folder / name).write_text('<TS/>')

    def register(ctx):
        ctx.add_translations(folder)
        ctx.add_translations(tmp_path / 'missing')

    manager, record = _manager_with(make_manager, register)
    assert record.contributions[-1].kind == plugins.TRANSLATIONS and record.contributions[-1].detail == 'de, fr'
    assert 'is not a folder' in record.notes[0]
    assert [path.name for path in plugins.translation_files('de')] == ['acme_de.ts', 'acme_de.qm']
    assert plugins.translation_files('en') == [] and plugins.translation_files('ja') == []
    manager.set_enabled('tester', False)
    assert plugins.translation_files('de') == []


def test_local_plugin_translations_are_relative_to_its_folder(make_manager, tmp_path):
    folder = tmp_path / 'config' / 'plugins' / 'local'
    (folder / 'i18n').mkdir(parents=True)
    (folder / 'i18n' / 'local_de.ts').write_text('<TS/>')
    (folder / 'plugin.py').write_text(
        'from can_explorer.plugins import Plugin\n\n'
        'class P(Plugin):\n'
        "    name = 'local'\n"
        "    version = '1'\n"
        '    def register(self, ctx):\n'
        "        ctx.add_translations('i18n')\n\n"
        'plugin = P()\n'
    )
    manager = make_manager([], only=['local'])
    manager.discover()
    manager.load_enabled()
    assert manager.records['local'].state == plugins.LOADED, manager.records['local'].reason
    assert [path.name for path in plugins.translation_files('de')] == ['local_de.ts']


def test_conformance_kit_checks_trace_actions_and_translations(tmp_path):
    good = tmp_path / 'good'
    good.mkdir()
    (good / 'acme_de.ts').write_text('<TS version="2.1" language="de"></TS>')
    badly_named = tmp_path / 'named'
    badly_named.mkdir()
    (badly_named / 'german.ts').write_text('<TS/>')
    broken = tmp_path / 'broken'
    broken.mkdir()
    (broken / 'acme_fr.ts').write_text('<TS>')
    empty = tmp_path / 'empty'
    empty.mkdir()

    def register(ctx):
        ctx.add_trace_action('ok', 'OK', lambda messages: 'fine')
        ctx.add_trace_action('no_argument', 'No argument', lambda: 'x')
        for folder in (good, badly_named, broken, empty):
            ctx.add_translations(folder)

    report = check_plugin(SamplePlugin(register))
    checks = {check.name: (check.outcome, check.detail) for check in report.checks}
    assert checks['trace action ok'][0] == 'passed'
    assert 'cannot be called with one list' in checks['trace action no_argument'][1]
    assert checks['translations good'][0] == 'passed'
    assert '<anything>_<language>' in checks['translations named'][1]
    assert checks['translations broken'][0] == 'failed'
    assert checks['translations empty'][0] == 'skipped'
