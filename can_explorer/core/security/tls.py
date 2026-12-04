"""TLS contexts for DoIP (ISO 13400-2:2019) from the key store: trusted certificates and client certificates.

- **Verifying the entity.** With trusted certificates (a `tls-ca` entry) the entity's certificate chain is verified
  against them, and the address connected to (host name or IP address) must be named by the certificate's subject
  alternative names. Test benches whose entity certificates do not name their address opt out with
  `check_hostname=False`, which is recorded in the audit log and shown as a warning. Without trusted certificates
  the entity is not verified (encryption only), as before.
- **Mutual TLS.** A `tls-client` entry presents a client certificate. Python's `ssl` loads a private key only from a
  file, so it is written to a temporary file readable by the owner only and deleted as soon as it is loaded.
- **Client key on a PKCS#11 token.** Python's `ssl` cannot hand a key operation to a token itself. With OpenSSL 3
  and the pkcs11-provider (github.com/latchset/pkcs11-provider) loaded through the OpenSSL configuration, OpenSSL
  decodes a "PKCS#11 PROVIDER URI" PEM file (DER SEQUENCE { VisibleString "PKCS#11 Provider URI v1.0", UTF8String
  uri }, the format of the provider's tools/uri2pem.py) into a key that stays on the token; that is what `pkcs11`
  does. Without the provider (e.g. the Python builds bundled with CANExplorer, whose OpenSSL is not configured
  for it) loading fails with an explanation; the key never leaves the token either way.
- **Simulated entity.** `simulated_entity_tls` issues a throwaway CA and an entity certificate for the simulator's
  address, so the DoIP tool's simulated entity can be reached over TLS with verification and host-name checks.
- **Key log.** `keylog` (by default the file named by the `SSLKEYLOGFILE` environment variable, as in browsers)
  receives the session secrets in the NSS key log format, so a capture of the session can be decrypted, e.g. in
  Wireshark. The file lets anyone holding it read the sessions.
"""

import base64
import os
import ssl
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from can_explorer.core.security import audit, keystore
from can_explorer.core.security.keystore import KeyStore, KeyStoreError


