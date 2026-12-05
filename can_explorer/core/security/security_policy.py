"""Roles and policy: which CANExplorer actions the signed-in user may run, as the back-end decides.

A security profile may map actions to the roles or scopes that allow them (`actions`), and say which the user has
(`roles()`). For a key server both come from its key store entry and its sign-in: the action map is a setting of
the entry, the roles are read from the OAuth access or ID token (the claim named by `roles_claim`, default `roles`,
plus the standard `scope`/`scp`) and from its valid offline tickets (`roles`).

    {"flash": ["role:flash"], "0x2E": ["role:engineering", "scope:diag.write"], "secoc-send": ["role:secoc"]}

A requirement is `role:<name>`, `scope:<name>`, or a bare name (a role). An action is allowed when the user has any
of its requirements. Actions: `flash`, `coding`, `secoc-send`, `gateway-unlock`, or a UDS service as `0x2E`
(checked for every request of that service, whatever sends it). An action no profile maps is not restricted —
without a map, nothing changes. When several profiles map an action, one allowing it is enough; a caller that
knows which profile it works for passes it in the context (`{'profile': name}`) and only that profile's map counts.

This is a guard against mistakes (flashing the wrong car, writing with the wrong account), not a defence against a
hostile local user: tokens are read here without checking their signature (the key server does that), and the
code runs on the user's own computer.
"""

import base64
import json
import threading
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from can_explorer.core.security import audit

FLASH = 'flash'
CODING = 'coding'
SECOC_SEND = 'secoc-send'
GATEWAY_UNLOCK = 'gateway-unlock'
NAMED_ACTIONS = (FLASH, CODING, SECOC_SEND, GATEWAY_UNLOCK)
DEFAULT_ROLES_CLAIM = 'roles'
REFUSAL_LOG_INTERVAL = 60.0  # Seconds: a repeated refusal (e.g. per SecOC frame) is recorded once per interval


class PolicyError(ValueError):
    """An action map that cannot be read."""


class PolicyRefused(PermissionError):
    def __init__(self, action: str, reason: str):
        super().__init__(reason)
        self.action, self.reason = action, reason


def normalise_action(action: str) -> str:
    """'0x2e', '2E' → '0x2E'; named actions lower case."""
    text = str(action).strip()
    lowered = text.lower()
    if lowered.startswith('0x'):
        try:
            return f'0x{int(lowered, 16):02X}'
        except ValueError:
            raise PolicyError(f'{action!r} is not a UDS service') from None
    if lowered in NAMED_ACTIONS:
        return lowered
    raise PolicyError(f'Unknown action {action!r}: one of {", ".join(NAMED_ACTIONS)} or a UDS service such as 0x2E')


def parse_actions(value: Any) -> Dict[str, List[str]]:
    """An action map from a dict or its JSON text ('' or None for none)."""
    if value in (None, ''):
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as e:
            raise PolicyError(f'The action map is not JSON: {e}') from e
    if isinstance(value, dict) and set(value) == {'actions'}:
        value = value['actions']
    if not isinstance(value, dict):
        raise PolicyError('The action map is an object: {"flash": ["role:flash"], ...}')
    actions: Dict[str, List[str]] = {}
    for action, requirements in value.items():
        if isinstance(requirements, str):
            requirements = [requirements]
        if not isinstance(requirements, list) or not all(isinstance(r, str) and r.strip() for r in requirements):
            raise PolicyError(f'The requirements of {action!r} are a list of roles or scopes')
        actions[normalise_action(action)] = [_requirement(r) for r in requirements]
    return actions


def _requirement(text: str) -> str:
    text = text.strip()
    if ':' not in text:
        return f'role:{text}'
    kind, _, name = text.partition(':')
    if kind not in ('role', 'scope') or not name:
        raise PolicyError(f'{text!r}: a requirement is role:<name>, scope:<name> or a role name')
    return f'{kind}:{name}'


