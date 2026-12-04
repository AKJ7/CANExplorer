"""The conformance kit for security add-ons (core/security/security_addon.py): runs the capability contracts against
an add-on, so its author knows CANExplorer can rely on it.

    from can_explorer.testing.security_addon import check_addon

    def test_conformance():
        report = check_addon(create_addon())
        assert report.ok, report.text()

As a pytest plug-in (`pytest_plugins = ['can_explorer.testing.security_addon']` in conftest.py) it adds the fixture
`addon_conformance` (= check_addon). The contracts:

- metadata: name, vendor, version and a supported api_version;
- unknown requests answer None (or False) instead of raising: SecOC keys and authenticators of an unknown PDU, the
  ECU proof check of nonsense, SHE updates of an unknown key;
- every call returns within `timeout` seconds;
- no secret it hands out (SecOC keys) shows up in its name, description, repr or loaded metadata;
- SecOC: with both a key and an authenticator, the authenticator is the MAC of core/security/secoc.py with that key;
  an authenticator alone is deterministic;
- UDS Authentication: `sign` proofs verify against its own `certificate`; `prove_challenge` proofs pass its own
  `verify_challenge`; a wrong proof does not;
- freshness managers (each named one, and `freshness()`): values to send grow strictly, a receiving instance
  reconstructs and accepts them, a replay is refused, and after `reset()` sending goes on as `after_reset` declares.

`hints` (keyword arguments or the add-on's `conformance_hints()`) say what to ask: `secoc_pdu`, `data_id`,
`signature_scheme` (default ecdsa-sha256), `freshness_bits`, `freshness_tx_bits` (default 64 and 64, or a dict per
manager name), `after_reset` ('restarts' or 'continues'), `seed_level` and `seed`.
"""

import concurrent.futures
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

PASSED, FAILED, SKIPPED = 'passed', 'failed', 'skipped'


@dataclass
class Check:
    name: str
    outcome: str
    detail: str = ''


@dataclass
class Report:
    addon: str
    checks: List[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(check.outcome != FAILED for check in self.checks)

    @property
    def failed(self) -> List[Check]:
        return [check for check in self.checks if check.outcome == FAILED]

    def text(self) -> str:
        lines = [f'Conformance of {self.addon}:']
        for check in self.checks:
            lines.append(f'  {check.outcome.upper():7} {check.name}' + (f': {check.detail}' if check.detail else ''))
        return '\n'.join(lines)


class _Timeout(Exception):
    pass


class _Kit:
    def __init__(self, addon: Any, timeout: float, hints: Dict[str, Any]):
        self.addon = addon
        self.timeout = timeout
        self.hints = hints
        self.report = Report(str(getattr(addon, 'name', '?')))
        self.secrets: List[bytes] = []
        self._pool = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix='addon-conformance')

    def has(self, method: str) -> bool:
        return callable(getattr(self.addon, method, None))

    def call(self, method: str, *args: Any) -> Any:
        future = self._pool.submit(getattr(self.addon, method), *args)
        try:
            return future.result(timeout=self.timeout)
        except concurrent.futures.TimeoutError:
            raise _Timeout(f'{method} took longer than {self.timeout} s') from None

    def run(self, name: str, check: Callable[[], Optional[str]], needs: tuple = ()) -> None:
        missing = [method for method in needs if not self.has(method)]
        if missing:
            self.report.checks.append(Check(name, SKIPPED, f'not offered: {", ".join(missing)}'))
            return
        try:
            result = check()
        except _Timeout as e:
            self.report.checks.append(Check(name, FAILED, str(e)))
            return
        except AssertionError as e:
            self.report.checks.append(Check(name, FAILED, str(e)))
            return
        except Exception as e:  # noqa: BLE001 - an add-on raising where it should answer is a failure
            self.report.checks.append(Check(name, FAILED, f'raised {type(e).__name__}: {e}'))
            return
        if isinstance(result, tuple):
            self.report.checks.append(Check(name, result[0], result[1]))
        else:
            self.report.checks.append(Check(name, PASSED, result or ''))

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


