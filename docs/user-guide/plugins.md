# Plugins

A **plugin** is an installable Python package that extends CANExplorer: protocol decoders, log and signal
database formats, MCP tools for AI agents, receive listeners, views in the sidebar, commands in the command palette
and the trace's context menu, translations of their texts, and [security add-ons](security-addons.md). Plugins use one documented, versioned API, so a supplier, a team or the
community can add what they need without changing CANExplorer itself.

## Plugins or simulation scripts?

| | [Simulation scripts](simulation.md) | Plugins |
| --- | --- | --- |
| Written by | End users | Developers, suppliers |
| Lives in | A workspace | An installed package (or a folder of your plugin directory) |
| Runs | While a simulation runs | Whenever enabled |
| Extends | Bus behaviour: nodes, timers, handlers | The application: decoders, formats, views, tools |

To simulate an ECU or react to frames during a test, write a simulation script. To add a protocol, a file format
or a view that is there every time CANExplorer starts, use a plugin.

## Installing a plugin

Install the plugin package into CANExplorer's environment and start CANExplorer:

```bash
uv pip install canexplorer-acme-bus          # from PyPI or an index
uv pip install canexplorer_acme_bus-1.0.0-py3-none-any.whl
```

A **packaged build** (installer, AppImage, bundle) cannot install packages into itself: open **⋮ → Plugins…** and
use **Install from wheel…** instead. It unpacks a pure-Python wheel into your plugin folder
(`<configuration>/CANExplorer/plugins/site-packages`); wheels with compiled code are refused with the reason.

For a quick experiment without packaging, put a `plugin.py` into a folder of your plugin directory, e.g.
`~/.config/CANExplorer/plugins/my-plugin/plugin.py` on Linux (`%APPDATA%\CANExplorer\plugins\…` on Windows,
`~/Library/Application Support/CANExplorer/plugins/…` on macOS). **Open plugin folder** in the dialog opens it.
See [Writing a plugin](../development/writing-a-plugin.md).

## Enabling and disabling

**⋮ → Plugins…** (or *Plugins* in the command palette, Ctrl+K) lists every plugin found:

- its name, version, description and plugin API version;
- where it came from: the package and the installer that put it there, or the local folder;
- its signature state: *signed by …*, *unsigned*, *invalid signature* (files changed after installation, or signed
  for other files) or *untrusted signer*;
- its state: *loaded*, *disabled*, *refused* (for example built for a newer plugin API, or unsigned while *Signed
  plugins only* is on) or *broken* (it failed to import or to register), with the reason;
- what it adds (decoders, formats, tools, listeners, views, commands, trace actions, translations) and the errors
  it has raised since.

**A newly found plugin is disabled.** Turn on its switch to load it at once: its decoders join the protocol list,
its formats the file dialogs, its views the **PLUGINS** section of the sidebar, its trace actions the end of the
trace's right-click menu. Turning it off withdraws all of that
at once; its code stays in memory until the next start. The choice is remembered, and the `can-mcp` server follows
it too.

A plugin that receives **every frame** (an unfiltered listener) is marked: it may slow down busy buses.

## Trace actions

A plugin can add entries to the trace's right-click menu, below a separator after the built-in entries. Such an
entry works on the **selected rows** (on every displayed frame when nothing is selected), like *Export* does; what
it reports appears in the status line under the trace. An entry that fails shows the error there and on its plugin
in the dialog.

## Languages

A plugin can bring translations of its own texts. They follow the interface language you choose in the settings,
like CANExplorer's own texts; a plugin without a translation for your language shows its texts in English. Enabling
or disabling a plugin updates its texts at once.

## Trust

A plugin runs inside CANExplorer with your permissions, like any program you install. It is **not** sandboxed (an
isolated plugin would have to pass every frame between processes, which is far too slow for live decoding).
Enable only plugins you trust.

What CANExplorer gives you to decide:

- **Provenance**: the package, its version and the installer are shown for each plugin.
- **Signatures**: a vendor can sign its wheel. Trust the vendor's public key in the
  [Security Manager](security-manager.md) (**Add → Add-on signer**, the same signers as security add-ons) and the
  dialog shows the plugin as *signed by* that name. The signature covers every file of the installed package.
- **Signed plugins only**: refuses every plugin that is not signed by a trusted signer (off by default).
- **Opt-in**: nothing found is loaded until you enable it.

## When something goes wrong

A plugin that fails to import, fails in `register()` or is built for a newer major plugin API is listed with the
reason and the application continues. A decoder or listener that raises an exception while frames arrive is switched
off for the session and the error is shown on its plugin, once; the trace keeps going. A view whose QML does not
load shows an error page in its place, and the other views keep working.

To find out whether a plugin causes a problem, start CANExplorer with `canexplorer --no-plugins` (load none) or
`canexplorer --plugins-only=NAME` (load only that one); see the [command line](../reference/command-line.md). The
system report (**⋮ → Copy System Report**) and `canexplorer --check-interfaces` list every plugin with its version,
origin and state, for bug reports.

## Plugins and AI agents (MCP)

A plugin's protocol decoders are available to the [MCP](mcp.md) `decode_protocol` tool as soon as the plugin is
loaded. A plugin's own MCP tools are offered to agents only when you turn on **Expose to MCP** for that plugin, as
`plugin_<plugin>_<tool>`, from the next start of the server. A tool that sends requests on the bus has a
permission tier like the built-in tools, and is offered only by a server started with that tier (`--allow-diagnostics`
for reads, `--allow-control` for changes). The MCP tool `list_plugins` returns what the dialog shows.

## Plugins that send diagnostic requests

Some plugins (a VW-group diagnostics plugin, for example) send diagnostic requests to the modules of a car. They
always use the connection selected in the window, and their requests show in the trace like those of the built-in
pages. The first time a plugin wants to send, CANExplorer asks: "*plugin* wants to send diagnostic requests on
*can0*". Your answer is kept as the plugin's **Allow diagnostic requests** switch in the Plugins dialog; turn it off
there to be asked again (and to close the plugin's open channels). Nothing is sent while you replay a log.

One module address is used by one page or plugin at a time: while the TP 2.0 page has a channel to a module open, a
plugin gets "in use by the TP 2.0 page" for that module.

## Settings and data

A plugin keeps its settings with CANExplorer's plugin settings (`plugins.json` in the configuration directory, next
to the enabled list) and its caches in a folder of its own under `plugin-data`. Plugins never store secrets there;
keys belong in the [key store](security-manager.md).
