# State tracker

The **State tracker** view of a connection is a timing diagram: one row per item, all on the time axis of the
[signal plots](signal-plots.md), with the same cursors C1 and C2. It shows at a glance how states and events line up:
the ignition, the gear position, the engine frames, an error frame, a diagnostic request and its response.

It works live and on replayed recordings, and it is quick on long recordings of a busy bus: the rows are computed from
whole columns of frames at once, not frame by frame, and each row is drawn with at most one mark per pixel column.

## Rows

Choose a row type, its target, an optional label, and **Add row**. A row added later shows the frames of the trace so
far as well.

| Row type | Target | Drawn as |
|---|---|---|
| Signal | A database signal, `Message.Signal`; signals with a value table or of one bit are listed first | Bands labelled with the value table's names (`Off`, `Run`, `Crank`); one-bit signals as a low/high level |
| Variable | A [simulation variable](simulation.md), e.g. `ignition` | Bands or a level; texts (`'Second'`) become labelled bands |
| Condition | A [trigger condition](filters.md#conditions), e.g. `EngineData.GearPosition == Second` or `7E8 data[1] == 0x7F` | A true/false level |
| NM network | NM identifiers, by default `500-5FF` | *Awake* from an NM PDU, *Bus sleep* 2 seconds after the last one |
| Message | A database message name or a hex identifier | A tick for each frame |
| Error frames | — | A tick for each error frame |
| Bus off | — | A tick for each error frame reporting bus-off |
| Diagnostics | The request and response identifiers, by default `7E0,7E8` | Ticks: requests above, responses below, negative responses (`7F`) in the alarm colour |

A **condition** is true or false on the frames it is about (the frames of the signal's message, or the identifiers of
a frame condition) and keeps that value until the next one. A condition on the signals of a container PDU cannot be
tracked.

The **NM network** row shows the network as seen on the bus: it is awake while NM PDUs keep coming within the NM timeout.
The CanNm state of a single node (Repeat Message, Normal Operation, Ready Sleep) is internal to that node and not on
the bus. The timeout can be changed in the workspace file (`timeout` of the row).

When a row cannot be shown, e.g. a signal without a loaded database, it is kept and says why; it is shown again once
the database is loaded. Rows are saved in the [workspace](workspaces.md).

Clicking a row's name opens its menu: move cursor C1 or C2 to the next or previous edge of the row, move the row up or
down, or remove it.

## Time axis and cursors

The view shares its time axis with the Signals view: zooming, moving and **Live** in one change the other, and
**Fit all** covers the rows of both.

| Action | |
|---|---|
| Mouse wheel | Zoom in or out around the mouse pointer; with ++shift++, scroll the rows |
| Drag | Move the visible range |
| Click | Set cursor **C1**; ++shift++ + click or a right click sets **C2** |
| Double click | Follow the newest values again |

## Measuring between edges

An *edge* is a change of a band or level, or an event of a tick row. The table below the diagram lists for every row:

| Column | |
|---|---|
| C1, C2 | The state at each cursor (for bands and levels) |
| Edges | The number of edges between the cursors, both included, or in the visible range without both cursors |
| First … last edge | The time of the first and last of those edges and their distance |
| Jump C1 / C2 | ◀1 and 1▶ move C1 to the previous or next edge of the row; ◀2 and 2▶ move C2 |

To measure from an edge of one row to an edge of another, jump C1 to the first and C2 to the second: Δt above the table
is the time between them, the same as in the Signals view.
