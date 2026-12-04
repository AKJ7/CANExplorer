"""Security add-ons: the API version check, discovery as an installed distribution, provenance and signatures,
installing their capabilities, and the conformance kit on the reference add-on (examples/security-addon-template)."""

import base64
import hashlib
import importlib.metadata
import shutil
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from can_explorer.core.diagnostics import oem_tokens
from can_explorer.core.security import freshness, security_addon, security_policy, security_profiles
from can_explorer.core.security.keystore import KeyStore
from can_explorer.testing.security_addon import check_addon

TEMPLATE = Path(__file__).parents[4] / 'examples' / 'security-addon-template'
PACKAGE = 'example_security_addon'


def _hash(data: bytes) -> str:
    return 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()


def install_distribution(site: Path, signer_key=None, signer='Example Automotive') -> Path:
    """The reference add-on as pip leaves an installed wheel: the package, and a .dist-info with METADATA, the entry
    point, INSTALLER and RECORD (path, hash, size) — and RECORD.jws when signed."""
    package = site / PACKAGE
    shutil.copytree(TEMPLATE / 'src' / PACKAGE, package, ignore=shutil.ignore_patterns('__pycache__'))
    info = site / 'example_security_addon-1.0.0.dist-info'
    info.mkdir()
    (info / 'METADATA').write_text('Metadata-Version: 2.1\nName: example-security-addon\nVersion: 1.0.0\n')
    (info / 'entry_points.txt').write_text(f'[can_explorer.security_addons]\nexample = {PACKAGE}:create_addon\n')
    (info / 'INSTALLER').write_text('uv\n')
    rows = []
    for path in sorted(package.rglob('*')):
        if path.is_file():
            data = path.read_bytes()
            rows.append(f'{path.relative_to(site).as_posix()},{_hash(data)},{len(data)}')
    rows += [f'{info.name}/{name},,' for name in ('METADATA', 'entry_points.txt', 'INSTALLER', 'RECORD')]
    record = '\n'.join(rows) + '\n'
    (info / 'RECORD').write_text(record)
    if signer_key is not None:
        (info / security_addon.SIGNATURE_FILE).write_text(security_addon.sign_manifest(signer_key, record, signer))
    return package


@pytest.fixture
def site(tmp_path, monkeypatch):
    site = tmp_path / 'site-packages'
    site.mkdir()
    monkeypatch.syspath_prepend(str(site))
    yield site
    sys.modules.pop(PACKAGE, None)
    importlib.invalidate_caches()


def _entry_points():
    return list(importlib.metadata.entry_points(group=security_addon.ENTRY_POINT_GROUP))


def _pem(key) -> str:
    return (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )


def test_the_reference_add_on_passes_the_conformance_kit():
    """Part of the phase gate: the reference add-on passes the kit in our CI, with every capability checked."""
    sys.path.insert(0, str(TEMPLATE / 'src'))
    try:
        from example_security_addon import create_addon

        report = check_addon(create_addon())
    finally:
        sys.path.remove(str(TEMPLATE / 'src'))
        sys.modules.pop(PACKAGE, None)
    assert report.ok, report.text()
    assert not [check for check in report.checks if check.outcome == 'skipped'], report.text()


def test_installed_add_on_with_provenance_and_capabilities(site):
    """Part of the phase gate: an installed add-on is found, with all its capabilities installed."""
    install_distribution(site)
    loaded, refused = security_addon.load_addons(_entry_points(), signers={})
    assert refused == []
    [item] = loaded
    shown = item.as_dict()
    assert shown['name'] == 'Example add-on' and shown['vendor'] == 'Example Automotive'
    assert (shown['distribution'], shown['distribution_version'], shown['installer']) == (
        'example-security-addon',
        '1.0.0',
        'uv',
    )
    assert shown['signature'] == 'unsigned' and shown['api_version'] == '1.0'
    profiles, providers, registry = (
        security_profiles.ProfileRegistry(),
        oem_tokens.ProviderRegistry(),
        freshness.FreshnessRegistry(),
    )
    security_addon.install(loaded, profiles, providers, registry)
    [profile] = profiles.profiles
    assert profile.source == 'add-on example-security-addon'
    assert set(security_profiles.capabilities(profile.profile)) == set(security_profiles.CAPABILITIES) - {'freshness'}
    assert providers.get('Example add-on').oem == 'Example'
    assert 'example-counter' in registry.names() and registry.create('example-counter') is not None
    assert security_policy.allowed('flash', registry=profiles) == (True, '')  # Its roles() grant its actions


