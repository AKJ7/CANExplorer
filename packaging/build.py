"""Build a standalone CANExplorer bundle for the current platform.

Usage: uv run python packaging/build.py [--backend pyinstaller|nuitka] [--onefile] [--archive] [--j2534-bridge PYTHON]

Backends:
- pyinstaller (default): bundles the Python bytecode with an interpreter. Fast to build.
- nuitka: compiles the Python code to C and then to native code. Slower to build (several minutes,
  needs a C compiler: gcc/clang on Linux, Xcode command line tools on macOS, MSVC or MinGW on Windows,
  which Nuitka offers to download), but starts faster and does not ship the Python sources.

The bundle is written to dist/CANExplorer (dist/CANExplorer.app on macOS). With --onefile (Nuitka only)
it is a single executable instead. With --archive it is also zipped to
dist/CANExplorer-<version>-<platform>-<arch>[-<backend>].zip.

With --j2534-bridge (Windows), the 32-bit J2534 bridge (can_explorer/core/interfaces/j2534_bridge.py) is built with the given
32-bit Python, which needs PyInstaller, and added to the bundle as j2534-bridge32/j2534-bridge32.exe. It runs the
32-bit J2534 drivers that the 64-bit application cannot load.

On macOS the MacCAN Kvaser driver (libUVCANKVL.dylib, for the kvaser_mac interface) is built with the Leaf v3 patch by
packaging/maccan.py and added to the bundle; this needs git and Xcode command line tools. --no-kvaser-mac leaves it out.
"""

import argparse
import contextlib
import datetime
import importlib.util
import os
import platform
import re
import shutil
import subprocess
import sys
from importlib.metadata import distribution, version
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / 'dist'
BUILD = ROOT / 'build'
NAME = 'CANExplorer'
LAUNCHER = ROOT / 'packaging' / 'launcher.py'
ICONS = ROOT / 'packaging' / 'icons'  # Generated from docs/assets/logo.png by tools/make_icons.py
QML_DIR = ROOT / 'can_explorer' / 'gui' / 'qt'
RESOURCES_DIR = ROOT / 'can_explorer' / 'resources'  # Desktop entry icons
DOCS_DIR = ROOT / 'docs'  # Bundled for the in-app help (can_explorer.core.app.help)
DOCS_TARGET = 'can_explorer/resources/help/docs'
DISTRIBUTION = 'canexplorer-full'
VERSION_MODULE = ROOT / 'can_explorer' / '_build_version.py'
# Packages whose data files are read at runtime: the LDF grammar and the lark grammars it imports
DATA_PACKAGES = ('ldfparser', 'lark')
# python-can imports its interface backends by name at runtime, and pyserial its URL handlers (socket:// etc.), so
# they are not found by import analysis. uvicorn/h11 (the in-app MCP Agent server's HTTP transport) load their
# protocol and loop implementations by name too, so they are force-included for the frozen build.
DYNAMIC_PACKAGES = ('can.interfaces', 'serial.urlhandler', 'uvicorn', 'h11')
# python-can backends that load their vendor driver when imported, so --collect-submodules skips them on a build machine
# without that driver; named explicitly, they are bundled and load the driver on the user's machine
DRIVER_MODULES = (
    'can.interfaces.etas',
    'can.interfaces.etas.boa',
    'can.interfaces.ixxat',
    'can.interfaces.usb2can',
)
# The libusb library of the pyusb-based interfaces (gs_usb, CANalyst-II, panda), from the `usb` extra: the package is
# loaded by name in can_explorer/core/interfaces/usb_backend.py, and its shared library is a data file
USB_PACKAGES = ('libusb_package',)
# bleak (Bluetooth LE OBD dongles) imports the backend of the platform it runs on inside a function: name it, and the
# D-Bus library of the BlueZ backend, so the bundle has it
BLE_PACKAGES = {
    'win32': ('bleak.backends.winrt',),
    'darwin': ('bleak.backends.corebluetooth',),
    'linux': ('bleak.backends.bluezdbus', 'dbus_fast'),
}.get(sys.platform, ())
# macOS refuses (and ends the application on) access to the camera or Bluetooth without a usage description in the
# bundle's Info.plist: recording a video with a CAN log, and Bluetooth LE OBD dongles
MACOS_USAGE = {
    'NSCameraUsageDescription': 'Record a video in step with a CAN recording',
    'NSBluetoothAlwaysUsageDescription': 'Connect to Bluetooth LE OBD dongles',
}
# The J2534 bridge, a 32-bit program for 32-bit J2534 drivers (standard library only)
J2534_BRIDGE = ROOT / 'can_explorer' / 'core' / 'interfaces' / 'j2534_bridge.py'
J2534_BRIDGE_NAME = 'j2534-bridge32'


