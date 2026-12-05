"""Offline tickets: signed bundles from a key server, used while it cannot be reached."""

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from can_explorer.core.bench.simulation import UdsServer
from can_explorer.core.diagnostics import uds_auth
from can_explorer.core.diagnostics.uds import UdsClient
from can_explorer.core.security import audit, offline_tickets, security_profiles
from can_explorer.core.security.audit import AuditLog
from can_explorer.core.security.key_server_io import RetryPolicy
from can_explorer.core.security.keystore import KeyStore
from can_explorer.core.security.offline_tickets import Ticket, TicketError, TicketWallet
from can_explorer.core.security.secoc_check import ChainedSecOcKeys, KeyStoreSecOcKeys, SecOcConfig
from can_explorer.core.security.security_profiles import (
    KeyServerProfile,
    KeyServerUnavailable,
    LoadedProfile,
    ProfileRegistry,
)
from can_explorer.core.security.test_pki import generate_key, issue
from can_explorer.core.security.test_pki import _name as pki_name

SECOC_KEY = bytes(range(16))
AUTH_KEY = b'shared-auth-key-0123'
CONFIG = SecOcConfig('SecuredStatus', 18, 2, 28, 32, 4, 'CMAC_AES128', 'FreshnessCounter')
DOWN = 'http://127.0.0.1:9/'  # Nothing listens: connection refused
NOW = time.time()


class Loopback:
    def __init__(self, server: UdsServer):
        self.server, self._responses = server, []

    async def send(self, payload: bytes) -> None:
        self._responses += self.server.handle(bytes(payload))

    async def receive(self, timeout=None) -> bytes:
        return self._responses.pop(0)


def signer(key_type='ec-p256'):
    key = generate_key(key_type)
    return key, issue(pki_name('Ticket signer', 'OEM'), key, None, key, 30)


@pytest.fixture
def pki():
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = issue(pki_name('OEM CA', 'OEM'), ca_key, None, ca_key, 30, ca=True)
    tester_key = ec.generate_private_key(ec.SECP256R1())
    tester = issue(pki_name('Delegated tester', 'OEM'), tester_key, ca, ca_key, 1)
    return ca, tester, tester_key


def claims(pki=None, **extra):
    material = {'secoc_keys': [{'scope': 'SecuredStatus', 'key': SECOC_KEY.hex(), 'algorithm': ''}]}
    if pki is not None:
        _ca, tester, tester_key = pki
        material['certificate'] = tester.public_bytes(serialization.Encoding.PEM).decode()
        material['private_key'] = tester_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
    material['auth_key'] = {'key': AUTH_KEY.hex(), 'mac': 'hmac-sha256'}
    base = {
        'iss': 'https://keys.example.com',
        'sub': 'tech42',
        'jti': 'T-1',
        'iat': NOW - 10,
        'nbf': NOW - 10,
        'exp': NOW + 3 * 86400,
        'scope': {'vin': ['WVWZZZ1KZAW000001'], 'pdus': ['SecuredStatus']},
        'roles': ['flash'],
        'material': material,
    }
    base.update(extra)
    return base


@pytest.fixture
def store(tmp_path):
    store = KeyStore(tmp_path / 'keys.json', scrypt_cost=2**4)
    store.create('pw')
    return store


@pytest.fixture
def audit_log(tmp_path, store):
    log = AuditLog(tmp_path / 'audit.jsonl', store.audit_key)
    audit.set_log(log)
    yield log
    audit.set_log(None)


def _server_entry(store, name, signer_certificate=None, url=DOWN):
    pem = signer_certificate.public_bytes(serialization.Encoding.PEM).decode() if signer_certificate else ''
    store.add_key_server(name, url, 'token', ticket_signer=pem, retries=0)


# --- Signatures ---


@pytest.mark.parametrize('key_type', ['ec-p256', 'ed25519'])
def test_round_trip(key_type):
    key, certificate = signer(key_type)
    token = offline_tickets.issue(key, {'jti': 'x', 'exp': NOW}, kid='k1')
    header, body = offline_tickets.verify_token(token, certificate)
    assert header['alg'] == ('ES256' if key_type == 'ec-p256' else 'EdDSA') and header['kid'] == 'k1'
    assert body == {'jti': 'x', 'exp': NOW}
    if key_type == 'ec-p256':
        assert len(base64.urlsafe_b64decode(token.split('.')[2] + '==')) == 64  # RFC 7518: R || S, not DER


def _forge(header, body, signature=b'x' * 64):
    def part(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b'=').decode()

    return f'{part(header)}.{part(body)}.{base64.urlsafe_b64encode(signature).rstrip(b"=").decode()}'


