import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from can_explorer import build_info as build_info_module
from can_explorer.build_info import BuildInfo, build_info, source_commit

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def fresh_build_info():
    build_info.cache_clear()
    yield
    build_info.cache_clear()


def test_describe_a_bundle_and_a_source_tree():
    bundle = BuildInfo('1.7.1', '0c63aeb', '2026-11-13 10:02 UTC', 'PyInstaller')
    assert bundle.describe() == '1.7.1 (commit 0c63aeb, built 2026-11-13 10:02 UTC with PyInstaller)'
    assert BuildInfo('1.7.1', '0c63aeb-dirty').describe() == '1.7.1 (commit 0c63aeb-dirty, from source)'
    assert BuildInfo('1.7.1').describe() == '1.7.1 (from source)'
    assert BuildInfo('1.7.1', backend='Nuitka').details() == 'built with Nuitka'


def test_a_bundle_reads_its_build_module(monkeypatch):
    module = types.ModuleType('can_explorer._build_version')
    module.VERSION, module.COMMIT, module.BUILD_DATE, module.BACKEND = (
        '1.7.1',
        'abc1234',
        '2026-11-13 10:02 UTC',
        'Nuitka',
    )
    monkeypatch.setitem(sys.modules, 'can_explorer._build_version', module)
    info = build_info()
    assert (info.commit, info.date, info.backend) == ('abc1234', '2026-11-13 10:02 UTC', 'Nuitka')


def test_a_source_tree_reads_git(monkeypatch):
    monkeypatch.setitem(sys.modules, 'can_explorer._build_version', None)  # Import fails: no build module
    monkeypatch.setattr(build_info_module, 'source_commit', lambda: 'abc1234')
    assert build_info() == BuildInfo(build_info().version, 'abc1234')


def _git(outputs):
    calls = []

    def run(arguments, **kwargs):
        calls.append(arguments[1])
        output = outputs.get(arguments[1])
        if isinstance(output, Exception):
            raise output
        return subprocess.CompletedProcess(arguments, 0, stdout=output, stderr='')

    return run, calls


def test_source_commit(tmp_path):
    (tmp_path / '.git').mkdir()
    run, _ = _git({'rev-parse': 'abc1234\n', 'status': ''})
    assert source_commit(tmp_path, run) == 'abc1234'
    run, _ = _git({'rev-parse': 'abc1234\n', 'status': ' M can_explorer/x.py\n'})
    assert source_commit(tmp_path, run) == 'abc1234-dirty'
    run, _ = _git({'rev-parse': FileNotFoundError('git')})  # git not installed
    assert source_commit(tmp_path, run) == ''
    run, _ = _git({'rev-parse': subprocess.TimeoutExpired('git', 2)})
    assert source_commit(tmp_path, run) == ''


def test_source_commit_without_a_git_tree(tmp_path):
    run, calls = _git({})
    assert source_commit(tmp_path, run) == '' and calls == []