def interface_modules() -> tuple:
    """CANExplorer's own python-can interfaces: the modules of its `can.interface` entry points (pyproject.toml).

    python-can imports them by name only, so import analysis does not find them. Read from the installed package
    metadata (uv sync installs the project), so a new interface is bundled without being listed here.
    """
    entry_points = distribution(DISTRIBUTION).entry_points
    modules = sorted({entry.value.split(':')[0] for entry in entry_points if entry.group == 'can.interface'})
    if not modules:
        raise SystemExit(f'No python-can interfaces in the metadata of {DISTRIBUTION}: run uv sync first')
    return tuple(modules)


def _installed(package: str) -> bool:
    return importlib.util.find_spec(package) is not None


def _clean(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def add_macos_usage(bundle: Path) -> None:
    """Write the usage descriptions into a macOS bundle's Info.plist and sign it again (ad hoc, as PyInstaller does):
    changing the plist invalidates the signature, and Apple silicon runs no unsigned code."""
    import plistlib

    path = bundle / 'Contents' / 'Info.plist'
    with path.open('rb') as file:
        info = plistlib.load(file)
    info.update(MACOS_USAGE)
    with path.open('wb') as file:
        plistlib.dump(info, file)
    subprocess.run(['codesign', '--force', '--deep', '--sign', '-', str(bundle)], check=True)


def load_maccan():
    """packaging/maccan.py, which builds the patched MacCAN Kvaser driver (loaded by path: packaging is no package)."""
    spec = importlib.util.spec_from_file_location('packaging_maccan', ROOT / 'packaging' / 'maccan.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_maccan_bundled(bundle: Path, library: Path) -> Path:
    """The MacCAN library must be in the bundle: the kvaser_mac backend looks for it there (BUNDLED_LIBRARY)."""
    found = next((path for path in bundle.rglob(library.name) if path.parent.name == 'maccan'), None)
    if found is None:
        raise SystemExit(f'{library.name} is missing from {bundle}')
    return found


def build_pyinstaller(maccan: Optional[Path] = None) -> Path:
    """Build with PyInstaller; `maccan`: the MacCAN Kvaser library to bundle (macOS), with its license beside it."""
    import PyInstaller.__main__

    arguments = [
        str(LAUNCHER),
        '--name',
        NAME,
        '--windowed',
        '--noconfirm',
        '--icon',
        str(ICONS / ('canexplorer.icns' if sys.platform == 'darwin' else 'canexplorer.ico')),
        '--clean',
        '--add-data',
        f'{QML_DIR}{os.pathsep}can_explorer/gui/qt',
        '--add-data',
        f'{RESOURCES_DIR}{os.pathsep}can_explorer/resources',
        '--add-data',
        f'{DOCS_DIR}{os.pathsep}{DOCS_TARGET}',
        # The application version is read from the package metadata, the commit and build date from the build module
        '--copy-metadata',
        DISTRIBUTION,
        '--hidden-import',
        'can_explorer._build_version',
        '--distpath',
        str(DIST),
        '--workpath',
        str(BUILD / 'pyinstaller'),
        '--specpath',
        str(BUILD / 'pyinstaller'),
    ]
    for package in DYNAMIC_PACKAGES + BLE_PACKAGES:
        arguments += ['--collect-submodules', package]
    for module in interface_modules() + DRIVER_MODULES:
        arguments += ['--hidden-import', module]
    for package in USB_PACKAGES:
        if _installed(package):
            # Its own PyInstaller hook copies the library to the bundle's top folder only, where pyusb's run-time hook
            # finds it; libusb_package looks for it in its package folder, so it goes there as well
            arguments += ['--hidden-import', package, '--collect-binaries', package]
        else:
            print(f'Warning: {package} is not installed, the bundle has no libusb (sync with --extra usb)')
    for package in DATA_PACKAGES:
        arguments += ['--collect-data', package]
    if maccan is not None:
        module = load_maccan()
        arguments += ['--add-binary', f'{maccan}{os.pathsep}{module.BUNDLE_FOLDER}']
        arguments += ['--add-data', f'{maccan.parent / module.LICENSE}{os.pathsep}{module.BUNDLE_FOLDER}']
    PyInstaller.__main__.run(arguments)
    bundle = DIST / (f'{NAME}.app' if sys.platform == 'darwin' else NAME)
    if not bundle.exists():
        raise SystemExit(f'Expected bundle not found: {bundle}')
    if sys.platform == 'darwin':
        add_macos_usage(bundle)
    return bundle


def build_j2534_bridge(python: str, bundle: Path) -> Path:
    """Build the J2534 bridge with a 32-bit Python and copy it into the bundle."""
    bits = subprocess.run(
        [python, '-c', 'import struct; print(struct.calcsize("P") * 8)'], check=True, capture_output=True, text=True
    ).stdout.strip()
    if bits != '32':
        raise SystemExit(f'The J2534 bridge needs a 32-bit Python; {python} is {bits}-bit')
    work = BUILD / 'j2534-bridge'
    subprocess.run(
        [
            python,
            '-m',
            'PyInstaller',
            str(J2534_BRIDGE),
            '--name',
            J2534_BRIDGE_NAME,
            '--onedir',
            '--console',  # Talks over stdin and stdout; CANExplorer starts it without a window
            # The bridge imports j2534_driver from its own folder, which import analysis does not follow
            '--paths',
            str(J2534_BRIDGE.parent),
            '--hidden-import',
            'j2534_driver',
            '--noconfirm',
            '--clean',
            '--distpath',
            str(work / 'dist'),
            '--workpath',
            str(work / 'build'),
            '--specpath',
            str(work),
        ],
        check=True,
        cwd=ROOT,
    )
    if bundle.suffix == '.exe':  # Nuitka onefile: the bridge goes next to the executable
        target = bundle.parent / J2534_BRIDGE_NAME
    else:
        target = bundle / J2534_BRIDGE_NAME
    _clean(target)
    shutil.copytree(work / 'dist' / J2534_BRIDGE_NAME, target)
    return target


def _commit() -> str:
    """The short commit being built: from git, else from the GitHub Actions environment."""
    try:
        commit = subprocess.run(
            ['git', 'rev-parse', '--short', 'HEAD'], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        commit = ''
    return commit or os.environ.get('GITHUB_SHA', '')[:7]


def _build_date() -> str:
    """Now (UTC), or SOURCE_DATE_EPOCH for reproducible builds."""
    epoch = os.environ.get('SOURCE_DATE_EPOCH')
    moment = (
        datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc)
        if epoch
        else datetime.datetime.now(datetime.timezone.utc)
    )
    return moment.strftime('%Y-%m-%d %H:%M UTC')


def build_module_text(backend: str) -> str:
    """The build module: version, commit, build date and backend, read by can_explorer/build_info.py."""
    return (
        f'VERSION = {version(DISTRIBUTION)!r}\n'
        f'COMMIT = {_commit()!r}\n'
        f'BUILD_DATE = {_build_date()!r}\n'
        f'BACKEND = {backend!r}\n'
    )


@contextlib.contextmanager
def build_module(backend: str):
    """Write can_explorer/_build_version.py for the duration of the build (it is not part of the source tree)."""
    VERSION_MODULE.write_text(build_module_text(backend))
    try:
        yield
    finally:
        VERSION_MODULE.unlink(missing_ok=True)


def _numeric_version() -> str:
    """Windows version resources need a purely numeric version such as 1.2.3.0."""
    numbers = [int(part) for part in re.findall(r'\d+', version(DISTRIBUTION))[:4]]
    return '.'.join(str(number) for number in (numbers + [0, 0, 0, 0])[:4])


def build_nuitka(onefile: bool, maccan: Optional[Path] = None) -> Path:
    output = BUILD / 'nuitka'
    if sys.platform == 'darwin':
        mode = 'app'  # An .app bundle (onefile is not used for macOS GUI applications)
    else:
        mode = 'onefile' if onefile else 'standalone'
    arguments = [
        sys.executable,
        '-m',
        'nuitka',
        str(LAUNCHER),
        f'--mode={mode}',
        f'--output-dir={output}',
        f'--output-filename={NAME}',
        f'--output-folder-name={NAME}',
        '--enable-plugin=pyqt6',
        # QML modules (QtQuick, Controls, Dialogs, Layouts) on top of the default Qt plugins; multimedia: the
        # FFmpeg backend recording and playing the camera videos of Video & map
        '--include-qt-plugins=qml,multimedia',
        f'--include-data-dir={QML_DIR}=can_explorer/gui/qt',
        f'--include-data-dir={RESOURCES_DIR}=can_explorer/resources',
        f'--include-data-dir={DOCS_DIR}={DOCS_TARGET}',
        '--include-module=can_explorer._build_version',
        *(f'--include-package={package}' for package in DYNAMIC_PACKAGES + BLE_PACKAGES),
        *(f'--include-module={module}' for module in interface_modules()),
        # Nuitka's own package configuration bundles the libusb library of libusb_package
        *(f'--include-package={package}' for package in USB_PACKAGES if _installed(package)),
        # Nuitka's own package configuration already includes the lark grammars
        *(f'--include-package-data={package}' for package in DATA_PACKAGES if package != 'lark'),
        '--assume-yes-for-downloads',
        f'--report={output / "compilation-report.xml"}',
        f'--product-name={NAME}',
        f'--product-version={_numeric_version()}',
        f'--file-version={_numeric_version()}',
        '--company-name=AKJ7',
    ]
    if sys.platform == 'win32':
        arguments += ['--windows-console-mode=disable', f'--windows-icon-from-ico={ICONS / "canexplorer.ico"}']
    elif sys.platform == 'darwin':
        arguments += [
            f'--macos-app-name={NAME}',
            f'--macos-app-icon={ICONS / "canexplorer.icns"}',
            # Without usage descriptions macOS refuses camera and Bluetooth access (see MACOS_USAGE)
            *(f'--macos-app-protected-resource={key}:{text}' for key, text in MACOS_USAGE.items()),
        ]
    else:
        arguments.append(f'--linux-icon={ICONS / "canexplorer.png"}')
    # Nuitka cannot relate the package metadata of an editable install (uv sync) to the package, so the version
    # comes from the build module (see can_explorer/__version__.py)
    subprocess.run(arguments, check=True, cwd=ROOT)

    if sys.platform == 'darwin':
        built, bundle = output / f'{NAME}.app', DIST / f'{NAME}.app'
    elif onefile:
        executable = NAME + ('.exe' if sys.platform == 'win32' else '')
        built, bundle = output / executable, DIST / executable
    else:
        built, bundle = output / NAME, DIST / NAME
        if not built.exists():  # Older Nuitka versions keep the '.dist' suffix
            built = output / f'{NAME}.dist'
    if not built.exists():
        raise SystemExit(f'Expected Nuitka output not found: {built}')
    DIST.mkdir(exist_ok=True)
    _clean(bundle)
    shutil.move(str(built), str(bundle))
    if maccan is not None:
        # Copied in afterwards: Nuitka does not take shared libraries as data files. The app bundle keeps the
        # standalone folder (the package layout) in Contents/MacOS; changing it invalidates the signature
        module = load_maccan()
        target = bundle / 'Contents' / 'MacOS' / module.BUNDLE_FOLDER
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(maccan, target / maccan.name)
        shutil.copy2(maccan.parent / module.LICENSE, target / module.LICENSE)
        subprocess.run(['codesign', '--force', '--deep', '--sign', '-', str(bundle)], check=True)
    return bundle


def archive(bundle: Path, backend: str) -> Path:
    system = {'darwin': 'macos', 'win32': 'windows'}.get(sys.platform, sys.platform)
    suffix = '' if backend == 'pyinstaller' else f'-{backend}'
    base = DIST / f'{NAME}-{version(DISTRIBUTION)}-{system}-{platform.machine().lower()}{suffix}'
    return Path(shutil.make_archive(str(base), 'zip', root_dir=bundle.parent, base_dir=bundle.name))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--backend', choices=['pyinstaller', 'nuitka'], default='pyinstaller')
    parser.add_argument('--onefile', action='store_true', help='Nuitka: build a single executable (not on macOS)')
    parser.add_argument('--archive', action='store_true', help='also create a zip archive of the bundle')
    parser.add_argument(
        '--j2534-bridge', metavar='PYTHON', help='Windows: build the J2534 bridge with this 32-bit Python'
    )
    parser.add_argument(
        '--no-kvaser-mac', action='store_true', help='macOS: do not build and bundle the MacCAN Kvaser driver'
    )
    args = parser.parse_args()
    if args.onefile and args.backend != 'nuitka':
        parser.error('--onefile is only supported with --backend nuitka')
    maccan = load_maccan().build_maccan() if sys.platform == 'darwin' and not args.no_kvaser_mac else None
    with build_module('Nuitka' if args.backend == 'nuitka' else 'PyInstaller'):
        bundle = build_nuitka(args.onefile, maccan) if args.backend == 'nuitka' else build_pyinstaller(maccan)
    print(f'Bundle: {bundle}')
    if maccan is not None:
        print(f'MacCAN Kvaser driver: {check_maccan_bundled(bundle, maccan)}')
    if args.j2534_bridge:
        print(f'J2534 bridge: {build_j2534_bridge(args.j2534_bridge, bundle)}')
    if args.archive:
        print(f'Archive: {archive(bundle, args.backend)}')


if __name__ == '__main__':
    main()
