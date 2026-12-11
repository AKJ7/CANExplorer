"""`python -m can_explorer.plugins new <name>`: a plugin project from the template, with the name filled in.

The template is kept here (not read from examples/) so that it works from an installed CANExplorer.
examples/plugin-template is this template created with the name "example" (a unit test keeps the two the same).

The example protocol of the template is made up for it (identifier 0x7F0: node, counter); it is not a real
protocol, so the template never shows a guessed byte layout of a real one.
"""

import re
from pathlib import Path
from typing import Dict

API = '1.0'


class ScaffoldError(Exception):
    pass


def names(name: str) -> Dict[str, str]:
    """The placeholders for a plugin name: 'acme-bus' -> package canexplorer_acme_bus, class AcmeBusPlugin."""
    name = name.strip().lower()
    if not re.fullmatch(r'[a-z][a-z0-9_-]{0,40}', name):
        raise ScaffoldError(
            f'{name!r} is not a plugin name: start with a letter, then letters, digits, - or _ (at most 41)'
        )
    words = re.split(r'[-_]+', name)
    return {
        '__NAME__': name,
        '__DIST__': f'canexplorer-{name.replace("_", "-")}',
        '__PACKAGE__': 'canexplorer_' + '_'.join(words),
        '__CLASS__': ''.join(word.capitalize() for word in words) + 'Plugin',
        '__API__': API,
    }


PYPROJECT = """[project]
name = "__DIST__"
version = "0.1.0"
description = "A CANExplorer plugin"
requires-python = ">=3.10"
dependencies = ["canexplorer-full>=1.14"]

[project.optional-dependencies]
test = ["pytest>=8"]

# The entry point CANExplorer loads plugins from: name = "module:object"
[project.entry-points."can_explorer.plugins"]
__NAME__ = "__PACKAGE__:plugin"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/__PACKAGE__"]

[tool.pytest.ini_options]
testpaths = ["tests"]
"""

README = """# __DIST__

A CANExplorer plugin, created from the plugin template. It shows one of each common contribution:

| Contribution | Where it appears |
| --- | --- |
| Protocol decoder "Example heartbeat" | The protocol list of a connection, and the MCP `decode_protocol` tool |
| Receive listener (identifier 0x7F0 only) | Counts heartbeats on every connection |
| MCP tool `heartbeat_count` | As `plugin___PACKAGE_SHORT___heartbeat_count`, once *Expose to MCP* is on |
| Command palette action | Ctrl+K → "Plugin: Reset the heartbeat count" |
| Trace action | Right click in the trace → "Count example heartbeats" (on the selected frames) |
| View "Heartbeats" | The PLUGINS section of the sidebar |
| Translations (`i18n/heartbeats_de.ts`) | The view in German, when CANExplorer's language is Deutsch |

The example protocol (identifier 0x7F0: byte 0 the node, byte 1 a counter) is made up for the template. Replace it
with your own; do not guess the byte layout of a real protocol whose specification you do not have.

## Develop

    uv sync --extra test
    uv run pytest                      # Includes CANExplorer's plugin conformance kit

Install it next to CANExplorer (`uv pip install -e .` in CANExplorer's environment), start CANExplorer, open
⋮ → Plugins…, and enable it. A plugin that is found is disabled until you enable it.

For quick experiments without packaging, put a `plugin.py` defining `plugin` into
`<config>/CANExplorer/plugins/<name>/` (see "Writing a plugin" in the CANExplorer documentation).

## Sign (optional)

    uv build
    uv run python tools/sign_wheel.py dist/*.whl signer-key.pem "Your Company"

Users trust the matching public key in the Security Manager (Add → Add-on signer); the Plugins dialog then shows
the plugin as signed, and it loads with *Signed plugins only* on.
"""

