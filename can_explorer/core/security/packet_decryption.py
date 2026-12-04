"""Decrypting IPsec ESP, verifying IPsec AH and decrypting MACsec frames of an Ethernet capture with security
associations from the key store.

A decrypted frame is rebuilt as the plaintext Ethernet frame it protected, so the normal dissector (core/ethernet/ethernet.py)
decodes what it carried (SOME/IP, DoIP, …). Nothing here establishes a connection: IKE and MKA, which negotiate
these keys, are the operating system's job; the keys are entered in the key store (e.g. from `ip xfrm state` or
the MKA logs of a test setup).

IPsec ESP (RFC 4303), with the SA chosen by its SPI:

- AES-GCM (RFC 4106) with an 8-byte IV and an 8, 12 or 16-byte ICV; the key is followed by its 4-byte salt.
- AES-CBC (RFC 3602) with a 16-byte IV, or NULL encryption (RFC 2410), each with HMAC-SHA-256-128,
  HMAC-SHA-384-192, HMAC-SHA-512-256 (RFC 4868) or HMAC-SHA-1-96 (RFC 2404). The ICV is verified before decrypting.
- Tunnel mode (an inner IPv4/IPv6 packet) and transport mode (the outer IP header is rebuilt with the inner
  protocol), over IPv4 or over IPv6 after hop-by-hop, routing and destination options extension headers.
- Extended sequence numbers (RFC 4303 §2.2.1): the high 32 bits are not sent; they are recovered as in RFC 4303
  Appendix A (the half of the sequence space closest to the highest number seen) and confirmed by the ICV, which
  covers them (appended to the ICV input for HMAC, in the AAD for AES-GCM per RFC 4106 §5).

IPsec AH (RFC 4302): the ICV is checked over the IP packet with its mutable fields zeroed (§3.3.3.1: IPv4 TOS,
flags and fragment offset, TTL and checksum; IPv6 traffic class, flow label, hop limit and the data of options
whose type marks them as changing en route) and the AH header is removed. IPv4 options and IPv6 routing headers in
front of AH are not supported (their mutability rules depend on each option). AH followed by ESP is undone in turn.

MACsec (IEEE 802.1AE) with GCM-AES-128 or GCM-AES-256, both encrypted (E bit) and integrity-only frames. The IV is
the SCI and the packet number. A frame without an explicit SCI from an end station (ES bit) has the implicit SCI of
its source address and port 1; any other frame without one is decrypted only with an SA whose SCI is entered, since
its port does not show in a capture. The tests check both paths against the IEEE 802.1AE GCM-AES-128 test vectors.

The extended packet number suites GCM-AES-XPN-128/256 (IEEE 802.1AEbw) build the IV as (SSCI | 64-bit PN) XOR the
12-byte salt, as Linux's macsec driver does; the frame carries only the low 32 bits of the PN, the high half is
recovered like an ESN. No public XPN test vectors exist, so the XPN path is checked against frames built
independently in the tests, not against vectors from the standard.

A VLAN tag in front of the SecTAG (the "VLAN in clear" option of some PHYs, not part of 802.1AE) is accepted: the
ICV is tried with the tag in the authenticated data and without it, and the label says which one verified.
"""

import hashlib
import hmac
import struct
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from can_explorer.core.security import audit, keystore
from can_explorer.core.ethernet.ethernet import ETH_IPV4, ETH_IPV6, ETH_MACSEC, ETH_RTAG, ETH_VLAN
from can_explorer.core.security.keystore import KeyStore, KeyStoreError

ESP_PROTOCOL = 50
AH_PROTOCOL = 51
GCM_ICV = 16
_INTEGRITY = {
    'hmac-sha256-128': (hashlib.sha256, 16),
    'hmac-sha384-192': (hashlib.sha384, 24),
    'hmac-sha512-256': (hashlib.sha512, 32),
    'hmac-sha1-96': (hashlib.sha1, 12),
}
_IPV6_OPTIONS = (0, 60)  # Hop-by-hop and destination options: TLV options, (length + 1) * 8 bytes
_IPV6_ROUTING, _IPV6_FRAGMENT = 43, 44
_HALF = 1 << 31


