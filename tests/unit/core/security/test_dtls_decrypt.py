"""DTLS 1.2 decryption, against sessions recorded from OpenSSL (tests/data/dtls12_sessions.json, made by
tests/data/dtls12_sessions_generate.py): AES-128-GCM, AES-256-GCM and ChaCha20-Poly1305."""

import json
import socket
import struct
from pathlib import Path

import pytest

from can_explorer.core.ethernet import ethernet
from can_explorer.core.security.dtls_decrypt import DtlsDecryptor, looks_like_dtls
from can_explorer.core.security.tls_decrypt import KeyLog, TlsDecryptor

FIXTURE = json.loads((Path(__file__).parents[3] / 'data' / 'dtls12_sessions.json').read_text())
SESSIONS = FIXTURE['sessions']
CLIENT, SERVER = ('192.168.0.10', 50000), ('192.168.0.20', 30490)
FLOWS = {'client': (*CLIENT, *SERVER), 'server': (*SERVER, *CLIENT)}


def records_of(session, keylog=None):
    decryptor = DtlsDecryptor(KeyLog.parse('\n'.join(session['keylog'])) if keylog is None else keylog)
    return [
        record
        for datagram in session['datagrams']
        for record in decryptor.feed(FLOWS[datagram['sender']], bytes.fromhex(datagram['data']))
    ]


@pytest.mark.parametrize('session', SESSIONS, ids=[session['cipher'] for session in SESSIONS])
def test_openssl_sessions_decrypt(session):
    records = records_of(session)
    assert not [record.error for record in records if record.error]
    application = [(record.sender, record.plaintext.hex()) for record in records if record.content_type == 23]
    assert application == [(message['sender'], message['data']) for message in session['application_data']]
    # Both Finished messages are protected (epoch 1) and decrypt to 12 bytes of verify_data, here and there in
    # fragments (handshake header: type 20, length 12, message_seq, fragment offset and length)
    finished = [record for record in records if record.content_type == 22 and record.plaintext[:1] == b'\x14']
    assert sorted({record.sender for record in finished}) == ['client', 'server']
    for sender in ('client', 'server'):
        fragments = [record.plaintext for record in finished if record.sender == sender]
        assert all(fragment[1:4] == b'\0\0\x0c' for fragment in fragments)
        assert sum(int.from_bytes(fragment[9:12], 'big') for fragment in fragments) == 12


def test_without_secrets_or_with_wrong_ones():
    session = SESSIONS[0]
    records = records_of(session, KeyLog())
    assert {record.error for record in records if record.error} == {'no CLIENT_RANDOM for this session in the key log'}
    random = session['keylog'][0].split()[1]
    wrong = KeyLog.parse(f'CLIENT_RANDOM {random} {"00" * 48}')
    errors = {record.error for record in records_of(session, wrong) if record.error}
    assert errors == {'decryption failed (wrong secrets in the key log?)'}


def test_a_fragmented_client_hello_and_loss_of_datagrams():
    session = SESSIONS[2]
    first = bytes.fromhex(session['datagrams'][0]['data'])
    header, body = first[:13], first[13:]
    assert header[0] == 22 and body[0] == 1  # One record with the ClientHello
    message, length = body[12:], int.from_bytes(body[1:4], 'big')
    split = 40

    def fragment(offset, data):
        handshake = body[:6] + offset.to_bytes(3, 'big') + len(data).to_bytes(3, 'big') + data
        return header[:11] + struct.pack('>H', len(handshake)) + handshake

    assert len(message) == length
    datagrams = [
        dict(session['datagrams'][0], data=(fragment(split, message[split:]) + fragment(0, message[:split])).hex())
    ]
    datagrams += [datagram for datagram in session['datagrams'][1:]]
    records = records_of(dict(session, datagrams=datagrams))
    assert [record.plaintext.hex() for record in records if record.content_type == 23][-1] == (
        session['application_data'][-1]['data']
    )
    # A lost datagram does not stop the next one: each record carries its own sequence number
    without = dict(session, datagrams=session['datagrams'][:-2] + session['datagrams'][-1:])
    application = [record for record in records_of(without) if record.content_type == 23]
    assert application[-1].plaintext.hex() == session['application_data'][-1]['data']


def test_other_datagrams_and_dtls13_records():
    decryptor = DtlsDecryptor(KeyLog())
    assert decryptor.feed(FLOWS['client'], b'\x12\x34\x80\x01' + bytes(12)) == []  # Not DTLS
    hello = bytes.fromhex(SESSIONS[0]['datagrams'][0]['data'])
    assert looks_like_dtls(hello) and not looks_like_dtls(hello[:12])
    decryptor.feed(FLOWS['client'], hello)
    unified = bytes([0x2C]) + bytes(20)  # 001 C=0 S=1 L=1 EE=00: a DTLS 1.3 ciphertext record
    (record,) = decryptor.feed(FLOWS['server'], unified)
    assert record.error.startswith('DTLS 1.3 record, not decrypted')


def udp_frame(sender, payload):
    (source, source_port), (destination, destination_port) = (
        (CLIENT, SERVER) if sender == 'client' else (SERVER, CLIENT)
    )
    datagram = struct.pack('>HHHH', source_port, destination_port, 8 + len(payload), 0) + payload
    ip = (
        struct.pack('>BBHHHBBH', 0x45, 0, 20 + len(datagram), 0, 0, 64, 17, 0)
        + socket.inet_aton(source)
        + socket.inet_aton(destination)
    )
    return bytes(6) + bytes(range(1, 7)) + struct.pack('>H', ethernet.ETH_IPV4) + ip + datagram


def test_the_decoder_shows_what_dtls_carried():
    session = SESSIONS[0]
    decoder = ethernet.StreamDecoder(tls=TlsDecryptor(KeyLog.parse('\n'.join(session['keylog']))))
    packets = [decoder.decode(udp_frame(d['sender'], bytes.fromhex(d['data']))) for d in session['datagrams']]
    assert packets[0].protocol == 'DTLS' and 'client handshake' in packets[0].info
    request, response, other = packets[-3:]
    assert request.protocol == 'SOME/IP' and response.protocol == 'SOME/IP'
    assert other.protocol == 'DTLS' and other.info == '[DTLS decrypted] 22 bytes of application data'
    plain = ethernet.StreamDecoder().decode(udp_frame('client', bytes.fromhex(session['datagrams'][-1]['data'])))
    assert plain.protocol != 'SOME/IP'  # Without a key log the datagram stays opaque
