import hashlib
import hmac
import os
import socket
import struct

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from can_explorer.core.ethernet import ethernet
from can_explorer.core.security.keystore import KeyStore
from can_explorer.core.security.packet_decryption import EspSa, MacsecSa, PacketDecryptor

DST, SRC = '11:22:33:44:55:66', 'aa:bb:cc:dd:ee:ff'
SOMEIP = struct.pack('>IIIBBBB', (0x1234 << 16) | 0x0045, 8, 0, 0x01, 0x01, 0x00, 0x00)  # Request, no payload


def eth(dst, src, ethertype, payload=b''):
    return (
        bytes.fromhex(dst.replace(':', ''))
        + bytes.fromhex(src.replace(':', ''))
        + struct.pack('>H', ethertype)
        + payload
    )


def ipv4(src_ip, dst_ip, protocol, l4):
    return (
        struct.pack('>BBHHHBBH', 0x45, 0, 20 + len(l4), 0, 0, 64, protocol, 0)
        + socket.inet_aton(src_ip)
        + socket.inet_aton(dst_ip)
    )


def udp(sport, dport, payload):
    return struct.pack('>HHHH', sport, dport, 8 + len(payload), 0) + payload


def ipv6_frame(src_ip, dst_ip, next_header, payload):
    header = (
        struct.pack('>IHBB', 0x60000000, len(payload), next_header, 64)
        + socket.inet_pton(socket.AF_INET6, src_ip)
        + socket.inet_pton(socket.AF_INET6, dst_ip)
    )
    return eth(DST, SRC, ethernet.ETH_IPV6, header + payload)


GCM_KEY = bytes(range(16)) + b'SALT'  # Key and the RFC 4106 salt
CBC_KEY, AUTH_KEY = bytes(range(16, 32)), bytes(range(32))


def esp_trailer(payload: bytes, next_header: int, block: int) -> bytes:
    pad = (-(len(payload) + 2)) % block
    return payload + bytes(range(1, pad + 1)) + bytes([pad, next_header])


def esp_gcm(spi: int, seq: int, payload: bytes, next_header: int, key=GCM_KEY) -> bytes:
    header, iv = struct.pack('>II', spi, seq), os.urandom(8)
    return header + iv + AESGCM(key[:-4]).encrypt(key[-4:] + iv, esp_trailer(payload, next_header, 4), header)


def esp_cbc(spi: int, seq: int, payload: bytes, next_header: int, digest=hashlib.sha256, icv=16) -> bytes:
    header, iv = struct.pack('>II', spi, seq), os.urandom(16)
    encryptor = Cipher(algorithms.AES(CBC_KEY), modes.CBC(iv)).encryptor()
    body = header + iv + encryptor.update(esp_trailer(payload, next_header, 16)) + encryptor.finalize()
    return body + hmac.new(AUTH_KEY, body, digest).digest()[:icv]


def esp_null(spi: int, seq: int, payload: bytes, next_header: int) -> bytes:
    body = struct.pack('>II', spi, seq) + esp_trailer(payload, next_header, 4)
    return body + hmac.new(AUTH_KEY, body, hashlib.sha1).digest()[:12]


def outer_ipv4(esp: bytes) -> bytes:
    return eth(DST, SRC, ethernet.ETH_IPV4, ipv4('10.0.0.1', '10.0.0.2', 50, esp) + esp)


SOMEIP_DATAGRAM = udp(50000, 30509, SOMEIP)
INNER_IPV4 = ipv4('192.168.0.10', '192.168.0.20', 17, SOMEIP_DATAGRAM) + SOMEIP_DATAGRAM

DECRYPTOR = PacketDecryptor(
    esp=[
        EspSa('gcm', 0x1000, 'aes-gcm', GCM_KEY),
        EspSa('cbc', 0x2000, 'aes-cbc', CBC_KEY, 'hmac-sha256-128', AUTH_KEY),
        EspSa('null', 0x3000, 'null', b'', 'hmac-sha1-96', AUTH_KEY),
    ]
)


