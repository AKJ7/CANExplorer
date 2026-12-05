# Measurement setup

The **Measurement setup** tool in the sidebar is one picture of how frames flow through all open connections. It shows
and changes the settings that exist elsewhere; it is not a second configuration.

Each connection is a band of boxes, in four columns:

| Column | Boxes |
|---|---|
| Sends | What sends onto the bus: each [simulation](simulation.md) node, the [restbus](restbus.md), the [signal generators](stimulus-and-faults.md), the NM node, periodic frames of the [transmit panel](transmitting.md), and the [gateway](bus-gateway.md) rules forwarding to this connection (with a line from their source connection) |
| Bus | The bus or the playback of a log file |
| Filters and recordings | The [display filter](filters.md) of the trace, the main recording and further recordings with their own filters and triggers |
| Views | The trace, overview, signals, state tracker and dashboard, behind the display filter |

A box with a solid frame and a filled mark is running (connected, recording, enabled); the lines between running boxes
are solid, the others dashed.

## Changing the setup

| On a box | |
|---|---|
| Its name | Opens its settings: the connection's view, the simulation, restbus or stimulus page, the gateway, the record dialog |
| ▶ / ■ | Connects or disconnects a bus; starts or stops a recording, the simulation, the restbus, the generators; switches a gateway rule on or off |
| ⚲ | Edits a filter: the display filter (the same as the trace's filter field) or a recording's filter; ++enter++ applies it |
| + (on a bus) | Adds a recording with its own filter and trigger |
| ✕ | Removes a recording |

Starting the main recording asks for a file, as **Record…** does.

## Several recordings at once

A connection can record into several files at the same time, each with its own [filter](filters.md), trigger and
splitting, next to the main recording: for instance everything into one file and only the engine identifiers
(`100-1FF`) into another, or a [triggered recording](recording-and-replay.md#triggered-recording) of the diagnostic
traffic around each negative response.

**+** on a bus opens the record dialog with a name and a filter. The recording starts at once when the connection is
open; ▶ and ■ start and stop it later. Starting it again does not overwrite the previous file: it records into
`engine_2.blf`, `engine_3.blf`, … Changing the filter of a running recording applies to the next frames.

The recordings are saved in the [workspace](workspaces.md), stopped: they are started on purpose.
