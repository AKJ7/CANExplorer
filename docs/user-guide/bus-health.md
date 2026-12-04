# Bus health

The **Bus health** view of a connection shows how well the bus works over the last minute, ten minutes or hour:
its error state, error frames, the error counters of the CAN controller and the bus load.

![Bus health with an error passive period and a bus off](../assets/screenshots/bus-health.png)

## Error state

CAN controllers count transmit (TEC) and receive (REC) errors and change their state with them:

| State | When | Effect |
|---|---|---|
| Error active | Both counters below 96 | Normal operation |
| Error warning | A counter at 96 or above | Still normal; a sign of trouble |
| Error passive | A counter at 128 or above | The controller only sends passive error flags and waits longer before sending |
| Bus off | TEC at 256 or above | The controller does not take part in the bus until it is restarted |

The card at the top shows the current state; the timeline below shows the state of every second of the chosen
window, with the time spent in each state over the window under it, and the cards count the error frames and how
often the bus went bus off or error passive.

The state comes from the error frames, which the interface reports in the SocketCAN layout (SocketCAN on Linux,
and interfaces using it such as gs_usb, PCAN or Kvaser with SocketCAN drivers): bus off, controller restarted,
error warning and passive, and the TEC and REC when the driver includes them. Interfaces reporting their state
through python-can (e.g. PCAN on Windows) are used too.

!!! note "Error frames on Linux"
    SocketCAN delivers error frames only when they are enabled, and many drivers report the error counters only
    with `berr-reporting`: `sudo ip link set can0 type can bitrate 500000 berr-reporting on restart-ms 100`.
    Without error frames the state stays *unknown* (or *active* while frames flow).

## Charts

- **Bus load** in percent (or frames per second when the bitrate is unknown), with its peak in the window.
- **Error frames** per second; over 10 minutes and an hour each point covers 5 or 30 seconds and shows the peak
  of that time, so short bursts stay visible.
- **TEC** and **REC**, when the interface reports them, with dashed lines at 96 (warning), 128 (passive) and, for
  the TEC, 255 (bus off from 256 on).

**1 min**, **10 min** and **1 h** choose the window. The history covers the last hour while the connection exists,
also while the view is not shown; **Reset** forgets it.

## Error types

**Error types** counts the error frames by type: bit, stuff, form, CRC and ACK errors, overload, lost arbitration,
controller problems (buffer overflows), transceiver faults, bus off and TX timeouts, read from the SocketCAN error
classes and protocol details (`linux/can/error.h`, a public kernel header). A CRC error is reported by its location
(the CRC sequence); an ACK error by its class or its location (the ACK slot). Below it are the protocol errors
that happened while this node transmitted or received, and where in the frame they happened. Error frames without
these details — from interfaces and log formats that do not carry the SocketCAN classes, such as ASC logs — are
counted as *Type not reported*.

## Identifier before the errors

For each error frame, the identifier of the last frame on the bus before it is noted. **Identifier on the bus
before the errors** lists the identifiers that most often preceded an error, with their database name and sender:
the node sending a broken frame usually shows up at the top, so it is the first suspect. Click an identifier to show
it in the overview. Error events show the same identifier as *after …*. State notices and counter reports (not
errors of a frame) are not counted.

## Node presence

With a database that gives cycle times, **Node presence** lists the nodes (ECUs) sending cyclic messages: *present*,
*partial* when some of their cyclic messages are [missing](trace-and-overview.md#late-and-missing-messages), or
*absent* when all are, with the names of the missing messages.

## Alerts

**Alerts → Add…** adds a rule: when the bus load exceeds a percentage, when the error frames per second exceed a
number, or when the error state changes or reaches warning, passive or bus off. A rule fires when its condition
becomes true (not again while it stays true), at the once-per-second sample, also while the views are paused. It
then notifies — a line in the status bar, an entry in the error events and *Last* on the card — or also starts a
recording, unless one runs already. These recordings go to `Documents/CANExplorer/alert-<date>-<time>.blf`. The
rules apply to all connections and are kept between sessions.

## CAN FD

On CAN FD connections, **CAN FD** shows the share of FD frames sent with bit rate switch and the *data-phase load*:
the share of time spent in data phases at the data bitrate (unknown without a data bitrate).

## Error events

The list at the bottom shows the latest error frames, decoded: the error class (e.g. *bus off*, *no
acknowledgement*, *lost arbitration*), controller problems (*RX buffer overflow*, *TX error passive*, *back to
error active*), protocol violations (*bit stuffing error*, *frame format error*, *CRC error*) with *TX* or *RX* and
their location in the frame, and the counters. The trace shows the same text in the **Info** column of error frames.
Click an event to open the trace at its time; it also moves the shared
[time cursor](trace-and-overview.md#time-cursor-and-click-through).