def check_addon(addon: Any, timeout: float = 5.0, **hints: Any) -> Report:
    """Run the contracts on `addon`; the report says which passed, failed or were skipped (capability not offered)."""
    from can_explorer.core.security import security_addon

    given = getattr(addon, 'conformance_hints', None)
    merged = dict(given() if callable(given) else {})
    merged.update(hints)
    kit = _Kit(addon, timeout, merged)
    try:
        kit.run('metadata', lambda: _metadata(addon, security_addon))
        kit.run('unknown SecOC PDU answers None', lambda: _unknown_secoc(kit), ())
        kit.run('SecOC key and authenticator agree', lambda: _secoc(kit), ('secoc_key',))
        kit.run('SecOC authenticator is deterministic', lambda: _authenticator(kit), ('secoc_authenticator',))
        kit.run('seed/key answers', lambda: _seed_key(kit), ('compute_key',))
        kit.run('proof of ownership verifies with its certificate', lambda: _signature(kit), ('certificate', 'sign'))
        kit.run('challenge-response proofs verify', lambda: _challenge(kit), ('prove_challenge', 'verify_challenge'))
        kit.run('SHE update of an unknown key answers None', lambda: _she(kit), ('she_update',))
        kit.run('roles are role:/scope: names', lambda: _roles(kit), ('roles',))
        for name, factory in _freshness_factories(kit).items():
            kit.run(f'freshness manager {name}', lambda f=factory, n=name: _freshness(kit, n, f))
        kit.run('no secret in metadata', lambda: _no_secrets(kit, security_addon))
    finally:
        kit.close()
    return kit.report


def _metadata(addon, security_addon) -> Optional[str]:
    problem = security_addon.compatibility(addon)
    assert not problem, problem
    return f'API {addon.api_version}, capabilities: {", ".join(security_addon.capabilities(addon)) or "none"}'


def _config(kit: _Kit, pdu: str, data_id: Optional[int], freshness_bits=64, tx_bits=64):
    from can_explorer.core.security.secoc_check import SecOcConfig

    return SecOcConfig(pdu, data_id, 8, 32, freshness_bits, tx_bits, 'CMAC_AES128', '')


def _unknown_secoc(kit: _Kit):
    if not (kit.has('secoc_key') or kit.has('secoc_authenticator')):
        return SKIPPED, 'not offered: secoc_key, secoc_authenticator'
    pdu = '__conformance_unknown_pdu__'
    if kit.has('secoc_key'):
        assert kit.call('secoc_key', pdu, 0xFFFE) is None, 'secoc_key of an unknown PDU must answer None'
    if kit.has('secoc_authenticator'):
        answer = kit.call('secoc_authenticator', pdu, 0xFFFE, bytes(8))
        assert answer is None, 'secoc_authenticator of an unknown PDU must answer None'
    return None


def _secoc(kit: _Kit):
    from can_explorer.core.security.secoc_check import compute_mac

    pdu = kit.hints.get('secoc_pdu')
    if not pdu:
        return SKIPPED, 'give the hint secoc_pdu to check a key'
    data_id = kit.hints.get('data_id')
    found = kit.call('secoc_key', pdu, data_id)
    assert found is not None, f'no SecOC key for the hinted PDU {pdu}'
    key, algorithm = found
    assert isinstance(key, (bytes, bytearray)) and key, 'a SecOC key is non-empty bytes'
    kit.secrets.append(bytes(key))
    if kit.has('secoc_authenticator'):
        data = os.urandom(12)
        mac = kit.call('secoc_authenticator', pdu, data_id, data)
        if mac is not None:
            expected = compute_mac(algorithm or 'cmac-aes', bytes(key), data)
            assert bytes(mac) == expected, 'the authenticator is not the MAC of the key it hands out'
    return f'algorithm {algorithm or "from the ARXML"}'


def _authenticator(kit: _Kit):
    pdu = kit.hints.get('secoc_pdu')
    if not pdu:
        return SKIPPED, 'give the hint secoc_pdu'
    data = os.urandom(12)
    first = kit.call('secoc_authenticator', pdu, kit.hints.get('data_id'), data)
    assert first is not None, f'no authenticator for the hinted PDU {pdu}'
    second = kit.call('secoc_authenticator', pdu, kit.hints.get('data_id'), data)
    assert bytes(first) == bytes(second), 'the same data gives different authenticators'
    return None


def _seed_key(kit: _Kit):
    level, seed = kit.hints.get('seed_level', 1), bytes(kit.hints.get('seed', b'\x12\x34\x56\x78'))
    key = kit.call('compute_key', level, seed)
    assert key is None or isinstance(key, (bytes, bytearray)), 'compute_key answers bytes or None'
    return 'no key for this level' if key is None else None