@dataclass(frozen=True)
class EspSa:
    """An IPsec security association; `protocol` 'ah' for AH (then `encryption` is 'null')."""

    name: str
    spi: int
    encryption: str  # 'aes-gcm', 'aes-cbc', 'null'
    encryption_key: bytes = b''
    integrity: str = 'none'
    integrity_key: bytes = b''
    protocol: str = 'esp'
    esn: bool = False
    icv_length: int = GCM_ICV  # AES-GCM only
    esn_high: int = 0  # The high half of the sequence number to start from

    def __repr__(self) -> str:
        extra = ' esn' if self.esn else ''
        return (
            f'EspSa({self.name!r}, {self.protocol}, spi=0x{self.spi:08X}, {self.encryption}, {self.integrity}{extra})'
        )


@dataclass(frozen=True)
class MacsecSa:
    name: str
    sak: bytes
    sci: Optional[int] = None  # None: any secure channel
    ssci: Optional[int] = None  # XPN: the short SCI
    salt: bytes = b''  # XPN: the 12-byte salt
    pn_high: int = 0  # XPN: the high half of the packet number to start from

    @property
    def xpn(self) -> bool:
        return len(self.salt) == 12 and self.ssci is not None

    def __repr__(self) -> str:
        sci = f'{self.sci:016X}' if self.sci is not None else 'any'
        return f'MacsecSa({self.name!r}, sci={sci}, gcm-aes-{"xpn-" if self.xpn else ""}{len(self.sak) * 8})'


@dataclass(frozen=True)
class Decrypted:
    """The outcome for a protected frame: `frame` is the plaintext Ethernet frame, or None with `error`."""

    label: str  # e.g. 'ESP SPI 0x00001000 (lab-sa)'
    frame: Optional[bytes] = None
    error: str = ''

    def describe(self) -> str:
        return f'{self.label} decrypted' if self.frame is not None else f'{self.label}: {self.error}'


def _l3(data: bytes) -> Tuple[int, int, int]:
    """(EtherType, offset of the layer-3 header, offset of the EtherType field), past VLAN tags and the R-TAG."""
    position = 12
    ethertype = struct.unpack('>H', data[12:14])[0]
    offset = 14
    while True:
        if ethertype == ETH_VLAN and len(data) >= offset + 4:
            position = offset + 2
            ethertype = struct.unpack('>H', data[offset + 2 : offset + 4])[0]
            offset += 4
        elif ethertype == ETH_RTAG and len(data) >= offset + 6:
            position = offset + 4
            ethertype = struct.unpack('>H', data[offset + 4 : offset + 6])[0]
            offset += 6
        else:
            return ethertype, offset, position


def _ipv4_checksum(header: bytes) -> int:
    total = sum(struct.unpack(f'>{len(header) // 2}H', header))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def high_half_candidates(low: int, last: Optional[Tuple[int, int]], initial: int = 0) -> List[int]:
    """The high 32 bits to try for a received low half, most likely first (RFC 4303 Appendix A, also used for MACsec
    XPN): the half of the 32-bit space nearest the highest (high, low) accepted so far decides a wrap either way."""
    if last is None:
        high = initial
        order = [high, high + 1, high - 1]
    else:
        high, last_low = last
        if low < last_low and last_low - low > _HALF:
            order = [high + 1, high, high - 1]  # Wrapped past the top
        elif low > last_low and low - last_low > _HALF:
            order = [high - 1, high, high + 1]  # A late packet from before the last wrap
        else:
            order = [high, high + 1, high - 1]
    return [h for h in order if 0 <= h <= 0xFFFFFFFF]


@dataclass
class _Chain:
    """Where the IPsec header of an IP packet starts and which field names it."""

    protocol: int  # ESP or AH
    start: int  # Offset of the ESP/AH header in the frame
    next_header_field: int  # Offset of the byte naming `protocol` (IPv4 protocol, IPv6 next header)
    end: int  # End of the IP packet in the frame
    ipv6: bool
    error: str = ''


