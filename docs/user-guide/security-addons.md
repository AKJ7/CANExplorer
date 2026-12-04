# Security add-ons

A **security add-on** is an installable Python package that brings everything manufacturer specific to the
[Security Manager](security-manager.md): SecOC keys, authenticators and freshness managers, seed/key algorithms, UDS
Authentication certificates and proofs, session keys, OEM portal tokens and gateway unlocks, roles for the
[action policy](security-manager.md#roles-and-action-policy), image signature containers and SHE key provisioning.
CANExplorer ships the building blocks and the standards; an add-on carries the recipes and secrets of one
manufacturer, supplier or workshop chain, so nothing proprietary has to be guessed or built into CANExplorer.

## Installing and checking add-ons

Install the add-on package into CANExplorer's environment (e.g. `uv pip install oem_security_addon-1.0.0.whl`) and
start CANExplorer. **Security add-ons** in the Security Manager lists each add-on with its vendor, version, the
add-on API version, its capabilities and — in its tooltip — the package it came from and the installer that put it
there. An add-on that cannot be loaded is listed with the reason (for example a newer API version than this
CANExplorer supports). The MCP tool `security_addons` returns the same list.

Loading an add-on runs its code with your permissions. **Signed only** loads only add-ons signed by a key you trust:
**Trust Signer…** adds the vendor's public key (PEM public key or certificate, Ed25519 or ECDSA P-256) as an
*Add-on signer* entry. The signature covers every file of the package as installed (a file changed afterwards
breaks it). Each add-on shows its signature state: *signed by …*, *unsigned*, *signature invalid* (changed files,
or signed for other files) or *signature untrusted* (a key you do not trust). This is about provenance — who built
the package — not a sandbox.

## Writing a security add-on

Start from the template in `examples/security-addon-template` of the CANExplorer repository: a package with the
entry point, a reference add-on implementing every capability with test keys, tests running the conformance kit,
a CI workflow and a tool to sign the wheel. Copy it, rename the package, replace the test keys with your own
sources, and keep the tests passing.

The package registers the add-on in the entry point group `can_explorer.security_addons` (the object, a class, or a
factory function returning it):

```toml
[project.entry-points."can_explorer.security_addons"]
oem = "oem_security_addon:create_addon"
```

An add-on has four attributes, and any of the methods below; the methods it lacks are simply not offered:

```python
class OemAddon:
    name = 'OEM security'
    vendor = 'OEM Ltd'
    version = '2.3.0'
    api_version = '1.0'  # The add-on API it was built against
    description = 'Keys and recipes of the OEM networks'

    # SecOC — called for every secured frame: never wait for the network here
    def secoc_key(self, pdu, data_id): ...  # (key, 'cmac-aes' | 'hmac-sha256' | '') or None
    def secoc_authenticator(self, pdu, data_id, data): ...  # The full MAC, made elsewhere (an HSM), or None
    def freshness_managers(self): ...  # {'oem-fv': factory}: chosen per PDU in the dialog
    def freshness(self): ...  # A manager replacing the user's choice for all PDUs

    # Diagnostics — may block (called off the event loop); honour a timeout
    def compute_key(self, level, seed): ...  # Seed/key, or None for levels it does not know
    def certificate(self): ...  # UDS Authentication (0x29) tester certificate
    def sign(self, data, scheme): ...  # Proof of ownership; also signs flash images
    def prove_challenge(self, challenge, algorithm_indicator): ...
    def verify_challenge(self, challenge, proof, algorithm_indicator): ...
    def session_provider(self, context): ...  # Secured data transmission (0x84) with a session key

    # OEM right-to-repair portals
    oem = 'OEM'

    def request_token(self, request, credentials): ...  # An OemToken for a vehicle
    def gateway_unlock(self, token): ...  # How the token is presented (GatewayUnlock), or None

    # Action policy
    actions = {'flash': ['role:flash']}

    def roles(self): ...  # {'role:flash', 'scope:diag.write'}

    # Flashing and provisioning
    def image_container(self, image, signature): ...  # The signature in the OEM's container, or None
    def she_update(self, key, uid, slot, auth_slot, flags): ...  # SHE M1–M5 for one of its keys, or None
```

The methods' arguments and answers are those of [security profiles](security-manager.md#writing-a-profile) and the
modules named in `can_explorer/core/security/security_addon.py`, which documents the API.

**Versions.** `api_version` is MAJOR.MINOR. CANExplorer refuses an add-on with a newer major version than it
supports and says which one it supports; a newer minor version loads (methods it does not know are not called).
This version of CANExplorer provides add-on API **1.0**.

**Threading.** `secoc_authenticator` and the freshness managers run for every secured frame on the receive path: keep
what they need in memory and never wait for a network or a token there (fetch ahead, e.g. when the add-on is created).
All other methods may block — CANExplorer calls them on its key server pool, not on the event loop — but should give
up after a few seconds.

**Answers.** Answer `None` for a request you have no answer for (an unknown PDU, a seed/key level you do not know);
CANExplorer then asks the next profile. Raise only for real failures, with a message the user can act on.

**Secrets.** Never put a secret in `name`, `description`, `repr`, an exception or a log message. CANExplorer keeps
what an add-on hands out in memory only and never writes it to the audit log, the trace or MCP answers.

**Lifecycle.** CANExplorer creates the add-on once at start (and again when **Signed only** changes). Do the slow
work — signing in, fetching keys — lazily or in the background, not in the constructor's critical path.

## The conformance kit

`can_explorer.testing.security_addon` checks an add-on against the contracts CANExplorer relies on:

```python
from oem_security_addon import create_addon
from can_explorer.testing.security_addon import check_addon


def test_conformance():
    report = check_addon(create_addon(), secoc_pdu='SecuredStatus')
    assert report.ok, report.text()
```

(Or add `pytest_plugins = ['can_explorer.testing.security_addon']` to `conftest.py` and use the fixture
`addon_conformance`.) It checks:

- the metadata and a supported API version;
- that unknown requests answer `None` instead of raising (an unknown SecOC PDU, an unknown SHE key);
- that every call returns within the timeout (5 s unless given);
- that SecOC authenticators are the MAC of the key it hands out (CMAC/AES or HMAC-SHA-256), and deterministic;
- that `sign` proofs verify with its own certificate, and `prove_challenge` proofs with its own `verify_challenge`
  (and a wrong proof does not);
- that each freshness manager sends growing values, that a receiving instance reconstructs and accepts them and
  refuses a replay, and that sending goes on after `reset()`;
- that roles are `role:`/`scope:` names and the action map is valid;
- that no SecOC key it handed out appears in its metadata or `repr`.

Each check passes, fails (with the reason) or is skipped when the capability is not offered. An add-on can say what
to ask for with `conformance_hints()` (`secoc_pdu`, `data_id`, `signature_scheme`, `freshness_bits`,
`freshness_tx_bits`, `after_reset`, `seed_level`, `seed`) or as keyword arguments of `check_addon`.

## Signing an add-on

`tools/sign_wheel.py` of the template adds a signature to a built wheel:

```bash
uv build
python tools/sign_wheel.py dist/oem_security_addon-2.3.0-py3-none-any.whl signer-key.pem "OEM Ltd"
```

The signature is `RECORD.jws` in the wheel's `.dist-info` (the name the wheel format reserves for signatures of
RECORD): a JWS (ES256 or EdDSA) over the SHA-256 of the package's manifest — its RECORD lines without the
`.dist-info` files, sorted. Give users the public key to trust with **Trust Signer…**.

## Older plug-in mechanisms

[Security profile](security-manager.md#writing-a-profile) files, and the entry point groups
`can_explorer.security_profiles` and `can_explorer.oem_token_providers`, keep working. They are **deprecated** for
new work: an add-on covers both, has a version, provenance and a conformance kit.
