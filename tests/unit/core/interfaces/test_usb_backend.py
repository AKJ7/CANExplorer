import sys
import types

from can_explorer.core.interfaces import usb_backend
from can_explorer.core.interfaces.usb_backend import libusb1_backend, prepare_interface


def _fake_libusb_package(monkeypatch):
    calls = []
    backend = object()

    def get_libusb1_backend():
        calls.append(True)
        return backend

    monkeypatch.setitem(sys.modules, 'libusb_package', types.SimpleNamespace(get_libusb1_backend=get_libusb1_backend))
    return backend, calls


def test_the_backend_comes_from_libusb_package(monkeypatch):
    backend, _ = _fake_libusb_package(monkeypatch)
    assert libusb1_backend() is backend


def test_without_libusb_package_the_system_library_is_used(monkeypatch):
    monkeypatch.setitem(sys.modules, 'libusb_package', None)
    assert libusb1_backend() is None


def test_libusb_package_without_pyusb(monkeypatch):
    def no_pyusb():
        raise ImportError("No module named 'usb'")

    monkeypatch.setitem(sys.modules, 'libusb_package', types.SimpleNamespace(get_libusb1_backend=no_pyusb))
    assert libusb1_backend() is None


def test_pyusb_interfaces_load_the_bundled_libusb_first(monkeypatch):
    # gs_usb and canalystii call usb.core.find() without a backend: pyusb then keeps the libusb loaded first
    _, calls = _fake_libusb_package(monkeypatch)
    prepare_interface('socketcan')
    prepare_interface('slcan')
    assert calls == []
    for interface in sorted(usb_backend.PYUSB_INTERFACES):
        prepare_interface(interface)
    assert len(calls) == len(usb_backend.PYUSB_INTERFACES) == 2


def test_without_the_packaged_library_pyusb_looks_up_its_own(monkeypatch):
    # libusb_package finds no library of its own: pyusb's lookup (in a bundle: next to the program) is used
    backend = object()
    monkeypatch.setitem(sys.modules, 'libusb_package', types.SimpleNamespace(get_libusb1_backend=lambda: None))
    libusb1 = types.SimpleNamespace(get_backend=lambda: backend)
    monkeypatch.setitem(sys.modules, 'usb', types.SimpleNamespace(backend=types.SimpleNamespace(libusb1=libusb1)))
    monkeypatch.setitem(sys.modules, 'usb.backend', sys.modules['usb'].backend)
    monkeypatch.setitem(sys.modules, 'usb.backend.libusb1', libusb1)
    assert libusb1_backend() is backend
