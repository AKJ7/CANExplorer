"""Offline tickets: what a job needs from a key server, fetched while online and used until it expires — in a
workshop without network, a shielded test bench or a test drive.

A ticket is a JWS in compact serialisation (RFC 7515) with a JWT claims set (RFC 7519), signed by the key server.
Only two algorithms are accepted: `ES256` (ECDSA P-256 with SHA-256, RFC 7518 §3.4) and `EdDSA` with Ed25519
(RFC 8037). `none`, HMAC and RSA are refused, as is any `crit` header: a ticket is either one of these two or
rejected. The signature is checked against the server's ticket-signing certificate, pinned in the key server's
key store entry (`ticket_signer`) when the first ticket is fetched (or given by the user when adding the server).

Claims (beyond `iss`, `sub`, `jti`, `iat`, `nbf`, `exp`):

    "scope":    {"vin": [...], "ecu": [...], "pdus": [...], "capabilities": [...]}  # Empty or absent = unrestricted
    "max_uses": 10                                                                   # Optional
    "roles":    ["flash", ...]                                                       # For the action policy
    "material": {
        "secoc_keys":  [{"scope": "*" | "PDU, 0x12", "key": "<hex>", "algorithm": ""}],
        "certificate": "<PEM>",                         # A (short-lived) tester certificate for UDS 0x29
        "private_key": "<PEM>",                         # Its delegated private key: signs proofs of ownership
        "auth_key":    {"key": "<hex>", "mac": "hmac-sha256"},  # A shared key: 0x29 challenge-response proofs
        "extra":       {...}                            # Anything else, for security add-ons
    }

Seed/key answers cannot be prepared ahead (seeds are random): a ticket can carry what an add-on needs to compute
them (in `extra`), but CANExplorer does not run seed/key algorithms from tickets.

Tickets are kept encrypted in the key store (purpose `offline-ticket`); the token is checked again every time it is
loaded. `max_uses` and the VIN/ECU scope are recorded and enforced here as a guard against mistakes: whoever holds
the key store password and the ticket holds its material, so the real limits are the ticket's lifetime and what the
server put in it.
"""

import base64
import datetime
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

from can_explorer.core.security import audit

ALGORITHMS = ('ES256', 'EdDSA')  # The allow-list; everything else is refused
LEEWAY = 60.0  # Seconds of clock difference tolerated at not-before and expiry
EXPIRY_WARNING = 86400.0  # Seconds: tickets expiring sooner are announced
DEFAULT_VALIDITY = 'P3D'
CAPABILITIES = ('secoc_key', 'certificate', 'sign', 'prove_challenge')


