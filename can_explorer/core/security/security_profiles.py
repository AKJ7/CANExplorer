"""Security profiles: plug-ins supplying manufacturer-specific security — SecOC keys or authenticators, freshness
values, seed/key algorithms and UDS Authentication certificates and signatures — possibly from a key server, so
secrets need not be kept on this computer.

A profile is any object with a `name` and some of these methods (missing ones are simply not offered):

    secoc_key(pdu: str, data_id: int | None) -> (key: bytes, algorithm: str) | None
    secoc_authenticator(pdu: str, data_id: int | None, data: bytes) -> bytes | None   # The full MAC, made elsewhere
    freshness() -> FreshnessManager | None                                             # See core/security/secoc_check.py
    compute_key(level: int, seed: bytes) -> bytes | None                               # UDS security access
    certificate() -> cryptography.x509.Certificate | None                              # UDS Authentication (0x29)
    sign(data: bytes, scheme: str) -> bytes                                            # Proof of ownership
    prove_challenge(challenge: bytes, algorithm_indicator: bytes) -> bytes | None      # 0x29 challenge-response
    verify_challenge(challenge: bytes, proof: bytes, indicator: bytes) -> bool | None  # The ECU's proof (0x07)

A method answering None has no answer for that request: the next way is tried (e.g. `sign` for a challenge).

Profiles are loaded from a Python file defining `profile` (an instance) or `create_profile()`, or from installed
packages registering a factory in the entry point group `can_explorer.security_profiles` — the way a
manufacturer would deliver one. Loading executes the code: only load profiles you trust.

`KeyServerProfile` is the built-in remote provider: it talks to a key server over HTTPS with a bearer token — a
static one, or OAuth 2.0 access tokens (core/security/oauth.py: client credentials or device sign-in) — (the REST API is below), so seed/key and proof-of-ownership signatures are computed by the server and the private
keys never reach this computer. SecOC keys are fetched once and held in memory only (never written to disk):
verifying every frame on the bus cannot wait for a server.

    GET  /secoc/keys      -> {"keys": [{"scope": "*" | "PDU, 0x12", "key": "<hex>", "algorithm": ""}]}
    POST /uds/key         {"level": 1, "seed": "<hex>"}           -> {"key": "<hex>"}
    GET  /auth/certificate                                         -> {"certificate": "<PEM>"}
    POST /auth/sign       {"data": "<hex>", "scheme": "ecdsa-sha256"} -> {"signature": "<hex>"}
    POST /auth/prove      {"challenge": "<hex>", "algorithm_indicator": "<hex>"} -> {"proof": "<hex>"}
    POST /auth/verify     {"challenge": "<hex>", "proof": "<hex>", "algorithm_indicator": "<hex>"} -> {"valid": true}

    POST /tickets         {"scope": {...}, "valid_for": "P3D"}   -> {"ticket": "<JWS>"}   (core/security/offline_tickets.py)
    GET  /tickets/signer                                           -> {"certificate": "<PEM>"}
    POST /she/update      {"key": "<server's key name>", "uid": "<hex>", "slot": 4, "auth_slot": 1, "flags": 0}
                          -> {"m1": "<hex>", "m2": ..., "m3": ..., "m4": ..., "m5": ..., "counter": 7}

A server implements the endpoints it supports and answers 404 for the others.

Resolution: the registry asks the profiles in order — key servers first, then the others — and takes the first
answer, recording why each earlier one gave none (no answer, refused, unreachable). A key server that cannot be
reached (after its retries, or while its circuit breaker is open) answers from a valid offline ticket for the
request, if it has one. The SecOC keys of the key store come after all profiles (secoc_check.ChainedSecOcKeys).
Requests that wait for the network run on the key server pool (core/security/key_server_io.py): `submit` and
`prefetch` return futures, so the GUI and can-mcp never block on a server.

Key sources 'profile:<name>' name one profile; 'profile:*' (ANY) asks all of them in that order.
"""

