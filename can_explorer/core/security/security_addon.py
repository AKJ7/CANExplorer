"""Security add-ons: one installable package carrying everything manufacturer specific — SecOC keys, authenticators
and freshness managers, seed/key, UDS Authentication certificates and proofs, session keys, OEM portal tokens and
gateway unlocks, roles for the action policy, image signature containers and SHE key provisioning — built against a
versioned API and checked by the conformance kit (can_explorer.testing.security_addon).

An add-on is an object registered by a package in the entry point group `can_explorer.security_addons` (the object,
or a factory returning it). It has `name`, `vendor`, `version` and `api_version` ('MAJOR.MINOR'), and any of the
methods of `SecurityAddon` below; a method it lacks is simply not offered, one answering None has no answer for that
request. Add-ons with a newer major API version than API_VERSION are refused with the reason.

Threading: methods may block on I/O (a server, a token): CANExplorer calls the profile capabilities from the key
server pool, never per frame — except `secoc_authenticator` and the freshness managers, which run for every secured
frame and must not wait for the network (fetch ahead, keep in memory). Secrets: never return them in `name`,
`description`, `repr`, metadata or exceptions; CANExplorer keeps what it receives in memory only.

The older plug-in groups `can_explorer.security_profiles` and `can_explorer.oem_token_providers` keep working; an
add-on simply covers both.

Provenance (`AddonOrigin`): the distribution, its version and the installer that put it there. Optionally a
signature: the package ships `RECORD.jws` in its .dist-info (the file name the wheel format sets aside for RECORD
signatures), a JWS (ES256 or EdDSA, see core/security/offline_tickets.py) over the SHA-256 of the distribution's
manifest — its RECORD lines without the .dist-info files, sorted. When loading, each file the manifest lists is
hashed again, so a changed file breaks the signature too. Trusted signers are key store entries (purpose
`addon-signer`). This is about provenance — who built the package — not a sandbox: an add-on runs with the user's
permissions.
"""

import base64
import csv
import hashlib
import importlib.metadata
import inspect
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from can_explorer.core.security import audit

API_VERSION = '1.0'
ENTRY_POINT_GROUP = 'can_explorer.security_addons'
SIGNATURE_FILE = 'RECORD.jws'
PROFILE_CAPABILITIES = (
    'secoc_key',
    'secoc_authenticator',
    'freshness',
    'compute_key',
    'certificate',
    'sign',
    'prove_challenge',
    'verify_challenge',
    'session_provider',
    'she_update',
)
CAPABILITIES = PROFILE_CAPABILITIES + (
    'freshness_managers',
    'request_token',
    'gateway_unlock',
    'roles',
    'image_container',
)


class AddonError(Exception):
    pass


@runtime_checkable
class SecurityAddon(Protocol):
    """The add-on API, version 1.0. Only the four attributes are required; every method is optional."""

    name: str
    vendor: str
    version: str
    api_version: str

    # SecOC (per frame: never wait for the network)
    # def secoc_key(self, pdu: str, data_id: int | None) -> tuple[bytes, str] | None
    # def secoc_authenticator(self, pdu: str, data_id: int | None, data: bytes) -> bytes | None
    # def freshness(self) -> FreshnessManager | None                   # Replaces the built-in counters
    # def freshness_managers(self) -> dict[str, Callable[[], FreshnessManager]]   # Named, chosen per PDU
    # Diagnostics (may block; called off the event loop)
    # def compute_key(self, level: int, seed: bytes) -> bytes | None
    # def certificate(self) -> x509.Certificate | None
    # def sign(self, data: bytes, scheme: str) -> bytes
    # def prove_challenge(self, challenge: bytes, algorithm_indicator: bytes) -> bytes | None
    # def verify_challenge(self, challenge: bytes, proof: bytes, algorithm_indicator: bytes) -> bool | None
    # def session_provider(self, context) -> SecuredProvider | None
    # OEM portals (core/diagnostics/oem_tokens.py)
    # oem: str
    # def request_token(self, request: TokenRequest, credentials: Mapping[str, bytes]) -> OemToken
    # def gateway_unlock(self, token: OemToken) -> GatewayUnlock | None
    # Policy (core/security/security_policy.py)
    # actions: dict[str, list[str]]
    # def roles(self) -> set[str]
    # Flashing and provisioning (phase 3)
    # def image_container(self, image, signature: ImageSignature) -> bytes | None   # An OEM signature container
    # def she_update(self, key: str, uid: bytes, slot: int, auth_slot: int, flags: int) -> UpdateMessages | None