def test_refused_tickets():
    key, certificate = signer()
    token = offline_tickets.issue(key, {'jti': 'x', 'exp': NOW})
    head, body, signature = token.split('.')
    altered = json.loads(base64.urlsafe_b64decode(body + '=='))
    altered['exp'] += 86400
    altered_body = base64.urlsafe_b64encode(json.dumps(altered).encode()).rstrip(b'=').decode()
    _other, other_certificate = signer()
    _ed, ed_certificate = signer('ed25519')
    cases = [
        (f'{head}.{altered_body}.{signature}', 'does not verify'),
        (token, 'does not verify', other_certificate),
        (token, 'signed with ES256, the server signs with EdDSA', ed_certificate),
        (_forge({'alg': 'none'}, {'exp': NOW}, b''), "'none' is refused"),
        (_forge({'alg': 'HS256'}, {'exp': NOW}), "'HS256' is refused"),
        (_forge({'alg': 'RS256'}, {'exp': NOW}), "'RS256' is refused"),
        (_forge({'alg': 'ES256', 'crit': ['exp']}, {'exp': NOW}), 'critical header'),
        ('a.b', 'three parts'),
        (f'{head}.b!.c', 'base64url'),
    ]
    for token_text, message, *signer_certificate in cases:
        with pytest.raises(TicketError, match=message):
            offline_tickets.verify_token(token_text, signer_certificate[0] if signer_certificate else certificate)
    rsa_key = rsa.generate_private_key(65537, 2048)
    with pytest.raises(TicketError, match='ECDSA P-256'):
        offline_tickets.issue(rsa_key, {})
    with pytest.raises(TicketError, match='ECDSA P-256'):
        offline_tickets.issue(ec.generate_private_key(ec.SECP384R1()), {})


def test_validity_and_scope(pki):
    ticket = Ticket.from_claims(claims(pki, max_uses=2), 'Server')
    assert ticket.problem(NOW) == ''
    assert ticket.problem(NOW - 3600).startswith('not valid before')
    assert ticket.problem(NOW + 3 * 86400 + 61).startswith('expired')
    assert ticket.problem(NOW + 3 * 86400 + 30) == ''  # Clock leeway
    ticket.uses = 2
    assert ticket.problem(NOW) == 'used up (2 of 2 uses)'
    ticket.uses = 0
    assert ticket.capabilities == ['secoc_key', 'certificate', 'sign', 'prove_challenge']
    assert ticket.covers('secoc_key', pdu='SecuredStatus') and not ticket.covers('secoc_key', pdu='Other')
    assert ticket.covers('sign', vin='WVWZZZ1KZAW000001') and not ticket.covers('sign', vin='OTHER')
    assert not ticket.covers('compute_key')
    narrowed = Ticket.from_claims(claims(pki, scope={'capabilities': ['secoc_key']}), 'Server')
    assert narrowed.capabilities == ['secoc_key']
    assert ticket.secoc_key('SecuredStatus', 18) == (SECOC_KEY, '')
    with pytest.raises(TicketError, match='no expiry'):
        Ticket.from_claims({'jti': 'x'}, 'Server')
    # What may be shown: no material, no token
    metadata = ticket.metadata(NOW)
    assert metadata['valid'] and metadata['roles'] == ['flash'] and metadata['max_uses'] == 2
    text = json.dumps(metadata) + repr(ticket)
    assert SECOC_KEY.hex() not in text and AUTH_KEY.hex() not in text and 'PRIVATE KEY' not in text
    assert offline_tickets.parse_duration('P3D') == 3 * 86400
    assert offline_tickets.parse_duration('P1DT6H30M') == 86400 + 6 * 3600 + 1800
    for bad in ('3 days', 'P', 'PT', 'P1M'):
        with pytest.raises(TicketError, match='not a duration'):
            offline_tickets.parse_duration(bad)


# --- The wallet ---


