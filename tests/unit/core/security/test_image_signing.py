"""Signing and verifying flash images, the signature steps of a flash sequence, and can-sign."""

import datetime

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from can_explorer import sign_image as cli
from can_explorer.core.bench.simulation import UdsServer
from can_explorer.core.diagnostics.flashing import (
    FlashImage,
    FlashJob,
    FlashOptions,
    Segment,
    SequenceError,
    check_sequence,
    intel_hex_text,
)
from can_explorer.core.diagnostics.uds import UdsClient, UdsError
from can_explorer.core.security import image_signing, keystore, security_profiles
from can_explorer.core.security.image_signing import ImageSignature, ImageSigningError
from can_explorer.core.security.keystore import KeyStore
from can_explorer.core.security.security_profiles import LoadedProfile, ProfileRegistry
from tests.unit.core.diagnostics.test_uds_auth import Loopback, issue

FIRMWARE = bytes(range(256)) * 4
IMAGE = FlashImage([Segment(0x1000, FIRMWARE[:600]), Segment(0x800, FIRMWARE[600:])])


@pytest.fixture
def pki():
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = issue('OEM CA', ca_key, ca=True)
    signer_key = ec.generate_private_key(ec.SECP256R1())
    return ca, issue('Release signer', signer_key, ca, ca_key), signer_key


def test_digest_is_independent_of_the_file_format():
    reordered = FlashImage(list(reversed(IMAGE.segments)))
    assert image_signing.image_digest(reordered) == image_signing.image_digest(IMAGE)
    changed = FlashImage([Segment(0x1000, FIRMWARE[:600]), Segment(0x801, FIRMWARE[600:])])
    assert image_signing.image_digest(changed) != image_signing.image_digest(IMAGE)  # The address counts too


@pytest.mark.parametrize(
    'key, scheme',
    [
        (lambda: ec.generate_private_key(ec.SECP256R1()), 'ecdsa-sha256'),
        (ed25519.Ed25519PrivateKey.generate, 'ed25519'),
        (lambda: rsa.generate_private_key(65537, 2048), 'rsa-pss-sha256'),
    ],
)
def test_schemes(key, scheme):
    from can_explorer.core.diagnostics import uds_auth

    private = key()
    signed = image_signing.sign_image(IMAGE, lambda data, s: uds_auth.sign(private, data, s), scheme)
    assert image_signing.verify_image(IMAGE, signed, [private.public_key()]).ok
    tampered = FlashImage([Segment(0x1000, b'\xff' + FIRMWARE[1:600]), IMAGE.segments[1]])
    result = image_signing.verify_image(tampered, signed, [private.public_key()])
    assert not result.ok and 'digest mismatch' in result.reason
    forged = ImageSignature(scheme, signed.digest, bytes(len(signed.signature)))
    assert image_signing.verify_image(IMAGE, forged, [private.public_key()]).reason == 'The signature does not verify'


def test_certificates_and_the_detached_file(pki, tmp_path):
    from can_explorer.core.diagnostics import uds_auth

    ca, certificate, key = pki
    signed = image_signing.sign_image(
        IMAGE, lambda data, scheme: uds_auth.sign(key, data, scheme), 'ecdsa-sha256', certificate, 'release key'
    )
    path = signed.save(tmp_path / 'app.hex.sig.json')
    loaded = ImageSignature.load(path)
    assert loaded.signature == signed.signature and loaded.certificate == certificate
    assert loaded.metadata()['certificate_subject'] == certificate.subject.rfc4514_string()
    assert image_signing.verify_image(IMAGE, loaded, [ca]).ok  # Issued by a trusted CA
    assert image_signing.verify_image(IMAGE, loaded, [certificate]).ok  # The certificate itself trusted
    other_ca_key = ec.generate_private_key(ec.SECP256R1())
    result = image_signing.verify_image(IMAGE, loaded, [issue('Other CA', other_ca_key, ca=True)])
    assert not result.ok and result.reason == 'The signing certificate is not trusted'
    unchecked = image_signing.verify_image(IMAGE, loaded)
    assert unchecked.ok and 'not checked against trusted' in unchecked.reason
    later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=4000)
    assert (
        image_signing.verify_image(IMAGE, loaded, [ca], now=later).reason == 'The signing certificate is not valid now'
    )
    (tmp_path / 'bad.json').write_text('{"format": "other"}')
    with pytest.raises(ImageSigningError, match='Not a CANExplorer image signature'):
        ImageSignature.load(tmp_path / 'bad.json')
    with pytest.raises(ImageSigningError, match='Unknown signature scheme'):
        image_signing.sign_image(IMAGE, lambda data, scheme: b'', 'md5')


