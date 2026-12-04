"""Decrypting DTLS sessions of an Ethernet capture (SOME/IP and other services over UDP) with a key log.

The same NSS key log as captured TLS (core/security/tls_decrypt.py) holds the secrets: for DTLS 1.2 the line
`CLIENT_RANDOM <client random> <master secret>`, which OpenSSL writes for DTLS as for TLS.

DTLS 1.2 (RFC 6347): a datagram carries one or more records of 13-byte headers (type, version 0xFEFD or 0xFEFF,
16-bit epoch, 48-bit sequence number, length). The handshake (whose messages have a 12-byte header and may be
fragmented) gives the randoms and the cipher suite; records of epoch 1 are protected with the keys of the TLS 1.2
key expansion (RFC 5246 §6.3). The AEAD inputs are those of TLS 1.2 with the 64-bit epoch | sequence number in place
of the implicit sequence number: AES-GCM (RFC 5288) takes the 4-byte salt and the record's 8-byte explicit nonce,
ChaCha20-Poly1305 (RFC 7905 §2) the IV XOR the epoch | sequence number. Datagrams are decrypted one by one, so loss and
reordering do not matter. Checked against sessions recorded from OpenSSL (tests/data/dtls12_sessions.json).

Not supported: CBC suites, renegotiation (epochs above 1), connection IDs (RFC 9146) and DTLS 1.3 (RFC 9147). DTLS
1.3 records (the unified header, first byte 001xxxxx) are recognised and labelled; they are not decrypted, because
their record number encryption could not be checked against an implementation (OpenSSL has no DTLS 1.3).
"""

import struct
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305

from can_explorer.core.security.tls_decrypt import (
    APPLICATION_DATA,
    CLIENT_HELLO,
    CONTENT_TYPES,
    HANDSHAKE,
    SERVER_HELLO,
    SUITES,
    CipherSuite,
    KeyLog,
    TlsRecord,
    prf12,
)

DTLS10, DTLS12 = 0xFEFF, 0xFEFD
HELLO_VERIFY_REQUEST = 3
_HEADER = struct.Struct('>BHHHIH')  # Type, version, epoch, sequence number (16 + 32 bits), length
_UNIFIED = 0x20  # DTLS 1.3 unified header: 001CSLEE


def looks_like_dtls(payload: bytes) -> bool:
    """A UDP payload starting with a DTLS 1.0/1.2 record (header and length consistent)."""
    if len(payload) < _HEADER.size:
        return False
    content_type, version, _epoch, _high, _low, length = _HEADER.unpack_from(payload)
    return content_type in CONTENT_TYPES and version in (DTLS10, DTLS12) and _HEADER.size + length <= len(payload)


@dataclass
class _Keys:
    suite: CipherSuite
    key: bytes
    iv: bytes  # AES-GCM: the 4-byte salt; ChaCha20: 12 bytes

    def decrypt(self, content_type: int, version: int, epoch_sequence: int, fragment: bytes) -> bytes:
        sequence = epoch_sequence.to_bytes(8, 'big')
        if self.suite.cipher == 'aes-gcm':
            explicit, fragment = fragment[:8], fragment[8:]
            nonce = self.iv + explicit
            aead = AESGCM(self.key)
        else:
            nonce = bytes(a ^ b for a, b in zip(self.iv, bytes(4) + sequence, strict=True))
            aead = ChaCha20Poly1305(self.key)
        if len(fragment) < 16:
            raise ValueError('record shorter than its authentication tag')
        aad = sequence + struct.pack('>BHH', content_type, version, len(fragment) - 16)
        return aead.decrypt(nonce, fragment, aad)


@dataclass
class _Message:
    """A handshake message being reassembled from fragments."""

    kind: int
    body: bytearray
    received: set = field(default_factory=set)  # (offset, length) of the fragments seen

    def complete(self) -> bool:
        covered = 0
        for offset, length in sorted(self.received):
            if offset > covered:
                return False
            covered = max(covered, offset + length)
        return covered >= len(self.body)


@dataclass
class _Session:
    client: Optional[Tuple] = None
    client_random: Optional[bytes] = None
    server_random: Optional[bytes] = None
    suite_number: Optional[int] = None
    error: str = ''
    keys: Dict[Tuple, _Keys] = field(default_factory=dict)  # Per sending endpoint, epoch 1
    messages: Dict[Tuple[Tuple, int], _Message] = field(default_factory=dict)  # (endpoint, message_seq)

    @property
    def suite(self) -> Optional[CipherSuite]:
        return SUITES.get(self.suite_number) if self.suite_number is not None else None