def test_esp_gcm_tunnel_mode_is_decoded_as_what_it_carries():
    frame = outer_ipv4(esp_gcm(0x1000, 1, INNER_IPV4, 4))
    assert ethernet.decode(frame).protocol == 'IPsec ESP'
    result = DECRYPTOR.decrypt(frame)
    assert result.label == 'ESP SPI 0x00001000 (gcm)' and result.frame == eth(DST, SRC, ethernet.ETH_IPV4, INNER_IPV4)
    packet = ethernet.StreamDecoder(decryptor=DECRYPTOR).decode(frame, number=1)
    assert packet.protocol == 'SOME/IP' and packet.src == '192.168.0.10' and packet.length == len(frame)
    assert packet.decrypted == 'ESP SPI 0x00001000 (gcm)'
    assert packet.info.startswith('[ESP SPI 0x00001000 (gcm) decrypted] ')


def test_esp_cbc_transport_mode_rebuilds_the_ip_header():
    frame = outer_ipv4(esp_cbc(0x2000, 7, SOMEIP_DATAGRAM, 17))
    result = DECRYPTOR.decrypt(frame)
    assert result.frame is not None
    packet = ethernet.decode(result.frame)
    assert packet.l4 == 'UDP' and packet.protocol == 'SOME/IP' and packet.src == '10.0.0.1'
    header = result.frame[14:34]
    assert header[9] == 17 and struct.unpack('>H', header[2:4])[0] == 20 + len(SOMEIP_DATAGRAM)
    total = sum(struct.unpack('>10H', header))
    assert (total & 0xFFFF) + (total >> 16) == 0xFFFF  # Valid header checksum


def test_esp_null_encryption_over_ipv6():
    frame = ipv6_frame('fd00::1', 'fd00::2', 50, esp_null(0x3000, 1, SOMEIP_DATAGRAM, 17))
    result = DECRYPTOR.decrypt(frame)
    packet = ethernet.decode(result.frame)
    assert packet.l3 == 'IPv6' and packet.protocol == 'SOME/IP'
    assert struct.unpack('>H', result.frame[18:20])[0] == len(SOMEIP_DATAGRAM)


def test_esp_failures_are_explained():
    unknown = DECRYPTOR.decrypt(outer_ipv4(esp_gcm(0x9999, 1, INNER_IPV4, 4)))
    assert unknown.frame is None and unknown.describe() == 'ESP SPI 0x00009999: no security association for this SPI'
    wrong_key = outer_ipv4(esp_gcm(0x1000, 1, INNER_IPV4, 4, key=bytes(16) + b'SALT'))
    assert 'integrity check failed' in DECRYPTOR.decrypt(wrong_key).error
    tampered = bytearray(outer_ipv4(esp_cbc(0x2000, 1, INNER_IPV4, 4)))
    tampered[-20] ^= 1
    assert 'integrity check failed' in DECRYPTOR.decrypt(bytes(tampered)).error
    # In the packet list a failure is shown next to what the frame is
    packet = ethernet.StreamDecoder(decryptor=DECRYPTOR).decode(wrong_key)
    assert packet.protocol == 'IPsec ESP' and packet.info.endswith(
        'integrity check failed (wrong key, or not AES-GCM with an ICV of 16 bytes)]'
    )
    assert DECRYPTOR.decrypt(outer_ipv4(esp_gcm(0x1000, 1, b'', 59))).error == 'dummy packet (no next header)'


def test_frames_without_protection_or_associations_are_left_alone():
    plain = eth(DST, SRC, ethernet.ETH_IPV4, INNER_IPV4)
    assert DECRYPTOR.decrypt(plain) is None
    assert PacketDecryptor().decrypt(outer_ipv4(esp_gcm(0x1000, 1, INNER_IPV4, 4))) is None
    assert not PacketDecryptor() and DECRYPTOR


# IEEE 802.1AE MACsec GCM-AES test vectors (54-byte packets)
IEEE_AUTH_KEY = bytes.fromhex('AD7A2BD03EAC835A6F620FDCB506B345')
IEEE_AUTH_FRAME = bytes.fromhex(
    'D609B1F056637A0D46DF998D88E5222AB2C2846512153524C0895E81'
    '08000F101112131415161718191A1B1C1D1E1F202122232425262728292A2B2C2D2E2F30313233340001'
    'F09478A9B09007D06F46E9B6A1DA25DD'
)
IEEE_ENCRYPT_KEY = bytes.fromhex('071B113B0CA743FECCCF3D051F737382')
IEEE_ENCRYPT_FRAME = bytes.fromhex(
    'E20106D7CD0DF0761E8DCD3D88E54C2A76D457ED'
    '13B4C72B389DC5018E72A171DD85A5D3752274D3A019FBCAED09A425CD9B2E1C9B72EEE7C9DE7D52B3F3'
    'D6A5284F4A6D3FE22A5D6C2B960494C3'
)


