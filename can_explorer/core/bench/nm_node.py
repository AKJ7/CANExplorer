"""An AUTOSAR CAN Network Management (CanNm) node: the state machine an ECU uses to keep a CAN network awake and to
go to sleep together with the other nodes, following the AUTOSAR SWS CAN Network Management (a free document).

States and transitions (SWS CanNm, chapter 7):

- **Bus-Sleep** — silent. A network request (active wake-up) or, when `passive_wakeup`, a received NM PDU starts
  the network: → Repeat Message.
- **Repeat Message** — NM PDUs every `cycle_time`, for `repeat_message_time`; then → Normal Operation if the
  network is requested, else → Ready Sleep.
- **Normal Operation** — NM PDUs every `cycle_time`; a release → Ready Sleep; a received Repeat Message Request bit,
  or `repeat_message_request()`, → Repeat Message.
- **Ready Sleep** — no NM PDUs; a request → Normal Operation; a received Repeat Message Request → Repeat Message;
  when no NM PDU was seen for `timeout` (the NM-Timeout timer) → Prepare Bus-Sleep.
- **Prepare Bus-Sleep** — silent for `wait_bus_sleep_time`, then → Bus-Sleep; a request or a received NM PDU → Repeat
  Message.

The NM-Timeout timer restarts with every NM PDU received or sent in Network Mode. When it expires in Repeat Message
or Normal Operation it is restarted (the SWS reports this as a timeout error, kept in `events`).

The PDU uses the default layout of core/protocols/nm.py: byte 0 the Source Node Identifier, byte 1 the Control Bit
Vector (Repeat Message Request 0x01, Active Wake-up 0x10, Partial Network Information 0x80), then the user data or,
with partial networking, the PNC request bits. Positions are configurable.

Not implemented: OSEK/VDX direct NM (the token ring), immediate transmissions (CanNmImmediateNmTransmissions), bus
load reduction, the coordinator sleep bit, and the car wake-up bit.

`NmNode` is a pure state machine driven by `tick(now)` and `receive(msg, now)` (testable without a bus);
`NmRunner` runs one on a BusSession and the event loop. Qt-free.
"""

import asyncio
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Deque, List, Optional, Tuple

import can

from can_explorer.core.protocols.nm import CBV_ACTIVE_WAKEUP, CBV_PN_INFO, CBV_REPEAT_MESSAGE, parse

BUS_SLEEP = 'bus_sleep'
PREPARE_BUS_SLEEP = 'prepare_bus_sleep'
REPEAT_MESSAGE = 'repeat_message'
NORMAL_OPERATION = 'normal_operation'
READY_SLEEP = 'ready_sleep'
STATES = (BUS_SLEEP, PREPARE_BUS_SLEEP, REPEAT_MESSAGE, NORMAL_OPERATION, READY_SLEEP)
NETWORK_MODE = (REPEAT_MESSAGE, NORMAL_OPERATION, READY_SLEEP)
TICK = 0.005


class NmError(ValueError):
    """A configuration that cannot work."""


