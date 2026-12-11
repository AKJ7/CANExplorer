import asyncio
import uuid

import can
import pytest

from can_explorer.core.reverse.markers import Marker
from can_explorer.core.reverse.obd import response as obd_response
from can_explorer.core.reverse.synthetic import Behaviour, generate
from can_explorer.core.databases.decoding import open_signal_database
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.mcp.service import NOT_CONNECTED, CanService, SendNotAllowed, _parse_id


async def wait_until(predicate, timeout=3.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, 'Timed out waiting for condition'
        await asyncio.sleep(0.01)


@pytest.fixture
def channel():
    return f'mcp-{uuid.uuid4().hex}'


def service(channel, **options):
    source = LiveSource(BusConfig('virtual', channel, bitrate=500_000))
    svc = CanService(source, **options)
    svc.start()
    return svc


def service_unstarted(channel, **options):
    """A service whose trace is filled by dispatching frames directly (no bus), keeping their timestamps."""
    return CanService(LiveSource(BusConfig('virtual', channel, bitrate=500_000)), **options)


def test_parse_id():
    assert _parse_id('1A0') == 0x1A0 and _parse_id('0x1a0') == 0x1A0 and _parse_id(42) == 42
    with pytest.raises(ValueError):
        _parse_id('ZZ')


async def test_status_and_identifiers(channel, data_dir):
    svc = service(channel, database=open_signal_database(data_dir / 'example.dbc'))
    try:
        peer = can.Bus(interface='virtual', channel=channel)
        for i in range(10):
            peer.send(can.Message(arbitration_id=0x100, is_extended_id=False, data=bytes([i, 0x27, 0, 0, 0, 0, 0, 0])))
        peer.send(can.Message(arbitration_id=0x200, is_extended_id=False, data=bytes(3)))
        await wait_until(lambda: svc.session.trace.total == 11)
        await asyncio.sleep(0.05)

        status = svc.status()
        assert status['open'] and status['frames'] == 11 and status['identifiers'] == 2
        assert status['protocol'] == 'Raw' and status['database'].endswith('example.dbc')
        assert status['sending_allowed'] is False and status['error_frames'] == 0

        ids = svc.identifiers()
        assert [row['id'] for row in ids] == ['100', '200']
        engine = ids[0]
        assert engine['name'] == 'EngineData' and engine['count'] == 10 and engine['direction'] == 'rx'
        assert engine['cycle_ms'] is not None
        assert svc.identifiers(limit=1) == ids[:1]
        peer.shutdown()
    finally:
        svc.stop()


async def test_frames_and_decode(channel, data_dir):
    svc = service(channel, database=open_signal_database(data_dir / 'example.dbc'))
    try:
        peer = can.Bus(interface='virtual', channel=channel)
        peer.send(can.Message(arbitration_id=0x100, is_extended_id=False, data=bytes([0xA0, 0x0F, 90, 3, 0, 0, 0, 0])))
        await wait_until(lambda: svc.session.trace.total == 1)
        frames = svc.frames(limit=10)
        assert len(frames) == 1
        frame = frames[0]
        assert frame['id'] == '100' and frame['dlc'] == 8 and frame['rx'] is True
        assert frame['signals']['EngineSpeed'] == 1000.0  # 0x0FA0 * 0.25

        # decode_frame does not need traffic and does not transmit
        decoded = svc.decode_frame('100', 'A0 0F 5A 03')
        assert decoded['name'] == 'EngineData' and decoded['signals']['CoolantTemp'] == 50
        # Filter by identifier
        peer.send(can.Message(arbitration_id=0x200, is_extended_id=False, data=bytes(3)))
        await wait_until(lambda: svc.session.trace.total == 2)
        assert [f['id'] for f in svc.frames(identifier='200')] == ['200']
        peer.shutdown()
    finally:
        svc.stop()


async def test_decode_without_database(channel):
    svc = service(channel)
    try:
        assert svc.decode_frame('100', '00')['error'].startswith('No database')
        assert svc.load_database  # present
    finally:
        svc.stop()


async def test_load_database(channel, data_dir):
    svc = service(channel)
    try:
        result = svc.load_database(str(data_dir / 'example.dbc'))
        assert result['database'].endswith('example.dbc') and result['messages'] >= 2 and result['signals'] >= 2
        assert svc.status()['database'].endswith('example.dbc')
        with pytest.raises((FileNotFoundError, OSError, ValueError)):
            svc.load_database(str(data_dir / 'does_not_exist.dbc'))
    finally:
        svc.stop()


async def test_analyze(channel, data_dir):
    svc = service(channel)
    try:
        traffic = generate(
            open_signal_database(data_dir / 'reverse.dbc'),
            duration=30,
            seed=0,
            behaviours={
                'Powertrain.Checksum': Behaviour('checksum'),
                'Powertrain.Counter': Behaviour('counter'),
                'Powertrain.EngineSpeed': Behaviour('sine', period=20, amplitude=0.95),
            },
        )
        peer = can.Bus(interface='virtual', channel=channel)
        engine_frames = [m for m in traffic.messages if m.arbitration_id == 0x123]
        for message in engine_frames:
            peer.send(
                can.Message(arbitration_id=message.arbitration_id, is_extended_id=False, data=bytes(message.data))
            )
        await wait_until(lambda: svc.session.trace.total >= len(engine_frames))
        result = svc.analyze('123')
        assert result['frames'] >= 100 and result['note'] is None
        kinds = {field['field']: field['kind'] for field in result['fields']}
        assert kinds.get('123[0|8@1+]') == 'checksum'
        assert kinds.get('123[8|4@1+]') == 'counter'
        assert any(field['kind'] == 'physical' for field in result['fields'])
        # No constant fields unless asked
        assert all(field['kind'] != 'constant' for field in result['fields'])
        assert any(f['kind'] == 'constant' for f in svc.analyze('123', include_constant=True)['fields'])
        assert svc.analyze('7FF')['note'] == 'No frames for this identifier'
        peer.shutdown()
    finally:
        svc.stop()


async def _play(channel, svc, data_dir, seed=0):
    """Feed synthetic traffic of reverse.dbc (checksum, counter, Intel/Motorola values, multiplexer) onto the bus."""
    traffic = generate(
        open_signal_database(data_dir / 'reverse.dbc'),
        duration=40,
        seed=seed,
        behaviours={
            'Powertrain.Checksum': Behaviour('checksum'),
            'Powertrain.Counter': Behaviour('counter'),
            'Powertrain.EngineSpeed': Behaviour('sine', period=20, amplitude=0.95),
            'Powertrain.Torque': Behaviour('sine', period=13, amplitude=0.95),
            'Body.VehicleSpeed': Behaviour('sine', period=27, amplitude=0.95),
        },
    )
    peer = can.Bus(interface='virtual', channel=channel)
    for message in traffic.messages:
        peer.send(
            can.Message(
                arbitration_id=message.arbitration_id, is_extended_id=message.is_extended_id, data=bytes(message.data)
            )
        )
    await wait_until(lambda: svc.session.trace.total >= len(traffic.messages), timeout=10)
    return traffic, peer


def _dispatched_service(channel, data_dir, *, database=None, extra=None, seed=0):
    """A service whose trace is filled with synthetic traffic of reverse.dbc, with the synthetic timestamps kept
    (frames are dispatched directly, so a reference's times line up with the frames). `extra(message)` may yield
    additional frames to inject, e.g. an echo of a signal in another message."""
    svc = service_unstarted(channel, database=database)
    traffic = generate(
        open_signal_database(data_dir / 'reverse.dbc'),
        duration=40,
        seed=seed,
        behaviours={
            'Powertrain.Checksum': Behaviour('checksum'),
            'Powertrain.Counter': Behaviour('counter'),
            'Powertrain.EngineSpeed': Behaviour('sine', period=20, amplitude=0.95),
            'Powertrain.Torque': Behaviour('sine', period=13, amplitude=0.95),
            'Body.VehicleSpeed': Behaviour('sine', period=27, amplitude=0.95),
        },
    )
    for message in traffic.messages:
        svc.session._dispatch(message)
        if extra is not None:
            for echo in extra(message):
                svc.session._dispatch(echo)
    return svc, traffic


def test_correlate_with_a_database_signal(channel, data_dir):
    """The engine speed, echoed into another message (0x321), is found from the Powertrain.EngineSpeed signal; its
    own message 0x123 is excluded from the candidates."""

    def echo(message):
        if message.arbitration_id == 0x123:
            yield can.Message(
                timestamp=message.timestamp + 1e-4,
                arbitration_id=0x321,
                is_extended_id=False,
                data=bytes(message.data[2:4]) + bytes(6),
            )

    svc, _ = _dispatched_service(channel, data_dir, database=open_signal_database(data_dir / 'reverse.dbc'), extra=echo)
    result = svc.correlate(signal='Powertrain.EngineSpeed', max_lag=0.2)
    assert result['reference'] == 'Powertrain.EngineSpeed' and result['unit'] == 'rpm' and result['samples'] > 50
    best = result['matches'][0]
    assert best['id'] == '321' and best['field'] == '321[0|16@1+]' and best['correlation'] > 0.99
    assert all(match['id'] != '123' for match in result['matches'])  # The reference's own message is excluded
    assert svc.correlate(signal='Nope.Nope')['error'].startswith('No such signal')
    assert svc.correlate()['error'].startswith('Provide a reference')


def test_correlate_with_inline_series(channel, data_dir):
    svc, traffic = _dispatched_service(channel, data_dir)
    times = [t for t, _ in traffic.raw['Body.VehicleSpeed']]
    values = [raw * 0.01 for _, raw in traffic.raw['Body.VehicleSpeed']]
    result = svc.correlate(times=times, values=values, name='gps', unit='km/h', max_lag=0.2)
    best = result['matches'][0]
    assert best['field'] == '500[7|16@0+]' and best['correlation'] > 0.99 and abs(best['scale'] - 0.01) < 1e-4
    assert result['matches'][0]['lag_ms'] == 0.0
    assert svc.correlate(times=[1, 2], values=[1])['error']


def test_correlate_finds_a_non_byte_aligned_field(channel, data_dir):
    """Powertrain.Torque is a 12-bit signed Motorola field (39|12@0-); it is found only because correlate feeds
    the analysis's candidates, not just byte-aligned 8/16-bit ones."""
    svc, traffic = _dispatched_service(channel, data_dir)
    times = [t for t, _ in traffic.raw['Powertrain.Torque']]
    values = [raw * 0.5 for _, raw in traffic.raw['Powertrain.Torque']]
    result = svc.correlate(times=times, values=values, name='torque', unit='Nm', identifier='123', max_lag=0.2, top=12)
    match = next(m for m in result['matches'] if m['field'] == '123[39|12@0-]')  # The exact field, from the analysis
    assert match['correlation'] > 0.99 and abs(match['scale'] - 0.5) < 1e-3


async def test_promote_to_dbc(channel, data_dir, tmp_path):
    svc = service(channel)
    try:
        _, peer = await _play(channel, svc, data_dir)
        out = tmp_path / 'discovered.dbc'
        result = svc.promote_to_dbc(str(out), identifier='123')
        assert result['signals'] >= 3 and result['messages'] == 1 and out.is_file()

        # The written DBC decodes: the checksum, counter and engine-speed fields are there
        from can_explorer.core.databases.decoding import open_signal_database as load

        database = load(out)
        message = next(m for m in database.messages() if m.frame_id == 0x123)
        names = {signal.name for signal in message.signals}
        assert any(name.startswith('Checksum_') for name in names)
        assert any(name.startswith('Counter_') for name in names)
        assert any(name.startswith('Value_') for name in names)

        # Promoting again extends the same file (all identifiers now)
        after = svc.promote_to_dbc(str(out))
        assert after['signals'] >= result['signals']
        assert svc.promote_to_dbc(str(tmp_path / 'x.txt'))['error'].startswith('Cannot write')
        # A new ARXML is written; an existing system description is not overwritten
        assert svc.promote_to_dbc(str(tmp_path / 'new.arxml'))['signals'] > 0 and (tmp_path / 'new.arxml').is_file()
        system = tmp_path / 'system.arxml'
        system.write_bytes((data_dir / 'example.arxml').read_bytes())
        assert 'more than the signal database' in svc.promote_to_dbc(str(system))['error']
        assert system.read_bytes() == (data_dir / 'example.arxml').read_bytes()
        peer.shutdown()
    finally:
        svc.stop()


async def test_sending_is_gated(channel):
    svc = service(channel, allow_send=False)
    try:
        with pytest.raises(SendNotAllowed):
            svc.send_frame('100', '01 02 03')
        with pytest.raises(SendNotAllowed):
            await svc.query_obd(0x0D)
    finally:
        svc.stop()


async def test_send_frame(channel):
    svc = service(channel, allow_send=True)
    peer = can.Bus(interface='virtual', channel=channel)
    try:
        result = svc.send_frame('1A0', '01 02 03 04', extended=False)
        assert result == {'sent': True, 'id': '1A0', 'data': '01 02 03 04'}
        received = peer.recv(1.0)
        assert received is not None and received.arbitration_id == 0x1A0 and bytes(received.data) == bytes([1, 2, 3, 4])
    finally:
        peer.shutdown()
        svc.stop()


async def test_send_fd_frame_with_flags(channel):
    svc = service(channel, allow_send=True)
    peer = can.Bus(interface='virtual', channel=channel, fd=True)
    try:
        result = svc.send_frame('1A0', ' '.join(['11'] * 9), fd=True, brs=False, esi=True)
        assert result['sent'] and result['data'] == ' '.join(['11'] * 9 + ['00'] * 3)  # Padded to 12 bytes
        received = peer.recv(1.0)
        assert (received.is_fd, received.bitrate_switch, received.error_state_indicator) == (True, False, True)
        assert 'At most 64' in svc.send_frame('1A0', ' '.join(['11'] * 65), fd=True)['error']
    finally:
        peer.shutdown()
        svc.stop()


async def test_send_fd_message_follows_canfd_brs(channel, tmp_path):
    from tests.unit.core.databases.test_fd_attributes import DBC

    path = tmp_path / 'fd.dbc'
    path.write_text(DBC.replace('{default}', '1'))
    svc = service(channel, database=open_signal_database(path), allow_send=True)
    peer = can.Bus(interface='virtual', channel=channel, fd=True)
    try:
        for name, signal, brs in (('FdDefault', 'B', True), ('FdNoBrs', 'C', False), ('FdShort', 'D', True)):
            assert svc.send_message(name, {signal: 1})['sent']
            received = peer.recv(1.0)
            assert (received.is_fd, received.bitrate_switch) == (True, brs), name
    finally:
        peer.shutdown()
        svc.stop()


async def test_query_obd(channel):
    """An ECU answering the vehicle speed PID; the service sends the request and returns the decoded value."""
    svc = service(channel, allow_send=True)
    peer = can.Bus(interface='virtual', channel=channel)
    try:

        async def answer():
            while True:
                message = await asyncio.get_running_loop().run_in_executor(None, peer.recv, 0.2)
                if message is not None and message.arbitration_id == 0x7DF and message.data[2] == 0x0D:
                    peer.send(obd_response(0x0D, bytes([120])))  # 120 km/h
                    return

        answering = asyncio.ensure_future(answer())
        result = await svc.query_obd(0x0D, timeout=2.0)
        await answering
        assert result == {'pid': 0x0D, 'name': 'Vehicle speed', 'value': 120.0, 'unit': 'km/h', 'answered': True}

        # No answer -> not answered, not an exception
        missing = await svc.query_obd(0x05, timeout=0.2)
        assert missing['answered'] is False and missing['pid'] == 0x05
        with pytest.raises(ValueError):
            await svc.query_obd(0x99)
    finally:
        peer.shutdown()
        svc.stop()


def test_identifiers_cycle_ms_is_zero_not_none_for_equal_timestamps(channel):
    """A coarse clock (e.g. on Windows) can give frames identical timestamps; the cycle time is then 0.0, which
    must still be reported, not dropped as if it were unknown."""
    svc = service_unstarted(channel)
    for i in range(3):
        svc.session._dispatch(can.Message(timestamp=5.0, arbitration_id=0x100, is_extended_id=False, data=bytes([i])))
    row = svc.identifiers()[0]
    assert row['cycle_ms'] == 0.0


# --- New tools: protocol decode, timing, reaction, send-by-name, diagnostics ---


def _frame(can_id, data, extended=False, timestamp=0.0):
    return can.Message(arbitration_id=can_id, is_extended_id=extended, data=bytes(data), timestamp=timestamp)


def test_decode_protocol(channel):
    svc = service_unstarted(channel)
    out = svc.decode_protocol('J1939', '18FEF100', '00 11 22 33 44 55 66 77', extended=True)
    assert 'PGN' in out['description'] and out['protocol'] == 'J1939'
    assert svc.decode_protocol('Nope', '100', '00')['error']


def test_timing_and_capture_reaction(channel):
    svc = service_unstarted(channel)
    t0 = 1000.0
    for i in range(120):  # 0x100 every 20 ms; byte 1 bit 0 flips on only late in the window
        bit = 0x01 if i >= 90 else 0x00
        svc.session._dispatch(_frame(0x100, [i & 0xFF, bit], timestamp=t0 + i * 0.02))
    svc.session._dispatch(_frame(0x300, [9], timestamp=t0 + 2.38))  # Appears only at the end

    timing = {row['id']: row for row in svc.timing()}
    assert timing['100']['pattern'] == 'periodic' and abs(timing['100']['cycle_ms'] - 20) < 2

    reaction = svc.capture_reaction(baseline_seconds=0.6, action_seconds=0.6)
    reactions = {row['id']: row for row in reaction['reactions']}
    assert '300' in reactions and reactions['300']['appeared']
    assert any(field['field'].startswith('100[8') for field in reactions['100']['fields'])


def test_timing_series(channel):
    svc = service_unstarted(channel)
    t0 = 1000.0
    for i in range(50):
        svc.session._dispatch(_frame(0x100, [i & 0xFF], timestamp=t0 + i * 0.02))  # Every 20 ms
    row = {r['id']: r for r in svc.timing('100', series=True)}['100']
    assert 'intervals_ms' in row and len(row['intervals_ms']) == 49
    assert all(abs(delta - 20) < 1 for delta in row['intervals_ms'])


def test_bit_activity(channel):
    svc = service_unstarted(channel)
    t0 = 1000.0
    for i in range(100):
        # byte 0 is a free-running counter (every bit flips), byte 1 is constant 0xA5, bit 15-as-byte1 constant
        svc.session._dispatch(_frame(0x100, [i & 0xFF, 0xA5], timestamp=t0 + i * 0.01))
    result = svc.bit_activity('100')
    assert result['frames'] == 100 and result['length'] == 2
    by_bit = {bit['bit']: bit for bit in result['bits']}
    assert by_bit[0]['flips'] > 0.4 and not by_bit[0]['constant']  # Counter LSB toggles every frame
    assert by_bit[8]['constant'] and by_bit[8]['ones'] == 1.0  # byte 1 bit 0 of 0xA5 is a constant 1
    assert svc.bit_activity('7FF')['frames'] == 0


def test_extract_field_and_promote(channel, tmp_path):
    svc = service_unstarted(channel)
    t0 = 1000.0
    for i in range(80):
        value = i * 10  # A 16-bit little-endian ramp in bytes 2-3
        svc.session._dispatch(_frame(0x200, [0, 0, value & 0xFF, (value >> 8) & 0xFF], timestamp=t0 + i * 0.01))
    out = svc.extract_field('200', start=16, length=16, scale=0.5)
    assert out['frames'] == 80 and out['field'] == '200[16|16@1+]'
    assert out['min'] == 0.0 and out['max'] == 79 * 10 * 0.5 and out['changes'] == 79
    assert out['series'][0]['value'] == 0.0 and out['series'][-1]['value'] == 79 * 10 * 0.5
    assert svc.extract_field('200', start=0, length=0)['error']  # Invalid length

    # Promote the confirmed field, then load it back and check the signal exists
    path = tmp_path / 'found.dbc'
    result = svc.promote_to_dbc(
        str(path), fields=[{'identifier': '200', 'start': 16, 'length': 16, 'scale': 0.5, 'name': 'Speed'}]
    )
    assert result.get('signals', 0) == 1 and path.exists()
    assert 'Speed' in path.read_text()


def test_markers_reaction(channel):
    svc = service_unstarted(channel)
    t0 = 1000.0
    # 0x100 every 20 ms; byte 0 bit 0 flips only right after each of three "actions" at 1, 2 and 3 s
    actions = [t0 + 1.0, t0 + 2.0, t0 + 3.0]
    state = 0
    for i in range(250):
        time = t0 + i * 0.02
        if any(0 <= time - action < 0.1 for action in actions):
            state = 1
        svc.session._dispatch(_frame(0x100, [state, i & 0xFF], timestamp=time))
        state = 0 if any(0.1 <= time - action < 0.2 for action in actions) else state

    assert svc.reaction_at_markers()['error']  # No markers yet
    svc._markers = [Marker(action, 'press') for action in actions]  # Markers at the three action moments
    result = svc.reaction_at_markers(before=0.1, after=0.2, top=10)
    assert result['markers'] == 3
    assert any(r['field'].startswith('100[0') for r in result['reactions'])


def test_mark_and_clear(channel):
    svc = service_unstarted(channel)
    svc.session._dispatch(_frame(0x100, [0], timestamp=1000.0))
    svc.session._dispatch(_frame(0x100, [1], timestamp=1001.0))
    marked = svc.mark('door')
    assert marked['count'] == 1 and marked['markers'][0]['label'] == 'door'
    assert svc.clear_markers()['count'] == 0
    assert svc.reaction_at_markers()['error']


async def test_send_message_by_name(channel, data_dir):
    svc = service(channel, database=open_signal_database(data_dir / 'example.dbc'), allow_send=True)
    try:
        peer = can.Bus(interface='virtual', channel=channel)
        result = svc.send_message('EngineData', {'EngineSpeed': 1000, 'CoolantTemp': 20, 'GearPosition': 3})
        assert result['sent'] and result['id'] == '100'
        received = peer.recv(0.5)
        assert received is not None and received.arbitration_id == 0x100
        peer.shutdown()
        assert svc.send_message('Nope')['error']
    finally:
        svc.stop()


async def test_obd_diagnostics_against_simulated_ecu(channel):
    from can_explorer.core.diagnostics.obd import ECU_RESPONSE, FUNCTIONAL_REQUEST, ObdServer
    from can_explorer.core.bus.session import BusSession
    from can_explorer.core.bench.simulation import UdsEcuSimulator

    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu.start()
    simulator = UdsEcuSimulator(ecu, request_id=FUNCTIONAL_REQUEST, response_id=ECU_RESPONSE, server=ObdServer())
    simulator.start()
    svc = service(channel, allow_control=True)  # Control grants diagnostics and obd_clear
    try:
        assert (await svc.obd_status())['dtc_count'] == 2
        assert (await svc.obd_vin())['vin'] == '1HGCM82633A004352'
        assert (await svc.obd_dtcs())['dtcs'] == ['P0133', 'P0420']
        assert (await svc.obd_dtcs(pending=True))['dtcs'] == ['P0171']
        assert '0D' in (await svc.obd_supported())['supported_pids']
        values = {row['pid']: row for row in (await svc.obd_read([0x0C, 0x0D]))['values']}
        assert values[0x0D]['value'] == 60 and values[0x0C]['value'] == 2500
        assert (await svc.obd_clear())['cleared']
        assert (await svc.obd_dtcs())['dtcs'] == []
    finally:
        svc.stop()
        simulator.stop()
        ecu.stop()


async def test_uds_diagnostics_against_simulated_ecu(channel):
    from can_explorer.core.bus.session import BusSession
    from can_explorer.core.bench.simulation import UdsEcuSimulator, UdsServer

    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu.start()
    simulator = UdsEcuSimulator(ecu, server=UdsServer())  # Default 0x7E0 / 0x7E8
    simulator.start()
    svc = service(channel, allow_control=True)
    try:
        assert 'WDB1234567890ABCD' in (await svc.uds_read_did('F190'))['text']
        assert (await svc.uds_read_dtcs())['dtcs']
        details = await svc.uds_dtc_details('012345')
        assert details['dtc'] == 'P0123-45' and details['status'] == '0x09'
        assert details['snapshots'][0]['record'] == 1 and details['snapshots'][0]['undecoded']  # DID lengths unknown
        assert details['extended_data']['undecoded'].startswith('01 03')
        assert (await svc.uds_dtc_details('xyz'))['error'].startswith('Invalid DTC')
        assert (await svc.uds_find_ecus(timeout=0.3))['ecus'] == ['7E8']
        assert (await svc.uds_reset(1))['reset']
    finally:
        svc.stop()
        simulator.stop()
        ecu.stop()


async def test_uds_secured_request_against_simulated_ecu(channel, tmp_path):
    from can_explorer.core.bus.session import BusSession
    from can_explorer.core.bench.simulation import UdsEcuSimulator, UdsServer
    from can_explorer.core.diagnostics.uds_secured import SecuredServerConfig, load_provider_file

    provider_file = tmp_path / 'provider.py'
    provider_file.write_text(
        'import hashlib, hmac\n'
        'def signature_length(header):\n    return 8\n'
        'def sign(header, data):\n    return hmac.new(b"k" * 16, data, hashlib.sha256).digest()[:8]\n'
    )
    config = SecuredServerConfig(provider=load_provider_file(provider_file), secured_dids=(0xF190,))
    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu.start()
    simulator = UdsEcuSimulator(ecu, server=UdsServer(secured=config))
    simulator.start()
    svc = service(channel, allow_control=True)
    try:
        assert (await svc.uds_request('22 F1 90'))['response'] == '7F 22 38'  # secureDataTransmissionRequired
        result = await svc.uds_secured_request('22 F1 90', key=str(provider_file), signed_response=True)
        assert result['error'] is None and result['response'].startswith('62 F1 90')
        assert result['counter'] == 0 and result['response_signature_verified'] is True
        assert (await svc.uds_secured_request('22 F1 90', key=str(provider_file)))['counter'] == 1  # Continues
        replay = await svc.uds_secured_request('22 F1 90', key=str(provider_file), counter=1)
        assert replay['response'] == '7F 22 3A'  # secureDataVerificationFailed, for the wrapped request
        assert 'not a secured data key' in (await svc.uds_secured_request('3E 00', key='nothing'))['error']
    finally:
        svc.stop()
        simulator.stop()
        ecu.stop()


async def test_uds_authentication_tools_against_simulated_ecu(channel, tmp_path):
    from can_explorer.core.security import keystore
    from can_explorer.core.diagnostics import uds_auth, uds_secured
    from can_explorer.core.bus.session import BusSession
    from can_explorer.core.bench.simulation import UdsEcuSimulator, UdsServer
    from can_explorer.core.security.test_pki import create_test_pki

    store = keystore.KeyStore(tmp_path / 'keys.json', scrypt_cost=16)
    store.create('pw')
    pki = create_test_pki(store, 'Mcp')
    shared = bytes(range(16))
    store.add_auth_key('Shared', shared, 'aes-cmac')
    previous = keystore.default_store()
    keystore.set_default_store(store)
    authentication = uds_auth.AuthenticationServer(
        [pki.ca],
        challenge_response=uds_auth.symmetric_challenge_response(shared, 'aes-cmac'),
        session_keys=uds_secured.SessionKeyIssuer(shared, 'aes-cmac'),
        certificate_evaluation_ids=(0x0101,),
    )
    secured = uds_secured.SecuredServerConfig(require_session_key=True, secured_dids=(0xF190,))
    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu.start()
    simulator = UdsEcuSimulator(
        ecu, server=UdsServer(authentication=authentication, authentication_dids=(0xF18C,), secured=secured)
    )
    simulator.start()
    svc = service(channel, allow_control=True)
    try:
        assert 'APCE' in (await svc.uds_authenticate('configuration'))['configuration']
        result = await svc.uds_authenticate('certificate', pki.entries['tester'])
        assert result['authenticated'] and result['steps'][-1].startswith('proofOfOwnership')
        assert (await svc.uds_request('22 F1 8C'))['response'].startswith('62 F1 8C')
        assert (await svc.uds_deauthenticate())['result'] == 'de-authentication successful'
        assert (await svc.uds_request('22 F1 8C'))['response'] == '7F 22 34'
        assert (
            'No authentication with a session key'
            in (await svc.uds_secured_request('22 F1 90', key='session'))['error']
        )
        # Challenge-response asking for a session key, then a secured request with it
        result = await svc.uds_authenticate('challenge-response', 'Shared', communication_configuration=1)
        assert result['authenticated'] and result['session_key_info_bytes'] == 16
        secured_result = await svc.uds_secured_request('22 F1 90', key='session')
        assert secured_result['error'] is None and secured_result['response'].startswith('62 F1 90')
        transmitted = await svc.uds_transmit_certificate(pki.entries['ecu'], '0x0101')
        assert transmitted['result'] == 'certificate verified' and transmitted['evaluation_id'] == '0x0101'
        assert authentication.received_certificates[0x0101] == pki.ecu
        assert 'No certificate entry or file' in (await svc.uds_transmit_certificate('nothing', 1))['error']
        assert "method is 'certificate'" in (await svc.uds_authenticate('magic'))['error']
        assert 'client certificate' in (await svc.uds_authenticate('certificate', 'Shared'))['error']
    finally:
        svc.stop()
        simulator.stop()
        ecu.stop()
        keystore.set_default_store(previous)


async def test_permission_tiers_raise_when_disabled(channel):
    svc = service_unstarted(channel)  # Read-only
    with pytest.raises(SendNotAllowed):
        await svc.obd_status()
    with pytest.raises(SendNotAllowed):
        await svc.obd_clear()
    with pytest.raises(SendNotAllowed):
        svc.send_message('X')
    # Diagnostics tier allows reads but not control or send
    diag = service_unstarted(channel, allow_diagnostics=True)
    assert diag.can_diagnose and not diag.can_control and not diag.allow_send
    with pytest.raises(SendNotAllowed):
        await diag.obd_clear()


def test_interfaces_is_a_list(channel):
    assert isinstance(service_unstarted(channel).interfaces(), list)


# --- Dynamic connection: start unconnected, then connect/disconnect ---


async def test_connect_disconnect_flow(channel, data_dir):
    svc = CanService(database=open_signal_database(data_dir / 'example.dbc'))  # No source: unconnected
    assert not svc.connected
    status = svc.status()
    assert status['connected'] is False and status['state'] == 'disconnected' and 'hint' in status
    # Tools that need a bus report it clearly; database-only tools still work
    assert svc.identifiers() == [] and svc.timing() == []
    assert svc.analyze('100')['error'] == NOT_CONNECTED
    assert svc.decode_frame('100', '00 27 5A')['name'] == 'EngineData'  # Uses the database, no bus needed

    svc.start()  # No-op while unconnected
    connected = svc.connect('virtual', channel)
    try:
        assert svc.connected and connected['connected'] is True and connected['open'] is True
        peer = can.Bus(interface='virtual', channel=channel)
        peer.send(can.Message(arbitration_id=0x100, is_extended_id=False, data=bytes([0, 0x27, 0, 0, 0, 0, 0, 0])))
        await wait_until(lambda: svc.session.trace.total == 1)
        assert [row['id'] for row in svc.identifiers()] == ['100']
        peer.shutdown()
    finally:
        svc.disconnect()
    assert not svc.connected and svc.status()['state'] == 'disconnected'
    # The database persisted across the disconnect
    assert svc.decode_frame('100', '00 27 5A')['name'] == 'EngineData'
    # Unloading the database goes back to raw bytes (works while disconnected, too)
    assert svc.unload_database() == {'database': None, 'unloaded': True}
    assert svc.status()['database'] is None
    assert 'error' in svc.decode_frame('100', '00 27 5A')
    assert svc.unload_database()['unloaded'] is False  # Idempotent
    assert svc.load_database(str(data_dir / 'example.dbc'))['messages'] >= 1  # And can reload


def test_connect_reports_error_for_a_bad_interface(channel):
    svc = CanService()
    result = svc.connect('definitely-not-an-interface', channel)
    assert result['connected'] is False and 'error' in result
    assert not svc.connected


def test_from_config_without_interface_is_unconnected():
    svc = CanService.from_config()
    assert not svc.connected
    svc.start()  # Does not raise
    assert not svc.connected


async def test_attach_wraps_an_external_session(channel):
    from can_explorer.core.bus.session import BusSession

    session = BusSession(LiveSource(BusConfig('virtual', channel)))
    session.start()
    svc = CanService.attach(session, allow_diagnostics=True)
    assert svc.session is session and svc.connected and not svc.manages_connection
    assert svc.can_diagnose and not svc.allow_send
    assert svc.status()['connected'] is True
    svc.stop()  # Must not close a session it does not own
    assert session.is_open
    session.stop()


def test_flexray_tools(channel, tmp_path):
    from pathlib import Path

    from can_explorer.core.flexray import flexray
    from can_explorer.core.flexray.flexray_database import ClusterSimulator, load_database

    data = Path(__file__).resolve().parents[2] / 'data'
    svc = service_unstarted(channel)
    with pytest.raises(ValueError, match='Load the FlexRay cluster'):
        svc.flexray_decode(12, 0, '00')
    summary = svc.flexray_load_cluster(str(data / 'flexray_pdus.arxml'))
    assert summary['cluster'] == 'Chassis' and summary['clusters'] == ['Chassis', 'Body']
    assert summary['parameters']['Static slots'] == '50' and summary['controllers'] == ['EngineEcu']
    combined = next(frame for frame in summary['frames'] if frame['name'] == 'FrCombined')
    assert [(pdu['name'], pdu['offset'], pdu['update_bit']) for pdu in combined['pdus']] == [
        ('EnginePdu', 0, 120),
        ('WheelPdu', 8, 121),
    ]
    decoded = svc.flexray_decode(60, 0, 'A00F0000000000003930000000000001')
    assert decoded['name'] == 'FrCombined'
    assert decoded['pdus']['EnginePdu']['EngineSpeed'] == 1000 and decoded['pdus']['WheelPdu'] == 'not updated'
    assert svc.flexray_decode(33, 0, '0000')['name'] is None

    path = tmp_path / 'drive.pcap'
    flexray.write_capture(
        path, ClusterSimulator(load_database(data / 'flexray_pdus.arxml'), start=0.0).frames_until(0.05)
    )
    log = svc.flexray_read_log(str(path), slot=12, channel='B', limit=3)
    assert log['format'] == 'pcap' and log['matching'] == 10 and len(log['frames']) == 3
    assert log['frames'][0]['name'] == 'FrEngine' and log['frames'][0]['sync'] is True
    report = svc.flexray_analyze_log(str(path))
    assert report['described'] and report['issues'] == [] and report['channels']['A']['cycles'] == 10
    with pytest.raises(ValueError, match='Not a pcap, pcapng, BLF or ASC'):
        svc.flexray_read_log(str(data / 'example.dbc'))
    with pytest.raises(ValueError, match='no FlexRay cluster'):
        svc.flexray_load_cluster(str(data / 'example.arxml'))


async def test_uds_with_extended_addressing(channel):
    """Identifiers with an address byte ('6F1:12') select extended or mixed addressing for the ISO-TP transport."""
    from can_explorer.core.bus.session import BusSession
    from can_explorer.core.bench.simulation import UdsEcuSimulator, UdsServer
    from can_explorer.mcp.service import _parse_isotp_id

    assert _parse_isotp_id('6F1:12') == (0x6F1, 0x12) and _parse_isotp_id('7E0') == (0x7E0, None)
    with pytest.raises(ValueError):
        _parse_isotp_id('6F1:XY')
    svc = service(channel, allow_diagnostics=True)
    ecu = BusSession(LiveSource(BusConfig('virtual', channel, bitrate=500_000)))
    ecu.start()
    simulator = UdsEcuSimulator(
        ecu, 0x6F1, 0x612, UdsServer(), functional_id=None, request_address=0x12, response_address=0xF1
    )
    simulator.start()
    try:
        assert 'WDB1234567890ABCD' in (await svc.uds_read_did('F190', '6F1:12', '612:F1'))['text']
        assert 'error' in await svc.uds_read_did('F190', '6F1:40', '612:F1')  # No ECU at address 0x40
    finally:
        simulator.stop()
        ecu.stop()
        svc.stop()


async def test_j1939_request_and_send(channel):
    from can_explorer.core.networks.j1939_tools import J1939Name, build_can_id

    svc = service(channel, allow_send=True)
    peer = can.Bus(interface='virtual', channel=channel, receive_own_messages=False)
    engine = J1939Name((1 << 63) | (123 << 21) | 4567)

    async def node():
        """An engine at 0x00: claims its address on request, NACKs other requests, records other frames."""
        while True:
            frame = peer.recv(0)
            if frame is None:
                await asyncio.sleep(0.005)
                continue
            if (frame.arbitration_id >> 8) & 0x3FF00 == 0xEA00:
                pgn = int.from_bytes(bytes(frame.data[:3]), 'little')
                if pgn == 0xEE00:
                    peer.send(can.Message(arbitration_id=build_can_id(0xEE00, 0x00), data=engine.to_bytes()))
                else:
                    nack = [1, 0xFF, 0xFF, 0xFF, frame.arbitration_id & 0xFF, *frame.data[:3]]
                    peer.send(can.Message(arbitration_id=build_can_id(0xE800, 0x00), data=bytes(nack)))
            else:
                received.append(frame)

    received = []
    task = asyncio.ensure_future(node())
    try:
        claims = await svc.j1939_request('Address Claimed', timeout=0.3)
        assert claims['pgn'] == '0x0EE00' and claims['answers'][0]['source'] == '00'
        assert 'manufacturer 123, identity 4567' in claims['answers'][0]['decoded']
        nack = await svc.j1939_request('0xFEDA', destination='00')
        assert nack['answers'] == [{'source': '00', 'acknowledgment': 'NACK'}]
        result = await svc.j1939_send('CCVS1', 'FF 00 50 FF FF FF FF FF')
        assert result == {'sent': True, 'pgn': '0x0FEF1', 'bytes': 8, 'transport': 'single frame'}
        assert (await svc.j1939_send(0xEF00, '00 ' * 2000))['error'].startswith('At most 1785 bytes to all nodes')
    finally:
        task.cancel()
        peer.shutdown()
        svc.stop()


async def test_j1939_clearing_needs_the_control_tier(channel):
    svc = service(channel, allow_diagnostics=True)
    try:
        with pytest.raises(SendNotAllowed):
            await svc.j1939_request('DM11', destination='00')
    finally:
        svc.stop()


async def test_xcp_tools(channel, data_dir, tmp_path):
    from can_explorer.core.diagnostics.flashing import FlashImage, Segment, intel_hex_text
    from can_explorer.core.calibration.xcp_slave import XcpSlaveSimulator, example_memory
    from can_explorer.core.bus.session import BusSession

    a2l = str(data_dir / 'example.a2l')
    listing = service_unstarted(channel).xcp_list_variables(a2l, pattern='Fuel*')
    assert listing['total'] == 1 and listing['variables'][0]['kind'] == 'MAP' and listing['a2l']['epk'] == 'EX-1.0'

    read_only = service(channel)
    try:
        with pytest.raises(SendNotAllowed):
            await read_only.xcp_connect(a2l=a2l)
    finally:
        read_only.stop()

    svc = service(channel, allow_diagnostics=True)
    ecu = BusSession(LiveSource(BusConfig('virtual', channel, bitrate=500_000)))
    ecu.start()
    simulator = XcpSlaveSimulator(ecu, memory=example_memory())
    try:
        status = await svc.xcp_connect(a2l=a2l)
        assert status['connected'] and status['epk']['match'] is True
        values = await svc.xcp_read(['EngineSpeed', 'FuelMap', 'Nope'])
        assert values['values']['EngineSpeed'] == {'kind': 'MEASUREMENT', 'value': 1500.0, 'unit': 'rpm'}
        assert values['values']['FuelMap']['axes'][1] == [20.0, 50.0, 80.0]
        assert values['errors'] == {'Nope': 'Nope is not in the A2L'}
        assert (await svc.xcp_read_memory('1000', 2))['data'] == '70 17'
        measured = await svc.xcp_measure(['EngineSpeed', 'CoolantTemp'], duration=0.3)
        assert measured['method'] == 'DAQ (event 0)' and measured['values']['EngineSpeed']['last'] == 1500.0
        assert measured['values']['CoolantTemp']['samples'] > 3
        with pytest.raises(SendNotAllowed):
            await svc.xcp_write('IdleTarget', 900)
        with pytest.raises(SendNotAllowed):
            await svc.xcp_program('firmware.hex')
        with pytest.raises(SendNotAllowed):
            await svc.xcp_stimulate({'IdleTarget': 900})
        svc.allow_control = True
        written = await svc.xcp_write('IdleTarget', 900)
        assert written['now']['value'] == 900.0
        assert 'above its maximum' in (await svc.xcp_write('IdleTarget', 1e6))['error']
        assert (await svc.xcp_write_memory('2002', '01'))['written'] == 1 and simulator.memory[0x2002] == 1
        daq = await svc.xcp_daq_info()
        assert daq['configuration'] == 'dynamic' and daq['stim'] and daq['events'][0]['name'] == '10ms'
        flash = await svc.xcp_flash_info()
        assert flash['programming'] and flash['functional_mode'] and len(flash['sectors']) == 3
        stimulated = await svc.xcp_stimulate({'IdleTarget': 950}, duration=0.1)
        assert stimulated['now']['IdleTarget']['value'] == 950.0 and stimulated['sent'] >= 1
        assert 'above its maximum' in (await svc.xcp_stimulate({'IdleTarget': 1e6}))['error']
        firmware = tmp_path / 'firmware.hex'
        firmware.write_text(intel_hex_text(FlashImage([Segment(0x8000, bytes(range(32)))])))
        assert 'No such file' in (await svc.xcp_program(str(tmp_path / 'missing.hex')))['error']
        programmed = await svc.xcp_program(str(firmware), erase='functional', reset=False)
        assert programmed['ok'] and simulator.slave.flash[0x8000:0x8020] == bytes(range(32))
        assert [s['status'] for s in programmed['steps']] == ['done'] * len(programmed['steps'])
        assert (await svc.xcp_disconnect()) == {'connected': False}
        assert 'Not connected' in (await svc.xcp_read(['EngineSpeed']))['error']
    finally:
        simulator.stop()
        ecu.stop()
        svc.stop()


def _feed_uds(svc, exchanges, req_id=0x7E0, resp_id=0x7E8):
    t = 0.0
    for request, response in exchanges:
        svc.session._dispatch(can.Message(arbitration_id=req_id, is_extended_id=False, data=request, timestamp=t))
        t += 0.05
        svc.session._dispatch(can.Message(arbitration_id=resp_id, is_extended_id=False, data=response, timestamp=t))
        t += 0.05


def test_disclosure_report_and_dbc_and_preview(channel):
    svc = service_unstarted(channel)
    _feed_uds(
        svc,
        [
            (b'\x10\x03', b'\x50\x03\x00\x19\x01\xf4'),
            (b'\x2e\xf1\x90\x01', b'\x6e\xf1\x90'),
            (b'\x22\xf1\x90', b'\x62\xf1\x90\x41'),
        ],
    )

    disclosure = svc.disclosure_report(vehicle='Mule', researcher='R')
    assert 'report' in disclosure and disclosure['report'].startswith('# Security disclosure: Mule')
    assert svc.disclosure_report(format='bogus')['error']

    dbc = svc.gateway_findings_to_dbc()
    assert dbc['ecus'] >= 1 and 'BO_ 2016 ECU_7E0_Request' in dbc['dbc']

    preview = svc.preview_probe_plan('enumerate')
    assert preview['plan'] == 'enumerate' and preview['steps_planned'] >= 1
    assert isinstance(preview['would_skip_dangerous'], int)
    assert svc.preview_probe_plan('nope')['error']


def test_new_gateway_tools_need_connection(channel):
    svc = service_unstarted(channel)
    svc.session = None
    assert svc.disclosure_report()['error'] == NOT_CONNECTED
    assert svc.gateway_findings_to_dbc()['error'] == NOT_CONNECTED
    assert svc.preview_probe_plan()['error'] == NOT_CONNECTED


async def test_kwp_over_tp20_against_a_module(channel, tmp_path):
    import json

    from can_explorer.core.bus.session import BusSession
    from tests.unit.core.diagnostics.test_tp20 import GROUP_1, FakeModule

    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu.start()
    answers = {b'\x10\x89': b'\x50\x89', b'\x21\x01': GROUP_1, b'\x1a\x9b': b'\x5a\x9b03L906018'}
    module = FakeModule(ecu, handler=lambda request: answers.get(bytes(request), b'\x7f' + request[:1] + b'\x31'))
    svc = service(channel, allow_control=True)
    try:
        block = await svc.kwp_read_measuring_block(1)
        assert block['group'] == 1 and len(block['values']) == 8
        assert block['values'][3] == {'formula': '0x1A', 'a': 0x32, 'b': 0x4B}
        table = tmp_path / 'formulas.json'
        table.write_text(json.dumps({'formulas': {'1A': {'expression': 'a + b', 'unit': 'u'}}}), encoding='utf-8')
        scaled = await svc.kwp_read_measuring_block(1, formulas=str(table))
        assert scaled['values'][3]['value'] == 0x32 + 0x4B and scaled['values'][3]['unit'] == 'u'
        assert (await svc.kwp_read_identification('9B'))['text'] == '03L906018'
        raw = await svc.kwp_request('21 02')
        assert raw['response'] == '7F 21 31' and 'requestOutOfRange' in raw['description']
        assert 'requestOutOfRange' in (await svc.kwp_read_measuring_block(2))['error']
        assert 'did not answer' in (await svc.kwp_read_measuring_block(1, module='17'))['error']
        assert 'Unknown KWP2000 transport' in (await svc.kwp_read_measuring_block(1, transport='most'))['error']
        assert 'Cannot read' in (await svc.kwp_read_measuring_block(1, formulas=str(tmp_path / 'none.json')))['error']
        # Every call closed its channel: the module saw a disconnect after each
        await wait_until(lambda: module.channel is not None and not module.channel.open)
    finally:
        svc.stop()
        module.close()
        ecu.stop()


async def test_kwp_tools_respect_the_tiers(channel):
    svc = service(channel)
    try:
        with pytest.raises(SendNotAllowed):
            await svc.kwp_read_measuring_block(1)
    finally:
        svc.stop()
    diagnostics = service(channel, allow_diagnostics=True)
    try:
        with pytest.raises(SendNotAllowed):
            await diagnostics.kwp_request('11 01')
    finally:
        diagnostics.stop()


class CodingModuleHandler:
    """A module keeping a three-byte coding record at local identifier 0x9A (illustrative)."""

    def __init__(self, coding=b'\x01\x30\x07'):
        self.coding = bytearray(coding)

    def __call__(self, request):
        request = bytes(request)
        if request == b'\x10\x89':
            return b'\x50\x89'
        if request == b'\x21\x9a':
            return b'\x61\x9a' + bytes(self.coding)
        if request[:2] == b'\x3b\x9a':
            self.coding[:] = request[2:]
            return b'\x7b\x9a'
        return b'\x7f' + request[:1] + b'\x11'


LABELS = {
    'modules': {
        '01': {
            'name': 'Engine',
            'coding': {
                'Coding': {
                    'protocol': 'kwp',
                    'identifier': '0x9A',
                    'length': 3,
                    'fields': [
                        {'name': 'Option A', 'byte': 0, 'bit': 0, 'values': {'0': 'off', '1': 'on'}},
                        {'name': 'Variant', 'byte': 1, 'bit': 4, 'width': 4},
                    ],
                }
            },
        }
    }
}


async def test_kwp_scan_and_coding_over_tp20(channel, tmp_path):
    import json

    from can_explorer.core.bus.session import BusSession
    from tests.unit.core.diagnostics.test_tp20 import FakeModule

    labels = tmp_path / 'labels.json'
    labels.write_text(json.dumps(LABELS), encoding='utf-8')
    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu.start()
    handler = CodingModuleHandler()
    modules = [FakeModule(ecu, 0x01, handler=handler), FakeModule(ecu, 0x17)]
    svc = service(channel, allow_control=True)
    try:
        scan = await svc.kwp_scan_modules('01-03, 17', labels=str(labels))
        assert scan['scanned'] == 4
        assert [(m['address'], m.get('name', '')) for m in scan['modules']] == [('01', 'Engine'), ('17', '')]
        assert 'error' in await svc.kwp_scan_modules('zz')

        read = await svc.coding_read('01', 'Coding', str(labels), session='89')
        assert read['data'] == '01 30 07' and read['location'] == 'KWP2000 local identifier 0x9A'
        assert read['fields'][0]['meaning'] == 'on' and read['fields'][1]['value'] == 3
        raw = await svc.coding_read('01', 'kwp:9A')
        assert raw['data'] == '01 30 07' and raw['fields'] == []

        written = await svc.coding_write('01', 'Coding', str(labels), changes={'Option A': 0, 'Variant': 9})
        assert written['before'] == '01 30 07' and written['written'] == '00 90 07' and written['verified']
        assert bytes(handler.coding) == b'\x00\x90\x07'
        whole = await svc.coding_write('01', 'kwp:9A', data='01 30 07')
        assert whole['verified'] and bytes(handler.coding) == b'\x01\x30\x07'

        assert 'is 3 bytes' in (await svc.coding_write('01', 'Coding', str(labels), data='01 02'))['error']
        assert 'takes 0-1' in (await svc.coding_write('01', 'Coding', str(labels), changes={'Option A': 2}))['error']
        assert 'either changes' in (await svc.coding_write('01', 'Coding', str(labels)))['error']
        assert 'Give a label file' in (await svc.coding_read('01', 'Coding'))['error']
        assert 'no coding record' in (await svc.coding_read('17', '', str(labels)))['error']
        assert bytes(handler.coding) == b'\x01\x30\x07'  # The refused writes changed nothing
    finally:
        svc.stop()
        for module in modules:
            module.close()
        ecu.stop()


async def test_kwp_over_isotp_and_kline(channel, tmp_path):
    from can_explorer.core.bus.session import BusSession
    from tests.unit.core.diagnostics.kwp_fakes import IsoTpModule, KLineModule

    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu.start()
    svc = service(channel, allow_control=True)
    coding = bytearray(b'\x12\x34\x56')

    def handler(request):
        if request == b'\x22\x06\x00':
            return b'\x62\x06\x00' + bytes(coding)
        if request[:3] == b'\x2e\x06\x00':
            coding[:] = request[3:]
            return b'\x6e\x06\x00'
        from tests.unit.core.diagnostics.kwp_fakes import default_handler

        return default_handler(request)

    isotp = IsoTpModule(ecu, 0x7E0, 0x7E8)
    kline = KLineModule(ecu, 0x10, handler)
    try:
        scan = await svc.kwp_scan_modules('7E0-7E1', identification='9B', session='', transport='isotp')
        assert scan['transport'] == 'isotp' and scan['scanned'] == 2
        assert [(m['request'], m['identification_text']) for m in scan['modules']] == [('7E0', '4B0907551K  ENGINE')]
        identification = await svc.kwp_read_identification('9B', transport='isotp', request='7E0', response='7E8')
        assert identification['text'] == '4B0907551K  ENGINE'
        block = await svc.kwp_read_measuring_block(1, transport='isotp', session='')
        assert block['group'] == 1

        kline_scan = await svc.kwp_scan_modules('10-11', transport='kline', setup_timeout=0.1)
        assert [m['address'] for m in kline_scan['modules']] == ['10']
        assert (await svc.kwp_read_identification('9B', module='10', transport='kline', session=''))['text'] == (
            '4B0907551K  ENGINE'
        )
        # A UDS record on K-Line goes through the KWP2000 client (0x22/0x2E)
        read = await svc.coding_read('10', 'uds:0600', transport='kline')
        assert read['data'] == '12 34 56'
        written = await svc.coding_write('10', 'uds:0600', data='12 34 57', transport='kline')
        assert written['verified'] and bytes(coding) == b'\x12\x34\x57'
        assert 'Unknown KWP2000 transport' in (await svc.coding_read('10', 'uds:0600', transport='most'))['error']
        assert 'Unknown KWP2000 transport' in (await svc.kwp_scan_modules(transport='most'))['error']
    finally:
        svc.stop()
        isotp.close()
        kline.close()
        ecu.stop()


async def test_kw1281_tools(channel):
    from can_explorer.core.bus.session import BusSession
    from tests.unit.core.diagnostics.kwp_fakes import Kw1281Module

    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu.start()
    module = Kw1281Module(ecu, 0x17)
    svc = service(channel, allow_control=True)
    try:
        ident = await svc.kw1281_read_identification('17')
        assert ident['part_number'] == '1J0920905L' and ident['coding'] == '00400' and ident['workshop_code'] == '99999'
        faults = await svc.kw1281_read_fault_codes('17')
        assert faults['count'] == 2 and faults['fault_codes'][0] == {'code': '00500', 'status': '23'}
        assert (await svc.kw1281_clear_fault_codes('17'))['cleared']
        assert (await svc.kw1281_login(12345, '17', 99999))['logged_in']
        assert 'NAK' in (await svc.kw1281_login(1, '17'))['error']
        # The KWP2000 tools with transport="kw1281": the default session is not sent
        block = await svc.kwp_read_measuring_block(1, module='17', transport='kw1281')
        assert block['group'] == 1 and block['values'][0]['formula'] == '0x01'
        raw = await svc.kwp_request('07', module='17', transport='kw1281')
        assert raw['response'].startswith('FC 01 F4 23') and 'FaultCodes' in raw['description']
        assert (await svc.kwp_read_identification('00', module='17', transport='kw1281'))['text'].startswith(
            '1J0920905L'
        )
        scan = await svc.kwp_scan_modules('17', transport='kw1281', setup_timeout=2.0)
        assert [m['address'] for m in scan['modules']] == ['17']
        assert 'KW1281 keeps' in (await svc.coding_read('17', 'kwp:9A', transport='kw1281'))['error']
        assert not any(title == 0x10 for title, _ in module.requests)  # No session request reached the module
    finally:
        svc.stop()
        module.close()
        ecu.stop()


async def test_isobus_object_pools(channel, tmp_path):
    from pathlib import Path

    from can_explorer.core.bus.session import BusSession
    from tests.unit.core.protocols.test_isobus_decoder import _etp

    data = Path(__file__).resolve().parents[2] / 'data' / 'isobus'
    ddop = (data / 'sprayer.ddop').read_bytes()
    frames = _etp(b'\x61' + ddop, 0xCB00, 0x80, 0xF7)  # A TC client's DDOP transfer
    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu.start()
    svc = service(channel)
    try:
        for frame in frames:
            ecu.send(frame)
        await wait_until(lambda: svc.session.trace.total >= len(frames))
        result = svc.isobus_object_pools(tree=True, save_dir=str(tmp_path))
        [pool] = result['pools']
        assert pool['kind'] == 'ddop' and pool['source'] == '0x80' and pool['objects'] == 97
        assert any('Actual Work State' in row for row in pool['rows'])
        assert Path(pool['saved']).read_bytes() == ddop
        assert 'not a folder' in svc.isobus_object_pools(save_dir=str(tmp_path / 'none'))['error']
    finally:
        svc.stop()
        ecu.stop()


async def test_bap_summary(channel, tmp_path):
    import json

    from can_explorer.core.bus.session import BusSession

    ecu = BusSession(LiveSource(BusConfig('virtual', channel)))
    ecu.start()
    svc = service(channel)
    try:
        for data, can_id in ((b'\x41\xd4\x01', 0x6DD), (b'\x80\x06\x41\xd4\x01\x02\x03\x04', 0x6DD),
                             (b'\xc0\x05\x06', 0x6DD), (b'\x00\x00', 0x3C0)):  # fmt: skip
            ecu.send(can.Message(arbitration_id=can_id, is_extended_id=False, data=data))
        await wait_until(lambda: svc.bap_summary('6DD')['messages'] == 2)
        summary = svc.bap_summary('6DD', skeleton=True)
        assert summary['functions'][0]['lsg'] == '07' and summary['functions'][0]['longest'] == 6
        assert summary['label_skeleton']['ids'] == ['6DD']
        labels = tmp_path / 'bap.json'
        labels.write_text(json.dumps({'ids': ['6DD'], 'lsg': {'07': {'name': 'Tyre pressure'}}}), encoding='utf-8')
        named = svc.bap_summary(labels=str(labels))  # The label file's identifiers
        assert named['messages'] == 2 and named['functions'][0]['name'].startswith('Tyre pressure')
        assert 'Cannot read' in svc.bap_summary(labels=str(tmp_path / 'none.json'))['error']
    finally:
        svc.stop()
        ecu.stop()


async def test_coding_write_needs_control(channel):
    diagnostics = service(channel, allow_diagnostics=True)
    try:
        with pytest.raises(SendNotAllowed):
            await diagnostics.coding_write('01', 'kwp:9A', data='00')
    finally:
        diagnostics.stop()


def test_canxl_logs_are_summarised(channel, tmp_path):
    from can_explorer.core.bus.canxl import CanXlFrame
    from can_explorer.core.logs.canxl_logs import write_candump, write_pcap

    frames = [
        CanXlFrame(0x123, 0x45, 0x04, 0x1, bytes(100), timestamp=1.0, channel='can0'),
        CanXlFrame(0x123, 0x45, 0x04, 0x1, bytes(60), timestamp=1.1, channel='can0'),
        CanXlFrame(0x010, 0x00, 0x0A, 0x2, b'\x01', sec=True, timestamp=1.2, channel='can0'),
        can.Message(timestamp=1.3, arbitration_id=0x7DF, data=bytes(8), is_extended_id=False, channel='can0'),
    ]
    svc = service_unstarted(channel)
    for name, writer in (('xl.log', write_candump), ('xl.pcap', write_pcap)):
        writer(tmp_path / name, frames)
        log = svc.canxl_read_log(str(tmp_path / name), sdt='04', limit=1, data_bytes=4)
        assert (log['canxl_frames'], log['can_cc_frames'], log['can_fd_frames'], log['sec_frames']) == (3, 1, 0, 1)
        assert log['streams'][1] == {
            'vcid': 0x45,
            'priority': '123',
            'sdt': '04',
            'sdt_name': 'IEEE 802.3 (MAC frame)',
            'count': 2,
            'lengths': [60, 100],
        }
        assert log['matching'] == 2 and log['frames'][0]['data'] == '00 00 00 00 …'
    with pytest.raises(ValueError, match='candump logs'):
        svc.canxl_read_log(str(tmp_path / 'trace.blf'))


async def test_canxl_capture_and_send_need_a_canxl_interface(channel):
    svc = service_unstarted(channel, allow_send=True)
    result = await svc.canxl_capture('no-such-if0', seconds=0.1)
    assert not result['captured'] and 'no-such-if0' in result['error']
    assert not svc.canxl_send('no-such-if0', '123', '01')['sent']
    assert 'hex' in svc.canxl_send('no-such-if0', 'XYZ', '01')['error']
    assert 'Priority 000-7FF' in svc.canxl_send('no-such-if0', '800', '01')['error']
    with pytest.raises(SendNotAllowed):
        service_unstarted(channel).canxl_send('no-such-if0', '123', '01')
