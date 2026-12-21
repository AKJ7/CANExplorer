"""Simulated modules for testing a plugin's diagnostic requests (`ctx.diagnostics`, plugin API 1.1) without hardware.

    from can_explorer.testing.diagnostics import simulated_diagnostics

    async def test_reads_the_vin():
        async with simulated_diagnostics() as bench:
            bench.uds_server.dids[0xF190] = b'WVWZZZ1KZ6W000001'
            async with bench.access.uds(0x7E0, 0x7E8) as uds:
                assert await uds.read_data_by_identifier(0xF190) == b'WVWZZZ1KZ6W000001'

The bench is two virtual-bus sessions on one channel: the tester's (the "active connection" a plugin's requests go
to) and the modules' side, with

- a UDS server (`core/bench/simulation.py:UdsServer`) answering on ISO-TP `uds_request` → `uds_response` (7E0/7E8 by
  default; add more with `add_uds_module`);
- VW TP 2.0 modules (`SimulatedTp20Module`) at the logical addresses given, answering KWP2000 requests with a
  handler (`kwp_answers` by default; add more with `add_tp20_module`).

`bench.access` is a real `DiagnosticsAccess` with consent already given, so the same code paths run as in the app.
"""

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Dict, Iterable, List, Mapping, Optional

import can

from can_explorer.core.app.plugin_diagnostics import DiagnosticsAccess, DiagnosticsHost, TransportLocks
from can_explorer.core.bench.simulation import UdsEcuSimulator, UdsServer
from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.diagnostics.tp20 import (
    OP_SETUP_POSITIVE,
    OP_SETUP_REQUEST,
    SETUP_ID,
    ChannelParameters,
    ChannelSetup,
    Tp20Channel,
    Tp20Error,
)

Handler = Callable[[bytes], Optional[bytes]]


def kwp_answers(identification: Mapping[int, bytes] = (), blocks: Mapping[int, bytes] = ()) -> Handler:
    """A KWP2000 handler: StartDiagnosticSession and TesterPresent answered positively, ReadEcuIdentification
    (1A <option>) from `identification`, ReadDataByLocalIdentifier (21 <group>) from `blocks`; anything else
    "service not supported" (7F <sid> 11). The data is whatever the test gives: nothing VW-specific is built in."""
    identification, blocks = dict(identification), dict(blocks)

    def handle(request: bytes) -> Optional[bytes]:
        request = bytes(request)
        if not request:
            return None
        sid = request[0]
        if sid == 0x10 and len(request) >= 2:
            return bytes([0x50, request[1]])
        if sid == 0x3E:
            return b'\x7e'
        if sid == 0x1A and len(request) >= 2 and request[1] in identification:
            return bytes([0x5A, request[1]]) + identification[request[1]]
        if sid == 0x21 and len(request) >= 2 and request[1] in blocks:
            return bytes([0x61, request[1]]) + blocks[request[1]]
        return bytes([0x7F, sid, 0x11])

    return handle


class SimulatedTp20Module:
    """A module end of VW TP 2.0 (core/diagnostics/tp20.py) at logical address `module`: it answers the channel setup
    on 0x200 + module with a positive response (transmitting on the identifier the tester asked for, listening on
    `rx_id`), then answers each request with `handler(payload)` (None: no answer). `refuse` answers the setup with
    that opcode instead. `requests` records what it received."""

    def __init__(
        self,
        session: BusSession,
        module: int,
        handler: Optional[Handler] = None,
        rx_id: Optional[int] = None,
        refuse: Optional[int] = None,
        parameters: Optional[ChannelParameters] = None,
    ):
        self.session, self.module = session, module
        self.handler = handler or kwp_answers()
        self.rx_id = rx_id if rx_id is not None else 0x740 + (module & 0x3F)
        self.refuse = refuse
        self.parameters = parameters or ChannelParameters(0x0F, 0.1, 0.01)
        self.channel: Optional[Tp20Channel] = None
        self.requests: List[bytes] = []
        self.setups = 0
        self._task: Optional[asyncio.Task] = None
        session.add_message_listener(self._on_setup, ids=[SETUP_ID])

    @property
    def connected(self) -> bool:
        return self.channel is not None and self.channel.open

    def _on_setup(self, msg: can.Message) -> None:
        if not msg.is_rx or not msg.data or msg.data[0] != self.module:
            return
        request = ChannelSetup.parse(bytes(msg.data))
        if request is None or request.opcode != OP_SETUP_REQUEST:
            return
        self.setups += 1
        if self.refuse is not None:
            self._send(SETUP_ID + self.module, ChannelSetup(0x00, self.refuse, None, None).encode())
            return
        if self.channel is not None:
            self.channel.close()
        if self._task is not None:
            self._task.cancel()
        self.channel = Tp20Channel(self.session, request.tx_id, self.rx_id, self.parameters)
        self._send(SETUP_ID + self.module, ChannelSetup(0x00, OP_SETUP_POSITIVE, request.tx_id, self.rx_id).encode())
        self._task = asyncio.get_running_loop().create_task(self._serve(self.channel), name='TP 2.0 module')

    def _send(self, can_id: int, data: bytes) -> None:
        self.session.send(can.Message(arbitration_id=can_id, is_extended_id=False, data=data))

    async def _serve(self, channel: Tp20Channel) -> None:
        while channel.open:
            try:
                payload = await channel.receive(10)
            except Tp20Error:
                return
            self.requests.append(bytes(payload))
            response = self.handler(bytes(payload))
            if response:
                await channel.send(response)

    def close(self) -> None:
        self.session.remove_message_listener(self._on_setup)
        if self._task is not None:
            self._task.cancel()
        if self.channel is not None:
            self.channel.close()


