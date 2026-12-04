"""The SHE memory update protocol against the test vectors of the SHE functional specification v1.1 (rev 439), as
republished by AUTOSAR (AUTOSAR_TR_SecureHardwareExtensions, R21-11), §4.13."""

import pytest

from can_explorer.core.security import she
from can_explorer.core.security.she import SheError


def h(text: str) -> bytes:
    return bytes.fromhex(text.replace(' ', ''))


def test_miyaguchi_preneel_4_13_2_4():
    message = h('6bc1bee22e409f96e93d7e117393172a ae2d8a571e03ac9c9eb76fac45af8e51')
    assert she.pad(message)[32:] == h('80000000000000000000000000000100')  # PADDING
    assert she.miyaguchi_preneel(message) == h('c7277a0dc1fb853b5f4d9cbd26be40c6')


def test_key_derivation_4_13_2_5():
    assert she.KEY_UPDATE_ENC_C == h('010153484500800000000000000000b0')
    assert she.kdf(h('000102030405060708090a0b0c0d0e0f'), she.KEY_UPDATE_ENC_C) == h('118a46447a770d87828a69c222e2d17e')


AUTH_KEY = h('000102030405060708090a0b0c0d0e0f')  # KEY_AuthID
NEW_KEY = h('0f0e0d0c0b0a09080706050403020100')  # KEY_NEW
UID = h('000000000000000000000000000001')


def test_memory_update_protocol_4_13_2_10():
    assert she.kdf(AUTH_KEY, she.KEY_UPDATE_MAC_C) == h('2ebb2a3da62dbd64b18ba6493e9fbe22')  # K2
    assert she.kdf(NEW_KEY, she.KEY_UPDATE_ENC_C) == h('ed2de7864a47f6bac319a9dc496a788f')  # K3
    assert she.kdf(NEW_KEY, she.KEY_UPDATE_MAC_C) == h('ec9386fefaa1c598246144343de5f26a')  # K4
    messages = she.update_messages(AUTH_KEY, NEW_KEY, UID, she.KEY_1, she.MASTER_ECU_KEY, counter=1, flags=0)
    assert messages.m1 == h('00000000000000000000000000000141')
    assert messages.m2 == h('2b111e2d93f486566bcbba1d7f7a9797 c94643b050fc5d4d7de14cff682203c3')
    assert messages.m3 == h('b9d745e5ace7d41860bc63c2b9f5bb46')
    assert messages.m4 == h('00000000000000000000000000000141 b472e8d8727d70d57295e74849a27917')
    assert messages.m5 == h('820d8d95dc11b4668878160cb2a4e23e')
    assert NEW_KEY.hex() not in repr(messages) and AUTH_KEY.hex() not in repr(messages)


def test_debug_authorization_4_13_2_11():
    assert she.kdf(AUTH_KEY, she.DEBUG_KEY_C) == h('1b5f959633c8c39ec42e965132bcec9b')  # KDEBUG
    authorization = she.debug_authorization(AUTH_KEY, h('40abdeab16de77b9599964b3d2dd7261'), UID)
    assert authorization == h('953cb601d8ffa1954795fab3cad72c53')


def test_checking_the_answer():
    expected = she.update_messages(AUTH_KEY, NEW_KEY, UID, she.KEY_1, she.MASTER_ECU_KEY, counter=2)
    assert she.check_answer(expected, expected.m4, expected.m5) == ''
    stale = she.update_messages(AUTH_KEY, NEW_KEY, UID, she.KEY_1, she.MASTER_ECU_KEY, counter=1)
    assert 'another counter' in she.check_answer(expected, stale.m4, stale.m5)  # The ECU kept its old counter
    other_key = she.update_messages(AUTH_KEY, bytes(16), UID, she.KEY_1, she.MASTER_ECU_KEY, counter=2)
    assert 'another counter' in she.check_answer(expected, other_key.m4, other_key.m5)  # K3 differs
    forged_m5 = she.check_answer(expected, expected.m4, bytes(16))
    assert forged_m5 == 'M5 does not verify: the ECU did not store this key'
    other_slot = she.update_messages(AUTH_KEY, NEW_KEY, UID, she.KEY_1 + 1, she.MASTER_ECU_KEY, counter=2)
    assert 'another key slot' in she.check_answer(expected, other_slot.m4, other_slot.m5)
    assert 'M4 has 32 bytes' in she.check_answer(expected, b'', b'')
    # The wildcard UID: the ECU answers with its real UID
    wildcard = she.update_messages(AUTH_KEY, NEW_KEY, she.WILDCARD_UID, she.KEY_1, she.MASTER_ECU_KEY, counter=2)
    real = she.verification_messages(NEW_KEY, UID, she.KEY_1, she.MASTER_ECU_KEY, 2)
    assert 'another UID' in she.check_answer(wildcard, *real)


def test_refused_inputs():
    for kwargs, message in (
        ({'counter': 0}, 'counter is 1'),
        ({'counter': 1 << 28}, 'counter is 1'),
        ({'flags': 0x20}, 'flags are 5 bits'),
        ({'slot': 0x10}, 'memory slot'),
        ({'uid': bytes(16)}, '120 bits'),
        ({'auth_key': bytes(15)}, 'AES-128'),
    ):
        arguments = {
            'auth_key': AUTH_KEY,
            'new_key': NEW_KEY,
            'uid': UID,
            'slot': she.KEY_1,
            'auth_slot': she.MASTER_ECU_KEY,
            'counter': 1,
        }
        arguments.update(kwargs)
        with pytest.raises(SheError, match=message):
            she.update_messages(**arguments)
    with pytest.raises(SheError, match='whole 128-bit chunks'):
        she.compress(b'short')


