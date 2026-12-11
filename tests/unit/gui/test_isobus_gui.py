"""The ISOBUS page: object pools found in the trace, opened from a file, drawn and saved, and the page rendered."""

import uuid
from pathlib import Path

import can
import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QUrl

from can_explorer.gui.application_metadata import ApplicationMetadata
from can_explorer.gui.connection_manager import ConnectionManager
from can_explorer.gui.help import HelpController
from can_explorer.main_application import create_qml_engine
from tests.unit.core.protocols.test_isobus_decoder import _etp, _frame
from tests.unit.waiting import wait_until

DATA = Path(__file__).resolve().parents[2] / 'data' / 'isobus'


@pytest.fixture
def window(qapp):
    warnings = []
    manager = ConnectionManager(parent=qapp)
    engine = create_qml_engine(
        {
            'metadata': ApplicationMetadata(parent=qapp),
            'connectionManager': manager,
            'helpController': HelpController(parent=qapp),
        },
        lambda errors: warnings.extend(error.toString() for error in errors),
    )
    yield engine, manager, warnings
    while manager.connections:
        manager.remove_connection(0)
    for root in engine.rootObjects():
        root.deleteLater()
    engine.deleteLater()
    manager.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


def _connection_view(engine):
    from PyQt6 import sip
    from PyQt6.QtQuick import QQuickWindow

    stack = [sip.cast(engine.rootObjects()[0], QQuickWindow).contentItem()]
    while not stack[-1].metaObject().className().startswith('ConnectionView'):
        item = stack.pop()
        stack.extend(item.childItems())
    return stack[-1]


async def test_pools_from_the_trace_and_files(window, qapp, qtbot, tmp_path):
    engine, manager, warnings = window
    channel = f'isobus-{uuid.uuid4().hex}'
    manager.add_connection({'name': 'Tractor', 'interface': 'VirtualBus', 'channel': channel, 'protocol': 'ISOBUS'})
    connection = manager.connections[-1]
    isobus = connection.isobus
    assert isobus.active and connection.j1939.active
    pool = (DATA / 'seeder.iop').read_bytes()
    frames = _etp(b'\x11' + pool, 0xE700, 0x80, 0x26)
    frames.append(_frame(0xE700, [0x12, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF], 0x80, 0x26))
    connection.open()
    with can.Bus(interface='virtual', channel=channel) as bus:
        for frame in frames:
            bus.send(frame)
    assert await wait_until(lambda: connection.session.trace.total >= len(frames), pump=qapp.processEvents)

    assert isobus.scan() == f'1 transfer(s) in {len(frames)} frames'
    assert isobus.pools[0]['kind'] == 'vt' and isobus.selected == 0
    assert isobus.note == '206 objects'
    assert isobus.rows[0]['type'] == 'WorkingSet'
    [mask] = [row for row in isobus.masks if row['label'] == '1000 DataMask']
    assert isobus.draw(mask['id']) == '' and isobus.drawing.endswith('.svg')
    saved = tmp_path / 'seeder.iop'
    assert isobus.save(QUrl.fromLocalFile(str(saved))) == ''
    assert saved.read_bytes() == pool

    assert isobus.open_file(QUrl.fromLocalFile(str(DATA / 'sprayer.ddop'))) == ''
    assert isobus.pools[-1]['kind'] == 'ddop' and isobus.selected == 1 and isobus.masks == []
    assert isobus.rows[1]['detail'].startswith('"Sprayer"')
    assert 'Select an object pool' in isobus.draw(1)
    assert isobus.scan().startswith('1 transfer(s)')  # The file stays
    assert [row['kind'] for row in isobus.pools] == ['ddop', 'vt']
    assert 'Could not read' in isobus.open_file(QUrl.fromLocalFile(str(tmp_path / 'missing.iop')))

    # Upload the object pool to a simulated VT as a working set
    from can_explorer.core.bus.session import BusSession
    from can_explorer.core.bus.sources import BusConfig, LiveSource
    from tests.unit.core.networks.test_isobus_vt_client import SimulatedVt

    isobus.select(0)  # The DDOP
    assert 'Select a VT object pool' in isobus.upload_to_vt()
    isobus.select(1)
    vt_session = BusSession(LiveSource(BusConfig('virtual', channel)))
    vt_session.start()
    vt = SimulatedVt(vt_session)
    try:
        assert isobus.upload_to_vt() == '' and isobus.upload_state == 'uploading'
        assert await wait_until(lambda: isobus.upload_state == 'connected', timeout=10, pump=qapp.processEvents)
        assert vt.decoder.pools[-1].data == pool
        isobus.stop_working_set()
        assert isobus.upload_state == ''
    finally:
        vt.close()
        vt_session.stop()

    view = _connection_view(engine)
    pages = [page['key'] for page in view.property('pages').toVariant()]
    assert 'j1939' in pages and 'isobus' in pages
    for page in ('isobus', 'j1939'):
        view.setProperty('page', page)
        qtbot.wait(50)
    assert warnings == []


def test_rvc_connections_have_the_j1939_page_but_not_the_isobus_page(window, qtbot):
    engine, manager, warnings = window
    manager.add_connection(
        {'name': 'RV', 'interface': 'VirtualBus', 'channel': f'rvc-{uuid.uuid4().hex}', 'protocol': 'RV-C'}
    )
    qtbot.wait(50)
    connection = manager.connections[-1]
    assert connection.j1939.active and not connection.isobus.active
    pages = [page['key'] for page in _connection_view(engine).property('pages').toVariant()]
    assert 'j1939' in pages and 'isobus' not in pages
    assert warnings == []