class PacketDecryptor:
    """Decrypts ESP and MACsec frames and verifies AH with the given security associations."""

    def __init__(self, esp: Sequence[EspSa] = (), macsec: Sequence[MacsecSa] = ()):
        self.esp: Dict[Tuple[str, int], EspSa] = {(sa.protocol, sa.spi): sa for sa in esp}
        self.macsec: List[MacsecSa] = list(macsec)
        self._sequence: Dict[Tuple[str, int], Tuple[int, int]] = {}  # ESN: highest (high, low) accepted per SA
        self._packet_number: Dict[Tuple[str, Optional[int]], Tuple[int, int]] = {}  # XPN: per SA and channel

    def __bool__(self) -> bool:
        return bool(self.esp or self.macsec)

    @classmethod
    def from_keystore(cls, store: KeyStore) -> 'PacketDecryptor':
        """The IPsec and MACsec associations of an unlocked key store (none while it is locked)."""
        if not store.unlocked or not store.exists:
            return cls()
        esp, macsec = [], []
        for info in store.entries(keystore.IPSEC):
            try:
                secrets = store.secrets(info.name)
                esp.append(
                    EspSa(
                        info.name,
                        int(info.params['spi'], 16),
                        info.params['encryption'],
                        secrets.get('encryption_key', b''),
                        info.params.get('integrity', 'none'),
                        secrets.get('integrity_key', b''),
                        protocol=info.params.get('protocol', 'esp'),
                        esn=info.params.get('esn') == 'yes',
                        icv_length=int(info.params.get('icv', GCM_ICV)),
                    )
                )
            except (KeyStoreError, KeyError, ValueError):
                continue
        for info in store.entries(keystore.MACSEC):
            try:
                sci, ssci = info.params.get('sci', ''), info.params.get('ssci', '')
                secrets = store.secrets(info.name)
                macsec.append(
                    MacsecSa(
                        info.name,
                        secrets['sak'],
                        int(sci, 16) if sci else None,
                        int(ssci, 16) if ssci else None,
                        secrets.get('salt', b''),
                    )
                )
            except (KeyStoreError, KeyError, ValueError):
                continue
        if esp or macsec:
            audit.record(
                'decryption associations used', ipsec=[sa.name for sa in esp], macsec=[sa.name for sa in macsec]
            )
        return cls(esp, macsec)

    def decrypt(self, data: bytes) -> Optional[Decrypted]:
        """The decrypted frame, or why it could not be decrypted; None if the frame is neither ESP, AH nor MACsec
        or no association is configured for its kind. AH around ESP is undone in turn (one label for both)."""
        result = self._decrypt_once(data)
        labels = []
        for _ in range(3):
            if result is None or result.frame is None:
                break
            following = self._decrypt_once(result.frame)
            if following is None:
                break
            labels.append(result.label)
            result = following
        if result is not None and labels:
            result = Decrypted(', '.join(labels + [result.label]), result.frame, result.error)
        return result

    def _decrypt_once(self, data: bytes) -> Optional[Decrypted]:
        if len(data) < 14:
            return None
        try:
            ethertype, offset, position = _l3(data)
            if ethertype == ETH_MACSEC and self.macsec:
                return self._macsec(data, offset)
            if not self.esp:
                return None
            chain = self._ipsec_header(data, ethertype, offset)
            if chain is None:
                return None
            if chain.error:
                return Decrypted('IPsec', error=chain.error)
            if chain.protocol == AH_PROTOCOL:
                return self._ah(data, offset, position, chain)
            return self._esp(data, offset, position, chain)
        except (struct.error, IndexError, ValueError) as e:
            return Decrypted('Decryption', error=f'malformed frame ({e})')

    @staticmethod
    def _ipsec_header(data: bytes, ethertype: int, offset: int) -> Optional[_Chain]:
        """The ESP/AH header of an IPv4 or IPv6 packet (past IPv6 extension headers), None if there is none."""
        if ethertype == ETH_IPV4 and len(data) >= offset + 20:
            protocol = data[offset + 9]
            if protocol not in (ESP_PROTOCOL, AH_PROTOCOL):
                return None
            ihl = (data[offset] & 0x0F) * 4
            end = min(len(data), offset + struct.unpack('>H', data[offset + 2 : offset + 4])[0])
            return _Chain(protocol, offset + ihl, offset + 9, end, ipv6=False)
        if ethertype != ETH_IPV6 or len(data) < offset + 40:
            return None
        end = min(len(data), offset + 40 + struct.unpack('>H', data[offset + 4 : offset + 6])[0])
        field, position = offset + 6, offset + 40
        for _ in range(16):
            next_header = data[field]
            if next_header in (ESP_PROTOCOL, AH_PROTOCOL):
                return _Chain(next_header, position, field, end, ipv6=True)
            if next_header in _IPV6_OPTIONS or next_header == _IPV6_ROUTING:
                length = (data[position + 1] + 1) * 8
            elif next_header == _IPV6_FRAGMENT:
                if not (struct.unpack('>H', data[position + 2 : position + 4])[0] & 0xFFF9 == 0):
                    return None  # A fragment other than a whole packet: not reassembled
                length = 8
            else:
                return None
            field, position = position, position + length
            if position > end:
                return None
        return None

    @staticmethod
    def _unwrap(data: bytes, offset: int, position: int, chain: _Chain, payload: bytes, next_header: int) -> bytes:
        """The frame with the IPsec header and what follows it replaced by `payload` of protocol `next_header`:
        tunnel mode (inner IPv4/IPv6) yields the inner packet, transport mode the rebuilt outer packet."""
        if next_header == 4:
            return bytes(data[:position]) + struct.pack('>H', ETH_IPV4) + payload
        if next_header == 41:
            return bytes(data[:position]) + struct.pack('>H', ETH_IPV6) + payload
        packet = bytearray(data[offset : chain.start])
        packet[chain.next_header_field - offset] = next_header
        if chain.ipv6:
            packet[4:6] = struct.pack('>H', len(packet) - 40 + len(payload))
        else:
            ihl = (packet[0] & 0x0F) * 4
            packet[2:4] = struct.pack('>H', len(packet) + len(payload))
            packet[10:12] = b'\0\0'
            packet[10:12] = struct.pack('>H', _ipv4_checksum(bytes(packet[:ihl])))
        return bytes(data[:offset]) + bytes(packet) + payload

    def _with_sequence(
        self, sa: EspSa, low: int, attempt: Callable[[Optional[int]], bytes]
    ) -> Tuple[bytes, Optional[int]]:
        """`attempt(high)` for the likely high halves of an ESN SA (just `attempt(None)` without ESN); raises the
        last failure when none verifies, and remembers the highest sequence number accepted."""
        if not sa.esn:
            return attempt(None), None
        key = (sa.protocol, sa.spi)
        failure: Optional[_Failed] = None
        for high in high_half_candidates(low, self._sequence.get(key), sa.esn_high):
            try:
                result = attempt(high)
            except _Failed as e:
                failure = failure or e
                continue
            if (high, low) > self._sequence.get(key, (-1, -1)):
                self._sequence[key] = (high, low)
            return result, high
        raise failure or _Failed('integrity check failed')

    # ESP

    def _esp(self, data: bytes, offset: int, position: int, chain: _Chain) -> Decrypted:
        esp = bytes(data[chain.start : chain.end])
        if len(esp) < 8:
            return Decrypted('ESP', error='shorter than the ESP header')
        spi, low = struct.unpack('>II', esp[:8])
        sa = self.esp.get(('esp', spi))
        label = f'ESP SPI 0x{spi:08X}'
        if sa is None:
            return Decrypted(label, error='no security association for this SPI')
        label += f' ({sa.name})'
        try:
            plain, high = self._with_sequence(sa, low, lambda high: self._esp_plaintext(sa, esp, high))
        except _Failed as e:
            return Decrypted(label, error=str(e))
        if high is not None:
            label += f' seq {(high << 32) | low}'
        if len(plain) < 2 or plain[-2] + 2 > len(plain):
            return Decrypted(label, error='bad ESP trailer (wrong key?)')
        pad_length, next_header = plain[-2], plain[-1]
        payload = plain[: -2 - pad_length]
        if next_header == 59:
            return Decrypted(label, error='dummy packet (no next header)')
        return Decrypted(label, self._unwrap(data, offset, position, chain, payload, next_header))

    @staticmethod
    def _esp_plaintext(sa: EspSa, esp: bytes, high: Optional[int]) -> bytes:
        esn = struct.pack('>I', high) if high is not None else b''
        if sa.encryption == 'aes-gcm':
            icv_length = sa.icv_length
            if len(esp) < 8 + 8 + icv_length:
                raise _Failed('too short for AES-GCM')
            key, salt = sa.encryption_key[:-4], sa.encryption_key[-4:]
            aad = esp[:4] + esn + esp[4:8]  # RFC 4106 §5: SPI, high and low sequence number with ESN
            try:
                if icv_length == GCM_ICV:
                    return AESGCM(key).decrypt(salt + esp[8:16], esp[16:], aad)
                decryptor = Cipher(
                    algorithms.AES(key), modes.GCM(salt + esp[8:16], esp[-icv_length:], min_tag_length=icv_length)
                ).decryptor()
                decryptor.authenticate_additional_data(aad)
                return decryptor.update(esp[16:-icv_length]) + decryptor.finalize()
            except InvalidTag:
                raise _Failed(
                    f'integrity check failed (wrong key, or not AES-GCM with an ICV of {icv_length} bytes)'
                ) from None
        hash_function, icv_length = _INTEGRITY.get(sa.integrity, (None, 0))
        if hash_function is None:
            raise _Failed(f'{sa.encryption} needs an integrity algorithm')
        if len(esp) < 8 + icv_length:
            raise _Failed('too short for its integrity check value')
        body, icv = esp[:-icv_length], esp[-icv_length:]
        expected = hmac.new(sa.integrity_key, body + esn, hash_function).digest()[:icv_length]
        if not hmac.compare_digest(expected, icv):
            raise _Failed('integrity check failed (wrong integrity key or algorithm)')
        if sa.encryption == 'null':
            return body[8:]
        iv, ciphertext = body[8:24], body[24:]
        if len(iv) != 16 or len(ciphertext) % 16:
            raise _Failed('the ciphertext is not whole AES-CBC blocks')
        decryptor = Cipher(algorithms.AES(sa.encryption_key), modes.CBC(iv)).decryptor()
        return decryptor.update(ciphertext) + decryptor.finalize()

    # AH

    def _ah(self, data: bytes, offset: int, position: int, chain: _Chain) -> Decrypted:
        ah = bytes(data[chain.start : chain.end])
        if len(ah) < 12:
            return Decrypted('AH', error='shorter than the AH header')
        next_header, length = ah[0], (ah[1] + 2) * 4
        spi, low = struct.unpack('>II', ah[4:12])
        label = f'AH SPI 0x{spi:08X}'
        sa = self.esp.get(('ah', spi))
        if sa is None:
            return Decrypted(label, error='no security association for this SPI')
        label += f' ({sa.name})'
        hash_function, icv_length = _INTEGRITY.get(sa.integrity, (None, 0))
        if hash_function is None:
            return Decrypted(label, error='AH needs an integrity algorithm')
        if length < 12 + icv_length or length > len(ah):
            return Decrypted(label, error=f'the AH header is too short for a {icv_length}-byte ICV')
        try:
            immutable = _ah_immutable_header(bytes(data[offset : chain.start]), chain.ipv6)
        except _Failed as e:
            return Decrypted(label, error=str(e))
        icv = ah[12 : 12 + icv_length]
        covered = immutable + ah[:12] + bytes(length - 12) + ah[length:]

        def verify(high: Optional[int]) -> bytes:
            esn = struct.pack('>I', high) if high is not None else b''  # RFC 4302 §3.3.3.2.1
            expected = hmac.new(sa.integrity_key, covered + esn, hash_function).digest()[:icv_length]
            if not hmac.compare_digest(expected, icv):
                raise _Failed('integrity check failed (wrong integrity key or algorithm)')
            return b''

        try:
            _, high = self._with_sequence(sa, low, verify)
        except _Failed as e:
            return Decrypted(label, error=str(e))
        if high is not None:
            label += f' seq {(high << 32) | low}'
        return Decrypted(label, self._unwrap(data, offset, position, chain, ah[length:], next_header))

    # MACsec

    def _macsec(self, data: bytes, offset: int) -> Decrypted:
        if len(data) < offset + 6 + GCM_ICV:
            return Decrypted('MACsec', error='shorter than the SecTAG and ICV')
        tci, short_length = data[offset], data[offset + 1] & 0x3F
        packet_number = data[offset + 2 : offset + 6]
        low = int.from_bytes(packet_number, 'big')
        has_sci = bool(tci & 0x20)
        sectag = 6 + (8 if has_sci else 0)
        if has_sci:
            frame_sci: Optional[int] = int.from_bytes(data[offset + 6 : offset + 14], 'big')
        elif tci & 0x40:  # End station: the source address with port identifier 1
            frame_sci = (int.from_bytes(data[6:12], 'big') << 16) | 0x0001
        else:
            frame_sci = None
        start = offset + sectag
        end = start + short_length if short_length else len(data) - GCM_ICV
        if end + GCM_ICV > len(data) or end < start:
            return Decrypted('MACsec', error='inconsistent length')
        secure_data, icv = bytes(data[start:end]), bytes(data[end : end + GCM_ICV])
        tagged = offset != 14  # Tags in clear between the source address and the SecTAG
        header = bytes(data[: offset - 2])
        aads = [bytes(data[:start])] + ([bytes(data[:12]) + bytes(data[offset - 2 : start])] if tagged else [])
        encrypted = bool(tci & 0x08)
        label = f'MACsec AN {tci & 0x03} PN {low}'
        candidates = [sa for sa in self.macsec if frame_sci is None or sa.sci is None or sa.sci == frame_sci]
        if not candidates:
            return Decrypted(label, error=f'no secure association for SCI {frame_sci:016X}')

        def open_frame(sak: bytes, nonce: bytes) -> Optional[Tuple[bytes, int]]:
            for index, aad in enumerate(aads):
                try:
                    if encrypted:
                        return AESGCM(sak).decrypt(nonce, secure_data + icv, aad), index
                    AESGCM(sak).decrypt(nonce, icv, aad + secure_data)  # Integrity only
                    return secure_data, index
                except InvalidTag:
                    continue
            return None

        tried_without_sci = False
        for sa in candidates:
            opened, pn_label = None, ''
            if sa.xpn:
                key = (sa.name, frame_sci)
                for high in high_half_candidates(low, self._packet_number.get(key), sa.pn_high):
                    pn = (high << 32) | low
                    iv = struct.pack('>IQ', sa.ssci, pn)
                    opened = open_frame(sa.sak, bytes(a ^ b for a, b in zip(iv, sa.salt, strict=True)))
                    if opened is not None:
                        if (high, low) > self._packet_number.get(key, (-1, -1)):
                            self._packet_number[key] = (high, low)
                        pn_label = f' XPN {pn}' if high else ''
                        break
            else:
                sci = frame_sci if frame_sci is not None else sa.sci
                if sci is None:
                    tried_without_sci = True
                    continue
                opened = open_frame(sa.sak, sci.to_bytes(8, 'big') + packet_number)
            if opened is None:
                continue
            plain, aad_index = opened
            clear = (' VLAN tag in clear, authenticated' if aad_index == 0 else ' VLAN tag in clear') if tagged else ''
            return Decrypted(f'{label}{pn_label} ({sa.name}{"," if clear else ""}{clear})', header + plain)
        if tried_without_sci and len(candidates) == 1:
            return Decrypted(label, error='the frame has no SCI; enter the SCI of the secure association')
        return Decrypted(label, error='integrity check failed (wrong SAK, SSCI or salt, or another cipher suite)')


