# Writing a plugin

A plugin extends CANExplorer through one versioned API, `can_explorer.plugins` (API version 1.1). Users install it
as a package and enable it in **⋮ → Plugins…**; see [Plugins](../user-guide/plugins.md) for that side.

## Start from the template

```bash
uv run python -m can_explorer.plugins new acme-bus     # creates canexplorer-acme-bus/
cd canexplorer-acme-bus
uv sync --extra test
uv run pytest
```

The project (the same as `examples/plugin-template` in the repository) contains one of each common contribution:
a protocol decoder, a filtered receive listener, an MCP tool, a command palette action, a trace action, a view with a
controller and its German translation, plus tests that run the conformance kit and a tool to sign the wheel. Its example protocol (identifier
0x7F0: node, counter) is made up for the template; replace it with yours.

## The plugin object

```python
from can_explorer.plugins import Plugin, PluginContext


class AcmeBusPlugin(Plugin):
    name = 'acme-bus'
    version = '0.1.0'
    api_version = '1.1'
    description = 'ACME bus decoder and tools'

    def register(self, ctx: PluginContext) -> None:
        ctx.add_decoder(AcmeDecoder)


plugin = AcmeBusPlugin()
```

and in `pyproject.toml`:

```toml
[project.entry-points."can_explorer.plugins"]
acme-bus = "canexplorer_acme_bus:plugin"
```

The entry point names the object, a class, or a factory function returning it. Subclassing `Plugin` is optional:
any object with `name`, `version`, `api_version`, `description` and `register(ctx)` works. An optional
`unregister(ctx)` runs when the user disables the plugin, before its contributions are withdrawn.

**Add everything through `ctx`.** Never import CANExplorer's registries or patch module globals: CANExplorer could
not withdraw such changes, show them in the dialog, or check them (the conformance kit fails a plugin that does).
Import only from `can_explorer.plugins`; everything under `can_explorer.core` may change between releases.

**API versions.** `api_version` is the plugin API you built against. A plugin for a newer major version than the
running CANExplorer is refused with the reason; one for a newer minor version of the same major version loads, with a
note (it may use something this CANExplorer lacks).

## What a plugin can add

| Call | Adds |
| --- | --- |
| `ctx.add_decoder(factory, name=None)` | A protocol decoder in the protocol list and the MCP `decode_protocol` tool |
| `ctx.add_mcp_tool(name, function, description, title=None)` | An MCP tool `plugin_<plugin>_<name>`, offered when the user turns on *Expose to MCP* |
| `ctx.add_log_format(suffix, name, compressible=False, reader=None, writer=None)` | A log format for recording, export, replay and the file dialogs |
| `ctx.add_database_format(suffix, name, load, dump=None)` | A signal database format (read-only without `dump`) |
| `ctx.add_listener(callback, ids=None, error_frames=False)` | A receive listener on every connection |
| `ctx.add_view(key, title, qml, controller=None, icon='')` | A page in the PLUGINS section of the sidebar |
| `ctx.add_action(id, title, callback, shortcut='')` | A command in the command palette (Ctrl+K), with an optional shortcut |
| `ctx.add_trace_action(id, title, callback)` | An entry in the trace's context menu, run on the selected frames |
| `ctx.add_translations(directory)` | Translations of your QML texts (`.ts` or `.qm` files), following the app's language |
| `ctx.add_security_addon(addon)` | A [security add-on](../user-guide/security-addons.md) carried by the plugin |
| `ctx.settings` | The plugin's settings: a dict of JSON values, persisted at once |
| `ctx.data_dir` | A folder of the plugin's own for caches and downloads |
| `ctx.report_error(text)` | An error shown on the plugin in the dialog |

Each `add_*` returns whether it was added. A name that is taken (by a built-in, which always wins, or by another
plugin) is refused for that contribution only, with the reason shown in the dialog.

### Protocol decoders

A decoder has a `name`, `describe(msg) -> str | None` and `reset()`, like the built-in ones in
`can_explorer/core/protocols/`. It runs for **every frame**, so keep it cheap. Return `None` for frames that are not
yours; never raise. If it raises anyway, CANExplorer switches that decoder off for the session and records the error
once on your plugin, instead of breaking the trace.

### MCP tools

The function's parameters, with type hints, become the tool's input schema; it returns JSON-like data (a dict or a
list). Write the description for the agent: what the tool does, when to use it, and whether it sends anything on
the bus. Tools run on the event loop: return quickly, or make the function `async`.

