import datetime
import ipaddress
import ssl
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from can_explorer.core.diagnostics.doip import DoipClient, DoipEntitySimulator, DoipError
from can_explorer.core.security.keystore import KeyStore, KeyStoreError
from can_explorer.core.security.tls import client_context


def _name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def issue(common_name, issuer=None, ca=False, ip=None):
    """A certificate and key, signed by `issuer` (certificate, key) or self-signed."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(issuer[0].subject if issuer else _name(common_name))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if ip:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]), False)
    if ca:
        builder = builder.add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True
        )
    return builder.sign(issuer[1] if issuer else key, hashes.SHA256()), key


def pem(certificate):
    return certificate.public_bytes(serialization.Encoding.PEM)


def key_pem(key):
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


@pytest.fixture
def pki(tmp_path):
    """A CA, an entity certificate for 127.0.0.1 and a tester certificate, plus a key store holding the tester's
    certificate and the CA."""
    ca = issue('Test CA', ca=True)
    entity = issue('DoIP entity', ca, ip='127.0.0.1')
    tester = issue('Tester', ca)
    store = KeyStore(tmp_path / 'keys.json', scrypt_cost=16)
    store.create('pw')
    store.add_tls_ca('CA', pem(ca[0]))
    store.add_tls_client('Tester', pem(tester[0]), key_pem(tester[1]))
    (tmp_path / 'entity.pem').write_bytes(pem(entity[0]))
    (tmp_path / 'entity.key').write_bytes(key_pem(entity[1]))
    return {'store': store, 'ca': ca, 'dir': tmp_path}


def server_context(pki, require_client=True) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pki['dir'] / 'entity.pem', pki['dir'] / 'entity.key')
    if require_client:
        context.load_verify_locations(cadata=pem(pki['ca'][0]).decode())
        context.verify_mode = ssl.CERT_REQUIRED
    return context


async def connect(context, server_tls):
    simulator = DoipEntitySimulator(tls=server_tls)
    await simulator.start()
    client = DoipClient(simulator.host, simulator.port, tls=context, timeout=2.0)
    try:
        return await client.connect()
    finally:
        await client.close()
        await simulator.stop()


async def test_mutual_tls_doip_session(pki):
    context = client_context(pki['store'], trusted='CA', client='Tester')
    assert context.check_hostname  # The default once the entity is verified
    activation = await connect(context, server_context(pki))
    assert activation.entity_address == 0x1000


async def test_entity_with_an_untrusted_certificate_is_refused(pki, tmp_path):
    other = KeyStore(tmp_path / 'other.json', scrypt_cost=16)
    other.create('pw')
    other.add_tls_ca('Someone else', pem(issue('Other CA', ca=True)[0]))
    with pytest.raises(DoipError):
        await connect(client_context(other, trusted='Someone else'), server_context(pki, require_client=False))


async def test_entity_demanding_a_client_certificate_refuses_a_tester_without_one(pki):
    with pytest.raises(DoipError):
        await connect(client_context(pki['store'], trusted='CA'), server_context(pki))


async def test_without_trusted_certificates_the_entity_is_not_verified(pki):
    context = client_context()
    assert context.verify_mode == ssl.CERT_NONE and not context.check_hostname
    activation = await connect(context, server_context(pki, require_client=False))
    assert activation.entity_address == 0x1000


async def test_key_log(pki, tmp_path):
    keylog = tmp_path / 'keys.log'
    context = client_context(pki['store'], trusted='CA', client='Tester', keylog=keylog)
    await connect(context, server_context(pki))
    assert 'CLIENT_' in Path(keylog).read_text()  # NSS key log lines, e.g. CLIENT_TRAFFIC_SECRET_0


def test_entry_errors(pki):
    store = pki['store']
    with pytest.raises(KeyStoreError, match='No key store entry'):
        client_context(store, trusted='Missing')
    with pytest.raises(KeyStoreError, match='is a tls-ca, not a tls-client'):
        client_context(store, client='CA')
    with pytest.raises(KeyStoreError, match='No key store'):
        client_context(None, trusted='CA')
    store.lock()
    with pytest.raises(KeyStoreError, match='locked'):
        client_context(store, client='Tester')
    assert client_context(store, trusted='CA').verify_mode == ssl.CERT_REQUIRED  # Certificates are public


async def test_entity_certificate_for_another_address_is_refused(pki, tmp_path, monkeypatch):
    records = []
    monkeypatch.setattr('can_explorer.core.security.audit.record', lambda event, **fields: records.append(event))
    other = issue('DoIP entity', pki['ca'], ip='10.1.2.3')  # Signed by the trusted CA, but for another address
    (tmp_path / 'other.pem').write_bytes(pem(other[0]))
    (tmp_path / 'other.key').write_bytes(key_pem(other[1]))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(tmp_path / 'other.pem', tmp_path / 'other.key')
    with pytest.raises(DoipError, match='IP address mismatch|hostname'):
        await connect(client_context(pki['store'], trusted='CA'), server)
    assert records == []
    context = client_context(pki['store'], trusted='CA', check_hostname=False)  # The test-bench opt-out
    assert (await connect(context, server)).entity_address == 0x1000
    assert records == ['tls host name not checked']


async def test_simulated_entity_serves_tls_with_its_own_ca(pki):
    from can_explorer.core.security.tls import simulated_entity_tls

    setup = simulated_entity_tls()
    activation = await connect(client_context(trusted_pem=setup.ca_pem), setup.server)
    assert activation.entity_address == 0x1000
    # Asked to verify a tester certificate, the simulated entity trusts it directly (not its CA)
    tester_pem = pki['store'].entries_by_name()['Tester'].params['certificate'].encode()
    mutual = simulated_entity_tls(client_ca_pem=tester_pem)
    context = client_context(pki['store'], client='Tester', trusted_pem=mutual.ca_pem)
    assert (await connect(context, mutual.server)).entity_address == 0x1000
    with pytest.raises(DoipError):
        await connect(client_context(trusted_pem=mutual.ca_pem), mutual.server)  # No client certificate
    named = simulated_entity_tls(addresses=('ecu.example',))
    with pytest.raises(DoipError):
        await connect(client_context(trusted_pem=named.ca_pem), named.server)  # 127.0.0.1 is not named


def test_pkcs11_provider_uri_pem():
    from can_explorer.core.security.tls import pkcs11_key_pem, pkcs11_uri

    uri = pkcs11_uri('Workshop card', 'tls;key', '12 34')
    assert uri == 'pkcs11:token=Workshop%20card;object=tls%3Bkey;type=private?pin-value=12%2034'
    text = pkcs11_key_pem(uri)
    assert text.startswith(b'-----BEGIN PKCS#11 PROVIDER URI-----\n')
    assert text.endswith(b'\n-----END PKCS#11 PROVIDER URI-----\n')
    import base64

    der = base64.b64decode(b''.join(text.splitlines()[1:-1]))
    description = b'PKCS#11 Provider URI v1.0'  # DER: SEQUENCE { VisibleString, UTF8String } (uri2pem.py)
    inner = bytes([0x1A, len(description)]) + description + bytes([0x0C, len(uri)]) + uri.encode()
    assert der == bytes([0x30, len(inner)]) + inner
    long_uri = pkcs11_uri('t' * 100, 'k')  # 135 bytes: DER long-form lengths
    long_der = base64.b64decode(b''.join(pkcs11_key_pem(long_uri).splitlines()[1:-1]))
    assert long_der[:3] == bytes([0x30, 0x81, 27 + 3 + 135]) and long_der[30:33] == bytes([0x0C, 0x81, 135])
    with pytest.raises(KeyStoreError, match='type=private'):
        pkcs11_key_pem('pkcs11:token=x;object=y')
