"""The libusb library for pyusb-based interfaces (gs_usb, CANalyst-II, panda, aio_usb).

pyusb needs the libusb shared library. Linux usually has it; Windows and macOS do not, so CANExplorer uses the copy
shipped in the `libusb-package` wheel, which the installers bundle. Code of our own passes the backend to
`usb.core.find(backend=...)`. Third-party packages such as `gs_usb` and `canalystii` call `usb.core.find()`
without a backend; pyusb keeps the libusb it loaded first for the rest of the process, so loading it once here,
before such a package is used, makes them find the bundled copy too (see `prepare_interface`).
"""

from typing import Any, Optional

# python-can interfaces whose packages look up libusb through pyusb's default backend
PYUSB_INTERFACES = frozenset({'gs_usb', 'canalystii'})


def libusb1_backend() -> Optional[Any]:
    """pyusb's libusb 1.0 backend: on the library of `libusb-package`, else on pyusb's own lookup (the system's
    library, or in a bundle the copy next to the program); None without pyusb, libusb-package or a library.
    """
    try:
        import libusb_package
    except ImportError:
        return None
    try:
        backend = libusb_package.get_libusb1_backend()
        if backend is None:
            import usb.backend.libusb1

            backend = usb.backend.libusb1.get_backend()
    except ImportError:  # libusb-package without pyusb
        return None
    return backend


def prepare_interface(interface: str) -> None:
    """Before opening or detecting a python-can interface: point pyusb at the bundled libusb where it needs one."""
    if interface in PYUSB_INTERFACES:
        libusb1_backend()