import concurrent.futures
import importlib.metadata
import importlib.util
import json
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from cryptography import x509

from can_explorer.core.security import audit, key_server_io
from can_explorer.core.security.key_server_io import CircuitBreaker, RetryPolicy

ENTRY_POINT_GROUP = 'can_explorer.security_profiles'
CAPABILITIES = (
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
PREFIX = 'profile:'  # Key sources and certificate choices naming a profile
ANY = PREFIX + '*'  # The key source asking every profile in turn
ROLES_TTL = 30.0  # Seconds a key server's roles are reused before they are read again


class SecurityProfileError(Exception):
    pass


class KeyServerUnavailable(SecurityProfileError):
    """The key server could not answer: unreachable, timed out, overloaded (5xx/429), not asked while its circuit
    breaker is open, or the user is not signed in. Its offline tickets may answer instead."""


class NoAnswer(SecurityProfileError):
    """No profile answered; `chain` lists (profile, why not) for each one asked."""

    def __init__(self, capability: str, chain: List[Tuple[str, str]]):
        self.capability, self.chain = capability, list(chain)
        if not chain:
            text = f'No security profile offers {capability}'
        else:
            text = f'No security profile answered {capability}: ' + '; '.join(f'{n}: {r}' for n, r in chain)
        super().__init__(text)

    @property
    def unanswered(self) -> bool:
        """True when every profile asked simply had no answer (no error, nothing unreachable)."""
        return all(reason == 'no answer' for _name, reason in self.chain)


def capabilities(profile) -> List[str]:
    return [name for name in CAPABILITIES if callable(getattr(profile, name, None))]


@dataclass
class LoadedProfile:
    profile: Any
    source: str  # A file path, 'entry point <name>', or 'key server <entry>'

    @property
    def name(self) -> str:
        return str(getattr(self.profile, 'name', '') or 'Unnamed profile')

    @property
    def rank(self) -> int:
        """Key servers are asked first (live server → its tickets), then the other profiles."""
        return 0 if isinstance(self.profile, KeyServerProfile) else 1

    def as_dict(self) -> Dict[str, Any]:
        return {
            'name': self.name,
            'source': self.source,
            'description': str(getattr(self.profile, 'description', '') or ''),
            'capabilities': capabilities(self.profile),
            'device_sign_in': bool(getattr(self.profile, 'device_sign_in', False)),
            'signed_in': bool(getattr(self.profile, 'signed_in', True)),
        }


def load_profile_file(path: str | Path) -> Any:
    """A profile from a Python file: its `profile` object, or the result of its `create_profile()`."""
    path = Path(path)
    spec = importlib.util.spec_from_file_location(f'can_explorer_profile_{path.stem}', path)
    if spec is None or spec.loader is None:
        raise SecurityProfileError(f'Cannot load {path}')
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
        if callable(getattr(module, 'create_profile', None)):
            return module.create_profile()
    except Exception as e:
        raise SecurityProfileError(f'Error in security profile {path.name}: {e}') from e
    profile = getattr(module, 'profile', None)
    if profile is None:
        raise SecurityProfileError(f'{path.name} defines neither profile nor create_profile()')
    return profile


def entry_point_profiles() -> List[LoadedProfile]:
    """The profiles installed packages register (entry point group can_explorer.security_profiles)."""
    loaded = []
    for entry_point in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP):
        try:
            factory = entry_point.load()
            loaded.append(LoadedProfile(factory() if callable(factory) else factory, f'entry point {entry_point.name}'))
        except Exception as e:  # noqa: BLE001 - a broken plug-in must not stop the others
            audit.record('security profile failed to load', entry_point=entry_point.name, error=str(e))
    return loaded