A tool that puts requests on the bus (through [`ctx.diagnostics`](#diagnostic-requests)) declares its permission
tier, like the built-in tools, and is only offered by a server started with that tier or a higher one:

```python
ctx.add_mcp_tool('auto_scan', self.auto_scan, description='…', tier='diagnostics')  # reads: --allow-diagnostics
ctx.add_mcp_tool('write_coding', self.write_coding, description='…', tier='control')  # changes the ECU
```

Without `tier` a tool is read-only and must not send anything. Tiers need API 1.1.

### Log formats

Give the python-can reader and writer classes (`can.io.MessageReader` / `can.io.MessageWriter` subclasses), or
declare python-can's own entry points `can.io.message_reader` / `can.io.message_writer` in your package and only the
name with `add_log_format`. `compressible=True` lets text formats be gzip compressed (`.xyz.gz`).

### Database formats

`load(path)` returns a cantools `Database` (or `(database, warnings)`); `dump(database, path)` writes one and may
return a list of warnings. A format without `dump` is read-only: it can be opened, decoded and converted from, and
is never written back in place.

### Receive listeners

`callback(msg)` runs on the event loop for the received and transmitted frames of every connection, including ones
opened later. **Pass `ids=`** (or `error_frames=True`) when only some frames matter: the other frames then cost
nothing. An unfiltered listener needs a `can.Message` for every frame and is marked in the Plugins dialog as
receiving every frame. Do not start your own per-frame threads: under the GIL that was measured slower, not faster.

### Views and actions

`qml` is a QML file inside your package. It can `import CanExplorer 1.0` and use `Theme` (colours, spacing), so it
follows the theme switch. `controller` is a factory returning a `QObject`; CANExplorer builds it on first use and
sets it as the view's `controller` property (declare `property var controller: null` in the root item). Import
PyQt6 only inside that factory: the `can-mcp` server loads the same plugin without Qt.

```qml
import QtQuick 2.15
import QtQuick.Controls 2.15
import CanExplorer 1.0

Item {
    property var controller: null
    Label { text: controller ? controller.status : ""; color: Theme.text }
}
```

A QML error shows an error page in place of the view and is recorded on the plugin; the other views keep working.

### Trace actions

`callback(messages)` gets the selected trace frames as a list of `can.Message` (every displayed frame when nothing
is selected), on the event loop. Return a string to show it in the status line under the trace, or `None`. An
exception is shown there and recorded once on your plugin. The entry is listed after the built-in entries of the
trace's right-click menu.

```python
def count_heartbeats(messages) -> str:
    count = sum(1 for msg in messages if msg.arbitration_id == 0x7F0)
    return f'{count} heartbeats in {len(messages)} frames'


ctx.add_trace_action('count', 'Count heartbeats', count_heartbeats)
```

The callback gets the whole selection at once, which can be millions of frames on a long trace: keep the work
proportional, or say in the returned text how many frames you looked at.

### Translations

`ctx.add_translations(directory)` takes a folder of Qt Linguist files named `<anything>_<language>.ts`, for example
`i18n/acme_de.ts`, or compiled `.qm` files. `.ts` files are read directly, as CANExplorer reads its own, so no
compilation step is needed. They are installed with CANExplorer's translation and follow its language setting.

Translations are looked up by **context**, the QML file name for `qsTr` texts: give your QML files names of your own
(`AcmeBusView.qml`, not `TraceView.qml`), so your translations and CANExplorer's never meet. Create and update the
`.ts` files with Qt's `lupdate` (`pyside6-lupdate HeartbeatView.qml -ts i18n/heartbeats_de.ts`) or write them by
hand, as the template does. The titles given to `add_view`, `add_action` and `add_trace_action` are plain strings
and are not translated.

### Diagnostic requests

Since API 1.1 a plugin can send diagnostic requests, over the **user's active connection** (the one selected in the
window; in `can-mcp`, the server's bus), never over a bus of its own. Its requests show in the trace like any other.

```python
from can_explorer.plugins import DiagnosticsError, KwpLink


async def read_vin(ctx):
    async with ctx.diagnostics.uds(request=0x7E0, response=0x7E8) as uds:  # UdsClient over ISO-TP
        return await uds.read_data_by_identifier(0xF190)


async def identify(ctx, address):
    async with ctx.diagnostics.kwp(KwpLink.tp20(address)) as kwp:  # KwpClient over VW TP 2.0
        return await kwp.request(bytes([0x1A, 0x9B]))
```

- `ctx.diagnostics.available` is false without a connection, while it is closed and on a replayed log;
  `unavailable_reason` says why. Check it before offering a button that sends.
- `uds()` takes `extended`, the address bytes of extended or mixed addressing (`request_address`,
  `response_address`), `timeout` and `keep_alive` (TesterPresent while the block runs). `kwp()` takes any
  `KwpLink` (TP 2.0, KWP2000 on ISO-TP, K-Line, KW1281), `timeout` and `keep_alive`. The client is closed when the
  block ends; a TP 2.0 channel is disconnected.
- **Consent.** The first request asks the user once ("acme-bus wants to send diagnostic requests on can0"); the
  answer is remembered as the plugin's *Allow diagnostic requests* switch in the Plugins dialog. In `can-mcp` the
  server's tier is the consent: `--allow-diagnostics` or higher.
- **One user per address.** Two clients of one ISO-TP pair or one TP 2.0 module break each other, so each address
  can be used by one client at a time, the built-in pages included: otherwise `TransportInUse` ("TP 2.0 module 0x09
  is in use by the TP 2.0 page").
- **Withdraw.** When the user disables the plugin, its open clients are closed under it; the running block gets
  errors from its client.
- Errors: `DiagnosticsUnavailable`, `DiagnosticsRefused` and `TransportInUse` (all `DiagnosticsError`), and the
  clients' own (`UdsError`, `KwpError`, `Tp20Error`).

Not offered (yet): opening a connection of the plugin's own, and raw frame transmission.

## Testing: the conformance kit

```python
from can_explorer.testing.plugin import check_plugin


def test_conformance():
    report = check_plugin(create_plugin())
    assert report.ok, report.text()
```

Or as a pytest plug-in (`pytest_plugins = ['can_explorer.testing.plugin']` in `conftest.py`) with the fixture
`plugin_conformance`. The kit checks the metadata and API version; runs `register()` against a recording context
and fails if anything was added behind its back; feeds every decoder a fuzzed frame set (classic, FD, extended,
remote, error frames, empty and full payloads, random data) twice with `reset()` in between; runs listeners on the
frames they asked for; checks that the MCP server can build each tool's schema; and checks formats, views,
actions, trace actions (their signature only: they are not run, as they may write files or send frames) and
translation files (names and well-formed `.ts`). `register()` gets no connection: `ctx.diagnostics.available` is
false there.

To test what a plugin sends, `can_explorer.testing.diagnostics` has simulated modules on a virtual bus: a UDS server
and VW TP 2.0 modules answering KWP2000 requests, with a `DiagnosticsAccess` that already has consent:

```python
from can_explorer.testing.diagnostics import kwp_answers, simulated_diagnostics


async def test_identification():
    async with simulated_diagnostics(tp20=(0x09,), tp20_handler=kwp_answers({0x9B: b'TEST'})) as bench:
        bench.uds_server.dids[0xF190] = b'WVWZZZ1KZ6W000001'
        async with bench.access.uds(0x7E0, 0x7E8) as uds:
            assert await uds.read_data_by_identifier(0xF190) == b'WVWZZZ1KZ6W000001'
```

Pass `bench.access` where your code expects `ctx.diagnostics`.

## Quick experiments: local folders

Without packaging, put the plugin into `<configuration>/CANExplorer/plugins/<name>/plugin.py`, defining `plugin`
(or `create_plugin()`). The folder is loaded as a package, so `plugin.py` may import sibling modules relatively
(`from .helpers import …`). Local plugins are always unsigned.

## Signing and distribution

Publish the package to PyPI or your own index, or hand out the wheel: users of packaged builds install wheels from
the dialog (pure-Python wheels only). To let users check who built it, sign the wheel:

```bash
uv build
uv run python tools/sign_wheel.py dist/canexplorer_acme_bus-0.1.0-py3-none-any.whl signer-key.pem "ACME"
```

This adds `RECORD.jws`, a signature over every file of the package, to its `.dist-info`. Users trust your public
key in the Security Manager (**Add → Add-on signer**); plugins and security add-ons share these signers.

## Rules

- **Not a sandbox.** Your plugin runs with the user's permissions; behave like it. Never send anything on the bus
  unless the user asked for it: `ctx.diagnostics` asks for consent once, but each request should still come from
  something the user did (a button, a tool call).
- **No guessed byte layouts.** For a protocol whose specification you do not have, recognise and label its frames
  and say what is not decoded, rather than inventing field layouts that people will trust.
- **Secrets are not settings.** Keys and passwords belong in the key store (or a security add-on), never in
  `ctx.settings` or `ctx.data_dir`.