class DtlsDecryptor:
    """Decrypts the DTLS sessions of a capture fed datagram by datagram (`feed`)."""

    def __init__(self, keylog: KeyLog):
        self.keylog = keylog
        self._sessions: Dict[FrozenSet, _Session] = {}

    def feed(self, flow: Tuple, payload: bytes) -> List[TlsRecord]:
        """The records of one UDP datagram of direction `flow` (src, src port, dst, dst port); [] if it is not DTLS
        (a flow is taken as DTLS from its first ClientHello on)."""
        source, destination = (flow[0], flow[1]), (flow[2], flow[3])
        key = frozenset((source, destination))
        session = self._sessions.get(key)
        if session is None:
            if not looks_like_dtls(payload) or payload[0] != HANDSHAKE or payload[13:14] != bytes([CLIENT_HELLO]):
                return []
            session = self._sessions[key] = _Session()
        records, position = [], 0
        while position < len(payload):
            if payload[position] & 0xE0 == _UNIFIED:
                records.append(
                    TlsRecord(
                        self._sender(session, source),
                        APPLICATION_DATA,
                        error='DTLS 1.3 record, not decrypted (DTLS 1.3 is not supported)',
                    )
                )
                break
            if len(payload) < position + _HEADER.size:
                break
            content_type, version, epoch, high, low, length = _HEADER.unpack_from(payload, position)
            start = position + _HEADER.size
            if content_type not in CONTENT_TYPES or version not in (DTLS10, DTLS12) or start + length > len(payload):
                break
            fragment = payload[start : start + length]
            position = start + length
            sequence = (epoch << 48) | (high << 32) | low
            records.append(self._record(session, source, content_type, version, epoch, sequence, fragment))
        return records

    @staticmethod
    def _sender(session: _Session, source: Tuple) -> str:
        return 'client' if session.client == source else 'server'

    def _record(
        self, session: _Session, source: Tuple, content_type: int, version: int, epoch: int, sequence: int, data: bytes
    ) -> TlsRecord:
        if epoch == 0:
            if content_type == HANDSHAKE:
                self._handshake(session, source, data)
            return TlsRecord(self._sender(session, source), content_type, data)
        sender = self._sender(session, source)
        if epoch > 1:
            return TlsRecord(sender, content_type, error=f'epoch {epoch} (renegotiation) is not supported')
        keys = session.keys.get(source) or self._keys(session, source)
        if keys is None:
            return TlsRecord(sender, content_type, error=session.error or 'no keys for this session')
        try:
            plain = keys.decrypt(content_type, version, sequence, data)
        except (InvalidTag, ValueError):
            return TlsRecord(sender, content_type, error='decryption failed (wrong secrets in the key log?)')
        return TlsRecord(sender, content_type, plain)

    def _handshake(self, session: _Session, source: Tuple, data: bytes) -> None:
        position = 0
        while position + 12 <= len(data):
            kind = data[position]
            length = int.from_bytes(data[position + 1 : position + 4], 'big')
            message_seq = int.from_bytes(data[position + 4 : position + 6], 'big')
            offset = int.from_bytes(data[position + 6 : position + 9], 'big')
            fragment_length = int.from_bytes(data[position + 9 : position + 12], 'big')
            fragment = data[position + 12 : position + 12 + fragment_length]
            position += 12 + fragment_length
            if offset + len(fragment) > length or len(fragment) != fragment_length:
                return
            message = session.messages.get((source, message_seq))
            if message is None or message.kind != kind or len(message.body) != length:
                message = session.messages[(source, message_seq)] = _Message(kind, bytearray(length))
            message.body[offset : offset + fragment_length] = fragment
            message.received.add((offset, fragment_length))
            if message.complete():
                self._message(session, source, kind, bytes(message.body))

    def _message(self, session: _Session, source: Tuple, kind: int, body: bytes) -> None:
        if kind == CLIENT_HELLO and len(body) >= 34:
            # A ClientHello repeated after a HelloVerifyRequest carries the same random (RFC 6347 §4.2.1)
            session.client, session.client_random = source, body[2:34]
        elif kind == SERVER_HELLO and len(body) >= 38:
            session.server_random = body[2:34]
            position = 35 + body[34]  # Past the session id
            session.suite_number = int.from_bytes(body[position : position + 2], 'big')
            session.keys.clear()
            if session.suite is None:
                session.error = f'cipher suite 0x{session.suite_number:04X} is not supported (only AEAD suites)'
            elif session.client_random is None:
                session.error = 'the ClientHello is not in the capture'
            elif self.keylog.get(session.client_random, 'CLIENT_RANDOM') is None:
                session.error = 'no CLIENT_RANDOM for this session in the key log'
            else:
                session.error = ''

    def _keys(self, session: _Session, source: Tuple) -> Optional[_Keys]:
        suite = session.suite
        master = self.keylog.get(session.client_random or b'', 'CLIENT_RANDOM')
        if suite is None or master is None or session.server_random is None or session.client_random is None:
            return None
        iv_length = 4 if suite.cipher == 'aes-gcm' else 12
        block = prf12(
            master,
            b'key expansion',
            session.server_random + session.client_random,
            2 * (suite.key_length + iv_length),
            suite.hash_name,
        )
        client_key, server_key = block[: suite.key_length], block[suite.key_length : 2 * suite.key_length]
        ivs = block[2 * suite.key_length :]
        if source == session.client:
            keys = _Keys(suite, client_key, ivs[:iv_length])
        else:
            keys = _Keys(suite, server_key, ivs[iv_length:])
        session.keys[source] = keys
        return keys
