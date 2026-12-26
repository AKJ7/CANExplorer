import io
import sys

import pytest

from can_explorer.core.interfaces import interface_check
from can_explorer.core.interfaces.interface_check import BUNDLED_PYTHON_CAN, LIBUSB, InterfaceCheck, check_interfaces


def test_own_interfaces_are_the_registered_entry_points():
    names = interface_check.own_interfaces()
    assert {'gvret', 'elm327', 'panda', 'zlg', 'toomoss', 'rp1210', 'j1708'} <= set(names)
    assert names == sorted(names)


def test_every_own_interface_loads():
    # The modules exist in the source tree; in a bundle this catches the ones the build left out (issue #30)
    failed = [check.line() for check in map(interface_check._load, interface_check.own_interfaces()) if not check.ok]
    assert failed == []


def test_check_covers_own_and_bundled_interfaces_and_libusb():
    loaded = []

    def load(name):
        loaded.append(name)
        return InterfaceCheck(name, True)

    checks = check_interfaces(
        load=load,
        libusb=lambda: InterfaceCheck(LIBUSB, True),
        libraries=lambda: [],
        ble=lambda: InterfaceCheck(interface_check.BLE, True),
    )
    assert loaded == interface_check.own_interfaces() + list(BUNDLED_PYTHON_CAN)
    assert [check.name for check in checks] == loaded + [LIBUSB, interface_check.BLE]


def test_the_bluetooth_le_backend_of_this_platform_is_required():
    check = interface_check._ble()
    assert check.ok and not check.optional and 'bleak.backends.' in check.detail


def test_a_missing_bluetooth_le_backend_fails(monkeypatch):
    import bleak.backends.client

    def missing():
        raise ImportError('No module named bleak.backends.winrt')

    monkeypatch.setattr(bleak.backends.client, 'get_platform_client_backend_type', missing)
    check = interface_check._ble()
    assert check.failed and 'winrt' in check.detail


def test_a_missing_package_is_reported():
    check = interface_check._load('no_such_interface')
    assert not check.ok and 'no_such_interface' in check.detail
    assert check.line().startswith('FAIL no_such_interface: ')


def test_run_prints_and_fails_on_a_missing_interface(monkeypatch):
    results = [InterfaceCheck('gvret', True, 'GvretBus'), InterfaceCheck('gs_usb', False, "No module named 'usb'")]
    monkeypatch.setattr(interface_check, 'check_interfaces', lambda: results)
    monkeypatch.setattr(interface_check, 'plugin_lines', lambda: ['Plugins: none installed'])
    out = io.StringIO()
    assert interface_check.run(out) == 1
    assert out.getvalue().splitlines() == [
        'ok   gvret: GvretBus',
        "FAIL gs_usb: No module named 'usb'",
        '1 of 2 loaded, FAILED',
        'Plugins: none installed',  # Informational: plugins never fail the check
    ]
    monkeypatch.setattr(interface_check, 'check_interfaces', lambda: results[:1])
    assert interface_check.run(io.StringIO()) == 0


def test_run_without_an_output_stream(monkeypatch):
    # A windowed bundle has no sys.stdout unless its output is redirected: the exit code still tells
    monkeypatch.setattr(interface_check, 'check_interfaces', lambda: [InterfaceCheck('gvret', True)])
    monkeypatch.setattr(interface_check, 'plugin_lines', lambda: [])
    monkeypatch.setattr(sys, 'stdout', None)
    assert interface_check.run() == 0


def test_libusb_check(monkeypatch):
    monkeypatch.setattr(interface_check, 'libusb1_backend', lambda: None)
    assert not interface_check._libusb().ok
    lib = type('Lib', (), {'_name': '/bundle/libusb-1.0.dylib'})()
    monkeypatch.setattr(interface_check, 'libusb1_backend', lambda: type('Backend', (), {'lib': lib})())
    assert interface_check._libusb() == InterfaceCheck(LIBUSB, True, '/bundle/libusb-1.0.dylib')


def test_the_command_line_option(monkeypatch):
    main = pytest.importorskip('can_explorer.__main__')
    monkeypatch.setattr(sys, 'argv', ['canexplorer', main.CHECK_INTERFACES_OPTION])
    monkeypatch.setattr(interface_check, 'run', lambda: 7)
    monkeypatch.setattr(main, 'run_app', lambda: pytest.fail('the application must not start'))
    with pytest.raises(SystemExit) as exit_info:
        main.main()
    assert exit_info.value.code == 7


def test_optional_vendor_libraries_never_fail(monkeypatch):
    results = [InterfaceCheck('gvret', True), InterfaceCheck('TOSUN libTSCAN (optional)', False, 'not found', True)]
    monkeypatch.setattr(interface_check, 'check_interfaces', lambda: results)
    monkeypatch.setattr(interface_check, 'plugin_lines', lambda: [])
    out = io.StringIO()
    assert interface_check.run(out) == 0
    assert out.getvalue().splitlines() == ['ok   gvret', '--   TOSUN libTSCAN (optional): not found', '1 of 1 loaded']


def test_the_vendor_libraries_are_reported_as_optional():
    tosun, etas, maccan = interface_check.vendor_libraries()
    assert tosun.optional and tosun.name.startswith('TOSUN')
    assert etas.optional and etas.name.startswith('ETAS BOA')
    assert maccan.optional and maccan.name == 'MacCAN Kvaser driver (optional)'  # Not bundled in a source checkout


def test_a_bundled_maccan_driver_must_load(monkeypatch, tmp_path):
    from can_explorer.core.interfaces import kvaser_mac

    bundled = tmp_path / 'libUVCANKVL.dylib'
    bundled.write_bytes(b'not a library')
    monkeypatch.setattr(kvaser_mac, 'BUNDLED_LIBRARY', bundled)
    monkeypatch.setattr(interface_check.sys, 'platform', 'darwin')
    check = interface_check._maccan_library()
    assert check.name == 'MacCAN Kvaser driver (bundled)' and check.failed
    monkeypatch.setattr(kvaser_mac, 'open_library', lambda path: type('Library', (), {'_name': str(path)})())
    check = interface_check._maccan_library()
    assert check.ok and not check.optional and check.detail == str(bundled)


def test_etas_boa_is_reported_with_its_channels(monkeypatch):
    from can_explorer.core.interfaces import etas

    monkeypatch.setattr(etas, 'load_boa', lambda: None)
    monkeypatch.setattr(etas.EtasBus, '_detect_available_configs', staticmethod(lambda: [{'channel': 'a'}] * 2))
    (check,) = [check for check in interface_check.vendor_libraries() if check.name.startswith('ETAS')]
    assert check.ok and check.optional and check.detail == '2 channel(s) found'
