"""Regenerate the screenshots of the documentation (docs/assets/screenshots).

Usage: QT_QPA_PLATFORM=offscreen uv run python tools/docs_screenshots.py [--only NAME,NAME…]

Drives the application with simulated buses, ECUs and LIN slaves; no hardware is needed. With --only, every
scenario still runs (later ones build on earlier ones) but only the named screenshots are written, so the others
stay as they are.
"""

import asyncio
import datetime
import math
import os
import sys
import tempfile
import time
import traceback
import uuid
from pathlib import Path

import can
import qasync
from PyQt6 import sip
from PyQt6.QtCore import Q_ARG, QMetaObject, QObject, QPointF, QSettings, QUrl
from PyQt6.QtQuick import QQuickWindow

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / 'docs' / 'assets' / 'screenshots'
DATA = ROOT / 'tests' / 'data'
EXAMPLES = ROOT / 'examples' / 'simulation'

# Render with OpenGL like on a desktop (the default offscreen renderer cannot draw the blur of the glass dialogs)
os.environ.setdefault('QT_QUICK_BACKEND', 'rhi')
os.environ.setdefault('QSG_RHI_BACKEND', 'opengl')
# on the GUI thread: Qt otherwise picks the threaded render loop, and its render thread occasionally crashed (in
# the GL driver) while a large new subtree was synchronised, e.g. on switching to a tab with a long result list
os.environ.setdefault('QSG_RENDER_LOOP', 'basic')

# Use throwaway settings, so the screenshots do not depend on (or change) the user's
QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, tempfile.mkdtemp())
# and a throwaway key store: never the user's (nor its audit log)
os.environ['CANEXPLORER_KEYSTORE'] = str(Path(tempfile.mkdtemp()) / 'keystore.json')

ONLY = set()
if '--only' in sys.argv:
    ONLY = set(sys.argv[sys.argv.index('--only') + 1].split(','))

from can_explorer.core.analysis.bushealth import ERR_BUSOFF, ERR_CNT, ERR_CRTL, ERR_PROT, ERR_RESTARTED  # noqa: E402
from can_explorer.__version__ import __version__  # noqa: E402
from can_explorer.core.app import updates  # noqa: E402
from can_explorer.core.networks.canopen_tools import CanOpenNodeSimulator, ObjectDictionary  # noqa: E402
from can_explorer.core.networks.j1939_tools import (  # noqa: E402
    PGN_ADDRESS_CLAIMED,
    PGN_DM1,
    PGN_DM2,
    Dtc,
    J1939Name,
    J1939Sender,
    encode_dm,
)
from can_explorer.core.reverse.markers import Marker  # noqa: E402
from can_explorer.core.bus.session import BusSession  # noqa: E402
from can_explorer.core.bench.simulation import LinSlaveSimulator, UdsEcuSimulator, UdsServer  # noqa: E402
from can_explorer.core.bus.sources import BusConfig, LiveSource  # noqa: E402
from can_explorer.main_application import MainApplication  # noqa: E402
from can_explorer.sys.environment import sanitize_snap_environment  # noqa: E402

sanitize_snap_environment()  # As canexplorer does: GLib aborts in a snap's terminal (e.g. VS Code) otherwise
app = MainApplication()
loop = qasync.QEventLoop(app)
asyncio.set_event_loop(loop)
window = sip.cast(app._qml_engine.rootObjects()[0], QQuickWindow)
window.resize(1440, 900)
manager = app.connection_manager
warnings = []
app._qml_engine.warnings.connect(lambda errors: warnings.extend(error.toString() for error in errors))


def items(type_name: str):
    found = window.findChildren(QObject)
    stack = [window.contentItem()]
    while stack:
        item = stack.pop()
        found.append(item)
        stack.extend(item.childItems())
    return [item for item in found if type_name in item.metaObject().className()]


def show_page(page: str):
    """Select a view of the current connection, like clicking it in the sidebar."""
    view = [view for view in items('ConnectionView') if view.isVisible()][0]
    view.setProperty('page', page)


async def shot(name: str, delay: float = 0.4):
    await asyncio.sleep(delay)
    if ONLY and name not in ONLY:
        return
    if window.height() > 900:
        await _grab_tall(name)
    else:
        window.grabWindow().save(str(OUT / f'{name}.png'))
    print('saved', name)


async def _grab_tall(name: str):
    """A window made taller than it was created: the offscreen surface keeps its first size (grabWindow would
    return garbage above it), so render the scene, dialogs included, into an image of its own."""
    root = window.contentItem().parentItem() or window.contentItem()
    result = root.grabToImage()
    done = asyncio.Event()
    result.ready.connect(done.set)
    await asyncio.wait_for(done.wait(), 5)
    result.image().save(str(OUT / f'{name}.png'))


def error_frame(timestamp: float, classes: int, data) -> can.Message:
    return can.Message(timestamp=timestamp, arbitration_id=classes, is_error_frame=True, data=bytes(data))


async def wait_idle(diagnostics):
    while diagnostics.busy:
        await asyncio.sleep(0.02)


async def mqtt_scenario(connection, view):
    """The MQTT dialog while publishing to a local broker (the one of the tests), on a tidy port if one is free
    (never to a broker running on this computer)."""
    sys.path.insert(0, str(ROOT / 'tests' / 'unit'))
    from mqtt_broker import MqttBroker

    for port in (1883, 1884, 1885, 0):
        broker = MqttBroker(port=port)
        try:
            broker.start()
            break
        except OSError:
            continue
    mqtt = connection.mqtt
    error = mqtt.start(
        {
            'broker': f'mqtt://localhost:{broker.port}',
            'username': 'dashboard',
            'prefix': 'canexplorer',
            'signals': True,
            'frames': False,
            'retain': True,
            'interval': 0.5,
            'allow_send': True,
            'allowlist': 'EngineControl 7DF',
        }
    )
    assert not error, error
    for _ in range(200):  # 10 s
        if mqtt.state == 'connected':
            break
        await asyncio.sleep(0.05)
    else:
        raise RuntimeError(f'MQTT did not connect: {mqtt.state} (run with --extra mqtt)')
    await asyncio.sleep(2.2)  # Some values published, and the statistics updated
    dialog = [o for o in view.findChildren(QObject) if o.metaObject().className().startswith('MqttDialog')][0]
    dialog.open()
    await shot('mqtt')
    dialog.close()
    mqtt.stop()
    broker.stop()


async def mcp_scenario(connection, view):
    """The in-app MCP server dialog, started read-only on the live connection, showing the URL and token an agent's
    client connects with."""
    server = connection.mcp_server
    if not server.available:
        print('skipping mcp screenshot: the mcp extra is not installed', file=sys.stderr)
        return
    dialog = view.findChild(QObject, 'mcpServerDialog')
    dialog.open()
    await asyncio.sleep(0.2)
    server.start('read-only')
    for _ in range(250):  # Wait for the server to bind and publish its URL and token
        if server.url:
            break
        await asyncio.sleep(0.02)
    await shot('mcp', 0.5)
    server.stop()
    dialog.close()
    await asyncio.sleep(0.2)


async def obd_scenario():
    """The OBD-II page reading live values, the VIN and trouble codes from a simulated OBD-II ECU (no vehicle)."""
    import uuid as _uuid

    from can_explorer.core.diagnostics.obd import ECU_RESPONSE, FUNCTIONAL_REQUEST, ObdServer

    channel = f'docs-obd-{_uuid.uuid4().hex[:6]}'
    manager.add_connection({'name': 'Vehicle OBD-II', 'interface': 'VirtualBus', 'channel': channel})
    connection = manager.connections[-1]
    connection.open()
    window.setProperty('selectedIndex', len(manager.connections) - 1)
    ecu_session = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu_session.start()
    ecu = UdsEcuSimulator(ecu_session, request_id=FUNCTIONAL_REQUEST, response_id=ECU_RESPONSE, server=ObdServer())
    ecu.start()
    obd = connection.obd
    show_page('obd')
    obd.scan()  # VIN, status and the supported PIDs
    while not obd.scanned:
        await asyncio.sleep(0.03)
    obd.read_dtcs()  # The stored and pending trouble codes
    await asyncio.sleep(0.1)
    while obd.busy:
        await asyncio.sleep(0.03)
    obd.toggle_live()  # Poll the supported values so the tiles fill
    await asyncio.sleep(0.8)
    await shot('obd', 0.5)
    obd.toggle_live()
    await asyncio.sleep(0.1)
    ecu.stop()
    ecu_session.stop()
    manager.remove_connection(len(manager.connections) - 1)
    window.setProperty('selectedIndex', 0)


