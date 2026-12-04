"""A reference CANExplorer security add-on: every capability of the add-on API, with test keys made when it starts.

Copy this package to start your own: keep the entry point in pyproject.toml, replace the test keys by your secrets
(a key server, an HSM, a token), keep tests/test_conformance.py passing. Everything manufacturer specific lives
here, never in CANExplorer.

Rules (see "Writing a security add-on" in the CANExplorer user guide):
- `secoc_authenticator` and the freshness managers run for every secured frame: never wait for the network there.
  The other methods may block (CANExplorer calls them off its event loop) but should honour a timeout.
- Answer None for requests you have no answer for; raise only for real failures.
- Never put secrets in name, description, repr, exceptions or logs.
"""

import hashlib
import hmac
import os
import time
from typing import Dict, Optional, Set, Tuple

from can_explorer.core.diagnostics import uds_auth
from can_explorer.core.diagnostics.oem_tokens import GatewayUnlock, OemToken, TokenRequest
from can_explorer.core.diagnostics.uds_secured import MacProvider
from can_explorer.core.security import she
from can_explorer.core.security.secoc import cmac_aes
from can_explorer.core.security.secoc_check import CounterFreshness
from can_explorer.core.security.test_pki import generate_key, issue
from can_explorer.core.security.test_pki import _name as certificate_name

CONTAINER_MAGIC = b'EXSG'  # The example's signature container: magic | 2-byte length | signature


class ExampleAddon:
    name = 'Example add-on'
    vendor = 'Example Automotive'
    version = '1.0.0'
    api_version = '1.0'
    description = 'Reference add-on: test keys generated at start, for trying out and as a template'
    oem = 'Example'

    # Action policy: flashing needs the role "flash" (see roles())
    actions = {'flash': ['role:flash']}

    def __init__(self) -> None:
        self._secoc_keys: Dict[str, bytes] = {'SecuredStatus': os.urandom(16)}
        self._auth_key = os.urandom(32)
        self._she_keys: Dict[str, bytes] = {'MASTER_ECU_KEY': os.urandom(16), 'SECOC_KEY_1': os.urandom(16)}
        self._she_counters: Dict[Tuple[bytes, int], int] = {}
        ca_key = generate_key('ec-p256')
        self._ca = issue(certificate_name('Example CA', 'Example Automotive'), ca_key, None, ca_key, 30, ca=True)
        self._tester_key = generate_key('ec-p256')
        self._tester = issue(
            certificate_name('Example tester', 'Example Automotive'), self._tester_key, self._ca, ca_key, 1
        )

    def __repr__(self) -> str:  # Never the keys
        return f'ExampleAddon({self.version})'

    def conformance_hints(self) -> dict:
        """What the conformance kit should ask for."""
        return {'secoc_pdu': 'SecuredStatus', 'data_id': 0x12, 'signature_scheme': 'ecdsa-sha256'}

    # SecOC (per frame: in memory only)

    def secoc_key(self, pdu: str, data_id: Optional[int]) -> Optional[Tuple[bytes, str]]:
        key = self._secoc_keys.get(pdu)
        return (key, 'cmac-aes') if key is not None else None

    def secoc_authenticator(self, pdu: str, data_id: Optional[int], data: bytes) -> Optional[bytes]:
        key = self._secoc_keys.get(pdu)
        return cmac_aes(key, bytes(data)) if key is not None else None

    def freshness_managers(self) -> dict:
        """Named managers, chosen per PDU in the Security Manager. A real add-on supplies its OEM scheme here."""
        return {'example-counter': CounterFreshness}

    # Diagnostics

    def compute_key(self, level: int, seed: bytes) -> Optional[bytes]:
        if level not in (1, 3):
            return None
        return hmac.new(self._auth_key, bytes([level]) + bytes(seed), hashlib.sha256).digest()[: len(seed)]

    def certificate(self):
        return self._tester

    def sign(self, data: bytes, scheme: str) -> bytes:
        return uds_auth.sign(self._tester_key, bytes(data), scheme)

    def prove_challenge(self, challenge: bytes, algorithm_indicator: bytes) -> Optional[bytes]:
        return uds_auth.proof_mac(self._auth_key, bytes(challenge), 'hmac-sha256')

    def verify_challenge(self, challenge: bytes, proof: bytes, algorithm_indicator: bytes) -> Optional[bool]:
        expected = uds_auth.proof_mac(self._auth_key, bytes(challenge), 'hmac-sha256')
        return hmac.compare_digest(expected, bytes(proof))

    def session_provider(self, context):
        """The session key: here an HMAC of the shared key and the session key information (an example scheme)."""
        key = hmac.new(self._auth_key, bytes(context.session_key_info), hashlib.sha256).digest()
        return MacProvider(key, 'hmac-sha256')

    # OEM portal

    def request_token(self, request: TokenRequest, credentials) -> OemToken:
        return OemToken(value=os.urandom(16).hex(), kind='one-time', expires_at=time.time() + 900, oem=self.oem)

    def gateway_unlock(self, token: OemToken) -> Optional[GatewayUnlock]:
        return GatewayUnlock(0x29, lambda t: bytes.fromhex(t.value), 'Example: the token as a 0x29 parameter')

    # Policy

    def roles(self) -> Set[str]:
        return {'role:flash'}

    # Flashing and provisioning

    def image_container(self, image, signature) -> Optional[bytes]:
        raw = bytes(signature.signature)
        return CONTAINER_MAGIC + len(raw).to_bytes(2, 'big') + raw

    def she_update(self, key: str, uid: bytes, slot: int, auth_slot: int, flags: int = 0):
        if key not in self._she_keys:
            return None
        counter = self._she_counters.get((bytes(uid), slot), 0) + 1
        self._she_counters[(bytes(uid), slot)] = counter
        auth_key = self._she_keys['MASTER_ECU_KEY'] if auth_slot == she.MASTER_ECU_KEY else self._she_keys[key]
        return she.update_messages(auth_key, self._she_keys[key], uid, slot, auth_slot, counter, flags)


def create_addon() -> ExampleAddon:
    return ExampleAddon()