def test_macsec_ieee_integrity_only_vector():
    result = PacketDecryptor(macsec=[MacsecSa('lab', IEEE_AUTH_KEY)]).decrypt(IEEE_AUTH_FRAME)
    assert result.label == 'MACsec AN 2 PN 2999092325 (lab)'
    assert result.frame == IEEE_AUTH_FRAME[:12] + IEEE_AUTH_FRAME[28:-16]
    tampered = IEEE_AUTH_FRAME[:40] + bytes([IEEE_AUTH_FRAME[40] ^ 1]) + IEEE_AUTH_FRAME[41:]
    assert 'integrity check failed' in PacketDecryptor(macsec=[MacsecSa('lab', IEEE_AUTH_KEY)]).decrypt(tampered).error


def test_macsec_ieee_encryption_vector_with_the_implicit_end_station_sci():
    result = PacketDecryptor(macsec=[MacsecSa('lab', IEEE_ENCRYPT_KEY)]).decrypt(IEEE_ENCRYPT_FRAME)
    expected = bytes.fromhex('08000F101112131415161718191A1B1C1D1E1F202122232425262728292A2B2C2D2E2F30313233340004')
    assert result.frame == IEEE_ENCRYPT_FRAME[:12] + expected
    assert ethernet.decode(result.frame).l3 == 'IPv4'


def test_macsec_sci_selection():
    other_channel = MacsecSa('other', IEEE_AUTH_KEY, sci=0x1)
    result = PacketDecryptor(macsec=[other_channel]).decrypt(IEEE_AUTH_FRAME)
    assert result.error == 'no secure association for SCI 12153524C0895E81'
    right = MacsecSa('right', IEEE_AUTH_KEY, sci=0x12153524C0895E81)
    assert PacketDecryptor(macsec=[other_channel, right]).decrypt(IEEE_AUTH_FRAME).label.endswith('(right)')
    # Neither an explicit SCI nor the ES bit: the SCI must be entered
    no_sci = IEEE_ENCRYPT_FRAME[:14] + bytes([IEEE_ENCRYPT_FRAME[14] & ~0x40]) + IEEE_ENCRYPT_FRAME[15:]
    assert 'enter the SCI' in PacketDecryptor(macsec=[MacsecSa('lab', IEEE_ENCRYPT_KEY)]).decrypt(no_sci).error


def test_dissection_gets_a_decrypted_branch():
    frame = outer_ipv4(esp_gcm(0x1000, 1, INNER_IPV4, 4))
    tree = ethernet.dissect(frame, decryptor=DECRYPTOR)
    labels = [child.label for child in tree.children]
    assert labels[-1] == 'Decrypted' and 'IPsec ESP' in labels
    branch = tree.children[-1]
    assert branch.value.startswith('ESP SPI 0x00001000 (gcm): ')
    assert [child.label for child in branch.children][:3] == ['Ethernet II', 'IPv4', 'UDP']
    failed = ethernet.dissect(outer_ipv4(esp_gcm(0x4242, 1, INNER_IPV4, 4)), decryptor=DECRYPTOR)
    assert failed.children[-1].label == 'Decryption'
    assert [child.label for child in ethernet.dissect(frame).children][-1] == 'IPsec ESP'  # Without a decryptor


@pytest.fixture
def unlocked_store(tmp_path):
    store = KeyStore(tmp_path / 'keys.json', scrypt_cost=16)
    store.create('pw')
    return store


def test_associations_from_the_key_store(unlocked_store):
    store = unlocked_store
    store.add_ipsec_sa('gcm', 0x1000, 'aes-gcm', GCM_KEY)
    store.add_ipsec_sa('cbc', 0x2000, 'aes-cbc', CBC_KEY, 'hmac-sha256-128', AUTH_KEY)
    store.add_macsec_sa('lab', IEEE_AUTH_KEY, sci=0x12153524C0895E81)
    store.add_secoc_key('not an SA', bytes(16))
    decryptor = PacketDecryptor.from_keystore(store)
    assert sorted(decryptor.esp) == [('esp', 0x1000), ('esp', 0x2000)] and len(decryptor.macsec) == 1
    assert decryptor.decrypt(outer_ipv4(esp_cbc(0x2000, 1, INNER_IPV4, 4))).frame is not None
    assert decryptor.decrypt(IEEE_AUTH_FRAME).frame is not None
    assert GCM_KEY.hex() not in repr(decryptor.esp) and IEEE_AUTH_KEY.hex() not in repr(decryptor.macsec)
    store.lock()
    assert not PacketDecryptor.from_keystore(store)


