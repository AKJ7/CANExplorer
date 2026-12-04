"""The security setup a workspace carries: names and fingerprints only, checked against the local key store."""

import datetime
import json
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from can_explorer.core.security import security_setup
from can_explorer.core.security.keystore import KeyStore


def certificate_pem(name):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)


def addon(name, version):
    return SimpleNamespace(name=name, addon=SimpleNamespace(version=version))


def make_store(path):
    store = KeyStore(path, scrypt_cost=16)
    store.create('pw')
    return store


LAB_CA = certificate_pem('Lab CA')


@pytest.fixture
def team_store(tmp_path):
    store = make_store(tmp_path / 'team.json')
    store.add_tls_ca('Lab CA', LAB_CA)
    store.add_key_server('OEM', 'https://keys.example/api', 'secret-token', trusted='Lab CA')
    store.add_pkcs11_key('Card', '/usr/lib/vendor-pkcs11.so', 'Workshop card', 'tester', '1234')
    store.add_secoc_key('Powertrain', bytes(16))  # Personal: not part of the setup
    return store


def test_the_setup_names_shared_entries_without_secrets(team_store):
    setup = security_setup.describe(team_store, [addon('acme', '2.1')])
    assert setup['key_servers'] == [{'name': 'OEM', 'url': 'https://keys.example/api'}]
    assert setup['pkcs11'] == [{'name': 'Card', 'token': 'Workshop card', 'key': 'tester'}]
    assert setup['addons'] == [{'name': 'acme', 'version': '2.1'}]
    assert len(setup['trusted'][0]['sha256'][0]) == 64
    text = json.dumps(setup)
    assert 'secret-token' not in text and '1234' not in text and 'vendor-pkcs11' not in text
    assert 'Powertrain' not in text and 'BEGIN CERTIFICATE' not in text
    assert security_setup.describe(make_store(team_store.path.parent / 'empty.json')) == {}


def test_check_lists_what_a_member_lacks(team_store, tmp_path):
    setup = security_setup.describe(team_store, [addon('acme', '2.1')])
    member = make_store(tmp_path / 'member.json')
    assert security_setup.check(setup, member) == [
        "Key server 'OEM' (https://keys.example/api) is not in your key store; add it and sign in",
        "PKCS#11 key 'Card' (token 'Workshop card', key 'tester') is not in your key store",
        "Trusted certificates 'Lab CA' are not in your key store",
        "Security add-on 'acme' 2.1 is not installed",
    ]
    # Same content under other names counts; a different URL, certificate or add-on version does not
    member.add_tls_ca('Our lab', LAB_CA)
    member.add_key_server('OEM', 'https://other.example/api', 'token')
    member.add_pkcs11_key('My card', '/opt/vendor/pkcs11.dll', 'Workshop card', 'tester')
    assert security_setup.check(setup, member, [addon('acme', '2.0')]) == [
        "Key server 'OEM' points to https://other.example/api, the workspace to https://keys.example/api",
        "Security add-on 'acme' is version 2.0, the workspace was made with 2.1",
    ]
    member.add_tls_ca('Lab CA', certificate_pem('Another CA'))
    other_setup = {'trusted': setup['trusted'] + [{'name': 'Lab CA', 'sha256': ['00' * 32]}]}
    assert security_setup.check(other_setup, member) == [
        "Trusted certificates 'Lab CA' differ from those of the workspace"
    ]
    assert security_setup.check(setup, team_store, [addon('acme', '2.1')]) == []