async def ethercat_scenario():
    """The EtherCAT tool on the simulated network: an output terminal's objects, SDO transfers and an emergency."""
    ethercat = manager.ethercat

    async def done():
        await asyncio.sleep(0.05)
        while ethercat.busy:
            await asyncio.sleep(0.02)

    window.setProperty('tool', 'ethercat')
    ethercat.open_network('simulated')
    await done()
    ethercat.request_state(0x04, False)  # The input terminal to Safe-Op
    await done()
    ethercat.select(3)
    for operation in (
        ethercat.read_dictionary,
        lambda: ethercat.sdo_read('1018', '02'),
        lambda: ethercat.sdo_write('7000', '01', '-1200'),
        lambda: ethercat.sdo_write('8000', '02', '5000'),  # Out of range: the terminal sends an emergency
        lambda: ethercat.sdo_write('1008', '00', 'Renamed'),
        ethercat.read_pdo_configuration,
    ):
        operation()
        await done()
    await ethercat._poll_states(ethercat._master)
    await shot('ethercat')
    tabs = [tab for tab in items('TabBar') if hasattr(tab, 'isVisible') and tab.isVisible()][0]
    tabs.setProperty('currentIndex', 1)
    await shot('ethercat-pdos')
    tabs.setProperty('currentIndex', 0)
    ethercat.close_network()
    await done()
    window.setProperty('tool', '')


async def physical_io_scenario():
    """The Physical I/O tool on the simulated device: two outputs switched, inputs wired back to them."""
    io = manager.physical_io
    window.setProperty('tool', 'physical-io')
    io.open_device('simulated')
    while not io.is_open:
        await asyncio.sleep(0.02)
    for operation in (
        lambda: io.configure_line(0, True, 'none', False),
        lambda: io.configure_line(1, True, 'none', False),
        lambda: io.configure_line(4, False, 'none', False),
        lambda: io.configure_line(5, False, 'down', False),
        lambda: io.configure_line(6, False, 'up', True),
        lambda: io.set_output(0, True),
    ):
        operation()
        await asyncio.sleep(0.05)
    await asyncio.sleep(3)  # History for the sparklines
    await shot('physical-io')
    io.close_device()
    window.setProperty('tool', '')


async def doip_scenario():
    """The DoIP tool connected to the simulated entity: VIN, session, DTCs and the entity status."""
    doip = manager.doip
    diagnostics = doip.diagnostics
    window.setProperty('tool', 'doip')
    doip.connect_entity({'host': 'simulated'})
    while doip.busy or not doip.is_open:
        await asyncio.sleep(0.02)
    for operation in (
        lambda: diagnostics.read_did('F190'),
        lambda: diagnostics.session_control(0x03),
        lambda: diagnostics.read_did('F18C'),
        lambda: diagnostics.read_dtcs('FF'),
    ):
        operation()
        while diagnostics.busy:
            await asyncio.sleep(0.02)
    doip.query_status()
    await shot('doip', 0.6)
    doip.disconnect_entity()
    await asyncio.sleep(0.2)
    window.setProperty('tool', '')


async def reverse_engineering_scenario():
    """A minute of traffic of an unknown vehicle (synthetic, from tests/data/reverse.dbc): the door switch toggles
    after a notch and is marked each time, a GPS log gives the vehicle speed."""
    from can_explorer.core.databases.decoding import open_signal_database
    from can_explorer.core.reverse.synthetic import Behaviour, generate

    def full(period):
        return Behaviour('sine', period=period, amplitude=0.95)

    behaviours = {
        'Powertrain.Checksum': Behaviour('checksum'),
        'Powertrain.Counter': Behaviour('counter'),
        'Powertrain.EngineSpeed': full(20),
        'Powertrain.Torque': full(23),
        'Powertrain.Throttle': Behaviour('ramp', period=15, amplitude=0.95),
        'Body.VehicleSpeed': full(27),
        'Body.SteeringAngle': full(31),
        'Body.DoorOpen': Behaviour('constant'),
        'Battery.Temperature': Behaviour('sine', period=40, amplitude=0.95),
    }
    for group in range(3):
        behaviours[f'Battery.CellA{group}'] = full(7 + 2 * group)
        behaviours[f'Battery.CellB{group}'] = full(9 + 2 * group)
    start = time.time() - 60
    traffic = generate(open_signal_database(DATA / 'reverse.dbc'), 60, behaviours, seed=1, start=start)
    door_toggles = [start + seconds for seconds in (32, 38, 44, 50, 56)]

    manager.add_connection(
        {'name': 'Test vehicle', 'interface': 'VirtualBus', 'channel': f'docs-{uuid.uuid4().hex[:6]}'}
    )
    connection = manager.connections[-1]
    connection.open()
    window.setProperty('selectedIndex', len(manager.connections) - 1)
    show_page('reverse')
    await asyncio.sleep(0.3)
    reverse = connection.reverse
    view = [view for view in items('ConnectionView') if view.isVisible()][0]
    tabs = view.findChild(QObject, 'reverseTabs')

    # The traffic arrives (the door switch, byte 4 bit 0 of 500, toggling at the marked moments)
    door = 0
    for msg in traffic.messages:
        if msg.timestamp >= start + 30 and not reverse.notched:
            reverse.notch()
        while door_toggles and msg.timestamp >= door_toggles[0]:
            door ^= 1
            door_toggles.pop(0)
            reverse.markers._markers.append(Marker(msg.timestamp + 0.3, 'door opened' if door else 'door closed'))
        if msg.arbitration_id == 0x500:
            msg.data[4] = (msg.data[4] & 0xFE) | door
        connection.session._dispatch(msg)
    connection._refresh()
    connection.session.bus_statistics.reset()  # The frames arrived all at once
    connection._sample_bus_statistics()
    # After the notch only the door switch stands out; the vehicle speed (Motorola, bytes 0-1) as bit field
    reverse.select('500')
    reverse.set_field({'byte_order': 'big_endian'})
    reverse.select_bits(7, 8)
    reverse.set_field({'scale': 0.01, 'unit': 'km/h', 'name': 'VehicleSpeed'})
    await shot('reverse-engineering', 0.6)

    reverse.analysis.run(False)
    while reverse.analysis.running:
        await asyncio.sleep(0.05)
    tabs.setProperty('currentIndex', 2)
    await shot('reverse-analysis')

    gps = Path(tempfile.mkdtemp()) / 'gps.csv'
    rows = [f'{stamp - start:.3f},{raw * 0.01:.1f}' for stamp, raw in traffic.raw['Body.VehicleSpeed'][::50]]
    gps.write_text('time_s,speed [km/h]\n' + '\n'.join(rows))
    reverse.reference.open_csv(QUrl.fromLocalFile(str(gps)))
    reverse.reference.find('csv:0', 1.0)
    while reverse.reference.running:
        await asyncio.sleep(0.05)
    tabs.setProperty('currentIndex', 3)
    await shot('reverse-reference')

    reverse.markers.find('', 0.5, 1.0)
    while reverse.markers.running:
        await asyncio.sleep(0.05)
    tabs.setProperty('currentIndex', 4)
    await shot('reverse-markers')

    # Related signals: re-broadcast the vehicle speed on another message, so it is found on two
    for stamp, raw in traffic.raw['Body.VehicleSpeed'][::2]:
        echo = can.Message(
            arbitration_id=0x510, is_extended_id=False, data=bytes([int(raw) & 0xFF, (int(raw) >> 8) & 0xFF, 0, 0])
        )
        echo.timestamp = stamp + 0.02
        connection.session._dispatch(echo)
    connection._refresh()
    reverse.analysis.run(False)
    while reverse.analysis.running:
        await asyncio.sleep(0.05)
    reverse.related.find(0.98, 0.5)
    while reverse.related.running:
        await asyncio.sleep(0.05)
    tabs.setProperty('currentIndex', 5)
    await shot('reverse-related')

    # Capture reaction: a steady baseline, then the action (headlights on, wiper stage up) flips a bit and steps a
    # nibble of the body switches (3B0), and a lamp status message (6A1) appears
    def feed(t0, seconds, action):
        frames = []
        for step in range(int(seconds / 0.02)):
            stamp = t0 + step * 0.02
            switches = bytearray([0x10, 0x04 if action else 0x00, 0x00, 0x25 if action else 0x22, 0, 0, 0, 0])
            frames.append(can.Message(timestamp=stamp, arbitration_id=0x3B0, is_extended_id=False, data=switches))
            if step % 5 == 0:
                cluster = bytes([0x42, 0x00, 0x7F, 0x01])
                frames.append(
                    can.Message(timestamp=stamp + 0.004, arbitration_id=0x420, is_extended_id=False, data=cluster)
                )
            if action and step % 5 == 2:
                lamps = bytes([0x03, 0x00])
                frames.append(
                    can.Message(timestamp=stamp + 0.008, arbitration_id=0x6A1, is_extended_id=False, data=lamps)
                )
        for frame in frames:
            connection.session._dispatch(frame)
        return t0 + seconds

    reaction = reverse.reaction
    t0 = feed(time.time(), 0.5, False)  # The frames before the baseline
    reaction.start_baseline()
    t0 = feed(t0, 2.0, False)
    reaction.mark_action()
    feed(t0, 2.0, True)
    connection._refresh()
    reaction.capture()
    while reaction.running:
        await asyncio.sleep(0.05)
    tabs.setProperty('currentIndex', 6)
    await shot('reverse-reaction')

    tabs.setProperty('currentIndex', 0)
    manager.remove_connection(len(manager.connections) - 1)
    window.setProperty('selectedIndex', 0)
    await asyncio.sleep(0.2)