def test_signing_with_a_pkcs11_token():
    """The phase gate: an image signed with a PKCS#11 key verifies."""
    pytest.importorskip('pkcs11')
    from tests.unit.core.security.test_pkcs11 import FakeLibrary, FakeToken
    from can_explorer.core.security.pkcs11 import Pkcs11Profile

    card = FakeToken('Release card', '1234')
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = issue('OEM CA', ca_key, ca=True)
    card.keys['release'] = ec.generate_private_key(ec.SECP256R1())
    card.certificates['release'] = issue('Release signer', card.keys['release'], ca, ca_key)
    library = FakeLibrary(card)
    registry = ProfileRegistry()
    registry.add(
        LoadedProfile(
            Pkcs11Profile('Card', 'vendor.so', 'Release card', 'release', '1234', lambda m: library), 'pkcs11'
        )
    )
    previous = security_profiles.registry()
    security_profiles.set_registry(registry)
    try:
        signer, certificate, description = image_signing.signer_from(None, 'profile:Card')
        signed = image_signing.sign_image(IMAGE, signer, 'ecdsa-sha256', certificate, description)
    finally:
        security_profiles.set_registry(previous)
    assert image_signing.verify_image(IMAGE, signed, [ca]).ok


@pytest.fixture
def store(tmp_path, pki):
    store = KeyStore(tmp_path / 'keys.json', scrypt_cost=16)
    store.create('pw')
    ca, certificate, key = pki
    store.add_tls_client(
        'Release',
        certificate.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
    )
    store.add_tls_ca('OEM CA', ca.public_bytes(serialization.Encoding.PEM))
    return store


def test_signing_with_a_key_store_entry(store):
    signer, certificate, description = image_signing.signer_from(store, 'Release')
    signed = image_signing.sign_image(IMAGE, signer, 'ecdsa-sha256', certificate, description)
    assert image_signing.verify_image(IMAGE, signed, image_signing.trusted_from(store, 'OEM CA')).ok
    with pytest.raises(ImageSigningError, match='No client certificate'):
        image_signing.signer_from(store, 'OEM CA')


# --- Flash sequence steps ---


def test_sequence_steps_are_checked():
    check_sequence([{'step': 'verify-local'}, {'step': 'program'}, {'step': 'signature', 'routine': 'FF01'}])
    check_sequence([{'step': 'program'}, {'step': 'signature', 'did': 'F1A0', 'prefix': '01'}])
    for bad, message in (
        ({'step': 'signature'}, 'a "routine" or a "did"'),
        ({'step': 'signature', 'routine': 'FF01', 'did': 'F1A0'}, 'a "routine" or a "did"'),
        ({'step': 'signature', 'routine': 'FF01', 'prefix': 'zz'}, 'prefix'),
    ):
        with pytest.raises(SequenceError, match=message):
            check_sequence([{'step': 'program'}, bad])


SEQUENCE = [
    {'step': 'verify-local'},
    {'step': 'session', 'session': 2},
    {'step': 'program'},
    {'step': 'signature', 'routine': 'F001', 'prefix': '01'},
    {'step': 'reset'},
]


async def test_flash_job_with_a_signature_step(pki):
    """The phase gate: the signature step against the simulated ECU succeeds; a tampered image is refused before
    anything is erased."""
    from can_explorer.core.diagnostics import uds_auth

    ca, certificate, key = pki
    signed = image_signing.sign_image(
        IMAGE, lambda data, scheme: uds_auth.sign(key, data, scheme), 'ecdsa-sha256', certificate
    )
    options = FlashOptions(image_signature=signed, trusted=[ca])
    server = UdsServer()
    job = FlashJob(IMAGE, options, sequence=SEQUENCE)
    await job.run(UdsClient(Loopback(server)))
    assert job.steps[0].detail == f'signed by {certificate.subject.rfc4514_string()}'
    sent = [request for request in server.requests if request[:4] == bytes([0x31, 0x01, 0xF0, 0x01])]
    assert sent == [bytes([0x31, 0x01, 0xF0, 0x01, 0x01]) + signed.signature]
    assert all(step.status == 'done' for step in job.steps)

    tampered = FlashImage([Segment(0x1000, b'\x00' * 600), IMAGE.segments[1]])
    server = UdsServer()
    job = FlashJob(tampered, options, sequence=SEQUENCE)
    with pytest.raises(UdsError, match='Image signature refused: The image differs'):
        await job.run(UdsClient(Loopback(server)))
    assert server.requests == [] and server.erased == []  # Nothing sent, nothing erased
    assert job.steps[0].status == 'failed' and all(step.status == 'skipped' for step in job.steps[1:])
    job = FlashJob(IMAGE, FlashOptions(), sequence=SEQUENCE)
    with pytest.raises(UdsError, match='no signature was given'):
        await job.run(UdsClient(Loopback(UdsServer())))


