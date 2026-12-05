"""Regenerates dtls12_sessions.json: real OpenSSL DTLS 1.2 sessions and their NSS key log, for test_dtls_decrypt.py.

pyOpenSSL is not a dependency of CANExplorer; run with
    uv run --no-project --with pyopenssl --with cryptography python -I tests/data/dtls12_sessions_generate.py tests/data/dtls12_sessions.json
"""

import datetime
import json
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from OpenSSL import SSL, crypto

key = ec.generate_private_key(ec.SECP256R1())
name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'dtls server')])
now = datetime.datetime.now(datetime.timezone.utc)
cert = (
    x509.CertificateBuilder()
    .subject_name(name)
    .issuer_name(name)
    .public_key(key.public_key())
    .serial_number(1)
    .not_valid_before(now)
    .not_valid_after(now + datetime.timedelta(days=1))
    .sign(key, hashes.SHA256())
)


def session(cipher):
    keylog = []
    server_ctx = SSL.Context(SSL.DTLS_METHOD)
    server_ctx.use_certificate(crypto.X509.from_cryptography(cert))
    server_ctx.use_privatekey(crypto.PKey.from_cryptography_key(key))
    client_ctx = SSL.Context(SSL.DTLS_METHOD)
    for ctx in (server_ctx, client_ctx):
        ctx.set_cipher_list(cipher.encode())
        ctx.set_max_proto_version(0xFEFD)
    client_ctx.set_keylog_callback(lambda conn, line: keylog.append(line.decode()))
    server = SSL.Connection(server_ctx, None)
    server.set_accept_state()
    client = SSL.Connection(client_ctx, None)
    client.set_connect_state()
    datagrams = []

    def pump(source, target, sender):
        try:
            data = source.bio_read(65536)
        except SSL.WantReadError:
            return False
        datagrams.append({'sender': sender, 'data': data.hex()})
        target.bio_write(data)
        return True

    for _ in range(20):
        for conn in (client, server):
            try:
                conn.do_handshake()
            except SSL.WantReadError:
                pass
        moved = pump(client, server, 'client') | pump(server, client, 'server')
        if not moved:
            break
    messages = [
        ('client', b'\x12\x34\x80\x01\x00\x00\x00\x10\x00\x01\x00\x01\x01\x01\x02\x00payload1'),
        ('server', b'\x12\x34\x80\x01\x00\x00\x00\x0a\x00\x01\x00\x01\x01\x01\x80\x00ok'),
        ('client', b'second client datagram'),
    ]
    for sender, text in messages:
        conn, peer = (client, server) if sender == 'client' else (server, client)
        conn.send(text)
        pump(conn, peer, sender)
        assert peer.recv(65536) == text
    return {
        'cipher': client.get_cipher_name(),
        'version': client.get_protocol_version_name(),
        'keylog': keylog,
        'datagrams': datagrams,
        'application_data': [{'sender': s, 'data': t.hex()} for s, t in messages],
    }


fixture = {
    'source': 'Recorded with OpenSSL '
    + SSL.OpenSSL_version(SSL.OPENSSL_VERSION).decode()
    + ' through pyOpenSSL (DTLS_METHOD, memory BIOs), generator: tests/data/dtls12_sessions_generate.py',
    'sessions': [
        session('ECDHE-ECDSA-AES128-GCM-SHA256'),
        session('ECDHE-ECDSA-AES256-GCM-SHA384'),
        session('ECDHE-ECDSA-CHACHA20-POLY1305'),
    ],
}
json.dump(fixture, open(sys.argv[1], 'w'), indent=1)
print([(s['cipher'], s['version'], len(s['datagrams'])) for s in fixture['sessions']])