def capabilities(addon: Any) -> List[str]:
    return [name for name in CAPABILITIES if callable(getattr(addon, name, None))]


def parse_version(text: str) -> Tuple[int, int]:
    try:
        major, _, minor = str(text).strip().partition('.')
        return int(major), int(minor or 0)
    except ValueError:
        raise AddonError(f'API version {text!r} is not MAJOR.MINOR') from None


def compatibility(addon: Any) -> str:
    """'' when CANExplorer can load the add-on, else why not."""
    for attribute in ('name', 'vendor', 'version', 'api_version'):
        if not str(getattr(addon, attribute, '') or '').strip():
            return f'The add-on has no {attribute}'
    try:
        wanted = parse_version(addon.api_version)
    except AddonError as e:
        return str(e)
    ours = parse_version(API_VERSION)
    if wanted[0] > ours[0]:
        return f'{addon.name} needs add-on API {addon.api_version}; this CANExplorer supports {API_VERSION}'
    if wanted[0] < 1:
        return f'{addon.name} declares API {addon.api_version}; the first version is 1.0'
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
    """The content of RECORD.jws for a distribution with this RECORD (for add-on authors: sign the wheel's RECORD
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
        raise AddonError(f'Cannot read the signer key (PEM public key or certificate): {e}') from e
    if not isinstance(key, (ed25519.Ed25519PublicKey, ec.EllipticCurvePublicKey)) or (
        isinstance(key, ec.EllipticCurvePublicKey) and not isinstance(key.curve, ec.SECP256R1)
    ):
        raise AddonError('Add-on signers use Ed25519 or ECDSA P-256 keys')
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
    `signers`: {name: PEM public key} of the trusted add-on signers."""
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
    return 'untrusted', 'signed by a key that is not a trusted add-on signer'


# --- Loading ---


@dataclass
class AddonOrigin:
    distribution: str = ''
    version: str = ''
    installer: str = ''
    signature: str = 'not checked'  # 'signed', 'unsigned', 'invalid', 'untrusted' or 'not checked'
    signature_detail: str = ''


@dataclass
class LoadedAddon:
    addon: Any
    entry_point: str
    origin: AddonOrigin = field(default_factory=AddonOrigin)

    @property
    def name(self) -> str:
        return str(self.addon.name)

    def as_dict(self) -> Dict[str, Any]:
        """Metadata for the dialog and MCP: never secrets."""
        return {
            'name': self.name,
            'vendor': str(getattr(self.addon, 'vendor', '')),
            'version': str(getattr(self.addon, 'version', '')),
            'api_version': str(getattr(self.addon, 'api_version', '')),
            'description': str(getattr(self.addon, 'description', '') or ''),
            'capabilities': capabilities(self.addon),
            'entry_point': self.entry_point,
            'distribution': self.origin.distribution,
            'distribution_version': self.origin.version,
            'installer': self.origin.installer,
            'signature': self.origin.signature,
            'signature_detail': self.origin.signature_detail,
        }


@dataclass
class Refused:
    entry_point: str
    reason: str
    origin: AddonOrigin = field(default_factory=AddonOrigin)

    def as_dict(self) -> Dict[str, Any]:
        return {
            'entry_point': self.entry_point,
            'reason': self.reason,
            'distribution': self.origin.distribution,
            'signature': self.origin.signature,
        }


def _origin(entry_point, signers: Optional[Mapping[str, str]]) -> AddonOrigin:
    distribution = getattr(entry_point, 'dist', None)
    if distribution is None:
        return AddonOrigin()
    try:
        installer = (distribution.read_text('INSTALLER') or '').strip()
    except Exception:  # noqa: BLE001
        installer = ''
    origin = AddonOrigin(str(distribution.metadata['Name'] or ''), str(distribution.version or ''), installer)
    if signers is not None:
        origin.signature, origin.signature_detail = check_signature(distribution, signers)
    return origin


