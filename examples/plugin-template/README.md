# canexplorer-example

A CANExplorer plugin, created from the plugin template. It shows one of each common contribution:

| Contribution | Where it appears |
| --- | --- |
| Protocol decoder "Example heartbeat" | The protocol list of a connection, and the MCP `decode_protocol` tool |
| Receive listener (identifier 0x7F0 only) | Counts heartbeats on every connection |
| MCP tool `heartbeat_count` | As `plugin_example_heartbeat_count`, once *Expose to MCP* is on |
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
