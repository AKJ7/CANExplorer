# Recording, replay and export

## Log file formats

CANExplorer reads and writes the log formats of python-can, chosen by the file extension. Every format can be
recorded and exported as well as replayed, also on a bus:

| Extension | Format |
|---|---|
| `.asc` | Vector ASCII |
| `.blf` | Vector binary logging format |
| `.csv` | Comma separated values |
| `.log` | can-utils `candump -l`; the only format that keeps [CAN XL](can-xl.md) frames |
| `.trc` | PEAK trace |
| `.db` | SQLite |
| `.mf4` | ASAM MDF 4 (with the optional `mf4` extra, see [File formats](../reference/file-formats.md#log-files)) |
| `.asc.gz`, `.csv.gz`, `.log.gz`, `.trc.gz` | The text formats, gzip compressed |

The file dialogs list each format; when no extension is typed, the one of the chosen format is added.

## Recording

**Record…** opens the recording dialog. A recording contains every frame of the connection from its start on,
independent of the display filter and of **Pause view**; a **● REC** pill in the toolbar and the status line show
it. **Stop recording**, disconnecting or closing the connection ends it.

![Record dialog](../assets/screenshots/record-dialog.png)

### Recording a camera video

Choose a camera under **Camera** to record a video along with the frames, saved next to the log (`drive.blf` →
`drive.mp4`). Replaying the log shows the video in step with it, together with an attached GPS track; see
[Video and GPS map](video-and-map.md).

### Splitting into several files

With **Split into numbered files**, a new file is started every given number of megabytes and/or minutes:
`trace.blf` becomes `trace_001.blf`, `trace_002.blf`, … The duration counts in frame time, so a replay is split
the same way as the live recording was. Long recordings stay in files of a manageable size.

### Triggered recording

**Record only around a trigger condition** records only what happens around an event:

| Option | Description |
|---|---|
| Start when | The trigger [condition](filters.md#conditions), e.g. `EngineData.EngineSpeed > 6000` or `7E8 data=03 7F` (a negative diagnostic response) |
| Stop when | Optional second condition that ends the recording |
| Keep before (s) | The frames of this time before the trigger are written too |
| Record after (s) | Recording continues this long after the stop condition, or after the trigger without one |
| Arm again | After each recording, wait for the next trigger and write the next numbered file |

While waiting, the toolbar shows **armed:** and the condition; trigger events appear in the status line. The
frames before the trigger are kept in memory only for the given time.

If writing fails, e.g. because the disk is full, the recording stops and an error is shown; the connection
keeps running.

### Several recordings at once

Further recordings, each with its own filter, trigger and splitting, run next to this one: add them in the
[Measurement setup](measurement-setup.md#several-recordings-at-once). For instance, the main recording keeps every
frame while another file keeps only the engine identifiers.

## Replay

**⋮ → Replay Log File…** (++ctrl+o++) or the welcome page opens a recording as a new connection:

- **Protocol**: protocol decoder for the *Info* column.
- **Speed**: 1× plays the frames with their recorded timing; 0.25× to 10× slow it down or speed it up, and
  *As fast as possible* reads the file at once, e.g. to analyse a long recording.

The replay starts immediately. The playback bar above the views shows the file, its state, the position and
length of the recording and the number of frames, and controls the replay while it runs:

| Control | Action |
|---|---|
| ▶ / ❚❚ | Pause and resume the replay (unlike **Pause view**, no frames are read while paused); ▶ plays a finished replay again |
| Position slider | Drag to another point of the recording; the replay continues there when the slider is released |
| ⏭ | Step: play the next frame, then pause |
| ● | [Breakpoints](#breakpoints-and-stepping): pause after a frame, a signal condition or a time |
| ⏪ / ⏩ | 10 seconds back or forward |
| Speed | Change the speed at any time |

Jumping forward passes the frames in between at once, so the trace, overview and statistics stay complete. Jumping
back clears the views and reads the recording again from its beginning up to the new position. **Replay from
here** in the context menu of a trace row jumps to that frame; jumping in a finished replay starts it again.

**Stop** in the top bar ends the replay and **Replay** starts it again. Replays can be filtered, plotted, decoded
with databases and exported like live connections, but nothing can be transmitted. **⋮ → Recent Log Files**
reopens recent replays with their settings.

![Replay of a log file, paused](../assets/screenshots/replay.png)

### Breakpoints and stepping

To find the moment something happens in a long recording, set breakpoints with **●** in the playback bar: the
replay runs (at any speed, also as fast as possible) and **pauses right after the frame that hits one**. The line
under the bar says which breakpoint stopped it, when, and the frame, which is the newest one in the trace. **▶**
resumes until the next hit, **⏭** plays exactly one more frame and pauses again. A breakpoint is one of:

| Kind | Example | Pauses |
|---|---|---|
| Frame | `7DF` with data `02 10 ??` | After every frame matching the identifiers ([display filter](filters.md) syntax: `100-1FF`, `ext`, `!7E8 rx`) and, when given, the data pattern: hex bytes from the first byte on, `?` for any digit |
| Signal condition | `EngineData.EngineSpeed > 3000`, `EngineData.Gear == Reverse`, `EngineData.Gear changes` | When the condition of a signal of the loaded database becomes true (not again while it stays true), or when the value changes. `==`, `!=`, `<`, `<=`, `>`, `>=`; value texts with `==` and `!=` |
| Time | `12.5` | Once, at the first frame at or after that position (again after jumping back before it) |

Each breakpoint counts its hits; **Hits to let pass** makes it pause only from a later hit, e.g. 9 to stop at the
10th request. Untick a breakpoint to keep it without stopping. Frames passed over by jumping forward do not hit
breakpoints. The breakpoints stay with the connection when the replay is played again.

## Replaying on the bus

**Replay to bus…** in the toolbar of a connected bus transmits the frames of a log file on that bus with their
recorded timing, e.g. to reproduce a situation for an ECU on the bench:

| Option | Description |
|---|---|
| File | Any of the log formats above |
| Speed | 0.25× to 10× the recorded timing, or as fast as possible |
| Frames | Empty for all frames, or a [display filter](filters.md) selecting them, e.g. `rx !7DF` sends only the frames received in the recording, except 7DF |
| Repeat until stopped | Start over at the end of the file |

Error frames are not sent. The transmitted frames appear as Tx frames in the trace, overview and statistics, and
can be recorded. A playback bar shows the progress (and the pass when repeating); pause, resume, change the
speed and jump within the recording there — the frames jumped over are not sent —, **■** stops and **✕** closes
the bar. [Breakpoints and stepping](#breakpoints-and-stepping) work the same way: the replay pauses right after
sending the frame that hits a breakpoint, e.g. to watch an ECU react before going on; a breakpoint can be set before
**Replay to bus…** starts it. Disconnecting stops the replay; if transmitting fails, it
stops with a notification.

![Log file replayed on the bus](../assets/screenshots/bus-replay.png)

## Export

**Export…** saves frames of the trace to a log file: the selected rows, or all rows currently displayed (which
honours the filter) when nothing is selected.

## Logs in scripts

The log files are those of [python-can](https://python-can.readthedocs.io/en/stable/file_io.html), so scripts read
and write them with `can.LogReader` and `can.Logger` (the format follows the file name; a `.gz` suffix compresses the
text formats, and `.mf4` needs the `mf4` extra). CANExplorer's decoding, display filters and trigger conditions work
on the frames:

```python
import can

from can_explorer.core.trace.conditions import condition_matcher
from can_explorer.core.databases.decoding import DbcDecoder
from can_explorer.core.trace.filters import MessageFilter

database = DbcDecoder('vehicle.dbc')
engine_frames = MessageFilter.parse('100-1FF !123')  # The display filter syntax
hot = condition_matcher('EngineData.CoolantTemp > 110', lambda: database)  # The trigger condition syntax

with can.LogReader('drive.blf') as log, can.Logger('hot.asc.gz') as hot_frames:
    for msg in log:
        if not engine_frames.matches(msg):
            continue
        values = database.decode(msg)  # {'EngineSpeed': 2400.0, 'CoolantTemp': 90, 'GearPosition': 'Second'}
        if values is None:  # Not in the database
            continue
        print(f'{msg.timestamp:.3f}', values['EngineSpeed'], values['GearPosition'])
        if hot(msg):
            hot_frames.on_message_received(msg)  # Written compressed: the .gz suffix
```