class ProfileRegistry:
    """The loaded profiles, consulted in order: key servers first, then the others, each group in load order."""

    def __init__(self) -> None:
        self.profiles: List[LoadedProfile] = []
        self._audited: set = set()  # (profile, PDU) whose SecOC key use was recorded: once, not for every frame
        self._pending: Set[concurrent.futures.Future] = set()
        self._lock = threading.Lock()

    def _record_secoc(self, profile: str, pdu: str) -> None:
        if (profile, pdu) not in self._audited:
            self._audited.add((profile, pdu))
            audit.record('secoc key used', profile=profile, pdu=pdu)

    def add(self, loaded: LoadedProfile) -> None:
        self.profiles = [existing for existing in self.profiles if existing.name != loaded.name] + [loaded]
        audit.record('security profile loaded', profile=loaded.name, source=loaded.source)

    def remove(self, name: str) -> None:
        for loaded in self.profiles:
            if loaded.name == name and callable(getattr(loaded.profile, 'forget', None)):
                loaded.profile.forget()  # Its requests in flight end; no thread keeps working for it
        self.profiles = [loaded for loaded in self.profiles if loaded.name != name]

    def ordered(self) -> List[LoadedProfile]:
        return sorted(self.profiles, key=lambda loaded: loaded.rank)

    def get(self, name: str) -> Any:
        if name == '*':
            return AnyProfile(self)
        for loaded in self.profiles:
            if loaded.name == name:
                return loaded.profile
        raise SecurityProfileError(f'No security profile named {name!r}')

    def with_capability(self, capability: str) -> List[Any]:
        return [loaded.profile for loaded in self.ordered() if capability in capabilities(loaded.profile)]

    def answer(self, capability: str, *args: Any) -> Any:
        """The first answer of the profiles offering `capability`, asked in order. Raises NoAnswer listing why
        each one gave none."""
        chain: List[Tuple[str, str]] = []
        for loaded in self.ordered():
            method = getattr(loaded.profile, capability, None)
            if not callable(method):
                continue
            try:
                result = method(*args)
            except KeyServerUnavailable as e:
                chain.append((loaded.name, f'unavailable ({e})'))
                continue
            except Exception as e:  # noqa: BLE001 - a failing profile must not hide the next one
                chain.append((loaded.name, f'error ({e})'))
                continue
            if result is None:
                chain.append((loaded.name, 'no answer'))
                continue
            return result
        raise NoAnswer(capability, chain)

    def submit(self, capability: str, *args: Any) -> concurrent.futures.Future:
        """`answer` on the key server pool: a future (await it with asyncio.wrap_future)."""
        future = key_server_io.submit(self.answer, capability, *args)
        self._track(future)
        return future

    def prefetch(self) -> List[concurrent.futures.Future]:
        """Fetch ahead, in the background, what per-frame work needs (SecOC keys) and the key servers' sign-in."""
        futures = []
        for loaded in self.ordered():
            if callable(getattr(loaded.profile, 'prefetch', None)):
                future = key_server_io.submit(loaded.profile.prefetch)
                self._track(future)
                futures.append(future)
        return futures

    def _track(self, future: concurrent.futures.Future) -> None:
        with self._lock:
            self._pending.add(future)
        future.add_done_callback(self._done)

    def _done(self, future: concurrent.futures.Future) -> None:
        with self._lock:
            self._pending.discard(future)

    def cancel_pending(self) -> None:
        """Cancel the registry's requests not started yet, and end the running ones of its key servers."""
        with self._lock:
            pending = list(self._pending)
        for future in pending:
            future.cancel()
        for loaded in self.profiles:
            if callable(getattr(loaded.profile, 'forget', None)):
                loaded.profile.forget()

    @property
    def pending(self) -> int:
        with self._lock:
            return sum(1 for future in self._pending if not future.done())

    # What the other modules ask for

    def secoc_key(self, config) -> Tuple[Optional[Any], str]:
        """A SecOcKey (core/security/secoc_check.py) for a secured PDU from the profiles, or None and why."""
        from can_explorer.core.security.secoc_check import SecOcKey

        chain: List[Tuple[str, str]] = []
        for profile in self.ordered():
            answer_key = getattr(profile.profile, 'secoc_key', None)
            if callable(answer_key):
                try:
                    found = answer_key(config.pdu, config.data_id)
                except SecurityProfileError as e:
                    chain.append((profile.name, str(e)))
                    found = None
                if found:
                    key, algorithm = found
                    self._record_secoc(profile.name, config.pdu)
                    return SecOcKey(bytes(key), algorithm or '', f'{PREFIX}{profile.name}'), ''
            authenticator = getattr(profile.profile, 'secoc_authenticator', None)
            if callable(authenticator):
                bound = profile.profile

                def compute(data: bytes, pdu=config.pdu, data_id=config.data_id, profile_object=bound) -> bytes:
                    mac = profile_object.secoc_authenticator(pdu, data_id, data)
                    if mac is None:
                        raise SecurityProfileError(
                            f'{getattr(profile_object, "name", "The profile")} has no key for {pdu}'
                        )
                    return bytes(mac)

                self._record_secoc(profile.name, config.pdu)
                return SecOcKey(b'', 'profile', f'{PREFIX}{profile.name}', authenticator=compute), ''
        reason = 'no security profile has a key for it'
        if chain:
            reason += ' (' + '; '.join(f'{name}: {why}' for name, why in chain) + ')'
        return None, reason

    def key_for(self, config) -> Tuple[Optional[Any], str]:
        """The SecOcKeys protocol (core/security/secoc_check.py): keys and authenticators from the profiles."""
        return self.secoc_key(config)

    def freshness(self):
        for profile in self.with_capability('freshness'):
            try:
                manager = profile.freshness()
            except SecurityProfileError:
                continue
            if manager is not None:
                return manager
        return None