def test_signatures(site):
    signer = ed25519.Ed25519PrivateKey.generate()
    package = install_distribution(site, signer)
    trusted = {'Example Automotive': _pem(signer)}
    [item], _ = security_addon.load_addons(_entry_points(), signers=trusted, require_signature=True)
    assert (item.origin.signature, item.origin.signature_detail) == ('signed', 'Example Automotive')
    other = {'Someone': _pem(ec.generate_private_key(ec.SECP256R1()))}
    loaded, [refused] = security_addon.load_addons(_entry_points(), signers=other, require_signature=True)
    assert loaded == [] and refused.reason.startswith('not loaded: signature untrusted')
    # A file changed after installation breaks it
    (package / '__init__.py').write_text((package / '__init__.py').read_text() + '\n# changed\n')
    loaded, [refused] = security_addon.load_addons(_entry_points(), signers=trusted, require_signature=True)
    assert 'invalid' in refused.reason and '__init__.py was changed' in refused.reason
    # Not required: loaded, the state shown
    [item], _ = security_addon.load_addons(_entry_points(), signers=trusted)
    assert item.origin.signature == 'invalid'


def test_unsigned_refused_when_signatures_are_required(site):
    install_distribution(site)
    loaded, [refused] = security_addon.load_addons(_entry_points(), signers={}, require_signature=True)
    assert loaded == [] and refused.reason == 'not loaded: signature unsigned'


def test_api_versions_and_broken_add_ons():
    class Addon:
        name, vendor, version, api_version = 'A', 'V', '1', '1.3'

    assert security_addon.compatibility(Addon()) == ''  # A newer minor version: missing methods are not offered
    newer = Addon()
    newer.api_version = '2.0'
    assert security_addon.compatibility(newer) == 'A needs add-on API 2.0; this CANExplorer supports 1.0'
    nameless = Addon()
    nameless.vendor = ''
    assert security_addon.compatibility(nameless) == 'The add-on has no vendor'

    class EntryPoint:
        def __init__(self, name, target):
            self.name, self.target, self.dist = name, target, None

        def load(self):
            if isinstance(self.target, Exception):
                raise self.target
            return self.target

    loaded, refused = security_addon.load_addons(
        [EntryPoint('ok', Addon), EntryPoint('new', lambda: newer), EntryPoint('broken', ImportError('no module'))]
    )
    assert [item.name for item in loaded] == ['A']  # A class is instantiated
    assert [(item.entry_point, item.reason) for item in refused] == [
        ('new', 'A needs add-on API 2.0; this CANExplorer supports 1.0'),
        ('broken', 'failed to load: no module'),
    ]


def test_the_kit_finds_broken_contracts():
    class Bad:
        name, vendor, version, api_version = 'Bad', 'V', '1', '1.0'
        key = bytes(range(16))

        def __repr__(self):
            return f'Bad({self.key.hex()})'  # Leaks its key

        def secoc_key(self, pdu, data_id):
            if pdu != 'Status':
                raise KeyError(pdu)  # Should answer None
            return self.key, 'cmac-aes'

        def secoc_authenticator(self, pdu, data_id, data):
            return bytes(16) if pdu == 'Status' else None  # Not the MAC of its key

        def freshness_managers(self):
            from can_explorer.core.security.secoc_check import CounterFreshness

            class Stuck(CounterFreshness):
                def next_value(self, config):
                    return 5

            return {'stuck': Stuck}

    report = check_addon(Bad(), secoc_pdu='Status')
    failed = {check.name for check in report.failed}
    assert failed == {
        'unknown SecOC PDU answers None',
        'SecOC key and authenticator agree',
        'freshness manager stuck',
        'no secret in metadata',
    }, report.text()
    assert not report.ok and 'FAILED' in report.text()

    class Slow:
        name, vendor, version, api_version = 'Slow', 'V', '1', '1.0'

        def compute_key(self, level, seed):
            import time

            time.sleep(1)
            return seed

    [check] = [c for c in check_addon(Slow(), timeout=0.2).checks if c.name == 'seed/key answers']
    assert check.outcome == 'failed' and 'longer than 0.2 s' in check.detail


def test_trusted_signers_in_the_key_store(tmp_path):
    store = KeyStore(tmp_path / 'keys.json', scrypt_cost=16)
    store.create('pw')
    key = ed25519.Ed25519PrivateKey.generate()
    store.add_addon_signer('Example Automotive', _pem(key).encode())
    store.lock()
    assert security_addon.trusted_signers(store) == {'Example Automotive': _pem(key)}  # Readable while locked
    store.unlock('pw')
    from can_explorer.core.security.keystore import KeyStoreError

    with pytest.raises(KeyStoreError, match='Ed25519 or ECDSA P-256'):
        store.add_addon_signer('P-384', _pem(ec.generate_private_key(ec.SECP384R1())).encode())
    with pytest.raises(KeyStoreError, match='Cannot read the signer key'):
        store.add_addon_signer('Broken', b'-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----\n')
