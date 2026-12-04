# Example CANExplorer security add-on

A template and reference for a CANExplorer **security add-on**: one installable package with everything
manufacturer specific — SecOC keys, authenticators and freshness managers, seed/key, UDS Authentication certificates
and proofs, session keys, OEM portal tokens and gateway unlocks, roles for the action policy, image signature
containers and SHE key provisioning.

This example implements every capability with test keys generated when it starts. Copy the folder, rename the
package, replace the test keys by your own sources (a key server, an HSM, a token) and keep the conformance test
passing.

```bash
uv venv && uv pip install -e ".[test]"
uv run pytest -q          # The CANExplorer conformance kit and the capability tests
uv build                  # dist/*.whl, to install next to CANExplorer: uv pip install dist/*.whl
```

After installing it into CANExplorer's environment, the add-on appears under **Security add-ons** in the Security
Manager with its capabilities, vendor, version and where it came from.

- `src/example_security_addon/__init__.py` — the add-on (`create_addon()` is the entry point).
- `tests/test_conformance.py` — runs `can_explorer.testing.security_addon.check_addon`.
- `tools/sign_wheel.py` — signs the built wheel (`RECORD.jws`) so users can require add-ons from trusted signers.
- `.github/workflows/tests.yml` — CI running the tests.

See *Writing a security add-on* in the CANExplorer user guide for the API, the threading rules and the rules for
secrets.