def test_wallet_keeps_tickets_encrypted(store, pki, audit_log):
    key, certificate = signer()
    _server_entry(store, 'Server', certificate)
    wallet = TicketWallet(store, clock=lambda: NOW)
    token = offline_tickets.issue(key, claims(pki, max_uses=1))
    ticket = wallet.add(token, 'Server')
    assert ticket.id == 'T-1'
    text = store.path.read_text()
    assert token not in text and SECOC_KEY.hex() not in text  # Encrypted at rest
    store.lock()
    [listed] = wallet.listing()  # Listed while locked, without the material
    assert listed['server'] == 'Server' and listed['valid'] and listed['uses'] == 0
    assert listed['capabilities'] == ['secoc_key', 'certificate', 'sign', 'prove_challenge']
    store.unlock('pw')
    [usable] = wallet.usable('Server', 'secoc_key', 'SecuredStatus')
    wallet.use(usable, 'secoc_key', pdu='SecuredStatus')
    assert wallet.listing()[0]['uses'] == 1
    assert wallet.usable('Server', 'secoc_key', 'SecuredStatus') == []  # Used up
    with pytest.raises(TicketError, match='used up'):
        wallet.use(usable, 'secoc_key')
    # Refused: another signer, expired
    other_key, _ = signer()
    with pytest.raises(TicketError, match='does not verify'):
        wallet.add(offline_tickets.issue(other_key, claims(pki)), 'Server')
    with pytest.raises(TicketError, match='expired'):
        wallet.add(offline_tickets.issue(key, claims(pki, jti='T-2', exp=NOW - 3600)), 'Server')
    with pytest.raises(TicketError, match='no pinned ticket-signing certificate'):
        _server_entry(store, 'Unpinned')
        wallet.add(token, 'Unpinned')
    # A ticket edited in the file is refused on load (the signature, and the encryption, protect it)
    records = [json.loads(line) for line in audit_log.path.read_text().splitlines()]
    assert [r['action'] for r in records].count('offline-use') == 1
    assert SECOC_KEY.hex() not in audit_log.path.read_text() and token not in audit_log.path.read_text()


def test_expiring_and_removing(store, pki):
    key, certificate = signer()
    _server_entry(store, 'Server', certificate)
    clock = [NOW]
    wallet = TicketWallet(store, clock=lambda: clock[0])
    wallet.add(offline_tickets.issue(key, claims(pki)), 'Server')
    assert wallet.expiring() == []
    clock[0] = NOW + 2.5 * 86400  # Less than a day left
    assert [t['id'] for t in wallet.expiring()] == ['T-1']
    clock[0] = NOW + 4 * 86400
    assert wallet.listing()[0]['problem'].startswith('expired')
    assert wallet.remove_expired() == ['Server ticket T-1'] and wallet.listing() == []


# --- Resolution: live server → valid ticket → other profiles → key store ---


def _offline_profile(store, wallet, name='Server'):
    return KeyServerProfile(name, DOWN, 'token', retry=RetryPolicy(timeout=1, retries=0), tickets=wallet)


def test_resolution_with_the_server_down(store, pki, audit_log):
    key, certificate = signer()
    _server_entry(store, 'Server', certificate)
    wallet = TicketWallet(store, clock=lambda: NOW)
    profile = _offline_profile(store, wallet)
    # Without a ticket: the error says why, and the next profile answers
    with pytest.raises(KeyServerUnavailable, match='no valid offline ticket covers secoc_key'):
        profile.secoc_key('SecuredStatus', 18)

    class Backup:
        name = 'Backup'

        def secoc_key(self, pdu, data_id):
            return bytes(16), 'cmac-aes'

    registry = ProfileRegistry()
    registry.add(LoadedProfile(Backup(), 'file'))
    registry.add(LoadedProfile(profile, 'key server Server'))
    assert [loaded.name for loaded in registry.ordered()] == ['Server', 'Backup']  # Key servers first
    found, _ = registry.key_for(CONFIG)
    assert found.entry == 'profile:Backup'
    profile.forget()
    # With a ticket: it answers before the other profiles, and before the key store
    wallet.add(offline_tickets.issue(key, claims(pki)), 'Server')
    store.add_secoc_key('Stored', bytes(16), 'SecuredStatus')
    chained = ChainedSecOcKeys(registry, KeyStoreSecOcKeys(store))
    found, _ = chained.key_for(CONFIG)
    assert found.key == SECOC_KEY and found.entry == 'profile:Server'
    profile.secoc_key('SecuredStatus', 18)  # Kept: one use per PDU, not per frame
    # 0x29 material from the ticket
    assert profile.certificate() == pki[1]
    signature = profile.sign(b'challenge', 'ecdsa-sha256')
    assert uds_auth.verify(pki[1].public_key(), signature, b'challenge', 'ecdsa-sha256')
    assert profile.prove_challenge(b'c', bytes(16)) == uds_auth.proof_mac(AUTH_KEY, b'c', 'hmac-sha256')
    assert profile.verify_challenge(b'c', b'p', bytes(16)) is None  # Offline: trusted certificates check it
    with pytest.raises(KeyServerUnavailable, match='cannot be prepared for offline use'):
        profile.compute_key(1, b'\x01')
    uses = [r for r in audit_log.records() if r['action'] == 'offline-use']
    assert [r['details']['capability'] for r in uses] == ['secoc_key', 'certificate', 'sign', 'prove_challenge']
    assert all(r['details']['ticket'] == 'T-1' for r in uses)
    text = audit_log.path.read_text()
    assert SECOC_KEY.hex() not in text and AUTH_KEY.hex() not in text and 'PRIVATE' not in text