def _ah_immutable_header(packet: bytes, ipv6: bool) -> bytes:
    """The IP header and extension headers in front of AH with the fields that change en route zeroed
    (RFC 4302 §3.3.3.1)."""
    if not ipv6:
        if len(packet) != 20:
            raise _Failed('IPv4 options in front of AH are not supported')
        header = bytearray(packet)
        header[1] = 0  # TOS
        header[6:8] = b'\0\0'  # Flags and fragment offset
        header[8] = 0  # TTL
        header[10:12] = b'\0\0'  # Checksum
        return bytes(header)
    header = bytearray(packet)
    header[0] &= 0xF0  # Version stays; traffic class and flow label are mutable
    header[1:4] = b'\0\0\0'
    header[7] = 0  # Hop limit
    next_header, position = header[6], 40
    while position < len(header):
        if next_header in _IPV6_OPTIONS:
            length = (header[position + 1] + 1) * 8
            _zero_mutable_options(header, position + 2, position + length)
        elif next_header == _IPV6_ROUTING:
            raise _Failed('a routing header in front of AH is not supported')
        elif next_header == _IPV6_FRAGMENT:
            length = 8
        else:
            raise _Failed(f'IPv6 next header {next_header} in front of AH')
        next_header, position = header[position], position + length
    return bytes(header)


def _zero_mutable_options(header: bytearray, start: int, end: int) -> None:
    """Zeroes the data of IPv6 options whose type has the 'may change en route' bit (RFC 8200 §4.2)."""
    position = start
    while position < end:
        option = header[position]
        if option == 0:  # Pad1
            position += 1
            continue
        length = header[position + 1]
        if option & 0x20:
            header[position + 2 : position + 2 + length] = bytes(length)
        position += 2 + length


class _Failed(Exception):
    pass
