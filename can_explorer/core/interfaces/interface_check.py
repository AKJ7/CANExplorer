"""Self-check of an installation: can the python-can interfaces it should have be loaded?

Run as `canexplorer --check-interfaces`. It loads every interface CANExplorer registers (the `can.interface` entry
points of the package), the python-can interfaces whose packages the installers ship (`BUNDLED_PYTHON_CAN`, from the
`usb` extra), the libusb library they use and bleak's Bluetooth LE backend for this platform, and reports each one. It only loads modules and libraries: no adapter
is needed. The release workflow runs it on every bundle, as import analysis misses modules that are only loaded by
name, which a build then silently leaves out.

Vendor libraries that CANExplorer cannot ship (TOSUN's libTSCAN, ETAS BOA) are reported as optional: found or not, they never
fail the check. The MacCAN Kvaser driver is optional too, except where the bundle ships it (macOS): then it must load.
"""

import sys
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, distribution
from typing import Callable, List, Optional, TextIO

from can.interface import _get_class_for_interface  # python-can's own backend loader (not public API)

from can_explorer.core.interfaces.usb_backend import libusb1_backend

DISTRIBUTION = 'canexplorer-full'
ENTRY_POINT_GROUP = 'can.interface'
# python-can interfaces whose Python packages are part of the installers (the `usb` extra)
BUNDLED_PYTHON_CAN = ('gs_usb', 'canalystii')
LIBUSB = 'libusb'
BLE = 'Bluetooth LE (bleak)'


@dataclass(frozen=True)
class InterfaceCheck:
    name: str
    ok: bool
    detail: str = ''
    optional: bool = False  # A vendor library the user installs: reported, never a failure

    @property
    def failed(self) -> bool:
        return not self.ok and not self.optional

    def line(self) -> str:
        status = 'ok  ' if self.ok else ('--  ' if self.optional else 'FAIL')
        return f'{status} {self.name}' + (f': {self.detail}' if self.detail else '')


def own_interfaces() -> List[str]:
    """The python-can interfaces CANExplorer registers as entry points, by name."""
    try:
        entry_points = distribution(DISTRIBUTION).entry_points
    except PackageNotFoundError:  # Should not happen: the version and the interfaces need the package metadata
        return []
    return sorted(entry.name for entry in entry_points if entry.group == ENTRY_POINT_GROUP)


def _load(name: str) -> InterfaceCheck:
    try:
        bus_class = _get_class_for_interface(name)
    except Exception as e:  # noqa: BLE001 - a backend's import may raise anything; reported, not raised
        return InterfaceCheck(name, False, str(e) or repr(e))
    return InterfaceCheck(name, True, f'{bus_class.__module__}.{bus_class.__name__}')


def _libusb() -> InterfaceCheck:
    try:
        backend = libusb1_backend()
    except Exception as e:  # noqa: BLE001
        return InterfaceCheck(LIBUSB, False, repr(e))
    if backend is None:
        return InterfaceCheck(LIBUSB, False, 'not found (pyusb and libusb-package are needed)')
    return InterfaceCheck(LIBUSB, True, str(getattr(backend.lib, '_name', '')))


def _ble() -> InterfaceCheck:
    """bleak and the backend of this platform (WinRT, CoreBluetooth or BlueZ), which bleak imports only when it
    connects or scans: the release check loads it, so a bundle without it fails here and not at the user."""
    try:
        from bleak.backends.client import get_platform_client_backend_type
        from bleak.backends.scanner import get_platform_scanner_backend_type

        client, backend = get_platform_client_backend_type()
        get_platform_scanner_backend_type()
    except Exception as e:  # noqa: BLE001
        return InterfaceCheck(BLE, False, str(e) or repr(e))
    return InterfaceCheck(BLE, True, f'{getattr(backend, "name", backend)}: {client.__module__}.{client.__name__}')