# --- Provisioning from the key store, against a model SHE ---


class ModelShe:
    """The receiving side of §4.9.1/§4.9.2: verify M3, check the UID (or the wildcard), decrypt M2, store the key
    when its counter is newer, answer M4/M5. Keys are kept per slot with their counter and flags."""

    def __init__(self, uid: bytes, keys: dict):
        self.uid = uid
        self.slots = {slot: (key, 0, 0) for slot, key in keys.items()}  # slot -> (key, counter, flags)

    def load_key(self, m1: bytes, m2: bytes, m3: bytes):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        from can_explorer.core.security.secoc import cmac_aes

        slot, auth_slot = m1[15] >> 4, m1[15] & 0x0F
        auth_key = self.slots[auth_slot][0]
        k1, k2 = she.kdf(auth_key, she.KEY_UPDATE_ENC_C), she.kdf(auth_key, she.KEY_UPDATE_MAC_C)
        if cmac_aes(k2, m1 + m2) != m3:
            raise SheError('ERC_KEY_UPDATE_ERROR: M3')
        current = self.slots.get(slot, (b'', 0, 0))
        if m1[:15] == she.WILDCARD_UID:
            if current[2] & she.WILDCARD:
                raise SheError('ERC_KEY_UPDATE_ERROR: wildcard not allowed')
        elif m1[:15] != self.uid:
            raise SheError('ERC_KEY_UPDATE_ERROR: UID')
        decryptor = Cipher(algorithms.AES(k1), modes.CBC(bytes(16))).decryptor()
        plain = decryptor.update(m2) + decryptor.finalize()
        header = int.from_bytes(plain[:16], 'big')
        counter, flags = header >> 100, (header >> 95) & 0x1F
        if counter <= current[1]:
            raise SheError('ERC_KEY_UPDATE_ERROR: counter')
        self.slots[slot] = (plain[16:], counter, flags)
        return she.verification_messages(plain[16:], self.uid, slot, auth_slot, counter)


@pytest.fixture
def store(tmp_path):
    from can_explorer.core.security.keystore import KeyStore

    store = KeyStore(tmp_path / 'keys.json', scrypt_cost=16)
    store.create('pw')
    store.add_she_key('Master', AUTH_KEY, she.MASTER_ECU_KEY, uid=UID.hex())
    store.add_she_key('SecOC key 1', NEW_KEY, she.KEY_1, uid=UID.hex(), flags=she.KEY_USAGE)
    return store


async def test_provisioning_with_counter_and_audit(store, tmp_path):
    from can_explorer.core.security import audit
    from can_explorer.core.security.audit import AuditLog

    log = AuditLog(tmp_path / 'audit.jsonl')
    audit.set_log(log)
    try:
        ecu = ModelShe(UID, {she.MASTER_ECU_KEY: AUTH_KEY})

        async def send(m1, m2, m3):
            return ecu.load_key(m1, m2, m3)

        assert await she.provision(store, 'SecOC key 1', 'Master', send) == 1
        assert ecu.slots[she.KEY_1] == (NEW_KEY, 1, she.KEY_USAGE)
        assert store.entries_by_name()['SecOC key 1'].params['counter'] == '1'
        assert await she.provision(store, 'SecOC key 1', 'Master', send) == 2  # Monotonic
        with pytest.raises(SheError, match='not newer than 2'):
            she.prepare_update(store, 'SecOC key 1', 'Master', counter=2)
        # An ECU keeping its old key: M4/M5 do not prove the update, the counter is not recorded
        prepared = she.prepare_update(store, 'SecOC key 1', 'Master')
        stale = she.verification_messages(NEW_KEY, UID, she.KEY_1, she.MASTER_ECU_KEY, 2)
        with pytest.raises(SheError, match='another counter'):
            she.confirm_update(store, prepared, *stale)
        assert store.entries_by_name()['SecOC key 1'].params['counter'] == '2'
        text = log.path.read_text()
        assert NEW_KEY.hex() not in text and AUTH_KEY.hex() not in text
        assert [r['action'] for r in log.records()].count('she key updated') == 2
    finally:
        audit.set_log(None)


async def test_wildcard_update_and_routine_transport(store):
    from can_explorer.core.security.keystore import KeyStoreError

    store.add_she_key('Any ECU', NEW_KEY, she.KEY_1 + 1)
    ecu = ModelShe(UID, {she.MASTER_ECU_KEY: AUTH_KEY})

    class Routine:  # An ECU taking M1|M2|M3 in a routine and answering M4|M5 (the convention routine_transport uses)
        async def routine_control(self, control, routine, data):
            assert (control, routine) == (1, 0xF100) and len(data) == 64
            m4, m5 = ecu.load_key(data[:16], data[16:48], data[48:])
            return b'\x00' + m4 + m5

    send = she.routine_transport(Routine(), 0xF100)
    assert await she.provision(store, 'Any ECU', 'Master', send, ecu_uid=UID) == 1
    assert ecu.slots[she.KEY_1 + 1][0] == NEW_KEY
    for kwargs, message in (
        ({'key': bytes(15), 'slot': 4}, '16 bytes'),
        ({'key': NEW_KEY, 'slot': 0}, '0x1'),
        ({'key': NEW_KEY, 'slot': 4, 'uid': '00'}, '30 hex digits'),
    ):
        with pytest.raises(KeyStoreError, match=message):
            store.add_she_key('Bad', **kwargs)