async def xcp_scenario():
    """The XCP/CCP page reading an ECU's measurements and calibration values from its A2L (simulated XCP slave)."""
    import uuid as _uuid

    from can_explorer.core.calibration.xcp_slave import XcpSlaveSimulator, example_memory

    channel = f'xcp-{_uuid.uuid4().hex}'
    manager.add_connection({'name': 'Powertrain ECU', 'interface': 'VirtualBus', 'channel': channel})
    connection = manager.connections[-1]
    connection.open()
    window.setProperty('selectedIndex', len(manager.connections) - 1)
    slave_session = BusSession(LiveSource(BusConfig('virtual', channel)))
    slave_session.start()
    slave = XcpSlaveSimulator(slave_session, request_id=0x7E0, response_id=0x7E1, memory=example_memory())
    xcp = connection.xcp
    show_page('xcp')
    xcp.load_a2l(QUrl.fromLocalFile(str(ROOT / 'examples' / 'calibration' / 'example.a2l')))
    xcp.connect_slave({'protocol': 'XCP', 'request_id': '7E0', 'response_id': '7E1'})
    while xcp.busy or not xcp.connected:
        await asyncio.sleep(0.05)
    await xcp._poll_once()
    await shot('xcp', 0.5)
    await xcp_flash_shot(xcp)
    xcp.disconnect_slave()
    await asyncio.sleep(0.1)
    slave.stop()
    slave_session.stop()
    manager.remove_connection(len(manager.connections) - 1)
    window.setProperty('selectedIndex', 0)


async def gmlan_scenario():
    """The GMLAN page reading a GM ECU's identifiers and trouble codes over a single-wire bus (simulated ECU)."""
    import uuid as _uuid

    from can_explorer.core.bench.simulation import GmlanEcuSimulator

    channel = f'gmlan-{_uuid.uuid4().hex}'
    manager.add_connection(
        {'name': 'Body control module', 'interface': 'VirtualBus', 'channel': channel, 'single_wire': True}
    )
    connection = manager.connections[-1]
    connection.open()
    window.setProperty('selectedIndex', len(manager.connections) - 1)
    ecu_session = BusSession(LiveSource(BusConfig('virtual', channel, bitrate=33_333, single_wire=True)))
    ecu_session.start()
    simulator = GmlanEcuSimulator(ecu_session)
    simulator.start()
    gmlan = connection.gmlan
    show_page('gmlan')
    key_file = Path(tempfile.mkdtemp()) / 'gm_key.py'
    key_file.write_text('def compute_key(level, seed):\n    return bytes(b ^ 0xFF for b in seed)\n')
    gmlan.set_key_file(QUrl.fromLocalFile(str(key_file)))
    gmlan.toggle_tester_present()
    for call in (
        lambda: gmlan.read_did('90'),
        lambda: gmlan.initiate_operation(0x02),
        lambda: gmlan.security_access('1'),
        lambda: gmlan.read_did('B0'),
        gmlan.read_dtcs,
        lambda: gmlan.raw_request('1A 42'),  # An identifier the ECU does not have: a negative response
    ):
        call()
        while gmlan.busy:
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.05)
    await shot('gmlan', 0.4)
    gmlan.toggle_tester_present()
    simulator.stop()
    ecu_session.stop()
    manager.remove_connection(len(manager.connections) - 1)
    window.setProperty('selectedIndex', 0)


async def j1850_scenario():
    """The J1850 / Class 2 page reading PIDs, the VIN and trouble codes over a GM Class 2 (SAE J1850 VPW) bus,
    through a simulated ELM327 adapter on a local socket (no hardware)."""
    import socket as _socket
    import threading as _threading

    class _VpwAdapter:
        """A minimal ELM327 (J1850 VPW) adapter behind a TCP socket: answers AT commands, monitors with AT MA,
        and prints the configured response for a data request."""

        def __init__(self):
            self.echo = True
            self.monitoring = False
            self.responses = {}
            self._server = _socket.create_server(('127.0.0.1', 0))
            self.url = f'socket://127.0.0.1:{self._server.getsockname()[1]}'
            _threading.Thread(target=self._serve, daemon=True).start()

        def _serve(self):
            try:
                self._conn, _ = self._server.accept()
            except OSError:
                return
            line = ''
            while True:
                try:
                    data = self._conn.recv(4096)
                except OSError:
                    return
                if not data:
                    return
                for char in data.decode('ascii'):
                    if self.monitoring:
                        self.monitoring = False
                        self._conn.sendall(b'\r>')
                    elif char == '\r':
                        self._handle(line.replace(' ', '').upper())
                        line = ''
                    else:
                        line += char

        def _handle(self, command):
            if self.echo:
                self._conn.sendall((command + '\r').encode('ascii'))
            if command == 'ATZ':
                self.echo = True
                self._conn.sendall(b'\rELM327 v1.5\r\r>')
            elif command == 'ATE0':
                self.echo = False
                self._conn.sendall(b'OK\r\r>')
            elif command == 'ATMA':
                self.monitoring = True
            elif command.startswith(('AT', 'ST')):
                self._conn.sendall(b'OK\r\r>')
            else:
                lines = self.responses.get(command, ['NO DATA'])
                self._conn.sendall((''.join(line + '\r' for line in lines) + '\r>').encode('ascii'))

        def close(self):
            if hasattr(self, '_conn'):
                self._conn.close()
            self._server.close()

    def vin_line(vin):
        return '48 6B 10 49 02 ' + ' '.join(f'{byte:02X}' for byte in vin.encode('ascii'))

    adapter = _VpwAdapter()
    adapter.responses['010C'] = ['48 6B 10 41 0C 0C 6B']  # Engine speed
    adapter.responses['0105'] = ['48 6B 10 41 05 5A']  # Coolant temperature (50 °C)
    adapter.responses['03'] = ['48 6B 10 43 01 43 01 71']  # Stored codes P0143, P0171
    adapter.responses['0902'] = [vin_line('1GCEK14V5XZ100001')]
    manager.add_connection({'name': 'GM powertrain (Class 2)', 'interface': 'elm327_vpw', 'channel': adapter.url})
    connection = manager.connections[-1]
    connection.open()
    window.setProperty('selectedIndex', len(manager.connections) - 1)
    j1850 = connection.j1850
    show_page('j1850')
    for call in (lambda: j1850.read_pid('0C'), lambda: j1850.read_pid('05'), j1850.read_vin, j1850.read_dtcs):
        call()
        while j1850.busy:
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.05)
    await shot('j1850', 0.4)
    manager.remove_connection(len(manager.connections) - 1)
    window.setProperty('selectedIndex', 0)
    adapter.close()


