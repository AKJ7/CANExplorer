"""The minimal working set against a simulated VT: the sequence of AgIsoStack++'s VT client (address claim, VT
status, working set master and maintenance, get memory, object pool transfer over ETP, end of object pool)."""

import asyncio
import uuid
from pathlib import Path

import can
import pytest

from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.networks.isobus_vt_client import VtClientError, WorkingSetClient
from can_explorer.core.networks.j1939_tools import J1939Name, TransportResponder, build_can_id
from can_explorer.core.protocols.isobus import IsobusDecoder
from can_explorer.core.protocols.j1939 import J1939Id

POOL = (Path(__file__).resolve().parents[3] / 'data' / 'isobus' / 'seeder.iop').read_bytes()
VT_ADDRESS = 0x26
NAME = J1939Name((1 << 63) | (2 << 60) | (4 << 49) | 0x1234)  # Agriculture, planter/seeder, arbitrary address


class SimulatedVt:
    """Announces itself, answers Get Memory and End of Object Pool, and keeps the pools it receives."""

    def __init__(self, session, memory_ok: bool = True, refuse: bool = False):
        self.session, self.memory_ok, self.refuse = session, memory_ok, refuse
        self.decoder = IsobusDecoder()  # Reassembles the transfers, as for the trace
        self.maintenance = []
        self.working_set_master = []
        self._responder = TransportResponder.attach(session, VT_ADDRESS)
        session.add_message_listener(self.on_message)
        self._status = asyncio.ensure_future(self._announce())

    async def _announce(self):
        while True:
            self._send(0xE6FF, [0xFE, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x00, 0xFF])
            await asyncio.sleep(0.05)

    def _send(self, pgn_and_destination: int, data):
        can_id = (5 << 26) | (pgn_and_destination << 8) | VT_ADDRESS
        self.session.send(can.Message(arbitration_id=can_id, is_extended_id=True, data=bytes(data)))

    def on_message(self, msg: can.Message):
        if not msg.is_rx or not msg.is_extended_id:
            return
        ident = J1939Id.from_can_id(msg.arbitration_id)
        self.decoder.describe(msg)
        if ident.pgn == 0xFE0D:
            self.working_set_master.append(bytes(msg.data))
        if ident.pgn != 0xE700 or ident.destination_address != VT_ADDRESS or not msg.data:
            return
        data, client = bytes(msg.data), ident.source_address
        if data[0] == 0xFF:
            self.maintenance.append(data[1])
        elif data[0] == 0xC0:
            self._send(0xE600 | client, [0xC0, 6, 0 if self.memory_ok else 1, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])
        elif data[0] == 0x12:
            if self.refuse:  # Errors in the pool: object 1234 of parent 1000 refers to a missing object
                self._send(0xE600 | client, [0x12, 0x01, 0xE8, 0x03, 0xD2, 0x04, 0x02, 0xFF])
            else:
                self._send(0xE600 | client, [0x12, 0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0x00, 0xFF])

    def close(self):
        self._status.cancel()
        self.session.remove_message_listener(self.on_message)
        self._responder.close()


@pytest.fixture
async def sessions():
    channel = f'isobus-{uuid.uuid4().hex}'
    implement = BusSession(LiveSource(BusConfig('virtual', channel)))
    vt = BusSession(LiveSource(BusConfig('virtual', channel)))
    implement.start()
    vt.start()
    yield implement, vt
    implement.stop()
    vt.stop()


async def test_the_pool_is_uploaded_and_the_working_set_kept_alive(sessions):
    implement, vt_session = sessions
    vt = SimulatedVt(vt_session)
    log = []
    client = WorkingSetClient(implement, NAME, POOL, address=0x80, log=log.append)
    try:
        result = await client.upload()
        assert (result.vt_address, result.vt_version, result.address) == (VT_ADDRESS, 6, 0x80)
        assert client.connected
        [pool] = vt.decoder.pools
        assert pool.kind == 'vt' and pool.source == 0x80 and pool.data == POOL
        assert vt.working_set_master == [b'\x01' + b'\xff' * 7]
        assert vt.maintenance[0] == 0x01  # Initiating
        await asyncio.sleep(1.2)
        assert 0x00 in vt.maintenance[1:]  # Then every second
        assert 'Object pool accepted' in log[-1]
    finally:
        client.close()
        vt.close()


async def test_a_refused_pool_names_the_faulty_object(sessions):
    implement, vt_session = sessions
    vt = SimulatedVt(vt_session, refuse=True)
    client = WorkingSetClient(implement, NAME, POOL, address=0x80)
    try:
        with pytest.raises(
            VtClientError, match='errors in the object pool, unknown object reference .*object 1234, parent 1000'
        ):
            await client.upload()
    finally:
        client.close()
        vt.close()


async def test_not_enough_memory(sessions):
    implement, vt_session = sessions
    vt = SimulatedVt(vt_session, memory_ok=False)
    client = WorkingSetClient(implement, NAME, POOL, address=0x80)
    try:
        with pytest.raises(VtClientError, match='not enough memory'):
            await client.upload()
    finally:
        client.close()
        vt.close()


async def test_no_vt(sessions):
    implement, _ = sessions
    client = WorkingSetClient(implement, NAME, POOL, address=0x80, status_timeout=0.3)
    try:
        with pytest.raises(VtClientError, match='No VT on the bus'):
            await client.upload()
    finally:
        client.close()
    with pytest.raises(VtClientError, match='empty'):
        await WorkingSetClient(implement, NAME, b'').upload()


def test_identifiers():
    assert build_can_id(0xE700, 0x80, VT_ADDRESS, 5) == (5 << 26) | (0xE726 << 8) | 0x80
