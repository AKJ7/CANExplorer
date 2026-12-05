"""Workspaces carry the security setup (core/security/security_setup.py) and report what a member lacks."""

import json
from types import SimpleNamespace

from tests.unit.core.security.test_security_setup import addon, make_store, team_store  # noqa: F401, F811 - fixture


def test_a_workspace_carries_the_setup(team_store, tmp_path, qapp):  # noqa: F811
    from can_explorer.gui import workspace

    class Manager:  # The parts of the ConnectionManager the workspace functions use
        def __init__(self, store, addons):
            self._connections = []
            self._security = SimpleNamespace(store=store, addons=addons)

    path = tmp_path / 'bench.cxw'
    workspace.save_workspace(Manager(team_store, [addon('acme', '2.1')]), path)
    saved = json.loads(path.read_text())
    assert saved['security']['key_servers'][0]['url'] == 'https://keys.example/api'
    problems = workspace.open_workspace(Manager(make_store(tmp_path / 'member.json'), []), path)
    assert problems[0] == (
        "Security: Key server 'OEM' (https://keys.example/api) is not in your key store; add it and sign in"
    )
    assert workspace.open_workspace(Manager(team_store, [addon('acme', '2.1')]), path) == []