INIT = '''"""__NAME__: a CANExplorer plugin (from the template: replace the example contributions with your own).

Everything is added through `ctx` in `register`; CANExplorer withdraws it all when the plugin is disabled.
"""

from pathlib import Path

from can_explorer.plugins import Plugin, PluginContext

from __PACKAGE__.decoder import HEARTBEAT_ID, HeartbeatDecoder

HERE = Path(__file__).parent


class __CLASS__(Plugin):
    name = '__NAME__'
    version = '0.1.0'
    api_version = '__API__'
    description = 'Template plugin: an example decoder, listener, MCP tool, actions, view and translation'

    def __init__(self) -> None:
        self.heartbeats = 0
        self.last_node = None

    def register(self, ctx: PluginContext) -> None:
        ctx.add_decoder(HeartbeatDecoder)
        # Filtered: frames with other identifiers cost nothing
        ctx.add_listener(self.on_heartbeat, ids=[HEARTBEAT_ID])
        ctx.add_mcp_tool(
            'heartbeat_count',
            self.heartbeat_count,
            description='How many example heartbeat frames (identifier 0x7F0) were received, and the last node.',
        )
        ctx.add_action('reset', 'Reset the heartbeat count', self.reset)
        ctx.add_trace_action('count', 'Count example heartbeats', self.count_in_selection)
        ctx.add_view('heartbeats', 'Heartbeats', HERE / 'HeartbeatView.qml', controller=self.create_controller)
        # Qt Linguist files <anything>_<language>.ts (or compiled .qm) for the qsTr texts of the view
        ctx.add_translations(HERE / 'i18n')

    def on_heartbeat(self, msg) -> None:
        self.heartbeats += 1
        if msg.data:
            self.last_node = msg.data[0]

    def heartbeat_count(self) -> dict:
        return {'heartbeats': self.heartbeats, 'last_node': self.last_node}

    def reset(self) -> None:
        self.heartbeats = 0
        self.last_node = None

    def count_in_selection(self, messages) -> str:
        # The selected trace frames as can.Message; the returned text is shown under the trace
        count = sum(1 for msg in messages if msg.arbitration_id == HEARTBEAT_ID and not msg.is_extended_id)
        return f'{count} example heartbeats in {len(messages)} frames'

    def create_controller(self):
        # Qt is imported only here: the MCP server loads plugins without it
        from __PACKAGE__.controller import HeartbeatController

        return HeartbeatController(self)


plugin = __CLASS__()
'''

DECODER = '''"""The example heartbeat protocol, made up for the template: identifier 0x7F0, byte 0 the node, byte 1 a counter."""

from typing import Dict, Optional

HEARTBEAT_ID = 0x7F0


class HeartbeatDecoder:
    """A protocol decoder: `describe(msg)` returns a text for frames it knows and None for every other frame (never
    raises); `reset()` forgets the state. It runs for every frame, so keep it cheap."""

    name = 'Example heartbeat'

    def __init__(self) -> None:
        self._counters: Dict[int, int] = {}

    def describe(self, msg) -> Optional[str]:
        if msg.arbitration_id != HEARTBEAT_ID or msg.is_extended_id or msg.is_error_frame or len(msg.data) < 2:
            return None
        node, counter = msg.data[0], msg.data[1]
        previous = self._counters.get(node)
        self._counters[node] = counter
        lost = previous is not None and counter != (previous + 1) % 256
        return f'Heartbeat node {node} #{counter}' + (' (counter jumped)' if lost else '')

    def reset(self) -> None:
        self._counters.clear()
'''

CONTROLLER = '''"""The view's controller: a QObject the GUI creates and sets as the view's `controller` property."""

from PyQt6.QtCore import QObject, QTimer, pyqtProperty, pyqtSignal, pyqtSlot


class HeartbeatController(QObject):
    changed = pyqtSignal()

    def __init__(self, plugin, parent=None) -> None:
        super().__init__(parent)
        self._plugin = plugin
        self._seen = -1
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(500)

    def _poll(self) -> None:
        if self._plugin.heartbeats != self._seen:
            self._seen = self._plugin.heartbeats
            self.changed.emit()

    @pyqtProperty(int, notify=changed)
    def heartbeats(self) -> int:
        return self._plugin.heartbeats

    @pyqtProperty(str, notify=changed)
    def last_node(self) -> str:
        return '' if self._plugin.last_node is None else str(self._plugin.last_node)

    @pyqtSlot()
    def reset(self) -> None:
        self._plugin.reset()
        self._poll()
'''

VIEW = """import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0

// A plugin view: imports CanExplorer and uses Theme, so it follows the theme switch. CanExplorer sets `controller`.
Item {
    id: root
    property var controller: null

    ColumnLayout {
        anchors.left: parent.left
        anchors.top: parent.top
        spacing: Theme.spacing

        Label {
            text: qsTr("Example heartbeats received: %1").arg(root.controller ? root.controller.heartbeats : 0)
            color: Theme.text
            font.pixelSize: 18
        }
        Label {
            text: root.controller && root.controller.last_node !== ""
                ? qsTr("Last node: %1").arg(root.controller.last_node) : qsTr("No heartbeat yet (identifier 0x7F0)")
            color: Theme.muted
        }
        Button {
            text: qsTr("Reset")
            enabled: root.controller !== null
            onClicked: root.controller.reset()
        }
    }
}
"""