@dataclass
class DiagnosticsBench:
    """See the module docstring. `tester` is the active connection; `modules` the bus the simulated modules sit on."""

    tester: BusSession
    modules: BusSession
    access: DiagnosticsAccess
    locks: TransportLocks
    uds_servers: Dict[int, UdsServer] = field(default_factory=dict)  # By request identifier
    tp20_modules: Dict[int, SimulatedTp20Module] = field(default_factory=dict)  # By logical address
    _simulators: List[Any] = field(default_factory=list)

    @property
    def uds_server(self) -> UdsServer:
        """The first UDS server (7E0/7E8 unless the bench was made otherwise)."""
        return next(iter(self.uds_servers.values()))

    def add_uds_module(self, request: int, response: int, server: Optional[UdsServer] = None) -> UdsServer:
        server = server or UdsServer()
        simulator = UdsEcuSimulator(self.modules, request, response, server, functional_id=None)
        simulator.start()
        self._simulators.append(simulator)
        self.uds_servers[request] = server
        return server

    def add_tp20_module(self, module: int, handler: Optional[Handler] = None, **options) -> SimulatedTp20Module:
        simulated = SimulatedTp20Module(self.modules, module, handler, **options)
        self._simulators.append(simulated)
        self.tp20_modules[module] = simulated
        return simulated

    def access_for(self, plugin: str, allowed: bool = True, ask: Optional[Callable[[str, str], Any]] = None):
        """Another plugin's access to the same bench (to test exclusive use), sharing the bench's locks."""
        host = DiagnosticsHost(session=lambda: self.tester, name=lambda: 'virtual', ask=ask)
        return DiagnosticsAccess(plugin, lambda: host, lambda: allowed, self.locks)

    def close(self) -> None:
        self.access.close()
        for simulator in self._simulators:
            simulator.stop() if hasattr(simulator, 'stop') else simulator.close()
        self._simulators.clear()


@asynccontextmanager
async def simulated_diagnostics(
    plugin: str = 'test',
    uds: Iterable[tuple] = ((0x7E0, 0x7E8),),
    tp20: Iterable[int] = (0x01,),
    tp20_handler: Optional[Handler] = None,
) -> AsyncIterator[DiagnosticsBench]:
    """A started DiagnosticsBench (needs a running event loop): UDS servers at the (request, response) pairs of
    `uds`, TP 2.0 modules at the logical addresses of `tp20` answering with `tp20_handler` (default `kwp_answers()`).
    Everything is stopped afterwards."""
    channel = f'plugin-diagnostics-{uuid.uuid4().hex}'
    tester = BusSession(LiveSource(BusConfig('virtual', channel)))
    modules = BusSession(LiveSource(BusConfig('virtual', channel)))
    tester.start()
    modules.start()
    locks = TransportLocks()
    host = DiagnosticsHost(session=lambda: tester, name=lambda: 'virtual')
    bench = DiagnosticsBench(tester, modules, DiagnosticsAccess(plugin, lambda: host, lambda: True, locks), locks)
    try:
        for request, response in uds:
            bench.add_uds_module(request, response)
        for module in tp20:
            bench.add_tp20_module(module, tp20_handler)
        yield bench
    finally:
        bench.close()
        tester.stop()
        modules.stop()