# Extended sequence numbers (RFC 4303 §2.2.1): the high half is in the ICV input, not on the wire


def esp_gcm_esn(spi, seq64, payload, next_header, icv=16, esn=True):
    high, low = seq64 >> 32, seq64 & 0xFFFFFFFF
    iv = os.urandom(8)
    encryptor = Cipher(algorithms.AES(GCM_KEY[:-4]), modes.GCM(GCM_KEY[-4:] + iv)).encryptor()
    aad = struct.pack('>III', spi, high, low) if esn else struct.pack('>II', spi, low)  # RFC 4106 §5
    encryptor.authenticate_additional_data(aad)
    body = encryptor.update(esp_trailer(payload, next_header, 4)) + encryptor.finalize()
    return struct.pack('>II', spi, low) + iv + body + encryptor.tag[:icv]


def esp_null_esn(spi, seq64, payload, next_header, digest=hashlib.sha512, icv=32):
    body = struct.pack('>II', spi, seq64 & 0xFFFFFFFF) + esp_trailer(payload, next_header, 4)
    return body + hmac.new(AUTH_KEY, body + struct.pack('>I', seq64 >> 32), digest).digest()[:icv]


def test_esp_extended_sequence_numbers_follow_the_wrap():
    decryptor = PacketDecryptor(esp=[EspSa('esn', 0x3000, 'aes-gcm', GCM_KEY, esn=True)])
    for seq in (0xFFFFFFF0, 0xFFFFFFFF, 0x1_00000002, 0xFFFFFFFE, 0x1_00000005):  # Across the wrap, one late
        result = decryptor.decrypt(outer_ipv4(esp_gcm_esn(0x3000, seq, INNER_IPV4, 4)))
        assert result.frame is not None, result.error
        assert result.label == f'ESP SPI 0x00003000 (esn) seq {seq}'
    # The SA without ESN cannot verify such a packet
    plain = PacketDecryptor(esp=[EspSa('no-esn', 0x3000, 'aes-gcm', GCM_KEY)])
    assert 'integrity check failed' in plain.decrypt(outer_ipv4(esp_gcm_esn(0x3000, 1 << 32, INNER_IPV4, 4))).error


def test_esp_esn_with_hmac_sha512_and_a_capture_starting_late():
    sa = EspSa('esn', 0x3001, 'null', integrity='hmac-sha512-256', integrity_key=AUTH_KEY, esn=True, esn_high=7)
    result = PacketDecryptor(esp=[sa]).decrypt(outer_ipv4(esp_null_esn(0x3001, (7 << 32) | 5, INNER_IPV4, 4)))
    assert result.frame is not None and result.label.endswith(f'seq {(7 << 32) | 5}')
    wrong = PacketDecryptor(esp=[sa]).decrypt(outer_ipv4(esp_null_esn(0x3001, (9 << 32) | 5, INNER_IPV4, 4)))
    assert 'integrity check failed' in wrong.error  # Two wraps away from the starting point


@pytest.mark.parametrize('icv', [8, 12])
def test_esp_gcm_with_a_truncated_icv(icv):
    sa = EspSa('short', 0x3002, 'aes-gcm', GCM_KEY, icv_length=icv)
    frame = outer_ipv4(esp_gcm_esn(0x3002, 9, INNER_IPV4, 4, icv=icv, esn=False))
    assert ethernet.decode(PacketDecryptor(esp=[sa]).decrypt(frame).frame).l4 == 'UDP'
    assert (
        'with an ICV of 16 bytes'
        in PacketDecryptor(esp=[EspSa('full', 0x3002, 'aes-gcm', GCM_KEY)]).decrypt(frame).error
    )


# ESP and AH after IPv6 extension headers


