"""Provenance of installed packages, shared by security add-ons (core/security/security_addon.py) and plugins
(core/app/plugins.py): where a package came from (`PackageOrigin`), whether it is signed by a trusted signer, and
the 'MAJOR.MINOR' API version rule.

A signature is `RECORD.jws` in the distribution's .dist-info (the file name the wheel format sets aside for RECORD
signatures): a JWS (ES256 or EdDSA, see core/security/offline_tickets.py) over the SHA-256 of the distribution's
manifest — its RECORD lines without the .dist-info files, sorted. When loading, each file the manifest lists is
hashed again, so a changed file breaks the signature too. Trusted signers are key store entries (purpose
`addon-signer`, shown as "package signer"). This is about provenance — who built the package — not a sandbox.
"""

import base64
import csv
import hashlib
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Tuple

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

SIGNATURE_FILE = 'RECORD.jws'


class PackageError(Exception):
    pass


def parse_version(text: str) -> Tuple[int, int]:
    try:
        major, _, minor = str(text).strip().partition('.')
        return int(major), int(minor or 0)
    except ValueError:
        raise PackageError(f'API version {text!r} is not MAJOR.MINOR') from None


def api_problem(name: str, declared: str, supported: str, what: str) -> str:
    """'' when an API version `declared` by a package can be loaded by one supporting `supported`, else why not:
    a newer major version is refused; a newer minor version of the same major loads (see minor_note)."""
    try:
        wanted = parse_version(declared)
    except PackageError as e:
        return str(e)
    if wanted[0] > parse_version(supported)[0]:
        return f'{name} needs {what} API {declared}; this CANExplorer supports {supported}'
    if wanted[0] < 1:
        return f'{name} declares API {declared}; the first version is 1.0'
    return ''


def minor_note(declared: str, supported: str) -> str:
    """A note when the package was built for a newer minor version than this CANExplorer (it still loads)."""
    try:
        wanted, ours = parse_version(declared), parse_version(supported)
    except PackageError:
        return ''
    if wanted[0] == ours[0] and wanted[1] > ours[1]:
        return f'built for API {declared}, this CANExplorer has {supported}: features it uses may be missing'
    return ''


# --- Signatures over a distribution ---


def manifest(record_text: str) -> bytes:
    """The signed manifest of a distribution: its RECORD lines (path, hash, size) without the .dist-info files,
    compiled files and files outside the package (scripts), sorted, one per line."""
    lines = []
    for row in csv.reader(io.StringIO(record_text)):
        if not row or not row[0]:
            continue
        path = row[0]
        top = path.split('/', 1)[0]
        if top.endswith('.dist-info') or path.endswith('.pyc') or path.startswith('..') or not row[1:2] or not row[1]:
            continue
        lines.append(f'{path},{row[1]}')
    return ('\n'.join(sorted(lines)) + '\n').encode('utf-8')


def sign_manifest(private_key, record_text: str, signer: str = '') -> str:
    """The content of RECORD.jws for a distribution with this RECORD (for authors: sign the wheel's RECORD
    and add RECORD.jws to its .dist-info)."""
    from can_explorer.core.security import offline_tickets

    claims = {'manifest_sha256': hashlib.sha256(manifest(record_text)).hexdigest(), 'signer': signer}
    return offline_tickets.issue(private_key, claims)


def load_signer_key(pem: bytes | str) -> str:
    """A trusted signer's public key (PEM) from a PEM public key or certificate; Ed25519 or ECDSA P-256."""
    data = pem.encode('ascii') if isinstance(pem, str) else bytes(pem)
    try:
        if b'BEGIN CERTIFICATE' in data:
            key = x509.load_pem_x509_certificate(data).public_key()
        else:
            key = serialization.load_pem_public_key(data)
    except ValueError as e:
        raise PackageError(f'Cannot read the signer key (PEM public key or certificate): {e}') from e
    if not isinstance(key, (ed25519.Ed25519PublicKey, ec.EllipticCurvePublicKey)) or (
        isinstance(key, ec.EllipticCurvePublicKey) and not isinstance(key.curve, ec.SECP256R1)
    ):
        raise PackageError('Package signers use Ed25519 or ECDSA P-256 keys')
    return key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


def _file_hash_ok(base: Path, path: str, expected: str) -> bool:
    algorithm, _, value = expected.partition('=')
    try:
        digest = hashlib.new(algorithm, (base / path).read_bytes()).digest()
    except (OSError, ValueError):
        return False
    return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii') == value


def check_signature(distribution, signers: Mapping[str, str]) -> Tuple[str, str]:
    """(state, detail): ('signed', signer name), ('unsigned', ''), ('invalid', why) or ('untrusted', why).
    `signers`: {name: PEM public key} of the trusted package signers."""
    from can_explorer.core.security import offline_tickets

    try:
        token = distribution.read_text(SIGNATURE_FILE)
        record = distribution.read_text('RECORD')
    except Exception:  # noqa: BLE001 - metadata that cannot be read counts as missing
        token, record = None, None
    if not token:
        return 'unsigned', ''
    if not record:
        return 'invalid', 'no RECORD to check the signature against'
    base = Path(str(distribution.locate_file('')))
    for row in csv.reader(io.StringIO(record)):
        if len(row) >= 2 and row[1] and not row[0].split('/', 1)[0].endswith('.dist-info'):
            if not row[0].endswith('.pyc') and not row[0].startswith('..') and not _file_hash_ok(base, row[0], row[1]):
                return 'invalid', f'{row[0]} was changed after installation'
    wanted = hashlib.sha256(manifest(record)).hexdigest()
    for name, pem in signers.items():
        try:
            _header, claims = offline_tickets.verify_token(
                token.strip(), serialization.load_pem_public_key(pem.encode())
            )
        except offline_tickets.TicketError:
            continue
        if claims.get('manifest_sha256') == wanted:
            return 'signed', name
        return 'invalid', f'signed by {name}, but for other files'
    return 'untrusted', 'signed by a key that is not a trusted package signer'


# --- Origin ---


@dataclass
class PackageOrigin:
    distribution: str = ''
    version: str = ''
    installer: str = ''
    signature: str = 'not checked'  # 'signed', 'unsigned', 'invalid', 'untrusted' or 'not checked'
    signature_detail: str = ''


def origin_of(entry_point, signers: Optional[Mapping[str, str]]) -> PackageOrigin:
    distribution = getattr(entry_point, 'dist', None)
    if distribution is None:
        return PackageOrigin()
    try:
        installer = (distribution.read_text('INSTALLER') or '').strip()
    except Exception:  # noqa: BLE001
        installer = ''
    origin = PackageOrigin(str(distribution.metadata['Name'] or ''), str(distribution.version or ''), installer)
    if signers is not None:
        origin.signature, origin.signature_detail = check_signature(distribution, signers)
    return origin
