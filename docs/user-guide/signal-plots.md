# Signal plots

The **Signals** view plots database signals over time, with cursors, statistics and export. Bit fields from the
[Reverse engineering](reverse-engineering.md) view are plotted here too, also without a database.

![Signal plots: engine and vehicle speed in one chart, cursors and readout](../assets/screenshots/signals.png)

1. [Load a signal database](signal-databases.md).
2. Tick the signals to plot in the list on the left; the search field filters the list.

Only frames carrying a ticked signal are decoded for plotting, so plotting does not slow down the rest of the
traffic. Each signal keeps its most recent 200 000 to 400 000 values. Signals with value tables are drawn as
steps, with the names of their values on the value axis and above each state where they fit (e.g. *Neutral*,
*First*, *Second* for a gear position).

## Charts

Each ticked signal starts in a chart of its own. The legend above a chart lists its signals; the menu of a signal
moves it into another chart, into a chart of its own, sets its [limits](#limits-and-alarms), pins it to the
[dashboard](index.md#dashboard), or stops plotting it. Signals in one chart share a value scale, unless **Separate
scales** is ticked: then each is scaled to its own range and gets a value axis of its own in its colour, the first
at the left of the chart and the others alternately right and left. Charts with signals of different units start
with separate scales; a signal moved into a chart with separate scales gets its own axis there. The charts, their
scales and X–Y setting are saved in the [workspace](workspaces.md).

### X–Y charts

Tick **X–Y** on a chart with several signals to plot the other signals against its first one, e.g. torque against
engine speed: each point pairs the values the signals had at the same moment (each keeping its last value), over
the visible time range. Move the signal for the horizontal axis into the chart first.

## Math channels

**Math channels → Add…** derives a signal from others with an expression, e.g. `speed_kmh` =
`EngineData.EngineSpeed * 0.12`. It is plotted like any signal (with the key `ƒ speed_kmh`), and the database
signals it uses are plotted as well.

| In an expression | |
|---|---|
| `Message.Signal` | A database signal |
| `sig("1A0[16\|8@1+]")` | A plotted signal whose key is not a name: bit fields, intervals, external values |
| `name` | Another math channel |
| `+ - * / // % **`, `< <= > >= == !=`, `and`, `or`, `not`, `a if c else b` | Arithmetic and comparisons (true is 1) |
| `abs sqrt exp log log10 sin cos tan floor ceil round` | Functions of one value |
| `min(a, b)`, `max(a, b)`, `clip(x, low, high)`, `where(c, a, b)` | |
| `der(x)` | The derivative per second |
| `integ(x)` | The integral over time (values hold between samples) |
| `lowpass(x, tau)` | A first-order low-pass filter with the time constant `tau` seconds |
| `avg(x, n)` | The mean of the last `n` values |

A channel gets a value whenever one of its signals does, with the others keeping their last value. Only new
values are computed as frames arrive. ✎ edits a channel, ✕ removes it. Math channels are saved in the
[workspace](workspaces.md).

## Limits and alarms

**Limits and alarm…** in the menu of a signal sets a low and a high limit, or takes the minimum and maximum of the
database. The limits are drawn as dashed lines, the spans outside them are shaded, and the column *Limits* of the
table below shows **⚠ outside** while the value (at C1, else the latest) is out of range, and how often the signal
left the range in the visible part or between the cursors. Limits are saved in the [workspace](workspaces.md).

## Time axis

All charts share one time axis, in seconds since the start of the session:

| Action | |
|---|---|
| **Live window** | Follow the newest values, showing the last 5 to 300 seconds |
| Mouse wheel | Zoom in or out around the mouse pointer |
| Drag | Move the visible range |
| **Fit all** | Show everything recorded for the plotted signals |
| **Live**, or a double click | Follow the newest values again |

While following the newest values on a live bus, the time axis moves on with the bus clock at every refresh of the
views (see the refresh interval in Preferences), also between two values of a plotted signal and while the bus is
quiet, so the charts scroll smoothly. Zooming or moving stops following the newest values; the range above the charts
shows what is visible.
**Pause view** freezes the plots as well.

## Values under the mouse

Moving the mouse over a chart shows the values at that time: a vertical line, a dot on each signal and a box with
the time and each signal's value, with its unit or the name from its value table. As with the cursors, the value is
that of the last frame at or before that time. The readout is hidden while dragging and in X–Y charts.

## Cursors

A click on a chart sets cursor **C1**, a click with ++shift++ or a right click sets **C2**; both are shown in all
charts. The table below the charts lists for each plotted signal:

| Column | |
|---|---|
| C1, C2 | The value at the cursor: of the last frame at or before it, as signals keep their value between frames |
| Δ | C2 − C1 |
| Min, Max, Mean, Values | Statistics of the values between the cursors, or of the visible range without two cursors |

The time of both cursors and their distance are shown above the table. **Clear cursors** removes them.

C1 is the [time cursor shared](trace-and-overview.md#time-cursor-and-click-through) by the views: setting it selects
the frame at that time in the trace, and clicking a trace row or an error event moves it here.

The [State tracker](state-tracker.md) shows states and events on the same time axis, with the same cursors.

## Overlaying a recorded log

**Overlay log…** draws the plotted signals of a recorded log over the live data, dashed in each signal's colour, to
compare a run with a reference run. An optional *trigger* ([condition](filters.md#conditions), e.g.
`EngineData.EngineSpeed > 3000` or `7E8 data[1] == 0x50`) aligns them: the log's first frame matching it is placed
on the newest matching frame of the live trace. Without a trigger, or before it happened live, the log starts at
the start of the session; **● Overlay → Align again** aligns it once the trigger happened. The log is read in the
background; the line above the charts tells how it was aligned.

## Export

**Export CSV…** writes the plotted signals to a CSV file: the visible range when zoomed or moved, everything
otherwise. Each row is a time at which a signal changed, in seconds since the start of the session, with one
column per signal (named with its unit); signals keep their last value in the rows of the other signals' frames.

```text
time_s,EngineData.EngineSpeed [rpm],VehicleSpeed.WheelSpeed [km/h]
0.000000,824,
0.000412,824,0
0.100107,989,0
```