def load_addons(
    entry_points: Optional[Sequence[Any]] = None,
    signers: Optional[Mapping[str, str]] = None,
    require_signature: bool = False,
) -> Tuple[List[LoadedAddon], List[Refused]]:
    """The installed add-ons, and those refused (incompatible API, broken, or — with `require_signature` — not
    signed by one of `signers`). Loading runs the add-ons' code."""
    if entry_points is None:
        entry_points = list(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))
    loaded, refused = [], []
    for entry_point in entry_points:
        origin = _origin(entry_point, signers if (signers is not None or require_signature) else None)
        if signers is None and require_signature:
            origin.signature = 'unsigned' if origin.signature == 'not checked' else origin.signature
        if require_signature and origin.signature != 'signed':
            reason = f'not loaded: signature {origin.signature}' + (
                f' ({origin.signature_detail})' if origin.signature_detail else ''
            )
            refused.append(Refused(entry_point.name, reason, origin))
            audit.record('security add-on refused', entry_point=entry_point.name, reason=reason)
            continue
        try:
            factory = entry_point.load()
            if inspect.isclass(factory) or (callable(factory) and not hasattr(factory, 'api_version')):
                addon = factory()  # A class or a factory function
            else:
                addon = factory
        except Exception as e:  # noqa: BLE001 - a broken add-on must not stop the others
            refused.append(Refused(entry_point.name, f'failed to load: {e}', origin))
            audit.record('security add-on failed to load', entry_point=entry_point.name, error=str(e))
            continue
        problem = compatibility(addon)
        if problem:
            refused.append(Refused(entry_point.name, problem, origin))
            audit.record('security add-on refused', entry_point=entry_point.name, reason=problem)
            continue
        loaded.append(LoadedAddon(addon, entry_point.name, origin))
        audit.record(
            'security add-on loaded',
            addon=str(addon.name),
            version=str(addon.version),
            distribution=origin.distribution,
            signature=origin.signature,
        )
    return loaded, refused


def install(loaded: Sequence[LoadedAddon], profiles=None, providers=None, freshness_registry=None) -> None:
    """Make the add-ons' capabilities available: each is a security profile ('add-on <name>'), a token provider
    when it requests OEM tokens, and its named freshness managers join the registry."""
    from can_explorer.core.security import security_profiles

    for item in loaded:
        addon = item.addon
        if profiles is not None and any(callable(getattr(addon, c, None)) for c in PROFILE_CAPABILITIES + ('roles',)):
            profiles.add(
                security_profiles.LoadedProfile(addon, f'add-on {item.origin.distribution or item.entry_point}')
            )
        if providers is not None and callable(getattr(addon, 'request_token', None)):
            if not getattr(addon, 'oem', ''):
                audit.record('security add-on without oem', addon=item.name)
            providers.add(_TokenProvider(addon), f'add-on {item.name}')
        if freshness_registry is not None and callable(getattr(addon, 'freshness_managers', None)):
            source = f'add-on {item.name}'
            freshness_registry.remove_source(source)
            try:
                managers = addon.freshness_managers() or {}
            except Exception as e:  # noqa: BLE001
                audit.record('security add-on freshness managers failed', addon=item.name, error=str(e))
                continue
            for name, factory in managers.items():
                freshness_registry.add(str(name), factory, source)


class _TokenProvider:
    """An add-on seen as an OEM token provider (core/diagnostics/oem_tokens.py)."""

    def __init__(self, addon):
        self._addon = addon
        self.name = str(addon.name)
        self.oem = str(getattr(addon, 'oem', '') or '')

    def __repr__(self) -> str:
        return f'AddonTokenProvider({self.name!r})'

    def request_token(self, request, credentials):
        return self._addon.request_token(request, credentials)

    def gateway_unlock(self, token):
        unlock = getattr(self._addon, 'gateway_unlock', None)
        return unlock(token) if callable(unlock) else None


def container_for(addons: Sequence[LoadedAddon], image, signature) -> Optional[Tuple[str, bytes]]:
    """(add-on name, bytes) of the first add-on wrapping an image signature in its OEM container, or None."""
    for item in addons:
        wrap: Optional[Callable] = getattr(item.addon, 'image_container', None)
        if callable(wrap):
            container = wrap(image, signature)
            if container is not None:
                return item.name, bytes(container)
    return None


def trusted_signers(store) -> Dict[str, str]:
    """{name: PEM public key} of the key store's add-on signers (readable while it is locked)."""
    from can_explorer.core.security import keystore

    try:
        return {info.name: info.params['public_key'] for info in store.entries(keystore.ADDON_SIGNER)}
    except keystore.KeyStoreError:
        return {}
