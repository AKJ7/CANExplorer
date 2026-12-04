"""The SHE (Secure Hardware Extension) memory update protocol: writing keys into an ECU's SHE-compatible HSM.

From the HIS "SHE - Secure Hardware Extension Functional Specification" v1.1 (rev 439), republished by AUTOSAR as
AUTOSAR_TR_SecureHardwareExtensions (Foundation, R19-11 to R21-11): §4.3.3 compression function, §4.3.3.1 key
derivation, §4.9 memory update protocol, §4.12 constants. The test vectors of its §4.13.2.4, §4.13.2.5 and
§4.13.2.10 are reproduced by the unit tests.

- Compression: Miyaguchi-Preneel with AES-128, OUT_i = ENC_ECB,OUT_{i-1}(x_i) ⊕ x_i ⊕ OUT_{i-1}, OUT_0 = 0, over
  the message padded with a '1' bit, '0' bits up to 88 mod 128, and its bit length in 40 bits.
- KDF(K, C) = AES-MP(K | C), with the constants C already padded (§4.12).
- M1 = UID (120 bits) | ID (4) | AuthID (4)
- M2 = ENC_CBC,K1,IV=0 (C_ID (28 bits) | F_ID (5 bits: WRITE_PROTECTION | BOOT_PROTECTION | DEBUGGER_PROTECTION |
  KEY_USAGE | WILDCARD) | 95 '0' bits | K_ID), K1 = KDF(K_AuthID, KEY_UPDATE_ENC_C)
- M3 = CMAC_K2(M1 | M2), K2 = KDF(K_AuthID, KEY_UPDATE_MAC_C)
- M4 = UID | ID | AuthID | ENC_ECB,K3(C_ID | '1' | 99 '0' bits), K3 = KDF(K_ID, KEY_UPDATE_ENC_C)
- M5 = CMAC_K4(M4), K4 = KDF(K_ID, KEY_UPDATE_MAC_C)

The messages are bytes: how an ECU receives M1..M3 and returns M4/M5 (a 0x31 routine, a 0x2E DID, an XCP command
or a manufacturer service) is a setting or an add-on's recipe, not part of SHE. Keys never appear in `repr`, logs
or results; a provisioning server can return M1..M3 itself (`KeyServerProfile.she_update`) so the keys never reach
this computer.
"""

from dataclasses import dataclass
from typing import Optional

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from can_explorer.core.security.secoc import cmac_aes

KEY_UPDATE_ENC_C = bytes.fromhex('010153484500800000000000000000B0')
KEY_UPDATE_MAC_C = bytes.fromhex('010253484500800000000000000000B0')
DEBUG_KEY_C = bytes.fromhex('010353484500800000000000000000B0')

# Memory slots (SHE §4.4 / AN4234 table 1)
SECRET_KEY = 0x0
MASTER_ECU_KEY = 0x1
BOOT_MAC_KEY = 0x2
BOOT_MAC = 0x3
KEY_1 = 0x4  # KEY_1 .. KEY_10: 0x4 .. 0xD
RAM_KEY = 0xE
SLOT_NAMES = {
    MASTER_ECU_KEY: 'MASTER_ECU_KEY',
    BOOT_MAC_KEY: 'BOOT_MAC_KEY',
    BOOT_MAC: 'BOOT_MAC',
    **{KEY_1 + n: f'KEY_{n + 1}' for n in range(10)},
    RAM_KEY: 'RAM_KEY',
}

# Flags F_ID, most significant first (5 bits)
WRITE_PROTECTION = 0x10
BOOT_PROTECTION = 0x08
DEBUGGER_PROTECTION = 0x04
KEY_USAGE = 0x02  # Set: the key is for CMAC generation/verification; clear: for encryption
WILDCARD = 0x01  # Set: the key cannot be updated with the wildcard UID 0
COUNTER_MAX = (1 << 28) - 1
WILDCARD_UID = bytes(15)


class SheError(ValueError):
    pass


def _aes_ecb(key: bytes, block: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(bytes(key)), modes.ECB()).encryptor()
    return encryptor.update(bytes(block)) + encryptor.finalize()


def _aes_cbc(key: bytes, data: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(bytes(key)), modes.CBC(bytes(16))).encryptor()
    return encryptor.update(bytes(data)) + encryptor.finalize()