@dataclass
class NmConfig:
    node_id: int
    nm_id: int  # CAN identifier of this node's NM PDU
    rx_base: int = 0x500  # NM PDUs of the network: identifiers in rx_base … rx_base + rx_count - 1
    rx_count: int = 0x100
    extended: bool = False
    length: int = 8
    cycle_time: float = 0.5  # CanNmMsgCycleTime
    timeout: float = 2.0  # CanNmTimeoutTime
    repeat_message_time: float = 1.5  # CanNmRepeatMessageTime
    wait_bus_sleep_time: float = 1.5  # CanNmWaitBusSleepTime
    passive_wakeup: bool = True  # Join the network when an NM PDU is received in Bus-Sleep
    user_data: bytes = b''
    pn_requests: Tuple[int, ...] = ()  # Partial network clusters this node requests (sets the PNI bit)
    source_pos: int = 0
    control_pos: int = 1

    def __post_init__(self) -> None:
        if not 0 <= self.node_id <= 0xFF:
            raise NmError('The node identifier is a byte (0-255)')
        if not 2 <= self.length <= 64:
            raise NmError('An NM PDU has 2 to 64 bytes')
        if min(self.cycle_time, self.timeout, self.repeat_message_time, self.wait_bus_sleep_time) <= 0:
            raise NmError('The NM times must be greater than 0')
        if self.timeout <= self.cycle_time:
            raise NmError('The NM timeout must be longer than the NM message cycle time')
        if max(self.source_pos, self.control_pos) >= self.length or self.source_pos == self.control_pos:
            raise NmError('The node identifier and control bit vector need two different bytes of the PDU')
        self.user_data = bytes(self.user_data)

    def is_nm(self, msg: can.Message) -> bool:
        return (
            msg.is_extended_id == self.extended
            and self.rx_base <= msg.arbitration_id < self.rx_base + self.rx_count
            and not msg.is_error_frame
            and not msg.is_remote_frame
        )