def client_context(
    store: Optional[KeyStore] = None,
    trusted: str = '',
    client: str = '',
    check_hostname: bool = True,
    keylog: Optional[str | Path] = None,
    minimum_version: ssl.TLSVersion = ssl.TLSVersion.TLSv1_2,
    trusted_pem: bytes = b'',
    pkcs11: str = '',
    pkcs11_library: Optional[Callable[[str], Any]] = None,
) -> ssl.SSLContext:
    """A client SSLContext. `trusted` and `client` name key store entries ('' for none), `trusted_pem` adds trusted
    certificates directly (e.g. the simulated entity's CA); `pkcs11` names a PKCS#11 key entry to present instead of
    a `tls-client` entry. `check_hostname` applies whenever the entity is verified; `keylog` '' for none."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = minimum_version
    if trusted or trusted_pem:
        info = None
        if trusted:
            info = _entry(store, trusted, keystore.TLS_CA)
            context.load_verify_locations(cadata=info.params['certificate'])
        if trusted_pem:
            context.load_verify_locations(cadata=trusted_pem.decode('ascii'))
        context.verify_mode = ssl.CERT_REQUIRED
        context.check_hostname = check_hostname
        if not check_hostname:
            audit.record('tls host name not checked', trusted=trusted or 'built-in')
        if info is not None:
            _load_revocation_lists(context, store, info)
    else:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    if client and pkcs11:
        raise KeyStoreError('Choose either a client certificate or a PKCS#11 key, not both')
    if client:
        info = _entry(store, client, keystore.TLS_CLIENT)
        if store is None or not store.unlocked:
            raise KeyStoreError('The key store is locked; unlock it to use the client certificate')
        private_key = store.secrets(client)['private_key']
        audit.record('tls client certificate used', entry=client)
        _load_client_certificate(context, info.params['certificate'].encode('ascii'), private_key)
    if pkcs11:
        _load_pkcs11_client(context, store, pkcs11, pkcs11_library)
    if keylog is None:
        keylog = os.environ.get('SSLKEYLOGFILE', '')
    if keylog:
        context.keylog_filename = str(keylog)
    return context


PKCS11_URI_PEM_LABEL = 'PKCS#11 PROVIDER URI'
_PKCS11_URI_DESCRIPTION = b'PKCS#11 Provider URI v1.0'


def pkcs11_uri(token: str, key: str, pin: str = '') -> str:
    """The RFC 7512 URI of the private key labelled `key` on the token labelled `token` (with the PIN as
    `pin-value`, §2.4, when given)."""

    def quote(text: str) -> str:
        return urllib.parse.quote(text, safe='')

    uri = f'pkcs11:token={quote(token)};object={quote(key)};type=private'
    return uri + (f'?pin-value={quote(pin)}' if pin else '')


def pkcs11_key_pem(uri: str) -> bytes:
    """The "PKCS#11 PROVIDER URI" PEM file that makes OpenSSL with the pkcs11-provider use the key `uri` names."""
    if not uri.startswith('pkcs11:') or 'type=private' not in uri or not ('object=' in uri or 'id=' in uri):
        raise KeyStoreError('A PKCS#11 key URI starts with pkcs11:, names the object and has type=private')
    der = _der(0x30, _der(0x1A, _PKCS11_URI_DESCRIPTION) + _der(0x0C, uri.encode('utf-8')))
    body = base64.encodebytes(der).replace(b'\n', b'')
    lines = b'\n'.join(body[i : i + 64] for i in range(0, len(body), 64))
    label = PKCS11_URI_PEM_LABEL.encode('ascii')
    return b'-----BEGIN ' + label + b'-----\n' + lines + b'\n-----END ' + label + b'-----\n'


def _der(tag: int, content: bytes) -> bytes:
    length = len(content)
    if length < 0x80:
        return bytes([tag, length]) + content
    encoded = length.to_bytes((length.bit_length() + 7) // 8, 'big')
    return bytes([tag, 0x80 | len(encoded)]) + encoded + content


def _load_pkcs11_client(
    context: ssl.SSLContext, store: Optional[KeyStore], name: str, library: Optional[Callable[[str], Any]]
) -> None:
    from can_explorer.core.security.pkcs11 import Pkcs11Profile
    from can_explorer.core.security.security_profiles import SecurityProfileError

    info = _entry(store, name, keystore.PKCS11)
    if store is None or not store.unlocked:
        raise KeyStoreError('The key store is locked; unlock it to use the PKCS#11 key')
    pin = store.secrets(name).get('pin', b'').decode('utf-8')
    params = info.params
    try:
        certificate = Pkcs11Profile(name, params['module'], params['token'], params['key'], pin, library).certificate()
    except SecurityProfileError as e:
        raise KeyStoreError(str(e)) from e
    if certificate is None:
        raise KeyStoreError(f'The token holds no certificate labelled {params["key"]!r} for the TLS client key')
    audit.record('tls client key on a pkcs11 token used', entry=name, token=params['token'])
    key_pem = pkcs11_key_pem(pkcs11_uri(params['token'], params['key'], pin))  # Holds the PIN: a private file
    with tempfile.TemporaryDirectory(prefix='canexplorer-tls-') as directory:
        certificate_file = Path(directory) / 'certificate.pem'
        key_file = Path(directory) / 'key.pem'
        certificate_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        descriptor = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'wb') as file:
            file.write(key_pem)
        try:
            context.load_cert_chain(certificate_file, key_file)
        except ssl.SSLError as e:
            raise KeyStoreError(
                f"This Python's OpenSSL ({ssl.OPENSSL_VERSION}) cannot use a key on a PKCS#11 token: it needs "
                'OpenSSL 3 with the pkcs11-provider loaded in its configuration (OPENSSL_CONF), pointing at the '
                f'same PKCS#11 module ({e.reason or e})'
            ) from e


@dataclass(frozen=True)
class SimulatedEntityTls:
    """The TLS setup of a simulated DoIP entity: its server context and the throwaway CA a client trusts."""

    server: ssl.SSLContext
    ca_pem: bytes


def simulated_entity_tls(
    addresses: Sequence[str] = ('127.0.0.1', 'localhost'), client_ca_pem: bytes = b''
) -> SimulatedEntityTls:
    """A fresh CA and an entity certificate naming `addresses`, as a server context. With `client_ca_pem` the entity
    asks for a client certificate and verifies it against those certificates (a client's own certificate counts as
    trusted directly, so a tester certificate from any CA can be tried against the simulator)."""
    from cryptography.hazmat.primitives.asymmetric import ec

    from can_explorer.core.security import test_pki

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = test_pki.issue(test_pki._name('Simulated DoIP CA', 'CANExplorer'), ca_key, None, ca_key, 1, ca=True)
    entity_key = ec.generate_private_key(ec.SECP256R1())
    entity = test_pki.issue(
        test_pki._name('Simulated DoIP entity', 'CANExplorer'),
        entity_key,
        ca,
        ca_key,
        1,
        usages=[x509.oid.ExtendedKeyUsageOID.SERVER_AUTH],
        addresses=addresses,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    key_pem = entity_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    _load_client_certificate(context, entity.public_bytes(serialization.Encoding.PEM), key_pem)
    if client_ca_pem:
        context.load_verify_locations(cadata=client_ca_pem.decode('ascii'))
        context.verify_mode = ssl.CERT_REQUIRED
        if hasattr(ssl, 'VERIFY_X509_PARTIAL_CHAIN'):  # Python 3.10+: a trusted leaf certificate suffices
            context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return SimulatedEntityTls(context, ca.public_bytes(serialization.Encoding.PEM))


def _load_revocation_lists(context: ssl.SSLContext, store: KeyStore, trusted: keystore.KeyInfo) -> None:
    """Check the entity's certificate against the store's revocation lists of the trusted issuers. OpenSSL then
    needs a list for the issuer of the entity's certificate, so this applies only when there is one."""
    issuers = {
        certificate.subject for certificate in x509.load_pem_x509_certificates(trusted.params['certificate'].encode())
    }
    crls = [crl for crl in store.revocation_lists() if crl.issuer in issuers]
    if not crls:
        return
    pem = b''.join(crl.public_bytes(serialization.Encoding.PEM) for crl in crls)
    with tempfile.TemporaryDirectory(prefix='canexplorer-crl-') as directory:
        path = Path(directory) / 'crls.pem'
        path.write_bytes(pem)  # Revocation lists are public
        context.load_verify_locations(cafile=str(path))
    context.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF
    audit.record('tls revocation lists used', issuers=[crl.issuer.rfc4514_string() for crl in crls])


def _entry(store: Optional[KeyStore], name: str, purpose: str) -> keystore.KeyInfo:
    if store is None:
        raise KeyStoreError('No key store')
    info = store.entries_by_name().get(name)
    if info is None:
        raise KeyStoreError(f'No key store entry named {name!r}')
    if info.purpose != purpose:
        raise KeyStoreError(f'The key store entry {name!r} is a {info.purpose}, not a {purpose}')
    return info


def _load_client_certificate(context: ssl.SSLContext, certificate: bytes, private_key: bytes) -> None:
    """Loads a certificate and its private key (also for the simulated entity's server context)."""
    with tempfile.TemporaryDirectory(prefix='canexplorer-tls-') as directory:
        certificate_file = Path(directory) / 'certificate.pem'
        key_file = Path(directory) / 'key.pem'
        certificate_file.write_bytes(certificate)
        descriptor = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'wb') as file:
            file.write(private_key)
        try:
            context.load_cert_chain(certificate_file, key_file)
        except ssl.SSLError as e:
            raise KeyStoreError(f'Cannot use the client certificate: {e}') from e