def jwt_claims(token: str) -> Dict[str, Any]:
    """The claims of a JWT, read without checking its signature ({} for anything that is not a JWT, e.g. an opaque
    access token). Only for the policy guard: never trust them for anything else."""
    parts = str(token or '').split('.')
    if len(parts) != 3:
        return {}
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + '=' * (-len(parts[1]) % 4)))
    except ValueError:
        return {}
    return claims if isinstance(claims, dict) else {}


def roles_from_claims(claims: Mapping[str, Any], roles_claim: str = DEFAULT_ROLES_CLAIM) -> Set[str]:
    """{'role:…', 'scope:…'} from a claims set: the roles claim (a list or a space separated string; a dotted
    name such as `realm_access.roles` reaches into objects) and `scope` / `scp`."""
    granted: Set[str] = set()
    value: Any = claims
    for part in (roles_claim or DEFAULT_ROLES_CLAIM).split('.'):
        value = value.get(part) if isinstance(value, Mapping) else None
    granted |= {f'role:{role}' for role in _names(value)}
    for name in ('scope', 'scp'):
        granted |= {f'scope:{scope}' for scope in _names(claims.get(name))}
    return granted


def _names(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        return value.split()
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value]
    return []


def _profiles(registry) -> List[Any]:
    if registry is None:
        from can_explorer.core.security import security_profiles

        registry = security_profiles.registry()
    return [loaded.profile for loaded in registry.profiles]


def _mapping(profile) -> Dict[str, List[str]]:
    try:
        return parse_actions(getattr(profile, 'actions', None))
    except PolicyError:
        return {}  # A broken map was refused when it was set; here it restricts nothing


def mapped_actions(registry=None) -> Dict[str, Dict[str, List[str]]]:
    """{profile name: its action map}, for the profiles that have one."""
    return {str(getattr(p, 'name', '')): m for p in _profiles(registry) if (m := _mapping(p))}


def _granted(profile) -> Set[str]:
    roles = getattr(profile, 'roles', None)
    if not callable(roles):
        return set()
    try:
        return {_requirement(role) for role in roles() or ()}
    except Exception:  # noqa: BLE001 - no roles known (signed out, offline without ticket)
        return set()


def allowed(action: str, context: Optional[Mapping[str, Any]] = None, registry=None) -> Tuple[bool, str]:
    """(allowed, reason): whether the user may run `action` (reason says what is missing, '' when allowed)."""
    action = normalise_action(action)
    context = context or {}
    wanted = str(context.get('profile') or '')
    rules = []
    for profile in _profiles(registry):
        requirements = _mapping(profile).get(action)
        if requirements is not None:
            rules.append((str(getattr(profile, 'name', '')), profile, requirements))
    if wanted and any(name == wanted for name, _p, _r in rules):
        rules = [rule for rule in rules if rule[0] == wanted]
    if not rules:
        return True, ''
    reasons = []
    for name, profile, requirements in rules:
        granted = _granted(profile)
        if granted & set(requirements):
            return True, ''
        needs = ' or '.join(requirements)
        reasons.append(f'{name} requires {needs}' + ('' if granted else ' (no roles known: sign in or fetch a ticket)'))
    return False, f'{action} is not allowed: ' + '; '.join(reasons)


_last_refusal: Dict[Tuple[str, str], float] = {}
_lock = threading.Lock()


def require(action: str, context: Optional[Mapping[str, Any]] = None, registry=None) -> None:
    """Raise PolicyRefused unless `action` is allowed; a refusal is recorded in the audit log."""
    permitted, reason = allowed(action, context, registry)
    if permitted:
        return
    key, now = (normalise_action(action), reason), time.monotonic()
    with _lock:
        last = _last_refusal.get(key)
        if last is None or now - last >= REFUSAL_LOG_INTERVAL:
            _last_refusal[key] = now
            audit.record('policy refused', denied=key[0], reason=reason, **_audit_context(context))
    raise PolicyRefused(key[0], reason)


def _audit_context(context: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    return {key: str(value) for key, value in (context or {}).items() if key in ('profile', 'vin', 'ecu', 'pdu')}