def pad(message: bytes) -> bytes:
    """§4.3.3: a '1' bit, '0' bits up to 88 mod 128, then the message's bit length in 40 bits."""
    length = len(message) * 8
    zeros = (88 - (length + 1)) % 128
    value = (int.from_bytes(message, 'big') << 1 | 1) << zeros
    value = value << 40 | length
    return value.to_bytes((length + 1 + zeros + 40) // 8, 'big')


def compress(chunks: bytes) -> bytes:
    """AES Miyaguchi-Preneel over 128-bit chunks (already padded)."""
    if len(chunks) % 16:
        raise SheError('The compression function takes whole 128-bit chunks')
    out = bytes(16)
    for index in range(0, len(chunks), 16):
        chunk = chunks[index : index + 16]
        encrypted = _aes_ecb(out, chunk)
        out = bytes(a ^ b ^ c for a, b, c in zip(encrypted, chunk, out, strict=True))
    return out


def miyaguchi_preneel(message: bytes) -> bytes:
    """AES-MP of a message (padded here)."""
    return compress(pad(message))


def kdf(key: bytes, constant: bytes) -> bytes:
    """KDF(K, C) = AES-MP(K | C), C one of the padded constants of §4.12."""
    _check_key(key, 'key')
    return compress(bytes(key) + bytes(constant))


def _check_key(key: bytes, what: str) -> None:
    if len(key) != 16:
        raise SheError(f'The {what} is an AES-128 key (16 bytes), not {len(key)} bytes')


def _check_slot(value: int, what: str) -> None:
    if not 0 <= value <= 0xF:
        raise SheError(f'{what} is a memory slot 0x0-0xF')


@dataclass(frozen=True)
class UpdateMessages:
    """M1..M3 to send, and the M4/M5 the ECU must answer when the update worked."""

    m1: bytes
    m2: bytes
    m3: bytes
    m4: bytes
    m5: bytes

    def as_hex(self) -> dict:
        return {name: getattr(self, name).hex() for name in ('m1', 'm2', 'm3', 'm4', 'm5')}


def m1(uid: bytes, slot: int, auth_slot: int) -> bytes:
    if len(uid) != 15:
        raise SheError(f'The UID has 120 bits (15 bytes), not {len(uid)} bytes')
    _check_slot(slot, 'The key ID')
    _check_slot(auth_slot, 'The AuthID')
    return bytes(uid) + bytes([slot << 4 | auth_slot])


def update_messages(
    auth_key: bytes,
    new_key: bytes,
    uid: bytes,
    slot: int,
    auth_slot: int,
    counter: int,
    flags: int = 0,
) -> UpdateMessages:
    """M1..M5 for writing `new_key` into `slot` of the SHE with `uid` (WILDCARD_UID: any whose key allows it),
    authorised by the key of `auth_slot` (`auth_key`). `counter` must be bigger than the slot's current counter."""
    _check_key(auth_key, 'authorising key')
    _check_key(new_key, 'new key')
    if not 0 < counter <= COUNTER_MAX:
        raise SheError('The counter is 1 to 2^28 - 1 (and must grow with every update of the slot)')
    if not 0 <= flags <= 0x1F:
        raise SheError(
            'The flags are 5 bits: WRITE_PROTECTION, BOOT_PROTECTION, DEBUGGER_PROTECTION, KEY_USAGE, WILDCARD'
        )
    first = m1(uid, slot, auth_slot)
    k1, k2 = kdf(auth_key, KEY_UPDATE_ENC_C), kdf(auth_key, KEY_UPDATE_MAC_C)
    header = (counter << 100 | flags << 95).to_bytes(16, 'big')  # C_ID (28) | F_ID (5) | 95 zero bits
    second = _aes_cbc(k1, header + bytes(new_key))
    third = cmac_aes(k2, first + second)
    fourth, fifth = verification_messages(new_key, uid, slot, auth_slot, counter)
    return UpdateMessages(first, second, third, fourth, fifth)


def verification_messages(new_key: bytes, uid: bytes, slot: int, auth_slot: int, counter: int) -> tuple:
    """(M4, M5) a SHE answers after storing `new_key` with `counter` (§4.9.2)."""
    k3, k4 = kdf(new_key, KEY_UPDATE_ENC_C), kdf(new_key, KEY_UPDATE_MAC_C)
    fourth = m1(uid, slot, auth_slot) + _aes_ecb(k3, (counter << 100 | 1 << 99).to_bytes(16, 'big'))
    return fourth, cmac_aes(k4, fourth)


def check_answer(expected: UpdateMessages, m4: bytes, m5: bytes, uid: Optional[bytes] = None) -> str:
    """'' when the ECU's M4/M5 prove the update; otherwise why not. With the wildcard UID in M1, the ECU answers with
    its real UID: give it as `uid` (the M4/M5 expected for it are computed then by the caller)."""
    m4, m5 = bytes(m4), bytes(m5)
    if len(m4) != 32 or len(m5) != 16:
        return f'M4 has 32 bytes and M5 16, not {len(m4)} and {len(m5)}'
    if m4[15] != expected.m4[15]:
        return 'M4 names another key slot or AuthID: the ECU updated something else'
    if uid is None and m4[:15] != expected.m4[:15]:
        return 'M4 carries another UID (with the wildcard UID, compare against the ECU UID)'
    if m4[16:] != expected.m4[16:]:
        return 'M4 carries another counter: the ECU did not store the update (counter not newer, or write protected)'
    if m5 != expected.m5:
        return 'M5 does not verify: the ECU did not store this key'
    return ''


def debug_authorization(master_ecu_key: bytes, challenge: bytes, uid: bytes) -> bytes:
    """The authorisation for CMD_DEBUG (resetting SHE, §4.11): CMAC_KDEBUG(challenge | UID),
    KDEBUG = KDF(MASTER_ECU_KEY, DEBUG_KEY_C)."""
    if len(challenge) != 16 or len(uid) != 15:
        raise SheError('The challenge has 128 bits and the UID 120')
    return cmac_aes(kdf(master_ecu_key, DEBUG_KEY_C), bytes(challenge) + bytes(uid))


# --- Provisioning with keys from the key store ---


def _slot_entry(store, name: str):
    from can_explorer.core.security import keystore

    info = store.entries_by_name().get(name)
    if info is None or info.purpose != keystore.SHE_KEY:
        raise SheError(f'No SHE key named {name!r} in the Security Manager')
    return info


@dataclass(frozen=True)
class PreparedUpdate:
    """An update of the slot of a key store entry: the messages, and what to record once the ECU proved it."""

    entry: str
    messages: UpdateMessages
    counter: int
    uid: bytes

    def __repr__(self) -> str:
        return f'PreparedUpdate({self.entry!r}, counter={self.counter})'


def prepare_update(store, entry: str, auth_entry: str, uid: Optional[bytes] = None, counter: Optional[int] = None):
    """M1..M5 writing the SHE key `entry` (purpose she-key: its slot, flags and last counter) with the key of
    `auth_entry` authorising it. The counter is the entry's last one + 1 unless given (it must be bigger: SHE
    refuses a counter that is not newer). `uid` defaults to the entry's UID (empty: the wildcard)."""
    info, auth = _slot_entry(store, entry), _slot_entry(store, auth_entry)
    last = int(info.params.get('counter', '0'))
    counter = last + 1 if counter is None else int(counter)
    if counter <= last:
        raise SheError(f'Counter {counter} is not newer than {last}, the last one written to {entry}')
    uid = uid if uid is not None else bytes.fromhex(info.params.get('uid') or WILDCARD_UID.hex())
    messages = update_messages(
        store.secrets(auth_entry)['key'],
        store.secrets(entry)['key'],
        uid,
        int(info.params['slot'], 0),
        int(auth.params['slot'], 0),
        counter,
        int(info.params.get('flags', '0'), 0),
    )
    return PreparedUpdate(entry, messages, counter, uid)


def confirm_update(store, prepared: PreparedUpdate, m4: bytes, m5: bytes, ecu_uid: Optional[bytes] = None) -> None:
    """Check the ECU's M4/M5 and record the counter in the entry. With the wildcard UID, `ecu_uid` (the ECU's real
    UID) is needed to check M4/M5. Raises SheError when they do not prove the update."""
    from can_explorer.core.security import audit

    expected = prepared.messages
    if prepared.uid == WILDCARD_UID and ecu_uid is not None:
        info = _slot_entry(store, prepared.entry)
        auth_slot = expected.m1[15] & 0x0F
        m4_expected, m5_expected = verification_messages(
            store.secrets(prepared.entry)['key'], ecu_uid, int(info.params['slot'], 0), auth_slot, prepared.counter
        )
        expected = UpdateMessages(expected.m1, expected.m2, expected.m3, m4_expected, m5_expected)
    problem = check_answer(expected, m4, m5, ecu_uid)
    if problem:
        audit.record('she key update failed', entry=prepared.entry, counter=prepared.counter, reason=problem)
        raise SheError(problem)
    store.update_params(prepared.entry, counter=str(prepared.counter))
    audit.record('she key updated', entry=prepared.entry, counter=prepared.counter)


async def provision(store, entry: str, auth_entry: str, send, uid: Optional[bytes] = None, ecu_uid=None) -> int:
    """Write a key store SHE key into an ECU: `send(m1, m2, m3)` (async) delivers the messages however the ECU takes
    them and returns its (M4, M5). Returns the counter written."""
    prepared = prepare_update(store, entry, auth_entry, uid)
    m4, m5 = await send(prepared.messages.m1, prepared.messages.m2, prepared.messages.m3)
    confirm_update(store, prepared, m4, m5, ecu_uid)
    return prepared.counter


def routine_transport(client, routine: int, control: int = 0x01):
    """A `send` for `provision` through RoutineControl: routineControlOptionRecord M1 | M2 | M3, and M4 | M5 as the
    routine status record. This layout is a convention, not part of SHE or UDS: use it for ECUs (or simulations)
    built that way; others need their manufacturer's recipe (a security add-on)."""

    async def send(first: bytes, second: bytes, third: bytes):
        status = await client.routine_control(control, routine, first + second + third)
        if len(status) < 48:
            raise SheError(f'The routine answered {len(status)} bytes, M4 | M5 has 48')
        return status[-48:-16], status[-16:]

    return send
