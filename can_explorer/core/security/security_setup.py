"""The security setup a workspace carries: which key servers, PKCS#11 keys, trusted certificates and security add-ons
a project needs, without any secret, so a team shares one setup while each member keeps their own key store.

A workspace (.cxw) gets a `security` section from `describe`:

    {"key_servers": [{"name": "OEM", "url": "https://keys.example/api"}],
     "pkcs11": [{"name": "Card", "token": "Workshop card", "key": "tester"}],
     "trusted": [{"name": "Lab CA", "sha256": ["<certificate fingerprint>", …]}],
     "addons": [{"name": "acme", "version": "2.1"}]}

Only entries that are the same for every member are named: key servers (by URL), PKCS#11 keys (by token and key
label, never the module path, which differs between machines, nor the PIN), trusted certificate sets (by the SHA-256
fingerprints of their certificates) and add-ons (by name and version). Keys, tokens, PINs, certificates of users and
their private keys stay in each member's key store. `check` compares the section with the local store and add-ons
and lists what is missing or different; nothing is added or changed automatically (adding a key server means
signing in, which only its user can do).
"""

import hashlib
from typing import Any, Dict, List, Mapping, Sequence

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from can_explorer.core.security import keystore
from can_explorer.core.security.keystore import KeyStore


def _fingerprints(pem: str) -> List[str]:
    try:
        certificates = x509.load_pem_x509_certificates(pem.encode('ascii'))
    except ValueError:
        return []
    return sorted(
        hashlib.sha256(certificate.public_bytes(serialization.Encoding.DER)).hexdigest() for certificate in certificates
    )


def describe(store: KeyStore, addons: Sequence[Any] = ()) -> Dict[str, Any]:
    """The security section of a workspace: metadata of the shared entries and add-ons, never a secret."""
    setup: Dict[str, Any] = {
        'key_servers': [
            {'name': info.name, 'url': info.params.get('url', '')} for info in store.entries(keystore.KEY_SERVER)
        ],
        'pkcs11': [
            {'name': info.name, 'token': info.params.get('token', ''), 'key': info.params.get('key', '')}
            for info in store.entries(keystore.PKCS11)
        ],
        'trusted': [
            {'name': info.name, 'sha256': _fingerprints(info.params.get('certificate', ''))}
            for info in store.entries(keystore.TLS_CA)
        ],
        'addons': [
            {'name': str(addon.name), 'version': str(getattr(addon.addon, 'version', '') or '')} for addon in addons
        ],
    }
    return {key: value for key, value in setup.items() if value}


def check(setup: Mapping[str, Any], store: KeyStore, addons: Sequence[Any] = ()) -> List[str]:
    """What the local key store and add-ons lack, or have differently, compared with a workspace's security
    section. Entries are matched by name; an entry by another name with the same content counts too."""
    problems: List[str] = []
    servers = {info.name: info.params.get('url', '') for info in store.entries(keystore.KEY_SERVER)}
    for wanted in setup.get('key_servers', []):
        name, url = str(wanted.get('name', '')), str(wanted.get('url', ''))
        if servers.get(name) == url or url in servers.values():
            continue
        if name in servers:
            problems.append(f'Key server {name!r} points to {servers[name]}, the workspace to {url}')
        else:
            problems.append(f'Key server {name!r} ({url}) is not in your key store; add it and sign in')
    tokens = {
        info.name: (info.params.get('token', ''), info.params.get('key', '')) for info in store.entries(keystore.PKCS11)
    }
    for wanted in setup.get('pkcs11', []):
        name, token, key = str(wanted.get('name', '')), str(wanted.get('token', '')), str(wanted.get('key', ''))
        if tokens.get(name) == (token, key) or (token, key) in tokens.values():
            continue
        problems.append(f'PKCS#11 key {name!r} (token {token!r}, key {key!r}) is not in your key store')
    trusted = {info.name: _fingerprints(info.params.get('certificate', '')) for info in store.entries(keystore.TLS_CA)}
    for wanted in setup.get('trusted', []):
        name, fingerprints = str(wanted.get('name', '')), sorted(str(value) for value in wanted.get('sha256', []))
        if trusted.get(name) == fingerprints or fingerprints in trusted.values():
            continue
        if name in trusted:
            problems.append(f'Trusted certificates {name!r} differ from those of the workspace')
        else:
            problems.append(f'Trusted certificates {name!r} are not in your key store')
    loaded = {str(addon.name): str(getattr(addon.addon, 'version', '') or '') for addon in addons}
    for wanted in setup.get('addons', []):
        name, version = str(wanted.get('name', '')), str(wanted.get('version', ''))
        if name not in loaded:
            problems.append(f'Security add-on {name!r} {version} is not installed'.rstrip())
        elif version and loaded[name] != version:
            problems.append(
                f'Security add-on {name!r} is version {loaded[name]}, the workspace was made with {version}'
            )
    return problems