async def gateway_scenario():
    """The bus gateway forwarding from a Powertrain to a Body virtual connection, with live counters."""
    import uuid as _uuid

    channel_a, channel_b = f'pt-{_uuid.uuid4().hex}', f'body-{_uuid.uuid4().hex}'
    manager.add_connection({'name': 'Powertrain', 'interface': 'VirtualBus', 'channel': channel_a})
    manager.add_connection({'name': 'Body', 'interface': 'VirtualBus', 'channel': channel_b})
    powertrain, body = manager.connections[-2], manager.connections[-1]
    powertrain.open()
    body.open()
    peer = can.Bus(interface='virtual', channel=channel_a)
    gateway = manager.gateway
    gateway.add_rule({'name': 'Engine data', 'source': 'Powertrain', 'destination': 'Body', 'filter': '100-2FF'})
    gateway.add_rule(
        {'source': 'Powertrain', 'destination': 'Body', 'filter': '7DF', 'new_id': '600', 'min_interval_ms': 100}
    )
    gateway.set_enabled(True)
    window.setProperty('tool', 'gateway')
    for i in range(60):
        peer.send(can.Message(arbitration_id=0x100 + (i % 0x60), is_extended_id=False, data=bytes([i % 256]) * 8))
        peer.send(can.Message(arbitration_id=0x7DF, is_extended_id=False, data=b'\x02\x01\x0d'))
        await asyncio.sleep(0.01)
    await shot('gateway', 0.4)
    gateway.set_enabled(False)
    gateway.clear_rules()
    peer.shutdown()
    powertrain.close()
    body.close()
    manager.remove_connection(manager.connections.index(body))
    manager.remove_connection(manager.connections.index(powertrain))
    window.setProperty('tool', '')


async def ethernet_scenario():
    """The Ethernet capture tool on a saved automotive-Ethernet capture: the decoded packet list, the protocol
    breakdown and the field-by-field details of a selected packet (opened by clicking a row)."""
    eth = manager.ethernet
    window.setProperty('tool', 'ethernet')
    eth.open_pcap(QUrl.fromLocalFile(str(DATA / 'automotive.pcap')))
    while eth.busy or eth.count == 0:
        await asyncio.sleep(0.02)
    # Select a SOME/IP packet so the details pane shows a full Ethernet → IP → UDP → SOME/IP dissection.
    number = next((row['number'] for row in eth.packets if row['protocol'] == 'SOME/IP'), 1)
    view = [item for item in items('EthernetView') if item.isVisible()][0]
    view.setProperty('selectedNumber', number)
    await shot('ethernet', 0.6)
    view.setProperty('selectedNumber', 0)
    eth.clear()
    window.setProperty('tool', '')


async def someip_scenario():
    """The live SOME/IP tool: services from Service Discovery and decoded messages, with a FIBEX loaded so payloads
    — including an optional/TLV struct and a union — show as named signals. Fed over loopback UDP (no real ECU)."""
    import socket as _socket
    import struct

    def message(service, method, message_type, payload=b''):
        length = 8 + len(payload)
        return struct.pack('>IIIBBBB', (service << 16) | method, length, 0x00010001, 1, 1, message_type, 0) + payload

    def ipv4_option(address, port):
        body = b'\x00' + _socket.inet_aton(address) + b'\x00\x11' + port.to_bytes(2, 'big')
        return len(body).to_bytes(2, 'big') + bytes([0x04]) + body

    def offer_entry(service, instance, minor=0):
        return (
            bytes([0x01, 0, 0, 0x10])
            + service.to_bytes(2, 'big')
            + instance.to_bytes(2, 'big')
            + bytes([1])
            + (3).to_bytes(3, 'big')
            + minor.to_bytes(4, 'big')
        )

    def sd(entries, options, flags=0xC0):
        return (
            bytes([flags, 0, 0, 0])
            + len(entries).to_bytes(4, 'big')
            + entries
            + len(options).to_bytes(4, 'big')
            + options
        )

    def tag(wire_type, data_id):
        return ((wire_type << 12) | data_id).to_bytes(2, 'big')

    someip = manager.someip
    window.setProperty('tool', 'someip')
    probe = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
    probe.bind(('127.0.0.1', 0))
    port = probe.getsockname()[1]
    probe.close()
    error = someip.open(str(port), '')
    assert not error, error
    while not someip.is_open:
        await asyncio.sleep(0.02)
    someip.load_description(QUrl.fromLocalFile(str(DATA / 'someip.fibex')))

    config_tlv = tag(1, 1) + b'\x0f\xa0' + tag(0, 2) + b'\x01'  # ConfigEvent: speed=4000, mode=1 (optional/TLV)
    reading_union = (2).to_bytes(4, 'big') + (1).to_bytes(4, 'big') + b'\x01\x2c'  # ReadingEvent union: as_count=300
    datagrams = [
        message(0xFFFF, 0x8100, 0x02, sd(offer_entry(0x1234, 0x0001), ipv4_option('192.168.0.10', 30509))),
        message(0x1234, 0x8001, 0x02, b'\x0f\xa0'),  # SpeedEvent: speed=4000
        message(0x1234, 0x8006, 0x02, config_tlv),  # ConfigEvent: optional/TLV members
        message(0x1234, 0x8005, 0x02, reading_union),  # ReadingEvent: a union
        message(0x1234, 0x0045, 0x00, b'\x02'),  # GetSpeed request
    ]
    sender = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
    for datagram in datagrams:
        sender.sendto(datagram, ('127.0.0.1', port))
        await asyncio.sleep(0.05)
    await shot('someip', 0.6)
    someip.close()
    sender.close()
    window.setProperty('tool', '')


BENCH_PROFILE = """
class BenchProfile:
    name = 'Bench ECUs'
    description = 'Seed/key and SecOC keys of the bench ECUs'

    def compute_key(self, level, seed):
        return bytes(b ^ 0xFF for b in seed)

    def secoc_key(self, pdu, data_id):
        return None


profile = BenchProfile()
"""
BENCH_KEY = bytes.fromhex('2B7E151628AED2A6ABF7158809CF4F3C')


async def security_events_scenario(connection, ecu_session):
    """The Security events page: unknown identifiers and refused security access and authentication, sent by
    another node (frames CANExplorer sends itself are not counted)."""
    connection.clear_security_events()

    def frame(can_id, data, extended=False):
        ecu_session.source.send(can.Message(arbitration_id=can_id, data=bytes(data), is_extended_id=extended))

    for _ in range(4):  # Someone trying keys: invalidKey, then exceedNumberOfAttempts
        frame(0x7E8, [0x03, 0x7F, 0x27, 0x35, 0, 0, 0, 0])
        await asyncio.sleep(0.05)
    frame(0x7E8, [0x03, 0x7F, 0x27, 0x36, 0, 0, 0, 0])
    frame(0x7E8, [0x03, 0x7F, 0x27, 0x37, 0, 0, 0, 0])
    frame(0x7E8, [0x03, 0x7F, 0x29, 0x52, 0, 0, 0, 0])  # A certificate from an untrusted issuer
    frame(0x7E8, [0x03, 0x7F, 0x22, 0x34, 0, 0, 0, 0])  # authenticationRequired
    for can_id in (0x5A0, 0x5A1, 0x6F1):
        frame(can_id, [0xDE, 0xAD, 0xBE, 0xEF])
        await asyncio.sleep(0.03)
    frame(0x18DA10F1, [0x02, 0x10, 0x03], extended=True)
    await asyncio.sleep(0.5)
    show_page('security')
    await shot('security-events', 0.8)