TESTS = '''import can
from can_explorer.testing.plugin import check_plugin

from __PACKAGE__ import __CLASS__
from __PACKAGE__.decoder import HeartbeatDecoder


def test_conformance():
    """CANExplorer's conformance kit: metadata, register(), decoders on odd frames, MCP tool schemas, ..."""
    report = check_plugin(__CLASS__())
    assert report.ok, report.text()


def test_decoder():
    decoder = HeartbeatDecoder()
    heartbeat = can.Message(arbitration_id=0x7F0, data=[3, 7], is_extended_id=False)
    assert decoder.describe(heartbeat) == 'Heartbeat node 3 #7'
    assert decoder.describe(can.Message(arbitration_id=0x7F0, data=[3, 9], is_extended_id=False)).endswith('jumped)')
    assert decoder.describe(can.Message(arbitration_id=0x123, data=[3, 9], is_extended_id=False)) is None


def test_listener_and_tool():
    plugin = __CLASS__()
    plugin.on_heartbeat(can.Message(arbitration_id=0x7F0, data=[5, 1], is_extended_id=False))
    assert plugin.heartbeat_count() == {'heartbeats': 1, 'last_node': 5}
    plugin.reset()
    assert plugin.heartbeat_count()['heartbeats'] == 0


def test_trace_action():
    plugin = __CLASS__()
    heartbeat = can.Message(arbitration_id=0x7F0, data=[5, 1], is_extended_id=False)
    other = can.Message(arbitration_id=0x100, data=[], is_extended_id=False)
    assert plugin.count_in_selection([heartbeat, other, heartbeat]) == '2 example heartbeats in 3 frames'
'''

TRANSLATION_DE = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE TS>
<TS version="2.1" language="de">
<context>
    <name>HeartbeatView</name>
    <message>
        <source>Example heartbeats received: %1</source>
        <translation>Empfangene Beispiel-Heartbeats: %1</translation>
    </message>
    <message>
        <source>Last node: %1</source>
        <translation>Letzter Knoten: %1</translation>
    </message>
    <message>
        <source>No heartbeat yet (identifier 0x7F0)</source>
        <translation>Noch kein Heartbeat (Kennung 0x7F0)</translation>
    </message>
    <message>
        <source>Reset</source>
        <translation>Zurücksetzen</translation>
    </message>
</context>
</TS>
"""

SIGN_WHEEL = '''"""Sign a built wheel for CANExplorer's provenance check: adds RECORD.jws to its .dist-info.

    python tools/sign_wheel.py dist/__PACKAGE__-0.1.0-py3-none-any.whl signer-key.pem "Your Company"

The key is an Ed25519 or ECDSA P-256 private key (PEM, unencrypted, or give its password in PLUGIN_KEY_PASSWORD).
Users trust the matching public key in the Security Manager (Add → Add-on signer). RECORD.jws is the name the wheel
format reserves for RECORD signatures, so the signature does not need to be listed in RECORD.
"""

import os
import sys
import zipfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization

from can_explorer.core.security.package_signature import SIGNATURE_FILE, sign_manifest


def main(wheel: str, key_file: str, signer: str = '') -> None:
    password = os.environ.get('PLUGIN_KEY_PASSWORD')
    key = serialization.load_pem_private_key(Path(key_file).read_bytes(), password.encode() if password else None)
    with zipfile.ZipFile(wheel) as archive:
        record = next(name for name in archive.namelist() if name.endswith('.dist-info/RECORD'))
        if record.replace('RECORD', SIGNATURE_FILE) in archive.namelist():
            sys.exit(f'{wheel} is signed already')
        token = sign_manifest(key, archive.read(record).decode('utf-8'), signer)
    with zipfile.ZipFile(wheel, 'a', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(record.replace('RECORD', SIGNATURE_FILE), token + '\\n')
    print(f'Signed {wheel}')


if __name__ == '__main__':
    main(*sys.argv[1:4])
'''

FILES = {
    'pyproject.toml': PYPROJECT,
    'README.md': README,
    'src/__PACKAGE__/__init__.py': INIT,
    'src/__PACKAGE__/decoder.py': DECODER,
    'src/__PACKAGE__/controller.py': CONTROLLER,
    'src/__PACKAGE__/HeartbeatView.qml': VIEW,
    'src/__PACKAGE__/i18n/heartbeats_de.ts': TRANSLATION_DE,
    'tests/test_plugin.py': TESTS,
    'tools/sign_wheel.py': SIGN_WHEEL,
}


def render(name: str) -> Dict[str, str]:
    """relative path -> content of the project for `name`."""
    values = names(name)
    values['__PACKAGE_SHORT__'] = values['__PACKAGE__'].removeprefix('canexplorer_')

    def fill(text: str) -> str:
        for key in sorted(values, key=len, reverse=True):
            text = text.replace(key, values[key])
        return text

    return {fill(path): fill(content) for path, content in FILES.items()}


def create(name: str, directory: Path, folder: str = '') -> Path:
    """Write the project into `directory/<folder or distribution name>`; refuses to overwrite a non-empty folder."""
    files = render(name)
    project = Path(directory) / (folder or names(name)['__DIST__'])
    if project.exists() and any(project.iterdir()):
        raise ScaffoldError(f'{project} exists and is not empty')
    for path, content in files.items():
        target = project / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
    return project
