"""Self-check of an installation: can the python-can interfaces it should have be loaded?

Run as `canexplorer --check-interfaces`. It loads every interface CANExplorer registers (the `can.interface` entry
points of the package), the python-can interfaces whose packages the installers ship (`BUNDLED_PYTHON_CAN`, from the
`usb` extra) and the libusb library they use, and reports each one. It only loads modules and libraries: no adapter
is needed. The release workflow runs it on every bundle, as import analysis misses modules that are only loaded by
name, which a build then silently leaves out.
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


@dataclass(frozen=True)
class InterfaceCheck:
    name: str
    ok: bool
    detail: str = ''

    def line(self) -> str:
        return f'{"ok  " if self.ok else "FAIL"} {self.name}' + (f': {self.detail}' if self.detail else '')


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


def check_interfaces(
    interfaces: Optional[List[str]] = None,
    load: Callable[[str], InterfaceCheck] = _load,
    libusb: Callable[[], InterfaceCheck] = _libusb,
) -> List[InterfaceCheck]:
    """Load each interface (by default CANExplorer's own and `BUNDLED_PYTHON_CAN`) and libusb; one result each."""
    names = (own_interfaces() + list(BUNDLED_PYTHON_CAN)) if interfaces is None else interfaces
    return [load(name) for name in names] + [libusb()]


def run(out: Optional[TextIO] = None) -> int:
    """Print the check and return the exit code: 0 when everything loads, 1 otherwise."""
    out = out if out is not None else sys.stdout
    checks = check_interfaces()
    failed = [check for check in checks if not check.ok]
    lines = [check.line() for check in checks]
    lines.append(f'{len(checks) - len(failed)} of {len(checks)} loaded' + (', FAILED' if failed else ''))
    if out is not None:  # None in a windowed bundle started without redirected output: the exit code still tells
        out.write('\n'.join(lines) + '\n')
        out.flush()
    return 1 if failed else 0