async def test_authentication_offline_until_the_ticket_expires(store, pki):
    """The phase gate: with the network out, a prepared ticket runs 0x29 for its scope until it expires."""
    clock = [NOW]
    key, certificate = signer()
    _server_entry(store, 'Server', certificate)
    wallet = TicketWallet(store, clock=lambda: clock[0])
    wallet.add(offline_tickets.issue(key, claims(pki)), 'Server')
    registry = ProfileRegistry()
    registry.add(LoadedProfile(_offline_profile(store, wallet), 'key server Server'))
    previous = security_profiles.registry()
    security_profiles.set_registry(registry)
    try:
        ca, tester, _tester_key = pki
        certificate_used, signer_function = uds_auth.credentials(None, 'profile:Server')
        assert certificate_used == tester
        server = UdsServer(authentication=uds_auth.AuthenticationServer([ca], 'ecdsa-sha256'))
        result = await UdsClient(Loopback(server)).authenticate(certificate_used, signer_function, 'ecdsa-sha256')
        assert result.authenticated
        prove, _verify, _how = uds_auth.challenge_response_credentials(None, 'profile:Server')
        acr = uds_auth.symmetric_challenge_response(AUTH_KEY, 'hmac-sha256')
        server = UdsServer(authentication=uds_auth.AuthenticationServer([], challenge_response=acr))
        assert (await UdsClient(Loopback(server)).authenticate_challenge_response(prove)).authenticated
        clock[0] = NOW + 4 * 86400  # Expired: refused
        with pytest.raises(uds_auth.UdsAuthenticationError, match='no valid offline ticket'):
            uds_auth.credentials(None, 'profile:Server')
    finally:
        security_profiles.set_registry(previous)


# --- Preparing for offline use ---


class TicketServer(BaseHTTPRequestHandler):
    key = None
    certificate_pem = ''
    requests = []

    def log_message(self, *args):
        pass

    def _answer(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        TicketServer.requests.append(self.path)
        if self.path == '/tickets/signer':
            return self._answer(200, {'certificate': TicketServer.certificate_pem})
        self._answer(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        TicketServer.requests.append((self.path, body))
        if self.path == '/tickets':
            now = time.time()
            ticket = claims(None, nbf=now - 10, exp=now + offline_tickets.parse_duration(body['valid_for']))
            ticket['scope'] = body['scope']
            return self._answer(200, {'ticket': offline_tickets.issue(TicketServer.key, ticket)})
        self._answer(404, {})


@pytest.fixture
def ticket_server():
    key, certificate = signer('ed25519')
    TicketServer.key = key
    TicketServer.certificate_pem = certificate.public_bytes(serialization.Encoding.PEM).decode()
    TicketServer.requests = []
    http = ThreadingHTTPServer(('127.0.0.1', 0), TicketServer)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{http.server_address[1]}'
    http.shutdown()
    http.server_close()


def test_prepare_pins_the_signer_and_keeps_the_ticket(store, ticket_server, audit_log):
    store.add_key_server('Server', ticket_server, 'token')
    profile = KeyServerProfile('Server', ticket_server, 'token')
    wallet = TicketWallet(store)
    scope = offline_tickets.request_scope(vin='WVWZZZ1KZAW000001', pdus='SecuredStatus, Other')
    ticket = wallet.prepare(profile, scope, 'P1D')
    assert ticket.scope == {'vin': ['WVWZZZ1KZAW000001'], 'pdus': ['SecuredStatus', 'Other']}
    assert store.entries_by_name()['Server'].params['ticket_signer'] == TicketServer.certificate_pem.strip()
    assert TicketServer.requests[-1] == ('/tickets', {'scope': scope, 'valid_for': 'P1D'})
    wallet.prepare(profile, scope, 'P3D')  # Pinned: the signer is not fetched again
    assert TicketServer.requests.count('/tickets/signer') == 1
    actions = [r['action'] for r in audit_log.records()]
    assert 'ticket signer pinned' in actions and actions.count('offline ticket fetched') == 2
    with pytest.raises(TicketError, match='not a duration'):
        wallet.prepare(profile, scope, '3 days')