class AnyProfile:
    """The key source 'profile:*': every request goes to all profiles in turn (`ProfileRegistry.answer`). A
    certificate and the signatures proving it come from the same profile."""

    name = '*'
    description = 'Any security profile, in order'

    def __init__(self, registry: ProfileRegistry):
        self._registry = registry
        self._certificate_from: Optional[Any] = None

    def _ask(self, capability: str, *args: Any) -> Any:
        try:
            return self._registry.answer(capability, *args)
        except NoAnswer as e:
            if e.unanswered:
                return None
            raise

    def compute_key(self, level: int, seed: bytes) -> Optional[bytes]:
        return self._ask('compute_key', level, seed)

    def certificate(self) -> Optional[x509.Certificate]:
        for profile in self._registry.with_capability('certificate'):
            if not callable(getattr(profile, 'sign', None)):
                continue
            try:
                certificate = profile.certificate()
            except SecurityProfileError:
                continue
            if certificate is not None:
                self._certificate_from = profile
                return certificate
        return None

    def sign(self, data: bytes, scheme: str) -> bytes:
        if self._certificate_from is not None:
            return self._certificate_from.sign(data, scheme)
        return self._registry.answer('sign', data, scheme)

    def prove_challenge(self, challenge: bytes, algorithm_indicator: bytes) -> Optional[bytes]:
        return self._ask('prove_challenge', challenge, algorithm_indicator)

    def verify_challenge(self, challenge: bytes, proof: bytes, algorithm_indicator: bytes) -> Optional[bool]:
        return self._ask('verify_challenge', challenge, proof, algorithm_indicator)

    def session_provider(self, context):
        return self._ask('session_provider', context)


_registry = ProfileRegistry()


def registry() -> ProfileRegistry:
    """The application's profiles."""
    return _registry


def set_registry(profiles: ProfileRegistry) -> None:
    global _registry
    _registry = profiles


# --- The key server ---