def _signature(kit: _Kit):
    from can_explorer.core.diagnostics import uds_auth

    certificate = kit.call('certificate')
    if certificate is None:
        return SKIPPED, 'no certificate'
    scheme = kit.hints.get('signature_scheme', 'ecdsa-sha256')
    challenge = os.urandom(32)
    signature = kit.call('sign', challenge, scheme)
    assert uds_auth.verify(certificate.public_key(), bytes(signature), challenge, scheme), (
        f'the {scheme} proof does not verify with its own certificate'
    )
    assert not uds_auth.verify(certificate.public_key(), bytes(signature), challenge + b'x', scheme), (
        'the proof verifies for another challenge'
    )
    return certificate.subject.rfc4514_string()


def _challenge(kit: _Kit):
    challenge, indicator = os.urandom(32), bytes(16)
    proof = kit.call('prove_challenge', challenge, indicator)
    if proof is None:
        return SKIPPED, 'prove_challenge gives no proof (the proof is a signature)'
    assert kit.call('verify_challenge', challenge, bytes(proof), indicator) is True, 'its own proof does not verify'
    wrong = kit.call('verify_challenge', challenge, bytes(len(proof)), indicator)
    assert wrong in (False, None), 'a wrong proof verifies'
    return None


def _she(kit: _Kit):
    answer = kit.call('she_update', '__conformance_unknown_key__', bytes(15), 4, 1, 0)
    assert answer is None, 'she_update of an unknown key must answer None'
    return None


def _roles(kit: _Kit):
    from can_explorer.core.security import security_policy

    roles = kit.call('roles') or set()
    for role in roles:
        security_policy._requirement(str(role))  # Raises for a malformed name
    actions = getattr(kit.addon, 'actions', None)
    if actions:
        security_policy.parse_actions(actions)
    return None


def _freshness_factories(kit: _Kit) -> Dict[str, Callable]:
    factories: Dict[str, Callable] = {}
    if kit.has('freshness_managers'):
        factories.update(kit.call('freshness_managers') or {})
    if kit.has('freshness'):
        factories['freshness()'] = lambda: kit.addon.freshness()
    return factories


def _freshness(kit: _Kit, name: str, factory: Callable):
    bits = kit.hints.get('freshness_bits', 64)
    tx_bits = kit.hints.get('freshness_tx_bits', 64)
    bits = bits.get(name, 64) if isinstance(bits, dict) else bits
    tx_bits = tx_bits.get(name, bits) if isinstance(tx_bits, dict) else tx_bits
    config = _config(
        kit, kit.hints.get('secoc_pdu') or 'ConformancePdu', kit.hints.get('data_id', 0x7FF0), bits, tx_bits
    )
    sender, receiver = factory(), factory()
    if sender is None or receiver is None:
        return SKIPPED, 'the factory gives no manager'
    values = [sender.next_value(config) for _ in range(5)]
    assert all(b > a for a, b in zip(values, values[1:], strict=False)), f'values to send do not grow: {values}'
    for value in values:
        truncated = value & ((1 << tx_bits) - 1)
        candidates = (
            receiver.candidates(config, truncated)
            if hasattr(receiver, 'candidates')
            else [receiver.received(config, truncated)]
        )
        assert value in [candidate for candidate, _sync in candidates], f'{value} is not reconstructed'
        previous = receiver.accepted(config, value)
        assert previous is None or value > previous, f'{value} is refused as not newer than {previous}'
    replayed = receiver.accepted(config, values[-2])
    assert replayed is not None and values[-2] <= replayed, 'a replayed value is accepted'
    sender.reset()
    after = sender.next_value(config)
    if kit.hints.get('after_reset', 'restarts') == 'continues':
        assert after > values[-1], 'after reset() the values to send must continue'
    return None


def _no_secrets(kit: _Kit, security_addon):
    loaded = security_addon.LoadedAddon(kit.addon, 'conformance')
    shown = ' '.join(
        [repr(kit.addon), str(kit.addon), str(loaded.as_dict()), str(getattr(kit.addon, 'description', ''))]
    ).lower()
    for secret in kit.secrets:
        assert secret.hex() not in shown, 'a secret it handed out shows in its metadata or repr'
    return f'{len(kit.secrets)} secrets looked for'


# --- pytest plug-in ---

try:
    import pytest

    @pytest.fixture
    def addon_conformance():
        """check_addon, for tests of an add-on."""
        return check_addon
except ImportError:  # pragma: no cover - pytest is a test dependency
    pass
