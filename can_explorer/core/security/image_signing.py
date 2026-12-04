"""Signing and verifying flash images with keys the security manager holds: a key store certificate, a PKCS#11
token, a security profile or a key server (anything with `sign(data, scheme)`).

The image digest is SHA-256 over the segments in ascending address order, each as

    address (8 bytes, big endian) | length (8 bytes, big endian) | data

so the same memory contents give the same digest whatever file format (Intel HEX, S-record, binary) carried them.
The signature is made over these 32 digest bytes with one of SCHEMES (the signature scheme hashes them once more
with SHA-256, as it does any message): ECDSA P-256/SHA-256 (DER), Ed25519, RSA-PSS/SHA-256, and where the
installed `cryptography` provides it the post-quantum ML-DSA-44/65/87 (FIPS 204, pure, empty context) as extra
choices, never the default.

The container — where an ECU expects the signature (a trailer in the image, a routine's option record, a
manufacturer's signature block) — is manufacturer specific. Built in: a detached signature file (JSON, below) and the
raw signature bytes, which a flash sequence's `signature` step sends with a configurable service
(core/diagnostics/flashing.py). Other containers come from security add-ons.

    {"format": "canexplorer-image-signature", "version": 1, "scheme": "ecdsa-sha256", "digest": "<hex>",
     "signature": "<base64>", "certificate": "<PEM or empty>", "signer": "<description>"}
"""

import base64
import datetime
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization

from can_explorer.core.diagnostics import uds_auth
from can_explorer.core.security import audit

FORMAT = 'canexplorer-image-signature'
VERSION = 1
SCHEMES = ('ecdsa-sha256', 'ed25519', 'rsa-pss-sha256') + uds_auth.ML_DSA_SCHEMES  # ML-DSA where available
SUFFIX = '.sig.json'


class ImageSigningError(Exception):
    pass


def image_digest(image) -> bytes:
    """SHA-256 over the segments (address | length | data) in ascending address order."""
    digest = hashlib.sha256()
    for segment in sorted(image.segments, key=lambda s: s.address):
        data = bytes(segment.data)
        digest.update(segment.address.to_bytes(8, 'big') + len(data).to_bytes(8, 'big') + data)
    return digest.digest()


@dataclass
class ImageSignature:
    scheme: str
    digest: bytes
    signature: bytes
    certificate: Optional[x509.Certificate] = None
    signer: str = ''

    def to_json(self) -> str:
        return json.dumps(
            {
                'format': FORMAT,
                'version': VERSION,
                'scheme': self.scheme,
                'digest': self.digest.hex(),
                'signature': base64.b64encode(self.signature).decode('ascii'),
                'certificate': self.certificate.public_bytes(serialization.Encoding.PEM).decode('ascii')
                if self.certificate is not None
                else '',
                'signer': self.signer,
            },
            indent=2,
        )

    def save(self, path: str | Path) -> Path:
        path = Path(path)
        path.write_text(self.to_json() + '\n', encoding='utf-8')
        return path

    @classmethod
    def from_json(cls, text: str) -> 'ImageSignature':
        try:
            document = json.loads(text)
            if document.get('format') != FORMAT:
                raise ImageSigningError('Not a CANExplorer image signature')
            if document.get('version') != VERSION:
                raise ImageSigningError(f'Image signature version {document.get("version")} is not supported')
            certificate = (
                x509.load_pem_x509_certificate(document['certificate'].encode('ascii'))
                if document.get('certificate')
                else None
            )
            return cls(
                str(document['scheme']),
                bytes.fromhex(document['digest']),
                base64.b64decode(document['signature'], validate=True),
                certificate,
                str(document.get('signer', '')),
            )
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise ImageSigningError(f'The image signature is damaged: {e}') from e

    @classmethod
    def load(cls, path: str | Path) -> 'ImageSignature':
        try:
            return cls.from_json(Path(path).read_text(encoding='utf-8'))
        except OSError as e:
            raise ImageSigningError(f'Cannot read {path}: {e}') from e

    def metadata(self) -> dict:
        """What may be shown (no key material exists here: a signature and a public certificate)."""
        certificate = self.certificate
        return {
            'scheme': self.scheme,
            'digest': self.digest.hex(),
            'signer': self.signer,
            'certificate_subject': certificate.subject.rfc4514_string() if certificate is not None else '',
        }


Signer = Callable[[bytes, str], bytes]


def _check_scheme(scheme: str) -> None:
    if scheme not in SCHEMES:
        raise ImageSigningError(f'Unknown signature scheme {scheme!r}; one of {", ".join(SCHEMES)}')