# --- can-sign ---


def test_command_line(store, tmp_path, monkeypatch, capsys):
    hex_file = tmp_path / 'app.hex'
    hex_file.write_text(intel_hex_text(IMAGE))
    monkeypatch.setenv(keystore.PASSWORD_VARIABLE, 'pw')
    previous = keystore.default_store()
    keystore.set_default_store(store)
    try:
        assert cli.main(['sign', str(hex_file), '--key', 'Release']) == 0
        assert (tmp_path / 'app.hex.sig.json').exists()
        assert cli.main(['verify', str(hex_file), '--trusted', 'OEM CA']) == 0
        assert 'Signature OK by CN=Release signer' in capsys.readouterr().out
        hex_file.write_text(intel_hex_text(FlashImage([Segment(0x1000, b'\x00' * 600), IMAGE.segments[1]])))
        assert cli.main(['verify', str(hex_file), '--trusted', 'OEM CA']) == 1
        assert 'REFUSED' in capsys.readouterr().err
        assert cli.main(['verify', str(tmp_path / 'missing.hex')]) == 1
    finally:
        keystore.set_default_store(previous)


# --- Post-quantum: ML-DSA (FIPS 204), where cryptography provides it ---


def ml_dsa_certificate(subject, key, issuer=None, issuer_key=None):
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    def name(text):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])

    now = datetime.datetime.now(datetime.timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(name(subject))
        .issuer_name(issuer.subject if issuer else name(subject))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
        .sign(issuer_key or key, None)  # ML-DSA signs the certificate without a separate hash
    )


@pytest.mark.skipif(
    'ml-dsa-65' not in image_signing.SCHEMES, reason='cryptography without ML-DSA (needs 46+ and its OpenSSL)'
)
def test_ml_dsa_signatures_with_a_key_store_certificate(tmp_path):
    from cryptography.hazmat.primitives.asymmetric import mldsa

    from can_explorer.core.diagnostics import uds_auth

    ca_key, signer_key = mldsa.MLDSA87PrivateKey.generate(), mldsa.MLDSA65PrivateKey.generate()
    ca = ml_dsa_certificate('PQ CA', ca_key)
    certificate = ml_dsa_certificate('PQ release signer', signer_key, ca, ca_key)
    store = KeyStore(tmp_path / 'keys.json', scrypt_cost=16)
    store.create('pw')
    store.add_tls_client(
        'PQ',
        certificate.public_bytes(serialization.Encoding.PEM),
        signer_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ),
    )
    store.add_tls_ca('PQ CA', ca.public_bytes(serialization.Encoding.PEM))
    signer, embedded, description = image_signing.signer_from(store, 'PQ')
    signed = image_signing.sign_image(IMAGE, signer, 'ml-dsa-65', embedded, description)
    assert len(signed.signature) == 3309  # FIPS 204 Table 2: ML-DSA-65 signatures have 3309 bytes
    loaded = ImageSignature.from_json(signed.to_json())
    assert image_signing.verify_image(IMAGE, loaded, image_signing.trusted_from(store, 'PQ CA')).ok
    with pytest.raises(uds_auth.UdsAuthenticationError, match='does not fit the signature scheme ml-dsa-44'):
        signer(b'data', 'ml-dsa-44')  # The scheme names the parameter set of the key
    ecdsa_key = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(uds_auth.UdsAuthenticationError, match='does not fit'):
        uds_auth.sign(ecdsa_key, b'challenge', 'ml-dsa-65')
    proof = uds_auth.sign(signer_key, b'challenge', 'ml-dsa-65')
    assert uds_auth.verify(signer_key.public_key(), proof, b'challenge', 'ml-dsa-65')
    assert not uds_auth.verify(signer_key.public_key(), proof, b'other', 'ml-dsa-65')
