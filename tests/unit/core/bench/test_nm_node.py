"""The CanNm state machine: transitions and timers on a simulated clock, two nodes agreeing on sleep, the Repeat
Message Request bit, the PDU layout, and a node on a virtual bus."""

import asyncio
import uuid

import can
import pytest

from can_explorer.core.bench import nm_node as nm
from can_explorer.core.bench.nm_node import NmConfig, NmError, NmNode, NmRunner
from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
from can_explorer.core.protocols.nm import parse

TIMES = dict(cycle_time=0.1, timeout=0.5, repeat_message_time=0.3, wait_bus_sleep_time=0.4)


def network(*nodes, until, step=0.01, start=0.0, actions=None):
    """Run nodes that hear each other's PDUs from `start` to `until`; `actions` maps a time to a callable."""
    actions = dict(actions or {})
    states = []
    now = start
    while now <= until + 1e-9:
        for at in [at for at in actions if at <= now + 1e-9]:
            actions.pop(at)(now)
        for node in nodes:
            for frame in node.tick(now):
                for other in nodes:
                    if other is not node:
                        other.receive(frame, now)
        states.append((round(now, 2), tuple(node.state for node in nodes)))
        now += step
    return states


def test_single_node_lifecycle():
    node = NmNode(NmConfig(0x11, 0x511, **TIMES))
    states = dict(network(node, until=2.0, actions={0.1: node.network_request, 0.6: node.network_release}))
    assert states[0.0] == (nm.BUS_SLEEP,)
    assert states[0.1] == (nm.REPEAT_MESSAGE,)
    assert states[0.45] == (nm.NORMAL_OPERATION,)  # Repeat message time 0.3 s
    assert states[0.6] == (nm.READY_SLEEP,)
    assert states[1.1] == (nm.PREPARE_BUS_SLEEP,)  # NM timeout 0.5 s after the last PDU sent
    assert states[1.55] == (nm.BUS_SLEEP,)  # Wait bus sleep time 0.4 s
    assert node.sent == 5  # 0.1 … 0.5 every 0.1 s


def test_two_nodes_sleep_together_and_wake_on_request():
    a = NmNode(NmConfig(0x01, 0x501, **TIMES))
    b = NmNode(NmConfig(0x02, 0x502, **TIMES))
    states = dict(
        network(
            a,
            b,
            until=4.0,
            actions={
                0.0: a.network_request,
                0.05: b.network_request,
                0.8: a.network_release,
                1.5: b.network_release,
                3.0: b.network_request,
            },  # fmt: skip
        )
    )
    assert states[0.6] == (nm.NORMAL_OPERATION, nm.NORMAL_OPERATION)
    assert states[1.2] == (nm.READY_SLEEP, nm.NORMAL_OPERATION)  # B's PDUs keep A awake
    assert states[2.2][0] == states[2.2][1] == nm.PREPARE_BUS_SLEEP  # Both time out together
    assert states[2.8] == (nm.BUS_SLEEP, nm.BUS_SLEEP)
    assert states[3.05] == (nm.REPEAT_MESSAGE, nm.REPEAT_MESSAGE)  # B wakes, A joins passively
    assert states[3.5] == (nm.READY_SLEEP, nm.NORMAL_OPERATION)


def test_repeat_message_request_bit():
    a = NmNode(NmConfig(0x01, 0x501, **TIMES))
    b = NmNode(NmConfig(0x02, 0x502, **TIMES))
    states = dict(network(a, b, until=1.2, actions={0.0: a.network_request, 0.01: b.network_request,
                                                     0.6: a.repeat_message_request}))  # fmt: skip
    assert states[0.55] == (nm.NORMAL_OPERATION, nm.NORMAL_OPERATION)
    assert states[0.65] == (nm.REPEAT_MESSAGE, nm.REPEAT_MESSAGE)
    assert any('repeat message request from node 0x01' in text for _, text in b.events)


def test_no_passive_wakeup_and_foreign_frames():
    node = NmNode(NmConfig(0x11, 0x511, passive_wakeup=False, **TIMES))
    node.receive(can.Message(arbitration_id=0x520, is_extended_id=False, data=b'\x20\x00'), 0.0)
    assert node.state == nm.BUS_SLEEP
    awake = NmNode(NmConfig(0x11, 0x511, **TIMES))
    awake.receive(can.Message(arbitration_id=0x123, is_extended_id=False, data=b'\x20\x00'), 0.0)
    assert awake.state == nm.BUS_SLEEP and awake.received == 0


def test_pdu_layout():
    node = NmNode(NmConfig(0x2A, 0x52A, user_data=b'\xaa\xbb', **TIMES))
    node.network_request(0.0)
    (frame,) = node.tick(0.0)
    pdu = parse(bytes(frame.data))
    assert frame.arbitration_id == 0x52A and len(frame.data) == 8
    assert pdu.source_node == 0x2A and pdu.active_wakeup and not pdu.repeat_message
    assert bytes(frame.data)[2:4] == b'\xaa\xbb'
    pn = NmNode(NmConfig(0x2A, 0x52A, pn_requests=(0, 9), **TIMES))
    pn.network_request(0.0)
    (frame,) = pn.tick(0.0)
    assert parse(bytes(frame.data)).pn_requests == (0, 9)


@pytest.mark.parametrize(
    'arguments',
    [{'node_id': 300}, {'length': 1}, {'cycle_time': 0}, {'timeout': 0.1, 'cycle_time': 0.2}, {'control_pos': 0}],
)
def test_invalid_configuration(arguments):
    with pytest.raises(NmError):
        NmConfig(**{'node_id': 1, 'nm_id': 0x501, **arguments})


async def test_nodes_on_a_virtual_bus():
    channel = f'nm-{uuid.uuid4().hex}'
    sessions = [BusSession(LiveSource(BusConfig('virtual', channel))) for _ in range(2)]
    for session in sessions:
        session.start()
    fast = dict(cycle_time=0.02, timeout=0.1, repeat_message_time=0.06, wait_bus_sleep_time=0.08)
    a = NmRunner(sessions[0], NmNode(NmConfig(1, 0x501, **fast)))
    b = NmRunner(sessions[1], NmNode(NmConfig(2, 0x502, **fast)))
    try:
        a.start()
        b.start()
        a.request()
        await asyncio.sleep(0.05)
        assert b.node.state == nm.REPEAT_MESSAGE  # Woken by A's PDUs
        a.release()
        await asyncio.sleep(0.5)
        assert a.node.state == b.node.state == nm.BUS_SLEEP and not a.errors
    finally:
        a.stop()
        b.stop()
        for session in sessions:
            session.stop()