class NmNode:
    """The CanNm state machine of one node; `tick` returns the NM PDUs to send now."""

    def __init__(self, config: NmConfig, now: float = 0.0):
        self.config = config
        self.state = BUS_SLEEP
        self.requested = False
        self.events: Deque[Tuple[float, str]] = deque(maxlen=500)
        self.sent = 0
        self.received = 0
        self._entered = now
        self._timeout_at: Optional[float] = None
        self._next_send: Optional[float] = None
        self._repeat_bit = False
        self._active_wakeup = False

    # Requests (from ComM, a panel, a script)

    def network_request(self, now: float) -> None:
        self.requested = True
        if self.state in (BUS_SLEEP, PREPARE_BUS_SLEEP):
            self._active_wakeup = True
            self._enter(REPEAT_MESSAGE, now, 'network requested')
        elif self.state == READY_SLEEP:
            self._enter(NORMAL_OPERATION, now, 'network requested')

    def network_release(self, now: float) -> None:
        self.requested = False
        if self.state == NORMAL_OPERATION:
            self._enter(READY_SLEEP, now, 'network released')

    def repeat_message_request(self, now: float) -> None:
        """Ask every node to (re)enter Repeat Message: sends the Repeat Message Request bit."""
        if self.state in (NORMAL_OPERATION, READY_SLEEP):
            self._repeat_bit = True
            self._enter(REPEAT_MESSAGE, now, 'repeat message requested')

    # Bus events

    def receive(self, msg: can.Message, now: float) -> None:
        config = self.config
        if not config.is_nm(msg) or msg.arbitration_id == config.nm_id:
            return
        pdu = parse(
            bytes(msg.data), config.source_pos, config.control_pos, max(config.source_pos, config.control_pos) + 1
        )
        if pdu is None:
            return
        self.received += 1
        if self.state == BUS_SLEEP:
            if config.passive_wakeup:
                self._enter(REPEAT_MESSAGE, now, f'NM PDU from node 0x{pdu.source_node:02X}: passive wake-up')
            return
        if self.state == PREPARE_BUS_SLEEP:
            self._enter(REPEAT_MESSAGE, now, f'NM PDU from node 0x{pdu.source_node:02X}')
            return
        self._timeout_at = now + config.timeout
        if pdu.repeat_message and self.state in (NORMAL_OPERATION, READY_SLEEP):
            self._enter(REPEAT_MESSAGE, now, f'repeat message request from node 0x{pdu.source_node:02X}')

    def tick(self, now: float) -> List[can.Message]:
        """Run the timers up to `now`; the PDUs to send now."""
        config = self.config
        frames = []
        if self.state == PREPARE_BUS_SLEEP and now >= self._entered + config.wait_bus_sleep_time:
            self._enter(BUS_SLEEP, now, 'wait bus sleep time expired')
        if self.state == REPEAT_MESSAGE and now >= self._entered + config.repeat_message_time:
            self._repeat_bit = False
            self._enter(NORMAL_OPERATION if self.requested else READY_SLEEP, now, 'repeat message time expired')
        if self.state in NETWORK_MODE and self._timeout_at is not None and now >= self._timeout_at:
            if self.state == READY_SLEEP:
                self._enter(PREPARE_BUS_SLEEP, now, 'NM timeout')
            else:
                self.events.append((now, 'NM timeout in ' + self.state + ' (timer restarted)'))
                self._timeout_at = now + config.timeout
        if self.state in (REPEAT_MESSAGE, NORMAL_OPERATION) and self._next_send is not None and now >= self._next_send:
            frames.append(self.pdu())
            self.sent += 1
            self._timeout_at = now + config.timeout
            while self._next_send <= now:
                self._next_send += config.cycle_time
        return frames

    def _enter(self, state: str, now: float, reason: str) -> None:
        previous, self.state, self._entered = self.state, state, now
        self.events.append((now, f'{previous} → {state}: {reason}'))
        if state in (BUS_SLEEP, PREPARE_BUS_SLEEP):
            self._timeout_at = self._next_send = None
            self._active_wakeup = self._repeat_bit = False
            return
        if previous not in NETWORK_MODE:
            self._timeout_at = now + self.config.timeout
        if state == READY_SLEEP:
            self._next_send = None
        elif self._next_send is None:
            self._next_send = now  # The first PDU at once

    def pdu(self) -> can.Message:
        config = self.config
        data = bytearray(config.length)
        control = (CBV_REPEAT_MESSAGE if self._repeat_bit else 0) | (CBV_ACTIVE_WAKEUP if self._active_wakeup else 0)
        start = max(config.source_pos, config.control_pos) + 1
        if config.pn_requests:
            control |= CBV_PN_INFO
            for cluster in config.pn_requests:
                if start + cluster // 8 < config.length:
                    data[start + cluster // 8] |= 1 << (cluster % 8)
        else:
            user = config.user_data[: config.length - start]
            data[start : start + len(user)] = user
        data[config.source_pos] = config.node_id
        data[config.control_pos] = control
        return can.Message(
            arbitration_id=config.nm_id,
            is_extended_id=config.extended,
            is_fd=config.length > 8,
            data=bytes(data),
        )

    def status(self):
        return {
            'state': self.state,
            'requested': self.requested,
            'sent': self.sent,
            'received': self.received,
            'events': [text for _, text in list(self.events)[-10:]],
        }


class NmRunner:
    """Runs an NmNode on a session: NM PDUs of the network go to `receive`, `tick` runs every 5 ms on the event loop
    and its PDUs are sent on the session."""

    def __init__(self, session, node: NmNode, clock: Callable[[], float] = time.monotonic):
        self.session = session
        self.node = node
        self.clock = clock
        self._task: Optional[asyncio.Task] = None
        self.errors: List[str] = []

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _listener(self, msg: can.Message) -> None:
        if msg.is_rx:
            self.node.receive(msg, self.clock())

    def start(self) -> None:
        if self.running:
            return
        self.session.add_message_listener(self._listener)
        self._task = asyncio.get_running_loop().create_task(self._run(), name=f'NM node {self.node.config.node_id}')

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
            self.session.remove_message_listener(self._listener)

    def request(self) -> None:
        self.node.network_request(self.clock())

    def release(self) -> None:
        self.node.network_release(self.clock())

    def repeat_message(self) -> None:
        self.node.repeat_message_request(self.clock())

    async def _run(self) -> None:
        while True:
            for frame in self.node.tick(self.clock()):
                try:
                    self.session.send(frame)
                except Exception as e:  # noqa: BLE001 - reported, the state machine goes on
                    if str(e) not in self.errors:
                        self.errors.append(str(e))
            await asyncio.sleep(TICK)
