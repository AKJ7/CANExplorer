"""The freshness value managers of AUTOSAR SecOC Annex A beyond the single-master scheme: the multi FV management
master method (§11.4) and the complete freshness value (§11.5); per-PDU managers and the trace note."""

import pytest

from can_explorer.core.security import freshness
from can_explorer.core.security.freshness import (
    CompleteFreshness,
    CompleteFreshnessConfig,
    MultiMasterTripResetFreshness,
    PerPduFreshness,
    TripResetMaster,
)
from can_explorer.core.security.secoc_check import (
    CounterFreshness,
    SecOcConfig,
    SecOcError,
    SecOcVerifier,
    StaticSecOcKeys,
    TripResetConfig,
)

KEY = bytes(range(16))
TRIP_RESET = TripResetConfig(trip_bits=8, reset_bits=8, message_bits=8, flag_bits=2)
FULL = TRIP_RESET.full_bits  # 26


def pdu(name, data_id, tx_bits=6, full_bits=FULL):
    return SecOcConfig(name, data_id, 2, 32, full_bits, tx_bits, 'CMAC_AES128', '')


SYNC_A, SYNC_B = pdu('SyncA', 0x10, 16, 16), pdu('SyncB', 0x20, 16, 16)
ENGINE, BRAKE = pdu('Engine', 0x11), pdu('Brake', 0x21)
MASTERS = {'SyncA': ['Engine'], 'SyncB': ['Brake']}


def verifiers(manager_factory):
    keys = StaticSecOcKeys({'*': (KEY, '')})
    return SecOcVerifier(keys, manager_factory()), SecOcVerifier(keys, manager_factory())


def sync(sender, receiver, config, master):
    """The master sends TripResetSyncMsg: both slaves take its counters."""
    value = master.sync_value()
    for verifier in (sender, receiver):
        assert verifier.check(config, _frame(config, value)).ok


def _frame(config, value):
    keys = StaticSecOcKeys({'*': (KEY, '')})
    return SecOcVerifier(keys, CounterFreshness()).secure(config, b'\x00\x00', value)


def test_multi_master_round_trip_and_lost_sync_message():
    factory = lambda: MultiMasterTripResetFreshness(TRIP_RESET, MASTERS)  # noqa: E731
    sender, receiver = verifiers(factory)
    master_a, master_b = TripResetMaster(TRIP_RESET, trip=4), TripResetMaster(TRIP_RESET, trip=9)
    master_a.start(), master_b.start()
    sync(sender, receiver, SYNC_A, master_a)
    sync(sender, receiver, SYNC_B, master_b)
    assert receiver.freshness.synchronised == {'SyncA': True, 'SyncB': True}
    assert receiver.freshness.masters['SyncA'].latest == (5, 0)  # Each master its own counters
    assert receiver.freshness.masters['SyncB'].latest == (10, 0)
    for _ in range(3):
        for config in (ENGINE, BRAKE):
            check = receiver.check(config, sender.secure(config, b'\x12\x34'))
            assert check.ok, check.describe()
    assert receiver.check(ENGINE, sender.secure(ENGINE, b'\x01\x02')).note == 'trip 5 reset 0 msg 4'
    # The receiver loses a synchronisation message of master A: the sender moves on, the receiver still verifies
    master_a.tick()
    frame = _frame(SYNC_A, master_a.sync_value())
    assert sender.check(SYNC_A, frame).ok  # Only the sender got it
    check = receiver.check(ENGINE, sender.secure(ENGINE, b'\x12\x34'))
    assert check.ok and 'reset 1' in check.describe()  # Reset counter + 1 is among the candidates
    master_a.tick()
    sync(sender, receiver, SYNC_A, master_a)  # The next one resynchronises both
    assert receiver.check(ENGINE, sender.secure(ENGINE, b'\x12\x34')).ok
    assert receiver.check(BRAKE, sender.secure(BRAKE, b'\x12\x34')).ok  # Master B unaffected
    note = receiver.check(SYNC_A, _frame(SYNC_A, master_a.sync_value() + 1)).note
    assert note.startswith('TripResetSyncMsg trip 5 reset')
    with pytest.raises(SecOcError, match='not assigned to an FV management master'):
        receiver.freshness.next_value(pdu('Other', 0x30))
    with pytest.raises(SecOcError, match='managed by two masters'):
        MultiMasterTripResetFreshness(TRIP_RESET, {'SyncA': ['Engine'], 'SyncB': ['Engine']})


def test_trip_reset_master():
    master = TripResetMaster(TRIP_RESET)
    assert master.start() == 1 and master.sync_value() == 1 << 8
    assert master.tick() == 1
    master.trip = 255
    assert master.start() == TRIP_RESET.trip_initial  # Back to the initial value after the maximum
    master.reset_counter = 255
    assert master.tick() == 255  # Stays at its maximum


COMPLETE = CompleteFreshnessConfig(trip_bits=8, message_bits=16, clear_acceptance_window=2)
STATUS = pdu('Status', 0x40, 24, 24)