class _Retry(Exception):
    """An attempt that may succeed when repeated (network error, 5xx, 429)."""

    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class KeyServerProfile:
    """A profile backed by a key server (see the module documentation for its REST API).

    Each request has a timeout and is retried on network errors, 5xx and 429 (`retry`); after repeated failures the
    `breaker` stops asking for a while. When the server cannot answer, the valid offline tickets of `tickets` (a
    TicketWallet, core/security/offline_tickets.py) for the request answer instead. `actions` and `roles_claim`
    feed the action policy (core/security/security_policy.py)."""

    description = 'Keys, seed/key and signatures from a key server'

    def __init__(
        self,
        name: str,
        url: str,
        token='',
        context: Optional[ssl.SSLContext] = None,
        timeout: Optional[float] = None,
        retry: Optional[RetryPolicy] = None,
        breaker: Optional[CircuitBreaker] = None,
        tickets=None,
        actions: Any = None,
        roles_claim: str = '',
        clock: Callable[[], float] = time.monotonic,
    ):
        """`token` is a static bearer token, or an `oauth.TokenSource` giving access tokens (renewed as needed)."""
        if not url.startswith(('https://', 'http://')):
            raise SecurityProfileError('A key server URL starts with https:// (or http:// for local tests)')
        from can_explorer.core.security import security_policy

        self.name = name
        self.url = url.rstrip('/')
        self._token = token
        self._context = context
        self.retry = retry or RetryPolicy()
        if timeout is not None:
            self.retry.timeout = float(timeout)
        self.breaker = breaker or CircuitBreaker()
        self.tickets = tickets
        try:
            self.actions = security_policy.parse_actions(actions)
        except security_policy.PolicyError as e:
            raise SecurityProfileError(f'Key server {name}: {e}') from e
        self.roles_claim = roles_claim or security_policy.DEFAULT_ROLES_CLAIM
        self._clock = clock
        self._secoc_keys: Optional[List[Dict[str, str]]] = None  # Fetched once, in memory only
        self._ticket_secoc: Dict[Tuple[str, Optional[int]], Tuple[bytes, str]] = {}  # From tickets, used once each
        self._roles: Optional[Tuple[float, Set[str]]] = None
        self._stop = threading.Event()  # Set by forget(): requests in flight stop retrying
        self._pending: Set[concurrent.futures.Future] = set()
        self._lock = threading.Lock()

    def __repr__(self) -> str:  # Never show the token
        return f'KeyServerProfile({self.name!r}, {self.url!r})'

    @property
    def timeout(self) -> float:
        return self.retry.timeout

    @property
    def signed_in(self) -> bool:
        """False while an OAuth device sign-in is needed."""
        return getattr(self._token, 'signed_in', True)

    @property
    def device_sign_in(self) -> bool:
        """Whether the user signs in to this server (OAuth device grant)."""
        return getattr(getattr(self._token, 'config', None), 'grant', '') == 'device'

    @property
    def state(self) -> str:
        """The circuit breaker's state: 'closed' (asked), 'open' (not asked for now) or 'half-open'."""
        return self.breaker.state

    def _bearer(self) -> str:
        if isinstance(self._token, str):
            return self._token
        from can_explorer.core.security import oauth

        try:
            return self._token.access_token()
        except oauth.SignInRequired as e:
            raise KeyServerUnavailable(f'Key server {self.name}: {e}') from e
        except oauth.OAuthError as e:
            if not e.code:  # The identity provider cannot be reached
                raise KeyServerUnavailable(f'Key server {self.name}: {e}') from e
            raise SecurityProfileError(f'Key server {self.name}: {e}') from e

    def _call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """The JSON answer of an endpoint, or None when the server does not offer it (404). Raises
        KeyServerUnavailable when it cannot answer, SecurityProfileError when it refuses."""
        stop = self._stop
        if not self.breaker.allow():
            raise KeyServerUnavailable(
                f'The key server {self.name} failed repeatedly; not asked again for {self.breaker.remaining():.0f} s'
            )
        attempt, renewed = 0, False
        while True:
            try:
                answer = self._attempt(method, path, body)
            except _Retry as e:
                attempt += 1
                if attempt > self.retry.retries or stop.is_set():
                    self.breaker.failure()
                    raise KeyServerUnavailable(str(e)) from e
                if stop.wait(self.retry.delay(attempt, e.retry_after)):
                    raise KeyServerUnavailable(f'{e} (cancelled)') from e
                continue
            except urllib.error.HTTPError as e:
                if e.code == 401 and not renewed and not isinstance(self._token, str):
                    renewed = True
                    self._token.invalidate()  # Revoked or expired early: one more try with a new access token
                    continue
                self.breaker.success()  # It answered: it is up, it refused
                raise SecurityProfileError(f'The key server {self.url} refused {path}: HTTP {e.code} {e.reason}') from e
            except KeyServerUnavailable:
                self.breaker.failure()
                raise
            self.breaker.success()
            return answer

    def _attempt(self, method: str, path: str, body: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        request = urllib.request.Request(
            self.url + path,
            data=json.dumps(body).encode('utf-8') if body is not None else None,
            method=method,
            headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
        )
        token = self._bearer()
        if token:
            request.add_header('Authorization', f'Bearer {token}')
        try:
            with urllib.request.urlopen(request, timeout=self.retry.timeout, context=self._context) as response:
                return json.loads(response.read() or b'{}')
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code == 429 or e.code >= 500:
                retry_after = key_server_io.parse_retry_after(e.headers.get('Retry-After') if e.headers else None)
                raise _Retry(f'The key server {self.url} is busy: HTTP {e.code} {e.reason}', retry_after) from e
            raise
        except (urllib.error.URLError, OSError) as e:
            raise _Retry(f'The key server {self.url} cannot be reached: {e}') from e
        except ValueError as e:
            raise SecurityProfileError(f'The key server {self.url} answered {path} with no JSON: {e}') from e

    # Offline tickets

    def _from_ticket(self, error: KeyServerUnavailable, capability: str, ask: Callable, pdu: str = '') -> Any:
        """The first valid ticket's answer for a request the server could not answer; raises `error` otherwise."""
        if self.tickets is not None:
            from can_explorer.core.security.offline_tickets import TicketError

            try:
                for ticket in self.tickets.usable(self.name, capability, pdu):
                    answer = ask(ticket)
                    if answer is not None:
                        self.tickets.use(ticket, capability, pdu=pdu or None)
                        return answer
            except TicketError as e:
                raise KeyServerUnavailable(f'{error}; offline ticket: {e}') from error
        raise KeyServerUnavailable(f'{error}; no valid offline ticket covers {capability}') from error

    def fetch_ticket(self, scope: Dict[str, Any], valid_for: str = 'P3D') -> str:
        """A new offline ticket (the signed token) for `scope`, valid for an ISO 8601 duration."""
        answer = self._call('POST', '/tickets', {'scope': dict(scope), 'valid_for': valid_for})
        if answer is None or not answer.get('ticket'):
            raise SecurityProfileError(f'The key server {self.name} does not issue offline tickets')
        audit.record('offline ticket fetched', server=self.name, valid_for=valid_for)
        return str(answer['ticket'])

    def ticket_signer(self) -> str:
        """The PEM certificate the server signs tickets with (pinned in the key store on first use)."""
        answer = self._call('GET', '/tickets/signer')
        if answer is None or not answer.get('certificate'):
            raise SecurityProfileError(f'The key server {self.name} does not issue offline tickets')
        return str(answer['certificate'])

    # Capabilities

    def _keys(self) -> List[Dict[str, str]]:
        with self._lock:
            keys = self._secoc_keys
        if keys is None:
            answer = self._call('GET', '/secoc/keys')
            keys = list((answer or {}).get('keys', []))
            with self._lock:
                self._secoc_keys = keys
            audit.record('secoc keys fetched from the key server', server=self.url, keys=len(keys))
        return keys

    def secoc_key(self, pdu: str, data_id: Optional[int]) -> Optional[Tuple[bytes, str]]:
        try:
            keys = self._keys()
        except KeyServerUnavailable as e:
            kept = self._ticket_secoc.get((pdu, data_id))
            if kept is not None:
                return kept
            found = self._from_ticket(e, 'secoc_key', lambda ticket: ticket.secoc_key(pdu, data_id), pdu)
            self._ticket_secoc[(pdu, data_id)] = found
            return found
        return best_secoc_key(keys, pdu, data_id)

    def compute_key(self, level: int, seed: bytes) -> Optional[bytes]:
        try:
            answer = self._call('POST', '/uds/key', {'level': level, 'seed': bytes(seed).hex()})
        except KeyServerUnavailable as e:
            raise KeyServerUnavailable(f'{e} (seed/key answers cannot be prepared for offline use)') from e
        if answer is None:
            return None
        audit.record('seed/key computed by the key server', server=self.url, level=level)
        return bytes.fromhex(answer['key'])

    def certificate(self) -> Optional[x509.Certificate]:
        try:
            answer = self._call('GET', '/auth/certificate')
        except KeyServerUnavailable as e:
            return self._from_ticket(e, 'certificate', lambda ticket: ticket.certificate())
        if answer is None:
            return None
        return x509.load_pem_x509_certificate(answer['certificate'].encode('ascii'))

    def sign(self, data: bytes, scheme: str) -> bytes:
        try:
            answer = self._call('POST', '/auth/sign', {'data': bytes(data).hex(), 'scheme': scheme})
        except KeyServerUnavailable as e:
            return self._from_ticket(e, 'sign', lambda ticket: ticket.sign(data, scheme))
        if answer is None:
            raise SecurityProfileError(f'The key server {self.url} does not sign')
        audit.record('proof of ownership signed by the key server', server=self.url, scheme=scheme)
        return bytes.fromhex(answer['signature'])

    def prove_challenge(self, challenge: bytes, algorithm_indicator: bytes) -> Optional[bytes]:
        body = {'challenge': bytes(challenge).hex(), 'algorithm_indicator': bytes(algorithm_indicator).hex()}
        try:
            answer = self._call('POST', '/auth/prove', body)
        except KeyServerUnavailable as e:
            if self.tickets is not None and not self.tickets.usable(self.name, 'prove_challenge'):
                if self.tickets.usable(self.name, 'sign'):
                    return None  # A ticket with a proving key: the proof is its signature (sign)
            return self._from_ticket(
                e, 'prove_challenge', lambda ticket: ticket.prove_challenge(challenge, algorithm_indicator)
            )
        if answer is None:
            return None  # Not offered: the proof is then a signature (/auth/sign)
        audit.record('challenge proven by the key server', server=self.url)
        return bytes.fromhex(answer['proof'])

    def verify_challenge(self, challenge: bytes, proof: bytes, algorithm_indicator: bytes) -> Optional[bool]:
        body = {
            'challenge': bytes(challenge).hex(),
            'proof': bytes(proof).hex(),
            'algorithm_indicator': bytes(algorithm_indicator).hex(),
        }
        try:
            answer = self._call('POST', '/auth/verify', body)
        except KeyServerUnavailable:
            return None  # Offline: checked against the trusted certificates, if any
        if answer is None:
            return None  # Not offered: checked against trusted certificates, if any
        return bool(answer.get('valid'))

    def she_update(self, key: str, uid: bytes, slot: int, auth_slot: int, flags: int = 0):
        """SHE memory update messages (core/security/she.py) made by the server for one of its keys, so neither
        the new key nor the authorising key reaches this computer. None when the server does not offer it."""
        from can_explorer.core.security import she

        body = {'key': key, 'uid': bytes(uid).hex(), 'slot': slot, 'auth_slot': auth_slot, 'flags': flags}
        answer = self._call('POST', '/she/update', body)
        if answer is None:
            return None
        try:
            messages = she.UpdateMessages(*(bytes.fromhex(answer[name]) for name in ('m1', 'm2', 'm3', 'm4', 'm5')))
        except (KeyError, TypeError, ValueError) as e:
            raise SecurityProfileError(f'The key server {self.name} answered /she/update without {e}') from e
        audit.record('she update messages from the key server', server=self.url, key=key, slot=slot)
        return messages

    # Roles (core/security/security_policy.py)

    def roles(self) -> Set[str]:
        """What the user may do: the roles and scopes of the sign-in's tokens and of the valid offline tickets
        (reused for ROLES_TTL seconds)."""
        with self._lock:
            if self._roles is not None and self._clock() - self._roles[0] < ROLES_TTL:
                return set(self._roles[1])
        from can_explorer.core.security import security_policy

        granted: Set[str] = set()
        for token in self._tokens():
            granted |= security_policy.roles_from_claims(security_policy.jwt_claims(token), self.roles_claim)
        if self.tickets is not None:
            try:
                for ticket in self.tickets.tickets(self.name):
                    if not ticket.problem():
                        granted |= {f'role:{role}' for role in ticket.roles}
            except Exception:  # noqa: BLE001 - the key store locked meanwhile
                pass
        with self._lock:
            self._roles = (self._clock(), granted)
        return set(granted)

    def _tokens(self) -> List[str]:
        if isinstance(self._token, str):
            return [self._token] if self._token else []
        cached = getattr(self._token, 'tokens', None)
        tokens = list(cached()) if callable(cached) else []
        if not tokens and self.signed_in and self.breaker.allow():
            try:
                self._token.access_token()
                self.breaker.success()
            except Exception:  # noqa: BLE001 - offline: the tickets' roles only
                self.breaker.failure()
            tokens = list(cached()) if callable(cached) else []
        return tokens

    # Background work

    def prefetch(self) -> None:
        """Fetch the SecOC keys and the sign-in's roles ahead (on the key server pool), so verifying frames and
        checking the policy never wait for the network. Errors are left for the real request to report."""
        try:
            self._keys()
        except SecurityProfileError:
            pass
        self.roles()

    def submit(self, capability: str, *args: Any) -> concurrent.futures.Future:
        """A capability on the key server pool: a future (cancelled by `forget`)."""
        future = key_server_io.submit(getattr(self, capability), *args)
        with self._lock:
            self._pending.add(future)
        future.add_done_callback(lambda done: self._pending.discard(done))
        return future

    def forget(self) -> None:
        """Drop the SecOC keys and roles held in memory, cancel queued requests and stop the running ones retrying
        (each ends within its timeout)."""
        with self._lock:
            self._secoc_keys, self._roles = None, None
            self._ticket_secoc.clear()
            pending, self._pending = list(self._pending), set()
            stop, self._stop = self._stop, threading.Event()
        stop.set()
        for future in pending:
            future.cancel()


def key_server_options(params: Dict[str, str]) -> Dict[str, Any]:
    """KeyServerProfile keyword arguments from the settings of a key server's key store entry."""
    return {
        'retry': RetryPolicy(timeout=float(params.get('timeout') or 5.0), retries=int(params.get('retries') or 2)),
        'actions': params.get('actions') or None,
        'roles_claim': params.get('roles_claim', ''),
    }


def best_secoc_key(entries: List[Dict[str, Any]], pdu: str, data_id: Optional[int]) -> Optional[Tuple[bytes, str]]:
    """The key of the entry whose scope fits the PDU best: its name, then its Data ID, then '*'."""
    best: Tuple[int, Optional[Dict[str, Any]]] = (0, None)
    for entry in entries:
        rank = _scope_rank(str(entry.get('scope', '*')), pdu, data_id)
        if rank > best[0]:
            best = (rank, entry)
    if best[1] is None:
        return None
    return bytes.fromhex(best[1]['key']), str(best[1].get('algorithm', ''))


def _scope_rank(scope: str, pdu: str, data_id: Optional[int]) -> int:
    best = 0
    for token in (part.strip() for part in scope.split(',')):
        if token == pdu:
            return 3
        if token == '*':
            best = max(best, 1)
            continue
        try:
            if data_id is not None and int(token, 0) == data_id:
                best = max(best, 2)
        except ValueError:
            pass
    return best
