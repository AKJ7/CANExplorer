"""Roles and policy: actions mapped to roles, roles from tokens and tickets, and the guarded paths."""

import time

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from can_explorer.core.diagnostics import oem_tokens
from can_explorer.core.diagnostics.coding import CodingError, CodingRecord
from can_explorer.core.diagnostics.flashing import FlashImage, FlashJob, FlashOptions, Segment
from can_explorer.core.diagnostics.uds import UdsClient, UdsError
from can_explorer.core.security import audit, offline_tickets, security_policy, security_profiles
from can_explorer.core.security.audit import AuditLog
from can_explorer.core.security.secoc_check import SecOcConfig, SecOcError, SecOcVerifier, StaticSecOcKeys
from can_explorer.core.security.security_policy import PolicyError, PolicyRefused
from can_explorer.core.security.security_profiles import KeyServerProfile, LoadedProfile, ProfileRegistry

CONFIG = SecOcConfig('SecuredStatus', 18, 2, 28, 32, 4, 'CMAC_AES128', 'FreshnessCounter')
DOWN = 'http://127.0.0.1:9/'


def jwt(**claims):
    return offline_tickets.issue(ec.generate_private_key(ec.SECP256R1()), claims)


class Profile:
    def __init__(self, name, actions=None, roles=()):
        self.name, self.actions, self._roles = name, actions, set(roles)

    def roles(self):
        return self._roles


@pytest.fixture
def registry():
    previous = security_profiles.registry()
    profiles = ProfileRegistry()
    security_profiles.set_registry(profiles)
    yield profiles
    security_profiles.set_registry(previous)


@pytest.fixture
def audit_log(tmp_path):
    log = AuditLog(tmp_path / 'audit.jsonl')
    audit.set_log(log)
    security_policy._last_refusal.clear()
    yield log
    audit.set_log(None)


def test_action_maps():
    assert security_policy.parse_actions('') == {}
    assert security_policy.parse_actions('{"actions": {"0x2e": "eng"}}') == {'0x2E': ['role:eng']}  # Wrapped
    parsed = security_policy.parse_actions({'FLASH': 'flash', '0x2e': ['role:eng', 'scope:diag.write']})
    assert parsed == {'flash': ['role:flash'], '0x2E': ['role:eng', 'scope:diag.write']}
    for bad, message in (
        ('[1]', 'is an object'),
        ('{', 'not JSON'),
        ({'reboot': ['x']}, 'Unknown action'),
        ({'0xZZ': ['x']}, 'not a UDS service'),
        ({'flash': [1]}, 'list of roles'),
        ({'flash': ['group:x']}, 'role:<name>'),
    ):
        with pytest.raises(PolicyError, match=message):
            security_policy.parse_actions(bad)


def test_roles_from_claims():
    claims = security_policy.jwt_claims(jwt(roles=['flash'], scope='diag.read diag.write', sub='tech'))
    assert claims['sub'] == 'tech'
    assert security_policy.roles_from_claims(claims) == {'role:flash', 'scope:diag.read', 'scope:diag.write'}
    nested = {'realm_access': {'roles': ['coding']}, 'scp': ['a']}
    assert security_policy.roles_from_claims(nested, 'realm_access.roles') == {'role:coding', 'scope:a'}
    assert security_policy.jwt_claims('opaque-token') == {} and security_policy.jwt_claims('a.!!.c') == {}


def test_allowed(registry):
    assert security_policy.allowed('flash') == (True, '')  # No map: nothing restricted
    registry.add(LoadedProfile(Profile('OEM', {'flash': ['role:flash'], '0x2E': ['scope:diag.write']}), 'file'))
    permitted, reason = security_policy.allowed('flash')
    assert not permitted
    assert reason == 'flash is not allowed: OEM requires role:flash (no roles known: sign in or fetch a ticket)'
    assert security_policy.allowed('coding') == (True, '')  # Not mapped
    registry.add(LoadedProfile(Profile('Other', {'flash': ['role:flash']}, ['role:flash']), 'file'))
    assert security_policy.allowed('flash') == (True, '')  # One profile allowing it is enough…
    assert not security_policy.allowed('flash', {'profile': 'OEM'})[0]  # …unless the caller names its profile
    assert not security_policy.allowed('0x2e')[0]
    assert security_policy.mapped_actions() == {
        'OEM': {'flash': ['role:flash'], '0x2E': ['scope:diag.write']},
        'Other': {'flash': ['role:flash']},
    }