def test_complete_freshness_sending_table_15():
    sender = CompleteFreshness(COMPLETE)
    assert [sender.decompose(sender.next_value(STATUS)) for _ in range(3)] == [(1, 1), (1, 2), (1, 3)]
    sender.new_trip()
    assert sender.decompose(sender.next_value(STATUS)) == (2, 1)  # New trip: the message counter starts again
    sender._sent[0x40] = (2, 0xFFFF)
    assert sender.decompose(sender.next_value(STATUS)) == (2, 0xFFFF)  # Fixed at its maximum
    sender.trip = 255
    assert sender.new_trip() == 1  # After its maximum, the initial value
    with pytest.raises(SecOcError, match='truncates its freshness value'):
        sender.next_value(pdu('Truncated', 0x41, 8, 24))
    with pytest.raises(SecOcError, match='trip \\+ message counter make 24'):
        sender.next_value(pdu('Wrong', 0x42, 26, 26))


def test_complete_freshness_round_trip_and_replay():
    sender, receiver = verifiers(lambda: CompleteFreshness(COMPLETE))
    frames = [sender.secure(STATUS, b'\x00\x01') for _ in range(4)]
    for frame in frames:
        check = receiver.check(STATUS, frame)
        assert check.ok and check.note.startswith('trip 1 msg')
    replay = receiver.check(STATUS, frames[1])
    assert not replay.ok and replay.previous is not None
    sender.freshness.new_trip()
    assert receiver.check(STATUS, sender.secure(STATUS, b'\x00\x01')).ok  # New trip, message counter 1: newer


def test_complete_freshness_trip_wrap_and_out_of_sequence():
    receiver = CompleteFreshness(COMPLETE)
    value = receiver.compose
    assert receiver.accepted(STATUS, value(254, 7)) is None
    assert receiver.accepted(STATUS, value(1, 1)) is None  # Wrapped: within ClearAcceptanceWindow, check skipped
    assert receiver.accepted(STATUS, value(1, 1)) == value(1, 1)  # Now a replay again
    assert receiver.accepted(STATUS, value(0xFF, 0xFFFF)) is None  # Not wrapped: bigger
    receiver.reset()
    receiver.accepted(STATUS, value(100, 5))
    assert receiver.accepted(STATUS, value(1, 1)) == value(100, 5)  # Far from the maximum: no wrap
    assert receiver.accepted(STATUS, value(100, 0xFFFF)) is None
    assert receiver.accepted(STATUS, value(100, 0xFFFF)) is None  # The maximum message counter repeats

    listed = CompleteFreshness(CompleteFreshnessConfig(8, 16, out_of_sequence='list', list_size=3))
    for message in (10, 12, 13):
        assert listed.accepted(STATUS, value(1, message)) is None
    assert listed.accepted(STATUS, value(1, 11)) is None  # Out of order, not received yet: within the list's range
    assert listed.accepted(STATUS, value(1, 11)) == value(1, 13)  # Received already
    assert listed.accepted(STATUS, value(1, 9)) == value(1, 13)  # Below the smallest listed value (tolerance)

    window = CompleteFreshness(CompleteFreshnessConfig(8, 16, out_of_sequence='window', tolerance_window=2))
    assert window.accepted(STATUS, value(1, 20)) is None
    assert window.accepted(STATUS, value(1, 18)) is None  # Reference - 2
    assert window.accepted(STATUS, value(1, 17)) == value(1, 20)  # Outside the tolerance window
    with pytest.raises(SecOcError, match='list'):
        CompleteFreshnessConfig(out_of_sequence='other')
    with pytest.raises(SecOcError, match='at most 64 bits'):
        CompleteFreshnessConfig(trip_bits=24, message_bits=48)


def test_per_pdu_managers_and_the_registry():
    complete = CompleteFreshness(COMPLETE)
    shared = PerPduFreshness(CounterFreshness(), {'Status': complete})
    assert shared.manager(STATUS) is complete and isinstance(shared.manager(ENGINE), CounterFreshness)
    sender, receiver = verifiers(lambda: PerPduFreshness(CounterFreshness(), {'Status': CompleteFreshness(COMPLETE)}))
    counter_pdu = pdu('Plain', 0x50, 8, 32)
    for config in (STATUS, counter_pdu):
        assert receiver.check(config, sender.secure(config, b'\x00\x01')).ok
    assert receiver.check(STATUS, sender.secure(STATUS, b'\x00\x01')).note == 'trip 1 msg 2'
    registry = freshness.FreshnessRegistry()
    registry.add('oem', lambda: CompleteFreshness(COMPLETE), 'add-on OEM')
    assert registry.names() == ['counter', 'oem'] and isinstance(registry.create('oem'), CompleteFreshness)
    registry.add('broken', object, 'add-on Bad')
    with pytest.raises(SecOcError, match='has no received'):
        registry.create('broken')
    registry.remove_source('add-on OEM')
    with pytest.raises(SecOcError, match="No freshness manager named 'oem'"):
        registry.create('oem')