async def security_manager_scenario():
    """The Security Manager dialog: an unlocked key store with test certificates, a SecOC key, a UDS
    authentication key and a key server, and a loaded security profile."""
    security = manager.security
    security.store._scrypt_cost = 2**10  # A throwaway store: unlocking fast matters more than its strength
    assert security.create('docs-password', 'docs-password') == ''
    assert security.create_test_pki({'prefix': 'Bench', 'key_type': 'ec-p256', 'days': 365}) == ''
    assert security.add_secoc_key('Powertrain SecOC', BENCH_KEY.hex(), 'SecuredStatus, 0x12', '') == ''
    assert security.add_auth_key('Bench ECUs key', BENCH_KEY.hex(), 'aes-cmac') == ''
    assert security.add_key_server('OEM key server', 'https://keys.example.com/api', 'token', 'Bench CA') == ''
    profile = Path(tempfile.mkdtemp()) / 'bench_profile.py'
    profile.write_text(BENCH_PROFILE)
    assert security.load_profile(QUrl.fromLocalFile(str(profile))) == ''
    dialog = items('SecurityManagerDialog')[0]
    window.resize(1440, 1300)
    await asyncio.sleep(1.0)  # Rendered at the new size before the dialog opens
    dialog.open()
    await shot('security-manager', 1.2)
    dialog.close()
    window.resize(1440, 900)
    await asyncio.sleep(0.5)


async def xcp_flash_shot(xcp):
    """The XCP page's Flash programming section after programming an image into the simulated slave's flash."""
    from can_explorer.core.diagnostics.flashing import FlashImage, Segment, intel_hex_text

    with tempfile.TemporaryDirectory() as directory:
        firmware = Path(directory) / 'application.hex'
        image = FlashImage([Segment(0x8000, bytes(range(256)) * 16), Segment(0xC000, b'\xa5' * 1024)])
        firmware.write_text(intel_hex_text(image))
        assert xcp.load_image(QUrl.fromLocalFile(str(firmware))) == ''
    assert xcp.program({'erase': 'sectors', 'verify': True, 'reset': False}) == ''
    while xcp.busy or xcp.flashing:
        await asyncio.sleep(0.05)
    view = [view for view in items('XcpView') if view.isVisible()][0]
    section = _section(view, 'Flash programming')
    for child in section.findChildren(QObject):
        if 'CheckBox' in child.metaObject().className() and child.property('text') == 'Reset the ECU afterwards':
            child.setProperty('checked', False)  # As programmed: the page stays connected for the picture
    flickable = section.parentItem()
    while flickable is not None and 'Flickable' not in flickable.metaObject().className():
        flickable = flickable.parentItem()
    if flickable is not None:
        content = flickable.property('contentItem')
        flickable.setProperty('contentY', max(0.0, section.mapToItem(content, QPointF(0, 0)).y() - 8))
    await shot('xcp-flash', 0.6)
    if flickable is not None:
        flickable.setProperty('contentY', 0.0)


def _section(view, title: str):
    for child in view.findChildren(QObject):
        try:
            if child.property('title') == title and 'Section' in child.metaObject().className():
                return child
        except RuntimeError:
            continue
    raise LookupError(title)


async def authentication_scenario(connection, ecu):
    """The Diagnostics view's Authentication section after a bidirectional challenge-response."""
    from can_explorer.core.diagnostics import uds_auth

    ecu.server.authentication = uds_auth.AuthenticationServer(
        [], challenge_response=uds_auth.symmetric_challenge_response(BENCH_KEY, 'aes-cmac')
    )
    diagnostics = connection.diagnostics
    diagnostics.clear_history()
    diagnostics.authentication_configuration()
    await wait_idle(diagnostics)
    error = diagnostics.authenticate_challenge_response({'source': 'Bench ECUs key', 'bidirectional': True})
    assert not error, error
    await wait_idle(diagnostics)
    show_page('diagnostics')
    await asyncio.sleep(0.3)
    view = [view for view in items('DiagnosticsView') if view.isVisible()][0]
    section = _section(view, 'Authentication')
    for box in section.findChildren(QObject):
        if 'ComboBox' in box.metaObject().className() and box.property('count') == 2:
            box.setProperty('currentIndex', 1)  # Challenge-response
            break
    for child in section.findChildren(QObject):
        if 'CheckBox' in child.metaObject().className() and child.property('text') == 'Bidirectional':
            child.setProperty('checked', True)
    flickable = section.parentItem()
    while flickable is not None and 'Flickable' not in flickable.metaObject().className():
        flickable = flickable.parentItem()
    if flickable is not None:
        content = flickable.property('contentItem')
        flickable.setProperty('contentY', max(0.0, section.mapToItem(content, QPointF(0, 0)).y() - 8))
    await shot('diagnostics-authentication', 0.6)
    if flickable is not None:
        flickable.setProperty('contentY', 0.0)
    ecu.server.authentication = None


async def restbus_scenario(connection):
    """The Restbus page sending the example database's messages, one of them excluded, with EngineData expanded:
    its values (the gear from its value table) and the coolant temperature byte made a counter."""
    restbus = connection.restbus
    restbus.set_all(True)
    restbus.set_value('EngineData', 'EngineSpeed', '850')
    restbus.set_value('EngineData', 'GearPosition', 'First')
    restbus.set_role('EngineData', 'CoolantTemp', 'counter', '', '0')
    restbus.set_enabled('VehicleSpeed', False)
    error = restbus.start()
    assert not error, error
    show_page('restbus')
    await asyncio.sleep(0.2)
    view = [view for view in items('RestbusView') if view.isVisible()][0]
    view.setProperty('expanded', {'EngineData': True})
    await shot('restbus', 1.0)
    view.setProperty('expanded', {})
    restbus.stop()
    restbus.set_role('EngineData', 'CoolantTemp', 'value', '', '0')
    restbus.set_all(False)


async def filter_scenario(connection):
    """A display filter in the top bar, on the trace."""
    connection.set_filter('100-1FF')
    bar = items('TopBar')[0]
    for field in bar.findChildren(QObject):
        if 'TextField' in field.metaObject().className() and 'Filter:' in str(field.property('placeholderText')):
            field.setProperty('text', '100-1FF')
    for find_bar in items('TraceFindBar'):  # The search of the trace-search screenshot
        for field in find_bar.findChildren(QObject):
            if 'TextField' in field.metaObject().className():
                field.setProperty('text', '')
    show_page('trace')
    await shot('filters', 0.6)
    connection.set_filter('')
    for field in bar.findChildren(QObject):
        if 'TextField' in field.metaObject().className() and field.property('text') == '100-1FF':
            field.setProperty('text', '')