class TicketError(Exception):
    """A ticket was refused (with the reason), or could not be stored or used."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _unb64url(text: str) -> bytes:
    if not text or any(c not in 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_' for c in text):
        raise TicketError('The ticket is not a compact JWS (base64url parts)')
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


# --- Signing and verifying (JWS compact, ES256 / EdDSA) ---


def _algorithm_for(key) -> str:
    if isinstance(key, (ed25519.Ed25519PrivateKey, ed25519.Ed25519PublicKey)):
        return 'EdDSA'
    if isinstance(key, (ec.EllipticCurvePrivateKey, ec.EllipticCurvePublicKey)) and isinstance(key.curve, ec.SECP256R1):
        return 'ES256'
    raise TicketError('Ticket signing keys are ECDSA P-256 (ES256) or Ed25519 (EdDSA)')


def issue(private_key, claims: Mapping[str, Any], kid: str = '') -> str:
    """A signed ticket (a key server's job; here for tests, simulations and reference servers)."""
    header: Dict[str, Any] = {'alg': _algorithm_for(private_key), 'typ': 'JWT'}
    if kid:
        header['kid'] = kid
    signing_input = (
        _b64url(json.dumps(header, separators=(',', ':')).encode())
        + '.'
        + _b64url(json.dumps(dict(claims), separators=(',', ':')).encode())
    )
    if header['alg'] == 'EdDSA':
        signature = private_key.sign(signing_input.encode('ascii'))
    else:
        r, s = decode_dss_signature(private_key.sign(signing_input.encode('ascii'), ec.ECDSA(hashes.SHA256())))
        signature = r.to_bytes(32, 'big') + s.to_bytes(32, 'big')  # RFC 7518 §3.4: R || S, 32 bytes each
    return signing_input + '.' + _b64url(signature)


def _signer_key(signer: x509.Certificate | Any):
    return signer.public_key() if isinstance(signer, x509.Certificate) else signer


def verify_token(token: str, signer) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(header, claims) of a ticket whose signature verifies with `signer` (a certificate or a public key). Times
    are not checked here (see `Ticket.problem`)."""
    parts = str(token).strip().split('.')
    if len(parts) != 3:
        raise TicketError('The ticket is not a compact JWS (three parts)')
    try:
        header = json.loads(_unb64url(parts[0]))
        claims = json.loads(_unb64url(parts[1]))
    except ValueError as e:
        raise TicketError(f'The ticket is damaged: {e}') from e
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise TicketError('The ticket is damaged: header and claims are JSON objects')
    algorithm = header.get('alg')
    if algorithm not in ALGORITHMS:
        raise TicketError(f'Ticket algorithm {algorithm!r} is refused; only {", ".join(ALGORITHMS)} are accepted')
    if 'crit' in header:
        raise TicketError('The ticket has critical header extensions; none are supported')
    key = _signer_key(signer)
    if _algorithm_for(key) != algorithm:
        raise TicketError(f'The ticket is signed with {algorithm}, the server signs with {_algorithm_for(key)}')
    signature = _unb64url(parts[2])
    signing_input = f'{parts[0]}.{parts[1]}'.encode('ascii')
    try:
        if algorithm == 'EdDSA':
            key.verify(signature, signing_input)
        else:
            if len(signature) != 64:
                raise InvalidSignature()
            der = encode_dss_signature(int.from_bytes(signature[:32], 'big'), int.from_bytes(signature[32:], 'big'))
            key.verify(der, signing_input, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise TicketError('The ticket signature does not verify: altered, or not from this key server') from None
    return header, claims


def load_signer(pem: str | bytes) -> x509.Certificate:
    try:
        certificate = x509.load_pem_x509_certificate(pem.encode('ascii') if isinstance(pem, str) else bytes(pem))
    except ValueError as e:
        raise TicketError(f'Cannot read the ticket-signing certificate: {e}') from e
    _algorithm_for(certificate.public_key())
    return certificate


# --- Tickets ---


def _strings(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(',') if part.strip()]
    return [str(part) for part in value]


@dataclass
class Ticket:
    """A verified ticket. `material` holds secrets: never log it, show it or return it from MCP."""

    id: str
    server: str  # The key store entry of the key server it came from
    issuer: str
    subject: str
    not_before: float
    not_after: float
    max_uses: Optional[int] = None
    uses: int = 0
    scope: Dict[str, List[str]] = field(default_factory=dict)
    roles: List[str] = field(default_factory=list)
    material: Dict[str, Any] = field(default_factory=dict, repr=False)
    token: str = field(default='', repr=False)

    @classmethod
    def from_claims(cls, claims: Mapping[str, Any], server: str, token: str = '', uses: int = 0) -> 'Ticket':
        try:
            not_after = float(claims['exp'])
        except (KeyError, TypeError, ValueError):
            raise TicketError('The ticket has no expiry (exp): refused') from None
        scope = claims.get('scope') or {}
        if not isinstance(scope, dict):
            raise TicketError('The ticket scope is an object (vin, ecu, pdus, capabilities)')
        material = claims.get('material') or {}
        if not isinstance(material, dict):
            raise TicketError('The ticket material is an object')
        max_uses = claims.get('max_uses')
        return cls(
            id=str(claims.get('jti') or ''),
            server=server,
            issuer=str(claims.get('iss') or ''),
            subject=str(claims.get('sub') or ''),
            not_before=float(claims.get('nbf') or claims.get('iat') or 0),
            not_after=not_after,
            max_uses=int(max_uses) if max_uses is not None else None,
            uses=uses,
            scope={key: _strings(scope.get(key)) for key in ('vin', 'ecu', 'pdus', 'capabilities') if scope.get(key)},
            roles=_strings(claims.get('roles')),
            material=dict(material),
            token=token,
        )

    def __repr__(self) -> str:  # Never the material or the token
        return f'Ticket({self.id!r}, server={self.server!r}, until={_iso(self.not_after)})'

    @property
    def capabilities(self) -> List[str]:
        """What the ticket's material can answer (narrowed by its scope's capabilities)."""
        material = self.material
        offered = []
        if material.get('secoc_keys'):
            offered.append('secoc_key')
        if material.get('certificate') and material.get('private_key'):
            offered += ['certificate', 'sign']
        if material.get('auth_key'):
            offered.append('prove_challenge')
        allowed = self.scope.get('capabilities')
        return [name for name in offered if not allowed or name in allowed]

    def problem(self, now: Optional[float] = None) -> str:
        """Why the ticket cannot be used now ('' when it can)."""
        now = time.time() if now is None else now
        if now + LEEWAY < self.not_before:
            return f'not valid before {_iso(self.not_before)}'
        if now - LEEWAY >= self.not_after:
            return f'expired {_iso(self.not_after)}'
        if self.max_uses is not None and self.uses >= self.max_uses:
            return f'used up ({self.uses} of {self.max_uses} uses)'
        return ''

    def covers(self, capability: str, pdu: str = '', vin: str = '', ecu: str = '') -> bool:
        if capability not in self.capabilities:
            return False
        for key, value in (('pdus', pdu), ('vin', vin), ('ecu', ecu)):
            listed = self.scope.get(key)
            if value and listed and '*' not in listed and value not in listed:
                return False
        return True

    def metadata(self, now: Optional[float] = None) -> Dict[str, Any]:
        """What may be shown or returned from MCP: no material, no token."""
        now = time.time() if now is None else now
        problem = self.problem(now)
        return {
            'id': self.id,
            'server': self.server,
            'issuer': self.issuer,
            'subject': self.subject,
            'not_before': _iso(self.not_before),
            'valid_until': _iso(self.not_after),
            'valid': not problem,
            'problem': problem,
            'expires_soon': not problem and self.not_after - now < EXPIRY_WARNING,
            'uses': self.uses,
            'max_uses': self.max_uses,
            'scope': dict(self.scope),
            'roles': list(self.roles),
            'capabilities': self.capabilities,
        }

    # What the material answers (see security_profiles for the methods' meaning)

    def secoc_key(self, pdu: str, data_id: Optional[int]) -> Optional[Tuple[bytes, str]]:
        from can_explorer.core.security.security_profiles import best_secoc_key

        if self.scope.get('pdus') and '*' not in self.scope['pdus'] and pdu not in self.scope['pdus']:
            return None
        return best_secoc_key(self.material.get('secoc_keys') or [], pdu, data_id)

    def certificate(self) -> Optional[x509.Certificate]:
        pem = self.material.get('certificate')
        return x509.load_pem_x509_certificate(pem.encode('ascii')) if pem else None

    def sign(self, data: bytes, scheme: str) -> bytes:
        from can_explorer.core.diagnostics import uds_auth

        pem = self.material.get('private_key')
        if not pem:
            raise TicketError(f'Ticket {self.id} holds no proving key')
        key = serialization.load_pem_private_key(pem.encode('ascii'), password=None)
        return uds_auth.sign(key, bytes(data), scheme)

    def prove_challenge(self, challenge: bytes, algorithm_indicator: bytes) -> Optional[bytes]:
        from can_explorer.core.diagnostics import uds_auth

        shared = self.material.get('auth_key')
        if not shared:
            return None
        return uds_auth.proof_mac(bytes.fromhex(shared['key']), bytes(challenge), shared.get('mac', 'hmac-sha256'))


def _iso(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat(timespec='seconds')


def parse_duration(text: str) -> float:
    """Seconds of an ISO 8601 duration as the ticket request uses it: PnD, PTnH, PnDTnHnM (no months or years)."""
    import re

    match = re.fullmatch(r'P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?', str(text).strip().upper())
    if not match or not any(match.groups()) or str(text).strip().upper().endswith('T'):
        raise TicketError(f'{text!r} is not a duration such as P3D, PT12H or P1DT6H')
    weeks, days, hours, minutes, seconds = (int(value or 0) for value in match.groups())
    return float(((weeks * 7 + days) * 24 + hours) * 3600 + minutes * 60 + seconds)


# --- Kept in the key store ---


class TicketWallet:
    """The offline tickets of a key store (purpose `offline-ticket`), checked against their key server's pinned
    ticket-signing certificate whenever they are loaded."""

    def __init__(self, store, clock: Callable[[], float] = time.time):
        self.store = store
        self._clock = clock

    def _signer(self, server: str) -> x509.Certificate:
        from can_explorer.core.security import keystore

        info = self.store.entries_by_name().get(server)
        if info is None or info.purpose != keystore.KEY_SERVER:
            raise TicketError(f'No key server named {server!r} in the Security Manager')
        pem = info.params.get('ticket_signer', '')
        if not pem:
            raise TicketError(f'The key server {server!r} has no pinned ticket-signing certificate')
        return load_signer(pem)

    def verify(self, token: str, server: str, uses: int = 0) -> Ticket:
        _header, claims = verify_token(token, self._signer(server))
        return Ticket.from_claims(claims, server, token, uses)

    def add(self, token: str, server: str) -> Ticket:
        """Verify a ticket of the key server `server` and keep it (encrypted). Refused when not yet usable."""
        from can_explorer.core.security import keystore

        ticket = self.verify(token, server)
        problem = ticket.problem(self._clock())
        if problem.startswith('expired') or problem.startswith('used up'):
            raise TicketError(f'The ticket is {problem}')
        name = _entry_name(server, ticket.id or str(int(ticket.not_after)))
        self.store.add(name, keystore.OFFLINE_TICKET, _params(ticket), {'token': token.encode('ascii')}, replace=True)
        audit.record('offline ticket stored', server=server, ticket=ticket.id, until=_iso(ticket.not_after))
        return ticket

    def prepare(self, profile, scope: Mapping[str, Any], valid_for: str = DEFAULT_VALIDITY) -> Ticket:
        """Prepare for offline use: fetch a ticket for `scope` from the key server `profile` (a KeyServerProfile
        named like its key store entry) and keep it. The server's ticket-signing certificate is pinned in its entry
        the first time (trust on first use, over the server's HTTPS connection)."""
        parse_duration(valid_for)
        info = self.store.entries_by_name().get(profile.name)
        if info is None:
            raise TicketError(f'No key server named {profile.name!r} in the Security Manager')
        if not info.params.get('ticket_signer'):
            pem = profile.ticket_signer()
            certificate = load_signer(pem)
            self.store.update_params(profile.name, ticket_signer=pem.strip())
            audit.record(
                'ticket signer pinned',
                server=profile.name,
                subject=certificate.subject.rfc4514_string(),
                fingerprint=certificate.fingerprint(hashes.SHA256()).hex(),
            )
        return self.add(profile.fetch_ticket(dict(scope), valid_for), profile.name)

    def entries(self, server: str = '') -> List[Any]:
        from can_explorer.core.security import keystore

        return [
            info
            for info in self.store.entries(keystore.OFFLINE_TICKET)
            if not server or info.params['server'] == server
        ]

    def listing(self, server: str = '') -> List[Dict[str, Any]]:
        """The tickets' metadata, from the store's public part (no password needed; signatures not re-checked)."""
        now = self._clock()
        listed = []
        for info in self.entries(server):
            params = info.params
            ticket = Ticket(
                id=params.get('id', ''),
                server=params['server'],
                issuer=params.get('issuer', ''),
                subject=params.get('subject', ''),
                not_before=float(params.get('not_before', 0)),
                not_after=float(params.get('not_after', 0)),
                max_uses=int(params['max_uses']) if params.get('max_uses') else None,
                uses=int(params.get('uses', 0)),
                scope=json.loads(params.get('scope', '{}')),
                roles=json.loads(params.get('roles', '[]')),
                material={name: True for name in json.loads(params.get('material', '[]'))},
            )
            listed.append({'entry': info.name, **ticket.metadata(now)})
        return listed

    def tickets(self, server: str = '') -> List[Ticket]:
        """The tickets of `server` (all with ''), verified and decrypted (the store must be unlocked). A ticket
        failing its check is skipped and recorded."""
        found = []
        for info in self.entries(server):
            try:
                token = self.store.secrets(info.name)['token'].decode('ascii')
                found.append(self.verify(token, info.params['server'], int(info.params.get('uses', 0))))
            except (TicketError, KeyError, ValueError) as e:
                audit.record('offline ticket refused', entry=info.name, reason=str(e))
        return found

    def usable(self, server: str, capability: str, pdu: str = '', vin: str = '', ecu: str = '') -> List[Ticket]:
        """The valid tickets of `server` covering a request, the one expiring last first."""
        now = self._clock()
        return sorted(
            (t for t in self.tickets(server) if not t.problem(now) and t.covers(capability, pdu, vin, ecu)),
            key=lambda ticket: -ticket.not_after,
        )

    def use(self, ticket: Ticket, capability: str, **details: Any) -> None:
        """Count one use of a ticket and record it in the audit log (never the material)."""
        problem = ticket.problem(self._clock())
        if problem:
            raise TicketError(f'Ticket {ticket.id} is {problem}')
        ticket.uses += 1
        name = _entry_name(ticket.server, ticket.id or str(int(ticket.not_after)))
        info = self.store.entries_by_name().get(name)
        if info is not None:
            params = dict(info.params, uses=str(ticket.uses))
            self.store.add(name, info.purpose, params, self.store.secrets(name), replace=True)
        audit.record('offline-use', ticket=ticket.id, server=ticket.server, capability=capability, **details)

    def remove(self, entry: str) -> None:
        self.store.remove(entry)
        audit.record('offline ticket removed', entry=entry)

    def remove_expired(self) -> List[str]:
        now = self._clock()
        removed = []
        for info in self.entries():
            if float(info.params.get('not_after', 0)) + LEEWAY <= now:
                self.store.remove(info.name)
                removed.append(info.name)
        if removed:
            audit.record('expired offline tickets removed', count=len(removed))
        return removed

    def expiring(self, within: float = EXPIRY_WARNING) -> List[Dict[str, Any]]:
        """Valid tickets expiring within `within` seconds (for a warning a day ahead)."""
        now = self._clock()
        return [
            ticket
            for ticket in self.listing()
            if ticket['valid'] and datetime.datetime.fromisoformat(ticket['valid_until']).timestamp() - now < within
        ]


def _entry_name(server: str, ticket_id: str) -> str:
    return f'{server} ticket {ticket_id}'


def _params(ticket: Ticket) -> Dict[str, str]:
    return {
        'server': ticket.server,
        'id': ticket.id,
        'issuer': ticket.issuer,
        'subject': ticket.subject,
        'not_before': str(ticket.not_before),
        'not_after': str(ticket.not_after),
        'valid_until': _iso(ticket.not_after),
        'max_uses': '' if ticket.max_uses is None else str(ticket.max_uses),
        'uses': str(ticket.uses),
        'scope': json.dumps(ticket.scope, sort_keys=True),
        'roles': json.dumps(ticket.roles),
        'material': json.dumps(sorted(ticket.material)),  # The kinds of material, not their values
    }


def request_scope(
    vin: Sequence[str] = (), ecu: Sequence[str] = (), pdus: Sequence[str] = (), capabilities: Sequence[str] = ()
) -> Dict[str, List[str]]:
    """The scope of a ticket request: only the parts given."""
    parts = {'vin': vin, 'ecu': ecu, 'pdus': pdus, 'capabilities': capabilities}
    return {key: _strings(value) for key, value in parts.items() if _strings(value)}