def hop_by_hop(next_header, options=b'\x01\x04\0\0\0\0'):  # PadN with 4 bytes: 8 bytes in all
    return bytes([next_header, 0]) + options


def test_esp_transport_mode_after_ipv6_extension_headers():
    destination = bytes([50, 0]) + b'\x01\x04\0\0\0\0'
    esp = esp_null(0x3000, 1, SOMEIP_DATAGRAM, 17)
    frame = ipv6_frame('fd00::1', 'fd00::2', 0, hop_by_hop(60) + destination + esp)
    result = PacketDecryptor(esp=[EspSa('null', 0x3000, 'null', integrity='hmac-sha1-96', integrity_key=AUTH_KEY)])
    decrypted = result.decrypt(frame).frame
    packet = ethernet.decode(decrypted)
    assert packet.l4 == 'UDP' and decrypted.endswith(SOMEIP_DATAGRAM)
    ip = decrypted[14:]
    assert struct.unpack('>H', ip[4:6])[0] == 16 + len(SOMEIP_DATAGRAM)  # Extension headers and the datagram
    assert ip[6] == 0 and ip[40] == 60 and ip[48] == 17  # The last extension header now names UDP


def test_a_fragment_of_an_esp_packet_is_left_alone():
    fragment = struct.pack('>BBHI', 50, 0, (8 << 3) | 1, 1234)  # Offset 64, more fragments
    frame = ipv6_frame('fd00::1', 'fd00::2', 44, fragment + esp_gcm(0x1000, 1, INNER_IPV4, 4))
    assert DECRYPTOR.decrypt(frame) is None


AH_KEY = bytes(range(64, 96))