async def map_scenario():
    """A replayed one-minute drive with its GPS track: the Video & map page without a video, the track drawn without
    map tiles (they are off by default)."""
    import cantools

    database = cantools.database.load_file(str(EXAMPLES / 'vehicle.dbc'))
    engine, vehicle = database.get_message_by_name('EngineData'), database.get_message_by_name('VehicleSpeed')
    directory = Path(tempfile.mkdtemp())
    log, track = directory / 'drive.blf', directory / 'drive.gpx'
    start, duration = time.time() - 120, 60.0
    points = []
    with can.Logger(str(log)) as writer:
        for i in range(int(duration * 10) + 1):  # 10 Hz
            t = i / 10
            speed = 48 + 14 * math.sin(t / 9)  # km/h
            data = engine.encode({'EngineSpeed': 900 + speed * 28, 'CoolantTemp': 88, 'GearPosition': 3})
            writer.on_message_received(can.Message(timestamp=start + t, arbitration_id=engine.frame_id, data=data))
            data = vehicle.encode({'WheelSpeed': speed})
            writer.on_message_received(
                can.Message(timestamp=start + t, arbitration_id=vehicle.frame_id, is_extended_id=True, data=data)
            )
    lat, lon = 48.13740, 11.57550  # A drive through Munich: about 800 m in a curve
    for i in range(int(duration) + 1):
        heading = math.radians(60 + 110 * i / duration)
        step = (48 + 14 * math.sin(i / 9)) / 3.6  # Metres in one second
        lat += step * math.cos(heading) / 111_320
        lon += step * math.sin(heading) / (111_320 * math.cos(math.radians(lat)))
        stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(start + i))
        points.append(f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}"><time>{stamp}</time></trkpt>')
    track.write_text(
        '<gpx xmlns="http://www.topografix.com/GPX/1/1" version="1.1"><trk><name>Test drive</name><trkseg>'
        + ''.join(points)
        + '</trkseg></trk></gpx>'
    )
    manager.open_log_file(QUrl.fromLocalFile(str(log)), 'Raw', 4.0)
    replayed = manager.connections[-1]
    show_page('media')  # Laid out first, so the map fits the track when it is attached
    await asyncio.sleep(0.8)
    replayed.media.refresh()
    error = replayed.media.attach_gps(QUrl.fromLocalFile(str(track)))
    assert not error, error
    await asyncio.sleep(6.0)  # Some way into the drive
    replayed.replay.set_paused(True)
    await shot('video-and-map', 1.0)
    replayed.media.detach_gps()
    manager.remove_connection(len(manager.connections) - 1)


async def panel_builder_scenario(connection):
    """The panel builder: an engine panel laid out, the gauge selected; then its preview on the running simulation."""
    builder = connection.panel_builder
    builder.new_panel()
    builder.set_panel('Engine bench', 720, 420)
    gauge = builder.add('gauge', 16, 16)
    builder.update(
        gauge, {'label': 'Engine speed', 'source': 'signal:EngineData.EngineSpeed', 'max': 4000, 'warn': 3500}
    )
    trend = builder.add('trend', 240, 16)
    builder.update(
        trend, {'label': 'Coolant', 'source': 'signal:EngineData.CoolantTemp', 'min': 60, 'max': 110, 'seconds': 20}
    )
    builder.resize(trend, 440, 144)
    lamp = builder.add('lamp', 240, 176)
    builder.update(lamp, {'label': 'Ignition', 'source': 'variable:ignition'})
    value = builder.add('value', 448, 176)
    builder.update(value, {'label': 'Vehicle speed', 'source': 'signal:VehicleSpeed.WheelSpeed'})
    switch = builder.add('switch', 16, 240)
    builder.update(switch, {'label': 'Ignition', 'variable': 'ignition'})
    slider = builder.add('slider', 16, 296)
    builder.update(slider, {'label': 'Target speed', 'variable': 'target_speed', 'min': 800, 'max': 4000, 'step': 100})
    button = builder.add('button', 240, 240)
    builder.update(button, {'label': 'Request vehicle speed', 'action': 'raw', 'id': '7DF', 'data': '02 01 0D'})
    builder.resize(button, 208, 40)
    builder.select(gauge)
    view = [view for view in items('SimulationView') if view.isVisible()][0]
    dialog = [o for o in view.findChildren(QObject) if o.metaObject().className().startswith('PanelBuilderDialog')][0]
    dialog.open()
    await shot('panel-builder', 0.8)
    from PyQt6.QtQuick import QQuickItem

    stack, tabs = [sip.cast(dialog.property('contentItem'), QQuickItem)], None
    while stack and tabs is None:
        item = stack.pop()
        if 'TabBar' in item.metaObject().className() and item.property('count') == 2:
            tabs = item
        stack.extend(item.childItems())
    tabs.setProperty('currentIndex', 1)
    await shot('panel-builder-preview', 1.5)
    tabs.setProperty('currentIndex', 0)
    dialog.close()
    builder.new_panel()


async def flexray_scenario():
    """The FlexRay tool on a simulated cluster, named and decoded with its ARXML description (with PDUs and update
    bits), sending a frame of its own in slot 12; then the schedule and bus check."""
    fr = manager.flexray
    assert fr.load_database(QUrl.fromLocalFile(str(DATA / 'flexray_pdus.arxml'))) == ''
    assert fr.start_simulation(0) == ''
    assert fr.transmit_definition(0, {'EngineSpeed': '2400', 'GearPosition': '2', 'OilPressure': '35.5'}, '') == ''
    window.setProperty('tool', 'flexray')
    await asyncio.sleep(2.0)
    fr.stop()
    await shot('flexray', 0.6)
    window.setProperty('tool', '')
    fr.clear()


