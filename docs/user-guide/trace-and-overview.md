# Trace and overview

## Trace

The trace lists every received (Rx) and transmitted (Tx) frame in arrival order.

![Trace](../assets/screenshots/trace.png)

| Column | Content |
|---|---|
| Time [s] | Time of the frame, in the chosen [time format](#time-format) |
| Dir | `Rx` or `Tx` |
| Type | `Std` or `Ext` identifier, plus `FD`, for CAN FD frames `BRS` (bit rate switch) and `ESI` (error state indicator: sent by an error passive node), `RTR` (remote frame) and `ERR` (error frame), e.g. `Std FD BRS` |
| ID [hex] | Identifier, 3 digits for standard and 8 for extended identifiers |
| DLC | Data length code |
| Data [hex] | Data bytes |
| Info | Protocol decoding and decoded signals of the loaded database |

With **Auto-scroll** the trace follows new frames, also while rows are selected (the selection stays on its
frames). Jumping to a frame — a search result or a bookmark — switches it off so that frame stays in view; tick it
again to return to the newest frame.

### Time format

The time selector next to *Auto-scroll* chooses how the first column shows the time of each frame. The choice
applies to all traces, including the multi-bus trace, and is kept between sessions. Copying rows copies the times
as shown.

| Format | Header | Content |
|---|---|---|
| Relative time | Time [s] | Seconds since the first frame of the session (the default) |
| Delta time | Δt [s] | Seconds since the previous row; with a display filter, between consecutive matching frames |
| Δ same identifier | Δt ID [s] | Seconds since the previous frame with the same identifier (empty for an identifier's first frame; searched up to 65 536 frames back) |
| Δ to bookmark | Δt mark [s] | Seconds since the nearest [bookmarked](#bookmarks) frame at or above the row (empty above the first bookmark) |
| Absolute time | Time | Local time of day, `HH:MM:SS.ffffff` |
| Unix time | Unix time [s] | The raw timestamp, seconds since 1970-01-01 UTC |

*Δ to bookmark* is the usual way to measure a request → response time: bookmark the request (++ctrl+b++) and read
the time at the response, e.g. a UDS response on 0x7E8 after a request on 0x7E0.

Absolute and Unix times are only meaningful when frames carry wall-clock timestamps, as they do from live
interfaces. Log files whose timestamps start at zero show times on 1 January 1970. Exported log files always keep
the original timestamps, whatever the format shown.

### Long recordings

Each connection keeps its trace within the *trace memory* (256 MB by default): the most recent frames as they are
(24 bytes each; with 256 MB about 1.4 million), older ones compressed (about 8 bytes each on busy synthetic vehicle
traffic, so 256 MB hold about 30 million frames, close to an hour of a fully loaded 1 Mbit/s bus). Only once the trace
memory is full do further frames go to temporary files on disk, up to the *trace history* (5 million frames by
default); beyond it the oldest frames are dropped. The trace can be scrolled, filtered, searched and exported
through all of them. The files are in the cache directory of the user (not in the system's temporary directory,
which is often in memory) and are deleted when the connection is cleared or closed. The memory, the history and
the directory are set in the [preferences](preferences.md); a history of 0 keeps what fits in memory and never
writes to disk. If the disk becomes full, the trace continues with what fits in memory and says so. The
[dashboard](index.md#dashboard) shows the memory the trace takes and how many frames are kept as they are,
compressed and on disk.

Filtering the trace by identifier and frame type stays fast through millions of frames: compressed blocks whose
identifiers cannot match are skipped, and the others are filtered without decompressing their data.

### Search

The find bar above the trace searches the rows (++ctrl+f++ focuses it; ++enter++ or ++f3++ finds the next,
++shift+f3++ the previous match; the search wraps around at the ends):

| Search for | Example |
|---|---|
| A [condition](filters.md#conditions) | `EngineData.EngineSpeed > 3500`, `7E8`, `7E8 data=03 7F ??`, `ext rx` |
| Any text of the row: identifier, data or info | `GearPosition=Second`, `41 0D` |
| Text that also looks like a condition, in quotes | `"BEEF"` (without quotes: the identifier 0xBEEF) |

The search runs in the background, also through frames on disk; ++escape++ in the find field cancels it. Pause
the view to search a fast changing trace.

![Searching the trace; the found frame is bookmarked](../assets/screenshots/trace-search.png)

### Bookmarks

++ctrl+b++ (or **Bookmark** in the context menu of a row) bookmarks the selected rows, or removes their bookmarks;
bookmarked rows have an orange mark. The **🔖** button lists the bookmarks with their time, identifier and
information; click one to jump to it, add a note, or remove it. Bookmarks of frames that left the trace remain in
the list, marked as no longer available.

### Decoded signals

With a database loaded, frames of its messages have a chevron in the first column: click it to show the frame's
decoded signals as rows below it (the signal's name in the *Data* column, its value with unit or value table text
in *Info*), click it again to hide them. **Show / hide signals** in the context menu does the same, **Collapse all
signals** hides all of them. Container frames list the signals of each contained PDU. The overview's rows expand
the same way, with the values of the identifier's latest frame.

### Colour rules

**Colours…** in the toolbar tints the trace rows that match a [condition](filters.md#conditions), for example
`7E8` in green or `data[1] == 0x7F` (UDS negative responses) in red. Rules are tried from the top; the first
enabled rule that matches colours the row. A rule whose condition cannot be used is marked red. The rules apply to
all connections and are kept between sessions.

### Error frames

Error frames in the SocketCAN layout (the public header `linux/can/error.h`) are decoded in the *Info* column:
the error class, the protocol error type (bit, stuff, form, CRC, ACK, overload), whether it happened while
transmitting (`TX`) or receiving (`RX`), where in the frame (e.g. *at CRC sequence*, *at data field*), the bit where
arbitration was lost, transceiver faults (e.g. *CAN_H shorted to ground*) and the error counters. Error frames from
interfaces or log formats without these details (e.g. ASC logs) only show *error frame*. The
[bus health](bus-health.md#error-types) view counts them by type.

### Context menu

A right click on a row offers bookmarking, showing its signals, copying the selected rows, finding, and — in
replays — **Replay from here**. In the overview it offers showing the row's signals, pinning the identifier's frame
rate to the [dashboard](index.md#dashboard), copying the selected rows and selecting all rows. A right click selects
the row it is on, unless that row is already selected: then the selection stays, so the menu acts on all selected
rows.

## Overview

The overview has one row per identifier and direction, sorted by identifier.

![Overview](../assets/screenshots/overview.png)

| Column | Content |
|---|---|
| Count | Number of frames |
| Cycle [ms] | Time between the identifier's last two frames |
| Min [ms], Max [ms] | The shortest and the longest time between two of its frames so far |
| Jitter [ms] | Standard deviation of the times between its frames |
| DB [ms] | The cycle time the database gives (DBC `GenMsgCycleTime`, the ARXML cyclic timing) |
| Status | For cyclic messages of the database: **OK**, **LATE** or **MISSING**, see [below](#late-and-missing-messages) |
| Age [s] | Time since the identifier's last frame |
| Bus % | The identifier's share of the bus time all frames took, so you see which identifiers use the bandwidth |
| Data [hex] | Latest data; bytes that differ from the previous frame of the identifier are highlighted in **bold orange** (the warning colour of the theme) |

Every interval counts for *Min*, *Max* and *Jitter*, also between frames that arrive together. Timestamps that go
back (e.g. two channels merged) are left out. *Bus %* uses the same frame sizes as the bus load (without bit
stuffing); it is a share of the used bus time, so the shares of all identifiers add up to 100 %.

### Late and missing messages

With a database that gives cycle times, the overview checks every cyclic message against it:

| Status | When |
|---|---|
| OK | The last interval was at most 1.5 times the cycle time |
| LATE | The last interval was longer than 1.5 times the cycle time |
| MISSING | No frame for 3 times the cycle time (at least half a second), or never seen |

Cyclic messages that were never seen get a greyed-out row of their own, marked *MISSING* with *never seen*;
untick **Missing messages** to hide these rows. A message that stops is the commonest real-world fault, and the
status shows it at once. Identifiers that have gone quiet — no frame for five of their cycles, at least a second
(two seconds when their cycle is unknown) — are greyed out, with or without a database. The [bus health](bus-health.md#node-presence)
view uses the same check for the nodes of the database. LIN description files give no cycle times (the schedule
tables set the timing), so LIN frames are not checked.

### What is new

**Set baseline** marks the moment: identifiers first seen afterwards get a green **NEW** badge. This is the quickest
way to find the frames of a control when reverse-engineering: set the baseline, press the button in the car, and
see what is new. **Clear baseline** removes the badges.

Tick **Fade changes** in the toolbar for a live "activity" view: each changed byte lights up in the highlight
colour and then **cools back to the normal text colour over about a second**, so a byte that keeps changing stays
bright while a byte that changed once fades away. It makes it easy to see which bytes are active while you operate
the vehicle — wiggle a control and watch the responsible bytes glow.

Click a column header to sort the overview by that column, click it again to reverse the order, and a third time
to return to the identifier order. The sorted column is marked with a chevron pointing up (ascending) or down (descending). Rows move as their values change
(e.g. when sorted by count), and selected rows stay selected.

The overview keeps up to 65 536 identifiers (per direction), far more than any real bus has. Frames of further
identifiers, e.g. from random or fuzzing traffic, are counted in one last row, *Other*, so such traffic cannot fill
the memory.

## Toolbar

The **Connect** / **Disconnect** button (Replay / Stop for log files) and the filter field are in the top bar;
the dashboard, trace, overview, signals and bus health views have these buttons:

| Button | Action |
|---|---|
| Pause view | Freeze all five views; frames are still received, recorded and counted (and alerts still fire), and appear when the views are resumed |
| Clear | Remove all frames, statistics and plot data of the connection |
| Record… | Record to a log file, see [Recording, replay and export](recording-and-replay.md) |
| Replay to bus… | Transmit a log file on the bus, see [Replaying on the bus](recording-and-replay.md#replaying-on-the-bus) |
| Export… | Save the selected trace rows, or all displayed rows, to a log file |
| Load database… | Load a signal database or a CDD diagnostic description, see [Signal databases](signal-databases.md) |
| Bus selector | Shown for databases describing several buses |
| Auto-scroll | Keep the newest frame of the trace visible |
| Time format | Relative, delta, Δ same identifier, Δ to bookmark, absolute or Unix time in the trace, see [Time format](#time-format) |
| Colours… | Colour rules of the trace, see [Colour rules](#colour-rules) |
| Fade changes, Set baseline, Missing messages | Overview options, see [Overview](#overview) |

## Time cursor and click-through

The views share one **time cursor** (⌖ in the toolbar, with the time since the start of the session): clicking a
trace row, setting cursor C1 in [Signals](signal-plots.md#cursors) or clicking an error event in
[bus health](bus-health.md#error-events) moves it. The trace then selects the frame at that time and the overview
the frame's identifier; a click on ⌖ shows the frame in the trace, **✕** removes the cursor.

Clicking a top identifier or an unknown identifier on the dashboard, or an identifier in bus health, opens the
overview filtered to it (the filter is set in the top bar, so the trace shows the same).

## Column widths

Drag the right edge of a column header to make the column wider or narrower; double-click the edge to restore its
width. The last column (*Info*) takes the remaining width. This works in the trace, the overview and the multi-bus
trace.

A right click on a column header opens the **column chooser**: untick columns to hide them, **Show all columns** to
show them again. The choice is kept per table (trace and overview) between sessions.

## Selecting and copying

Click a row to select it. ++shift++ + click selects all rows from the current row (the last row clicked
without ++shift++) to the clicked one; ++ctrl++ + click adds a row to the selection or removes it, and
++ctrl+shift++ + click adds a range. Right clicks select the same way. **⋮ → Copy Selected Rows**
(++ctrl+c++) copies them as tab separated text with a header line, e.g. to paste into a spreadsheet.
**⋮ → Select All** (++ctrl+a++) selects all rows of the current view.

## Bus statistics

The dashboard and the status line are updated every second:

- **Rx/Tx** frame rates in frames per second.
- **Load**: estimated share of time the bus is busy, computed from the frame sizes and the bitrate (and the
  data bitrate for CAN FD frames with bitrate switch). Bit stuffing is not included, so the real load can be up
  to about 20 % higher. For LIN, headers and responses are counted at the LIN baud rate. Not shown for replays.
- **Error frames** received.
- **Bus state** (`active`, `passive`, `error` for bus off) where the interface reports it.