def _tosun_library() -> InterfaceCheck:
    from can_explorer.core.interfaces import tosun

    name = 'TOSUN libTSCAN (optional)'
    try:
        library = tosun.load_library()
    except Exception as e:  # noqa: BLE001
        return InterfaceCheck(name, False, f'not found ({str(e).split(". Tried:")[0]})', optional=True)
    devices = tosun.detect_devices(library)
    return InterfaceCheck(
        name, True, f'{getattr(library, "_name", "")}; {len(devices)} channel(s) found', optional=True
    )


def _etas_library() -> InterfaceCheck:
    from can_explorer.core.interfaces import etas

    name = 'ETAS BOA (optional)'
    try:
        etas.load_boa()
    except Exception as e:  # noqa: BLE001
        detail = 'Windows only' if sys.platform != 'win32' else repr(e.__cause__ or e)
        return InterfaceCheck(name, False, f'not found ({detail})', optional=True)
    try:
        channels = etas.EtasBus._detect_available_configs()  # pylint: disable=protected-access
    except Exception as e:  # noqa: BLE001
        return InterfaceCheck(name, True, f'loaded; listing its channels failed: {e!r}', optional=True)
    return InterfaceCheck(name, True, f'{len(channels)} channel(s) found', optional=True)


def _maccan_library() -> InterfaceCheck:
    """The MacCAN Kvaser driver of the kvaser_mac interface. The macOS bundle ships it (packaging/maccan.py): when it is
    there, it must load (a wrong architecture or a broken signature fails here); otherwise it is an optional install."""
    from can_explorer.core.interfaces import kvaser_mac

    bundled = kvaser_mac.BUNDLED_LIBRARY.is_file()
    name = 'MacCAN Kvaser driver' + (' (bundled)' if bundled else ' (optional)')
    if sys.platform != 'darwin':
        return InterfaceCheck(name, False, 'not found (macOS only)', optional=True)
    try:
        library = kvaser_mac.open_library(kvaser_mac.BUNDLED_LIBRARY) if bundled else kvaser_mac.load_driver()
    except Exception as e:  # noqa: BLE001
        return InterfaceCheck(name, False, f'not loaded ({e})', optional=not bundled)
    return InterfaceCheck(name, True, str(getattr(library, '_name', '')), optional=not bundled)


def vendor_libraries() -> List[InterfaceCheck]:
    """The vendor libraries: found or not, with the devices they see (optional unless the bundle ships them)."""
    return [_tosun_library(), _etas_library(), _maccan_library()]


def check_interfaces(
    interfaces: Optional[List[str]] = None,
    load: Callable[[str], InterfaceCheck] = _load,
    libusb: Callable[[], InterfaceCheck] = _libusb,
    libraries: Callable[[], List[InterfaceCheck]] = vendor_libraries,
    ble: Callable[[], InterfaceCheck] = _ble,
) -> List[InterfaceCheck]:
    """Load each interface (by default CANExplorer's own and `BUNDLED_PYTHON_CAN`), libusb, bleak's platform
    backend and the optional vendor libraries; one result each."""
    names = (own_interfaces() + list(BUNDLED_PYTHON_CAN)) if interfaces is None else interfaces
    return [load(name) for name in names] + [libusb(), ble()] + libraries()


def plugin_lines() -> list:
    """The plugins as the application would load them (informational: a broken plugin does not fail the check)."""
    from can_explorer.core.app import plugins

    try:
        return plugins.start(signers=plugins.default_signers).report_lines()
    except Exception as e:  # noqa: BLE001
        return [f'Plugins: cannot be listed: {e}']


def run(out: Optional[TextIO] = None) -> int:
    """Print the check and return the exit code: 0 when everything loads, 1 otherwise."""
    out = out if out is not None else sys.stdout
    checks = check_interfaces()
    required = [check for check in checks if not check.optional]
    failed = [check for check in required if check.failed]
    lines = [check.line() for check in checks]
    lines.append(f'{len(required) - len(failed)} of {len(required)} loaded' + (', FAILED' if failed else ''))
    lines += plugin_lines()
    if out is not None:  # None in a windowed bundle started without redirected output: the exit code still tells
        out.write('\n'.join(lines) + '\n')
        out.flush()
    return 1 if failed else 0