def test_key_server_roles_from_its_token_and_tickets(registry, tmp_path):
    token = jwt(roles=['engineering'], scope='diag.write')
    profile = KeyServerProfile('Server', DOWN, token, actions='{"0x2E": ["role:engineering"], "flash": ["flash"]}')
    registry.add(LoadedProfile(profile, 'key server Server'))
    assert profile.roles() == {'role:engineering', 'scope:diag.write'}
    assert security_policy.allowed('0x2E') == (True, '')
    assert not security_policy.allowed('flash')[0]

    class Wallet:  # Offline tickets carry roles too
        def tickets(self, server):
            return [offline_tickets.Ticket('T', server, '', '', 0, time.time() + 3600, roles=['flash'])]

    with_ticket = KeyServerProfile('Ticketed', DOWN, '', tickets=Wallet(), actions={'flash': ['flash']})
    assert with_ticket.roles() == {'role:flash'}
    assert security_policy.allowed('flash', {'profile': 'Ticketed'}, registry=_only(with_ticket)) == (True, '')
    with pytest.raises(security_profiles.SecurityProfileError, match='Unknown action'):
        KeyServerProfile('Bad', DOWN, '', actions={'reboot': ['x']})


def _only(profile):
    registry = ProfileRegistry()
    registry.add(LoadedProfile(profile, 'x'))
    return registry


class Recorder:
    def __init__(self):
        self.sent = []

    async def send(self, payload):
        self.sent.append(bytes(payload))

    async def receive(self, timeout=None):
        return bytes([self.sent[-1][0] + 0x40]) + self.sent[-1][1:3]


async def test_guarded_paths_refuse_and_log(registry, audit_log):
    registry.add(
        LoadedProfile(
            Profile(
                'OEM',
                {
                    '0x2E': ['role:eng'],
                    'flash': ['role:flash'],
                    'coding': ['role:coding'],
                    'secoc-send': ['role:secoc'],
                    'gateway-unlock': ['role:sgw'],
                },
                ['role:other'],
            ),
            'file',
        )
    )
    transport = Recorder()
    client = UdsClient(transport)
    with pytest.raises(UdsError, match=r'0x2E is not allowed: OEM requires role:eng'):
        await client.write_data_by_identifier(0xF190, b'VIN')
    assert transport.sent == []  # Never sent
    assert await client.read_data_by_identifier(0xF190) == b''  # Other services pass
    job = FlashJob(FlashImage([Segment(0, b'\x00' * 16)]), FlashOptions())
    with pytest.raises(UdsError, match='flash is not allowed'):
        await job.run(client)
    assert job.error.startswith('flash is not allowed') and all(step.status == 'skipped' for step in job.steps)
    with pytest.raises(CodingError, match='coding is not allowed'):
        await CodingRecord('Coding', 'uds', 0x0600).write(client, b'\x01')
    verifier = SecOcVerifier(StaticSecOcKeys({'*': (bytes(16), '')}))
    for _ in range(3):  # Per frame: refused each time, recorded once
        with pytest.raises(SecOcError, match='secoc-send is not allowed'):
            verifier.secure(CONFIG, b'\x01\x02')

    class Provider:
        name, oem = 'portal', 'OEM'

        def request_token(self, request, credentials):
            raise AssertionError('not asked')

    with pytest.raises(oem_tokens.OemTokenError, match='gateway-unlock is not allowed'):
        oem_tokens.request_gateway_token(Provider(), oem_tokens.TokenRequest(vin='WVW1'), {})
    refusals = [r['details'] for r in audit_log.records() if r['action'] == 'policy refused']
    assert [r['denied'] for r in refusals] == ['0x2E', 'flash', 'coding', 'secoc-send', 'gateway-unlock']
    assert refusals[3]['pdu'] == 'SecuredStatus' and refusals[4]['vin'] == 'WVW1'
    # With the role, the same paths run
    registry.profiles[0].profile._roles = {'role:secoc', 'role:eng'}
    assert len(verifier.secure(CONFIG, b'\x01\x02')) > 2
    await client.write_data_by_identifier(0xF190, b'VIN')
    assert transport.sent[-1][:3] == b'\x2e\xf1\x90'


def test_require_raises_with_the_action(registry, audit_log):
    registry.add(LoadedProfile(Profile('OEM', {'flash': ['role:flash']}), 'file'))
    with pytest.raises(PolicyRefused) as refused:
        security_policy.require('FLASH')
    assert refused.value.action == 'flash' and 'role:flash' in refused.value.reason