def _load_build_script():
    spec = importlib.util.spec_from_file_location('packaging_build', ROOT / 'packaging' / 'build.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_build_script_writes_what_build_info_reads(monkeypatch, tmp_path):
    build = _load_build_script()
    monkeypatch.setattr(build, '_commit', lambda: 'abc1234')
    monkeypatch.setenv('SOURCE_DATE_EPOCH', '1794571200')  # Reproducible builds pin the date
    monkeypatch.setattr(build, 'VERSION_MODULE', tmp_path / '_build_version.py')
    with build.build_module('PyInstaller'):
        namespace = {}
        exec((tmp_path / '_build_version.py').read_text(), namespace)
    assert not (tmp_path / '_build_version.py').exists()  # Removed after the build
    assert namespace['COMMIT'] == 'abc1234' and namespace['BACKEND'] == 'PyInstaller'
    assert namespace['BUILD_DATE'] == '2026-11-13 12:00 UTC'
    assert namespace['VERSION'] == build_info().version


def test_the_build_script_finds_the_commit_from_the_ci_environment(monkeypatch):
    build = _load_build_script()

    def no_git(*args, **kwargs):
        raise FileNotFoundError('git')

    monkeypatch.setattr(build.subprocess, 'run', no_git)
    monkeypatch.setenv('GITHUB_SHA', '0c63aeb5e1d2f3a4b5c6d7e8f9a0b1c2d3e4f5a6')
    assert build._commit() == '0c63aeb'


def _registered_interface_modules():
    """The modules of the `can.interface` entry points in pyproject.toml."""
    tomllib = pytest.importorskip('tomllib')  # Python 3.11+
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']
    return {target.split(':')[0] for target in project['entry-points']['can.interface'].values()}


def test_the_build_bundles_every_registered_interface():
    # Issue #30: interfaces added to pyproject.toml but not to a list in the build script were left out of the
    # installers, as python-can imports them by name only
    assert set(_load_build_script().interface_modules()) == _registered_interface_modules()


def test_pyinstaller_gets_the_interfaces_and_libusb(monkeypatch, tmp_path):
    pyinstaller = pytest.importorskip('PyInstaller.__main__')
    build = _load_build_script()
    calls = []
    monkeypatch.setattr(pyinstaller, 'run', calls.append)
    monkeypatch.setattr(build, 'DIST', tmp_path)
    (tmp_path / (f'{build.NAME}.app' if sys.platform == 'darwin' else build.NAME)).mkdir()
    monkeypatch.setattr(build, '_installed', lambda package: True)
    signed = []  # On macOS the bundle's Info.plist is patched and signed again: PyInstaller is mocked, there is none
    monkeypatch.setattr(build, 'add_macos_usage', signed.append)
    build.build_pyinstaller()
    assert bool(signed) == (sys.platform == 'darwin')
    arguments = calls[0]
    hidden = {arguments[i + 1] for i, argument in enumerate(arguments) if argument == '--hidden-import'}
    assert _registered_interface_modules() <= hidden
    assert 'libusb_package' in hidden and 'can.interfaces.etas' in hidden
    assert arguments[arguments.index('--collect-binaries') + 1] == 'libusb_package'
    collected = {arguments[i + 1] for i, argument in enumerate(arguments) if argument == '--collect-submodules'}
    assert set(build.BLE_PACKAGES) <= collected  # bleak's backend of this platform, imported inside a function


def test_every_platform_bundles_its_bluetooth_le_backend():
    import bleak.backends

    build = _load_build_script()
    for backend in ('winrt', 'corebluetooth', 'bluezdbus'):
        assert (Path(bleak.backends.__file__).parent / backend).is_dir()  # The package names are bleak's
    assert build.BLE_PACKAGES[0].startswith('bleak.backends.')


def test_macos_bundles_get_usage_descriptions_and_are_signed_again(monkeypatch, tmp_path):
    import plistlib

    build = _load_build_script()
    contents = tmp_path / 'CANExplorer.app' / 'Contents'
    contents.mkdir(parents=True)
    with (contents / 'Info.plist').open('wb') as file:
        plistlib.dump({'CFBundleName': 'CANExplorer'}, file)
    commands = []
    monkeypatch.setattr(build.subprocess, 'run', lambda command, check: commands.append(command))
    build.add_macos_usage(tmp_path / 'CANExplorer.app')
    with (contents / 'Info.plist').open('rb') as file:
        info = plistlib.load(file)
    assert info['CFBundleName'] == 'CANExplorer'
    assert 'Bluetooth' in info['NSBluetoothAlwaysUsageDescription'] and info['NSCameraUsageDescription']
    assert commands == [['codesign', '--force', '--deep', '--sign', '-', str(tmp_path / 'CANExplorer.app')]]


def test_pyinstaller_bundles_the_maccan_driver_next_to_the_backend(monkeypatch, tmp_path):
    pyinstaller = pytest.importorskip('PyInstaller.__main__')
    build = _load_build_script()
    calls = []
    monkeypatch.setattr(pyinstaller, 'run', calls.append)
    monkeypatch.setattr(build, 'DIST', tmp_path)
    monkeypatch.setattr(build, 'add_macos_usage', lambda bundle: None)
    (tmp_path / (f'{build.NAME}.app' if sys.platform == 'darwin' else build.NAME)).mkdir()
    library = tmp_path / 'maccan' / 'libUVCANKVL.dylib'
    build.build_pyinstaller(library)
    arguments = calls[0]
    folder = 'can_explorer/core/interfaces/maccan'
    assert arguments[arguments.index('--add-binary') + 1] == f'{library}{os.pathsep}{folder}'
    assert f'{library.parent / "LICENSE.BSD-2-Clause"}{os.pathsep}{folder}' in arguments
    # The folder is where the backend looks for it
    from can_explorer.core.interfaces import kvaser_mac

    assert kvaser_mac.BUNDLED_LIBRARY.relative_to(ROOT).parent.as_posix() == folder


def test_the_bundle_check_finds_the_maccan_driver(tmp_path):
    build = _load_build_script()
    bundle = tmp_path / 'CANExplorer.app'
    library = tmp_path / 'libUVCANKVL.dylib'
    with pytest.raises(SystemExit, match='missing'):
        build.check_maccan_bundled(bundle, library)
    bundled = bundle / 'Contents' / 'Frameworks' / 'can_explorer' / 'core' / 'interfaces' / 'maccan' / library.name
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b'')
    assert build.check_maccan_bundled(bundle, library) == bundled


def test_the_maccan_driver_is_built_from_the_pinned_commit_with_the_patch(monkeypatch, tmp_path):
    maccan = _load_build_script().load_maccan()
    commands = []

    def run(arguments, cwd):
        commands.append([str(argument) for argument in arguments])
        if arguments[:2] == ['make', '-C']:  # What the library Makefile leaves behind
            built = cwd / 'Libraries' / 'CANAPI' / f'libUVCANKVL.{maccan.VERSION}.dylib'
            built.parent.mkdir(parents=True)
            built.write_bytes(b'dylib')
            (cwd / maccan.LICENSE).write_text('BSD')

    monkeypatch.setattr(maccan.sys, 'platform', 'darwin')
    monkeypatch.setattr(maccan.shutil, 'which', lambda tool: f'/usr/bin/{tool}')
    monkeypatch.setattr(maccan, '_run', run)
    library = maccan.build_maccan(tmp_path)
    assert library == tmp_path / 'libUVCANKVL.dylib' and library.read_bytes() == b'dylib'
    assert (tmp_path / maccan.LICENSE).read_text() == 'BSD'
    assert ['git', 'fetch', '--quiet', '--depth', '1', maccan.REPOSITORY, maccan.COMMIT] in commands
    assert ['git', 'apply', str(maccan.PATCH)] in commands
    assert commands[-1] == ['make', '-C', 'Libraries/CANAPI', 'BINARY=UNIVERSAL']
    commands.clear()
    assert maccan.build_maccan(tmp_path) == library and commands == []  # Same commit and patch: reused


def test_the_maccan_patch_is_in_the_repository():
    maccan = _load_build_script().load_maccan()
    assert maccan.PATCH.is_file() and 'USB_LEAF_V3_PRODUCT_ID' in maccan.PATCH.read_text()