async def scenario():
    OUT.mkdir(parents=True, exist_ok=True)
    await shot('welcome', 0.5)

    dialog = items('NewConnectionDialog')[0]
    dialog.open()
    await shot('new-connection')
    dialog.close()

    # CAN connection with the example simulation as traffic source
    channel = f'docs-{uuid.uuid4().hex[:6]}'
    manager.add_connection({'name': 'Vehicle', 'interface': 'VirtualBus', 'channel': channel})
    connection = manager.connections[0]
    connection.open()
    connection.load_database(QUrl.fromLocalFile(str(EXAMPLES / 'vehicle.dbc')))
    simulation = connection.simulation
    simulation.load_script(QUrl.fromLocalFile(str(EXAMPLES / 'engine_simulation.py')))
    simulation.add_panel(QUrl.fromLocalFile(str(EXAMPLES / 'engine_panel.qml')))
    simulation.start()
    simulation.panel.set_variable('ignition', True)
    simulation.panel.set_variable('target_speed', 2400)
    recording = Path(tempfile.mkdtemp()) / 'vehicle.blf'
    connection.start_recording(QUrl.fromLocalFile(str(recording)))
    connection.track_signal('EngineData', 'EngineSpeed', 'rpm')
    connection.track_signal('VehicleSpeed', 'WheelSpeed', 'km/h')
    connection.track_signal('EngineData', 'CoolantTemp', 'degC')
    await asyncio.sleep(1.5)
    simulation.panel.set_variable('target_speed', 3600)
    await asyncio.sleep(1.5)

    ecu_session = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu_session.start()
    ecu = UdsEcuSimulator(
        ecu_session,
        server=UdsServer(dids={0xF100: bytes([0x0F, 0xA0, 90, 2]), 0xF190: b'WDB1234567890ABCD', 0x123: bytes(4)}),
    )
    ecu.start()

    connection.stop_recording()
    show_page('dashboard')
    await shot('dashboard', 1.0)
    show_page('trace')
    await shot('trace')

    # Searching the trace and bookmarking the result, through the find bar's functions (QTest key presses would
    # process events inside this coroutine, which qasync does not allow)
    connection.set_paused(True)
    find_bar = [bar for bar in items('TraceFindBar') if bar.isVisible()][0]
    field = [child for child in find_bar.childItems() if 'TextField' in child.metaObject().className()][0]
    field.setProperty('text', 'EngineData.EngineSpeed > 3500')
    QMetaObject.invokeMethod(find_bar, 'focusSearch')
    QMetaObject.invokeMethod(find_bar, 'find', Q_ARG('QVariant', True))
    await asyncio.sleep(0.4)
    QMetaObject.invokeMethod(find_bar, 'toggleBookmarks')
    await shot('trace-search')
    view = [view for view in items('ConnectionView') if view.isVisible()][0]
    record_dialog = [o for o in view.findChildren(QObject) if o.metaObject().className().startswith('RecordDialog')][0]
    record_dialog.open()
    await shot('record-dialog')
    record_dialog.close()
    await mcp_scenario(connection, view)
    await mqtt_scenario(connection, view)
    connection.set_paused(False)
    show_page('overview')
    connection.overview.sort_by(3)
    connection.overview.sort_by(3)  # Count, descending
    await shot('overview')
    show_page('signals')
    # Engine and vehicle speed in one chart, a zoomed range and both cursors
    plot_view = connection.plot_view
    plot_view.move_to_chart('VehicleSpeed.WheelSpeed', 0)
    plot_view.fit_all()
    start, end = plot_view.time_range()
    plot_view.set_cursor(0, start + (end - start) * 0.3)
    plot_view.set_cursor(1, start + (end - start) * 0.75)
    await shot('signals', 1.0)
    plot_view.clear_cursors()
    plot_view.follow_live()
    show_page('simulation')
    await shot('simulation')
    await panel_builder_scenario(connection)
    await restbus_scenario(connection)
    await filter_scenario(connection)
    await security_events_scenario(connection, ecu_session)
    await security_manager_scenario()

    diagnostics = connection.diagnostics
    connection.load_database(QUrl.fromLocalFile(str(DATA / 'example.cdd')))
    for start in (
        lambda: diagnostics.session_control(3),
        lambda: diagnostics.read_did('F100'),
        lambda: diagnostics.read_did('F190'),
        lambda: diagnostics.read_dtcs('FF'),
        lambda: diagnostics.read_did('1234'),
    ):
        start()
        await wait_idle(diagnostics)
    show_page('diagnostics')
    await shot('diagnostics')
    await authentication_scenario(connection, ecu)
    # UDS discovery: scanning a range of data identifiers on the simulated ECU
    scan = connection.uds_scan
    scan.start({'kind': 'dids', 'start': 'F180', 'end': 'F1A0', 'timeout_ms': 150})
    while scan.running:
        await asyncio.sleep(0.05)
    show_page('uds-scan')
    await shot('uds-scan')
    # Flashing the example firmware into the simulated ECU
    flashing = connection.flashing
    flashing.load_file(QUrl.fromLocalFile(str(ROOT / 'examples' / 'flashing' / 'firmware.hex')), '')
    flashing.start({})  # The options of the form
    while flashing.running:
        await asyncio.sleep(0.05)
    show_page('flash')
    await shot('flashing')
    # Test automation: the example tests against the simulation
    tests = connection.tests
    tests.load_script(QUrl.fromLocalFile(str(ROOT / 'examples' / 'testing' / 'vehicle_tests.py')))
    ecu.stop()  # The diagnostics test is skipped without an ECU
    tests.run_selected()
    while tests.running:
        await asyncio.sleep(0.1)
    tests.show_case('EngineTests.speed_follows_the_target')
    show_page('tests')
    await shot('tests')

    simulation.stop()
    ecu_session.stop()

    # Replaying the recording on the bus, and as a log file
    simulation.panel.set_variable('ignition', False)
    connection.clear()
    assert connection.bus_replay.start(QUrl.fromLocalFile(str(recording)), 1.0, True, '') == ''
    show_page('trace')
    await shot('bus-replay', 1.5)
    connection.bus_replay.dismiss()
    manager.open_log_file(QUrl.fromLocalFile(str(recording)), 'Raw', 1.0)
    await asyncio.sleep(1.2)
    manager.connections[-1].replay.set_paused(True)
    await shot('replay')
    manager.remove_connection(len(manager.connections) - 1)
    await map_scenario()

    # LIN connection with simulated slaves
    lin_channel = f'docs-lin-{uuid.uuid4().hex[:6]}'
    manager.add_connection({'name': 'Body LIN', 'interface': 'VirtualBus', 'channel': lin_channel, 'bus': 'LIN'})
    lin = manager.connections[1]
    lin.open()
    lin.load_database(QUrl.fromLocalFile(str(DATA / 'example.ldf')))
    slaves = BusSession(LiveSource(BusConfig('virtual', lin_channel, bus_type='LIN')))
    slaves.start()
    counter = iter(range(10**6))
    simulator = LinSlaveSimulator(
        slaves, {0x10: lambda: bytes([next(counter) % 200, 0x2C, 0x01]), 0x20: bytes([0x42])}, server=UdsServer()
    )
    lin.set_master_signal('SeatHeating', 'High')
    lin.start_schedule('NormalTable')
    await asyncio.sleep(1.0)
    show_page('trace')
    await shot('lin-trace')
    show_page('lin')
    await shot('lin-schedule')
    # The vehicle bus and the LIN bus on one timeline
    simulation.start()
    await asyncio.sleep(1.0)
    manager.multi_bus.set_selected('Vehicle', True)
    manager.multi_bus.set_selected('Body LIN', True)
    window.setProperty('tool', 'multi-bus')
    await shot('multi-bus', 0.8)
    window.setProperty('tool', '')
    simulation.stop()
    lin.stop_schedule()
    simulator.close()
    slaves.stop()

    # J1939 network with an engine reporting trouble codes, a transmission, brakes and a node without a claim
    truck_channel = f'docs-j1939-{uuid.uuid4().hex[:6]}'
    manager.add_connection({'name': 'Truck', 'interface': 'VirtualBus', 'channel': truck_channel, 'protocol': 'J1939'})
    truck = manager.connections[-1]
    truck.open()
    ecus = BusSession(LiveSource(BusConfig('virtual', truck_channel)))
    ecus.start()
    ecu_sender = J1939Sender(ecus)
    names = {0x00: (0, 0, 123, 4567), 0x03: (3, 0, 123, 812), 0x0B: (11, 0, 68, 99001), 0x17: (23, 1, 274, 51)}
    for address, (function, instance, manufacturer, identity) in names.items():
        name = J1939Name((1 << 63) | (function << 40) | (instance << 35) | (manufacturer << 21) | identity)
        await ecu_sender.send(PGN_ADDRESS_CLAIMED, name.to_bytes(), source=address, priority=6)
    await ecu_sender.send(PGN_ADDRESS_CLAIMED, J1939Name((1 << 63) | (23 << 40) | (274 << 21) | 52).to_bytes(), 0xFE)
    for _ in range(5):
        await ecu_sender.send(0xF004, bytes([0xF0, 0x7D, 0x7D, 0x60, 0x3B, 0x00, 0xF0, 0x7D]), source=0x00, priority=3)
        await ecu_sender.send(0xF005, bytes([0x7D, 0x00, 0x00, 0x7D, 0x03, 0xFF, 0xFF, 0xFF]), source=0x03, priority=3)
        await ecu_sender.send(0xFEBF, bytes(8), source=0x0B)
        await ecu_sender.send(0xFEF1, bytes([0xFF, 0x00, 0x50, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]), source=0x21)
        await asyncio.sleep(0.05)
    dm1 = encode_dm([Dtc(110, 0, 3), Dtc(100, 1, 1)], {'MIL': 'on', 'AWL': 'on'})
    await ecu_sender.send(PGN_DM1, dm1, source=0x00)  # 10 bytes: BAM
    await ecu_sender.send(PGN_DM2, encode_dm([Dtc(190, 2, 4), Dtc(94, 18, 1), Dtc(3216, 16, 2)]), source=0x00)
    await ecu_sender.send(PGN_DM1, encode_dm([Dtc(521, 31, 1)], {'AWL': 'on'}), source=0x0B)
    truck.j1939.request_address_claims()
    show_page('j1939')
    await asyncio.sleep(0.7)
    [page for page in items('J1939View') if page.isVisible()][0].setProperty('selected', 0)
    await shot('j1939', 0.6)
    show_page('trace')  # The frames decoded as J1939 in the trace
    await shot('protocol-decoding', 0.6)
    ecus.stop()

    # CANopen network: two simulated I/O modules
    machine_channel = f'docs-canopen-{uuid.uuid4().hex[:6]}'
    manager.add_connection(
        {'name': 'Machine', 'interface': 'VirtualBus', 'channel': machine_channel, 'protocol': 'CANopen'}
    )
    machine = manager.connections[-1]
    machine.open()
    slaves = BusSession(LiveSource(BusConfig('virtual', machine_channel)))
    slaves.start()
    eds = ROOT / 'examples' / 'canopen' / 'io_module.eds'
    modules = [CanOpenNodeSimulator(slaves, node_id, ObjectDictionary.from_file(eds), 200) for node_id in (5, 6, 12)]
    for module in modules:
        module.start()
    modules[0].set_value(0x6401, 1, 2471)
    modules[0].set_value(0x6000, 1, 0b10110001)
    canopen = machine.canopen
    canopen.load_dictionary(QUrl.fromLocalFile(str(eds)))
    canopen.set_node(5)
    await asyncio.sleep(0.3)
    canopen.nmt(0x01, True)
    canopen.set_node(12)
    canopen.nmt(0x02, False)
    canopen.set_node(5)
    modules[1].emergency(0x4210, 0x09, b'\x5a')
    modules[1].emergency(0x0000, 0x00)
    modules[1].emergency(0x8130, 0x11)
    for start in (
        lambda: canopen.sdo_read('1018', '04'),
        lambda: canopen.sdo_read('1008', '00'),
        lambda: canopen.sdo_write('1017', '00', '200'),
        lambda: canopen.sdo_write('1000', '00', '0'),
        lambda: canopen.sdo_read('2000', '00'),
    ):
        start()
        while canopen.busy:
            await asyncio.sleep(0.02)
    show_page('canopen')
    await asyncio.sleep(0.7)
    await shot('canopen')
    tabs = [tab for tab in items('TabBar') if hasattr(tab, 'isVisible') and tab.isVisible()][0]
    tabs.setProperty('currentIndex', 1)
    canopen.send_sync()
    await shot('canopen-pdos', 0.7)
    for module in modules:
        module.stop()
    slaves.stop()

    # Comparing the recording with a variant: lower engine speed after 2 s, vehicle speed every 2nd frame, one more ID
    variant = recording.with_name('vehicle_variant.asc')
    with can.LogReader(str(recording)) as reader, can.Logger(str(variant)) as writer:
        first = None
        count = 0
        for msg in reader:
            first = msg.timestamp if first is None else first
            if msg.arbitration_id == 0x100 and msg.timestamp - first > 2.0:
                raw = int.from_bytes(msg.data[:2], 'little') * 9 // 10
                msg.data[:2] = raw.to_bytes(2, 'little')
            if msg.is_extended_id:
                count += 1
                if count % 2:
                    continue
            writer.on_message_received(msg)
            if msg.arbitration_id == 0x100 and count % 50 == 0:
                writer.on_message_received(
                    can.Message(timestamp=msg.timestamp, arbitration_id=0x7DF, is_extended_id=False, data=[2, 1, 0x0D])
                )
    compare_tool = manager.compare
    compare_tool.open_file('a', QUrl.fromLocalFile(str(recording)))
    compare_tool.open_file('b', QUrl.fromLocalFile(str(variant)))
    compare_tool.load_database(QUrl.fromLocalFile(str(EXAMPLES / 'vehicle.dbc')))
    while compare_tool.busy or not compare_tool.has_result:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)
    while compare_tool.busy:
        await asyncio.sleep(0.05)
    window.setProperty('tool', 'compare')
    await shot('compare')
    compare_tabs = [tab for tab in items('TabBar') if hasattr(tab, 'isVisible') and tab.isVisible()][0]
    compare_tabs.setProperty('currentIndex', 1)
    await shot('compare-signals')
    window.setProperty('tool', '')

    await ethercat_scenario()
    await physical_io_scenario()
    await doip_scenario()
    await xcp_scenario()
    await gmlan_scenario()
    await obd_scenario()
    await j1850_scenario()
    await gateway_scenario()
    await someip_scenario()
    await ethernet_scenario()
    await flexray_scenario()

    await reverse_engineering_scenario()

    # Bus health: ten minutes of a bus with rising error counters, an error passive period and a bus off
    health = connection.health
    health.reset()
    now = time.time()
    for second in range(600):
        stamp = now - 600 + second
        load = 0.32 + 0.08 * math.sin(second / 40) + (0.15 if 300 <= second < 420 else 0)
        if 240 <= second < 420 and second % 6 == 0:
            tec = min(255, (second - 240) * 1)
            classes = ERR_PROT | ERR_CNT | (ERR_CRTL if tec >= 96 else 0)
            problem = 0x20 if tec >= 128 else 0x08 if tec >= 96 else 0
            health.on_message(error_frame(stamp, classes, [0, problem, 0x04 | 0x80, 0, 0, 0, tec, 3]))
        if second == 420:
            health.on_message(error_frame(stamp, ERR_BUSOFF | ERR_CNT, [0, 0, 0, 0, 0, 0, 255, 3]))
        if second == 440:
            health.on_message(error_frame(stamp, ERR_RESTARTED | ERR_CNT, [0, 0x40, 0, 0, 0, 0, 0, 0]))
        if 420 <= second < 440:
            load = 0.0
        health.sample(stamp, load * 2000, 40, load, None)
    connection.bus_health.set_window(600)
    window.setProperty('selectedIndex', 0)  # The Vehicle connection
    show_page('health')
    await shot('bus-health', 0.8)

    # The command palette
    palette = [
        item for item in window.findChildren(QObject) if item.metaObject().className().startswith('CommandPalette')
    ][0]
    QMetaObject.invokeMethod(palette, 'open')
    await asyncio.sleep(0.3)
    field = [child for child in palette.findChildren(QObject) if 'TextField' in child.metaObject().className()][0]
    field.setProperty('text', 'con')
    await shot('command-palette', 0.5)
    QMetaObject.invokeMethod(palette, 'close')

    # The update dialog, with a sample release (the screenshots cannot wait for a real one): the next minor version
    # after this one, so it is newer whatever the version
    major, minor = (int(part) for part in __version__.split('.')[:2])
    sample = f'{major}.{minor + 1}.0'
    update_controller = manager.updates
    update_controller._release = updates.Release(
        sample,
        f'v{sample}',
        f'CANExplorer {sample}',
        '## Added\n\n- **Signal plots**: markers for trace bookmarks\n- **J1939**: DM4 freeze frames\n\n'
        '## Fixed\n\n- Replays of BLF files with CAN FD frames on Windows',
        f'https://github.com/AKJ7/CANExplorer/releases/tag/v{sample}',
        False,
        datetime.date.today().isoformat(),
        {f'CANExplorer-{sample}-linux-{updates.machine()}.AppImage': '', 'SHA256SUMS.txt': ''},
    )
    update_controller._kind = updates.APPIMAGE  # As installed from the AppImage, which can update itself
    update_controller._set_state('available')
    update_dialog = items('UpdateDialog')[0]
    update_dialog.open()
    await shot('update', 0.6)
    update_dialog.close()
    update_controller._release = None
    update_controller._set_state('idle')

    for name, dialog_name in (('convert-database', 'ConvertDatabaseDialog'), ('preferences', 'PreferencesDialog')):
        dialog = items(dialog_name)[0]
        dialog.open()
        await shot(name)
        dialog.close()

    # Database editor, on a copy of the example database
    database = Path(tempfile.mkdtemp()) / 'vehicle.dbc'
    database.write_bytes((EXAMPLES / 'vehicle.dbc').read_bytes())
    editor = manager.database_editor
    editor.open_path(str(database))
    editor.select_message('EngineData')
    editor.select_signal('CoolantTemp')
    window.setProperty('tool', 'database-editor')
    await shot('database-editor')
    # The whole editor with the bit layout, a Motorola signal overlapping another one
    editor.update_signal({'byte_order': 'big_endian', 'start': 19, 'length': 12})
    window.resize(1440, 1400)
    await shot('database-editor-layout')
    window.resize(1440, 900)
    # A LIN database
    lin_database = Path(tempfile.mkdtemp()) / 'body.ldf'
    lin_database.write_bytes((DATA / 'full.ldf').read_bytes())
    editor.new_database()
    editor.open_path(str(lin_database))
    editor.select_message('Door_Frm1')
    editor.select_signal('Temperature')
    await shot('database-editor-lin')
    window.setProperty('tool', '')

    manager.close_all()
    if warnings:
        print('QML warnings:', warnings, file=sys.stderr)
    app.quit()


async def main():
    failed = False

    async def guarded():
        nonlocal failed
        try:
            await scenario()
        except BaseException:
            traceback.print_exc()
            failed = True
            app.quit()

    asyncio.ensure_future(guarded())
    closed = asyncio.Event()
    app.aboutToQuit.connect(closed.set)
    await closed.wait()
    return failed


if __name__ == '__main__':
    os.chdir(ROOT)
    with loop:
        sys.exit(1 if loop.run_until_complete(main()) or warnings else 0)