def sign_image(
    image, signer: Signer, scheme: str, certificate: Optional[x509.Certificate] = None, description: str = ''
) -> ImageSignature:
    """Sign an image's digest with `signer(data, scheme)` (a private key's, a token's or a key server's)."""
    _check_scheme(scheme)
    digest = image_digest(image)
    signature = bytes(signer(digest, scheme))
    audit.record('image signed', signer=description, scheme=scheme, digest=digest.hex())
    return ImageSignature(scheme, digest, signature, certificate, description)


def signer_from(store, source: str) -> Tuple[Signer, Optional[x509.Certificate], str]:
    """(sign, certificate, description) of a key source: a TLS client certificate entry of the key store (unlocked),
    or 'profile:<name>' — a security profile with `sign` (a PKCS#11 token, a key server, an add-on)."""
    from can_explorer.core.diagnostics import uds_auth

    try:
        certificate, key = uds_auth.credentials(store, source)
    except uds_auth.UdsAuthenticationError as e:
        raise ImageSigningError(str(e)) from e
    if callable(key):
        return lambda data, scheme: bytes(key(data, scheme)), certificate, source
    return lambda data, scheme: uds_auth.sign(key, data, scheme), certificate, source


@dataclass
class Verification:
    ok: bool
    reason: str = ''
    subject: str = ''
    details: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {'ok': self.ok, 'reason': self.reason, 'subject': self.subject}


def _public_keys(trusted: Sequence[Any]) -> List[Tuple[Any, Optional[x509.Certificate]]]:
    keys = []
    for item in trusted:
        if isinstance(item, x509.Certificate):
            keys.append((item.public_key(), item))
        else:
            keys.append((item, None))
    return keys


def verify_image(
    image, signature: ImageSignature, trusted: Sequence[Any] = (), now: Optional[datetime.datetime] = None
) -> Verification:
    """Whether `signature` signs this image. `trusted`: certificates or public keys. With a certificate in the
    signature, it must be one of the trusted certificates or issued directly by one (and valid now); without, the
    signature must verify with one of the trusted keys. Without anything trusted, the embedded certificate's key is
    used and the result says it was not checked against a trusted one."""
    from can_explorer.core.diagnostics import uds_auth

    _check_scheme(signature.scheme)
    digest = image_digest(image)
    if digest != signature.digest:
        return Verification(False, 'The image differs from the one signed (digest mismatch)')
    now = now or datetime.datetime.now(datetime.timezone.utc)
    candidates: List[Any] = []
    note = ''
    certificate = signature.certificate
    trusted_keys = _public_keys(trusted)
    if certificate is not None:
        if not certificate.not_valid_before_utc <= now <= certificate.not_valid_after_utc:
            return Verification(False, 'The signing certificate is not valid now', certificate.subject.rfc4514_string())
        if trusted_keys and not _trusted_certificate(certificate, trusted_keys):
            return Verification(False, 'The signing certificate is not trusted', certificate.subject.rfc4514_string())
        if not trusted_keys:
            note = 'the certificate was not checked against trusted certificates'
        candidates = [certificate.public_key()]
    else:
        if not trusted_keys:
            return Verification(False, 'Nothing to verify with: the signature has no certificate and none is trusted')
        candidates = [key for key, _certificate in trusted_keys]
    subject = certificate.subject.rfc4514_string() if certificate is not None else ''
    for key in candidates:
        try:
            if uds_auth.verify(key, signature.signature, digest, signature.scheme):
                return Verification(True, note, subject)
        except uds_auth.UdsAuthenticationError:
            continue
    return Verification(False, 'The signature does not verify', subject)


def _trusted_certificate(certificate: x509.Certificate, trusted_keys) -> bool:
    for _key, trusted in trusted_keys:
        if trusted is not None and trusted == certificate:
            return True
        if trusted is not None:
            try:
                certificate.verify_directly_issued_by(trusted)
                return True
            except (ValueError, TypeError, InvalidSignature):
                continue
    return False


def trusted_from(store, source: str) -> List[Any]:
    """Trusted certificates from a key store entry (trusted certificates or a client certificate) or a PEM file."""
    from can_explorer.core.security import keystore

    if not source:
        return []
    info = store.entries_by_name().get(source) if store is not None else None
    if info is not None:
        if info.purpose not in (keystore.TLS_CA, keystore.TLS_CLIENT):
            raise ImageSigningError(f'The Security Manager entry {source!r} holds no certificate')
        return list(x509.load_pem_x509_certificates(info.params['certificate'].encode('ascii')))
    path = Path(source)
    if not path.is_file():
        raise ImageSigningError(f'No certificate entry or file named {source!r}')
    data = path.read_bytes()
    try:
        if b'BEGIN CERTIFICATE' in data:
            return list(x509.load_pem_x509_certificates(data))
        if b'BEGIN PUBLIC KEY' in data:
            return [serialization.load_pem_public_key(data)]
        return [x509.load_der_x509_certificate(data)]
    except ValueError as e:
        raise ImageSigningError(f'Cannot read {path.name}: {e}') from e