def ah_ipv4(payload, protocol, spi=0x5000, seq=1, tos=0x10, ttl=17, digest=hashlib.sha256, icv=16):
    ah_length = 12 + icv
    total = 20 + ah_length + len(payload)
    src, dst = socket.inet_aton('10.0.0.1'), socket.inet_aton('10.0.0.2')
    zeroed = struct.pack('>BBHHHBBH', 0x45, 0, total, 0x1234, 0, 0, 51, 0) + src + dst  # Mutable fields zero
    ah_header = struct.pack('>BBHII', protocol, ah_length // 4 - 2, 0, spi, seq)
    value = hmac.new(AH_KEY, zeroed + ah_header + bytes(icv) + payload, digest).digest()[:icv]
    header = bytearray(struct.pack('>BBHHHBBH', 0x45, tos, total, 0x1234, 0x4000, ttl, 51, 0) + src + dst)
    header[10:12] = struct.pack('>H', ipv4_checksum(bytes(header)))
    return eth(DST, SRC, ethernet.ETH_IPV4, bytes(header) + ah_header + value + payload)


def ipv4_checksum(header):
    total = sum(struct.unpack('>10H', header))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


AH_SA = EspSa('ah', 0x5000, 'null', integrity='hmac-sha256-128', integrity_key=AH_KEY, protocol='ah')


def test_ah_transport_mode_over_ipv4():
    result = PacketDecryptor(esp=[AH_SA]).decrypt(ah_ipv4(SOMEIP_DATAGRAM, 17))
    assert result.label == 'AH SPI 0x00005000 (ah)'
    ip = result.frame[14:]
    assert ip[9] == 17 and struct.unpack('>H', ip[2:4])[0] == 20 + len(SOMEIP_DATAGRAM)
    assert ipv4_checksum(ip[:20]) == 0 and ethernet.decode(result.frame).l4 == 'UDP'
    tampered = bytearray(ah_ipv4(SOMEIP_DATAGRAM, 17))
    tampered[-1] ^= 1
    assert 'integrity check failed' in PacketDecryptor(esp=[AH_SA]).decrypt(bytes(tampered)).error
    # The mutable fields may change on the way without breaking the ICV
    assert PacketDecryptor(esp=[AH_SA]).decrypt(ah_ipv4(SOMEIP_DATAGRAM, 17, tos=0, ttl=3)).frame is not None
    # An ESP SA with the same SPI is not used for AH
    esp_sa = EspSa('esp', 0x5000, 'null', integrity='hmac-sha256-128', integrity_key=AH_KEY)
    assert PacketDecryptor(esp=[esp_sa]).decrypt(ah_ipv4(SOMEIP_DATAGRAM, 17)).error.startswith('no security')


def test_ah_around_esp_is_undone_in_turn():
    esp = esp_gcm(0x1000, 1, INNER_IPV4, 4)
    result = PacketDecryptor(esp=[AH_SA, EspSa('gcm', 0x1000, 'aes-gcm', GCM_KEY)]).decrypt(ah_ipv4(esp, 50))
    assert result.label == 'AH SPI 0x00005000 (ah), ESP SPI 0x00001000 (gcm)'
    assert result.frame[14:] == INNER_IPV4


def test_ah_over_ipv6_zeroes_mutable_options():
    icv = 16
    src, dst = socket.inet_pton(socket.AF_INET6, 'fd00::1'), socket.inet_pton(socket.AF_INET6, 'fd00::2')
    ah_length = 12 + icv  # 28: not a multiple of 8, so 4 bytes padding for IPv6 (RFC 4302 §2.2)
    ah_length += 4
    payload = SOMEIP_DATAGRAM
    length = 8 + ah_length + len(payload)
    ah_header = struct.pack('>BBHII', 17, ah_length // 4 - 2, 0, 0x5000, 1)

    def options(value):
        return bytes([51, 0]) + bytes([0x3E, 2]) + value + b'\x01\0'  # A mutable option (0x20 bit), PadN

    zeroed = struct.pack('>IHBB', 0x60000000, length, 0, 0) + src + dst + options(b'\0\0')
    value = hmac.new(AH_KEY, zeroed + ah_header + bytes(icv + 4) + payload, hashlib.sha256).digest()[:icv]
    frame = eth(
        DST,
        SRC,
        ethernet.ETH_IPV6,
        struct.pack('>IHBB', 0x6ABCDEF1, length, 0, 9)
        + src
        + dst
        + options(b'\x12\x34')
        + ah_header
        + value
        + bytes(4)
        + payload,
    )
    result = PacketDecryptor(esp=[AH_SA]).decrypt(frame)
    assert result.frame is not None, result.error
    assert ethernet.decode(result.frame).l4 == 'UDP' and result.frame[14 + 40] == 17
    routing = eth(
        DST,
        SRC,
        ethernet.ETH_IPV6,
        struct.pack('>IHBB', 0x60000000, 8 + 32, 43, 9)
        + src
        + dst
        + bytes([51, 0, 0, 0, 0, 0, 0, 0])
        + ah_header
        + bytes(20),
    )
    assert PacketDecryptor(esp=[AH_SA]).decrypt(routing).error == 'a routing header in front of AH is not supported'


# MACsec XPN (IEEE 802.1AEbw) and a VLAN tag in clear; built here, no public XPN test vectors exist

XPN_KEY, XPN_SALT, XPN_SSCI = bytes(range(32)), bytes.fromhex('E630E81A48DE86A21C66FA6D'), 0x7A30C118


def macsec_xpn(pn64, user_data, sci=None, tags=b'', tags_authenticated=True, encrypt=True):
    tci = (0x2C if sci is not None else 0x0C) if encrypt else (0x20 if sci is not None else 0x00)
    sectag = bytes([tci, len(user_data) if len(user_data) < 48 else 0]) + struct.pack('>I', pn64 & 0xFFFFFFFF)
    sectag += sci.to_bytes(8, 'big') if sci is not None else b''
    addresses = bytes.fromhex('D609B1F056637A0D46DF998D')
    iv = bytes(a ^ b for a, b in zip(struct.pack('>IQ', XPN_SSCI, pn64), XPN_SALT, strict=True))
    aad = addresses + (tags if tags_authenticated else b'') + b'\x88\xe5' + sectag
    if encrypt:
        sealed = AESGCM(XPN_KEY).encrypt(iv, user_data, aad)
    else:
        sealed = user_data + AESGCM(XPN_KEY).encrypt(iv, b'', aad + user_data)
    return addresses + tags + b'\x88\xe5' + sectag + sealed


XPN_SA = MacsecSa('xpn', XPN_KEY, ssci=XPN_SSCI, salt=XPN_SALT)
USER_DATA = struct.pack('>H', ethernet.ETH_IPV4) + INNER_IPV4


def test_macsec_xpn_recovers_the_high_packet_number():
    decryptor = PacketDecryptor(macsec=[XPN_SA])
    for pn in (5, 0xFFFFFFFE, 0x1_00000001, 0x1_00000003):
        result = decryptor.decrypt(macsec_xpn(pn, USER_DATA, sci=0x7A0D46DF998D0001))
        assert result.frame is not None, result.error
        assert result.frame[14:] == INNER_IPV4
        assert result.label.endswith(f'XPN {pn} (xpn)' if pn >> 32 else '(xpn)')
    integrity_only = decryptor.decrypt(macsec_xpn(0x1_00000004, USER_DATA, encrypt=False))  # Without an SCI
    assert integrity_only.frame is not None and integrity_only.frame[14:] == INNER_IPV4
    wrong_salt = MacsecSa('xpn', XPN_KEY, ssci=XPN_SSCI, salt=bytes(12))
    assert 'integrity check failed' in PacketDecryptor(macsec=[wrong_salt]).decrypt(macsec_xpn(5, USER_DATA)).error
    assert repr(XPN_SA) == "MacsecSa('xpn', sci=any, gcm-aes-xpn-256)"


@pytest.mark.parametrize('authenticated', [True, False])
def test_macsec_with_a_vlan_tag_in_clear(authenticated):
    tag = struct.pack('>HH', ethernet.ETH_VLAN, 0x0064)
    frame = macsec_xpn(9, USER_DATA, tags=tag, tags_authenticated=authenticated)
    result = PacketDecryptor(macsec=[XPN_SA]).decrypt(frame)
    assert result.frame == frame[:12] + tag + USER_DATA
    assert ('VLAN tag in clear, authenticated' in result.label) == authenticated
    assert ethernet.decode(result.frame).l3 == 'IPv4'


def test_new_association_kinds_from_the_key_store(unlocked_store):
    store = unlocked_store
    store.add_ipsec_sa('esn', 0x3000, 'aes-gcm', GCM_KEY, esn=True, icv_length=12)
    store.add_ipsec_sa('ah', 0x5000, 'null', b'', 'hmac-sha256-128', AH_KEY, protocol='ah')
    store.add_macsec_sa('xpn', XPN_KEY, ssci=XPN_SSCI, salt=XPN_SALT)
    infos = {info.name: info.params for info in store.entries()}
    assert infos['esn'] == {
        'spi': '0x00003000',
        'encryption': 'aes-gcm',
        'integrity': 'none',
        'esn': 'yes',
        'icv': '12',
    }
    assert infos['ah']['protocol'] == 'ah' and infos['xpn'] == {
        'sci': '',
        'cipher': 'gcm-aes-xpn-256',
        'ssci': '7A30C118',
    }
    decryptor = PacketDecryptor.from_keystore(store)
    assert decryptor.esp[('esp', 0x3000)].esn and decryptor.esp[('esp', 0x3000)].icv_length == 12
    assert decryptor.decrypt(ah_ipv4(SOMEIP_DATAGRAM, 17)).frame is not None
    assert decryptor.decrypt(macsec_xpn(3, USER_DATA)).frame is not None
    assert XPN_SALT.hex() not in str(infos)


@pytest.mark.parametrize(
    'kwargs, message',
    [
        ({'protocol': 'ah', 'encryption': 'aes-cbc', 'encryption_key': bytes(16)}, 'AH does not encrypt'),
        ({'protocol': 'gre'}, 'Unknown IPsec protocol'),
        ({'encryption': 'aes-gcm', 'encryption_key': bytes(20), 'icv_length': 10}, 'ICV has 8, 12 or 16'),
    ],
)
def test_ipsec_entry_checks(unlocked_store, kwargs, message):
    arguments = {'encryption': 'null', 'integrity': 'hmac-sha1-96', 'integrity_key': bytes(20)} | kwargs
    if arguments['encryption'] != 'null':
        arguments['integrity'], arguments['integrity_key'] = 'none', b''
    with pytest.raises(Exception, match=message):
        unlocked_store.add_ipsec_sa('bad', 0x1, **arguments)


def test_macsec_xpn_entry_checks(unlocked_store):
    with pytest.raises(Exception, match='salt has 12 bytes'):
        unlocked_store.add_macsec_sa('bad', bytes(16), ssci=1, salt=bytes(8))
    with pytest.raises(Exception, match='SSCI'):
        unlocked_store.add_macsec_sa('bad', bytes(16), salt=bytes(12))
