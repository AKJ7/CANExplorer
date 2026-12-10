# Transmitting

The transmit panel below the trace and the overview sends frames on live connections, as raw bytes (**Bytes**) or
built from signal values (**Signals**).

## Bytes

| Field | Description |
|---|---|
| ID | Identifier in hexadecimal |
| Ext | Extended (29-bit) identifier |
| FD | CAN FD frame (CAN FD connections) |
| BRS | Bit rate switch: the data phase at the data bit rate. On by default; untick to send a CAN FD frame entirely at the nominal bit rate |
| ESI | Error state indicator: the frame is marked as sent by an error passive node, e.g. for fault injection. Not every interface can set it on the frames it sends |
| RTR | Remote frame; on LIN connections **Header only** |
| Data | Data bytes in hexadecimal: `01 02 FF`, `0102FF` or `01,02,FF`; up to 8 bytes, 64 for CAN FD |
| Every … ms | Send periodically |
| HW timed | Let the interface schedule periodic frames |

**BRS** and **ESI** can only be set together with **FD**. A CAN FD frame can only carry 0–8, 12, 16, 20, 24, 32,
48 or 64 data bytes, so other lengths are padded with `00` bytes to the next of these (13 bytes are sent as 16).

**Send** sends the frame once. With **Every**, **Start** begins a periodic transmission; several can run at the same
time and **Stop all** ends them. Disconnecting stops them as well.

## Application and hardware timing

- By default CANExplorer schedules periodic frames itself. They appear in the trace and in recordings, with a
  timing precision of about a millisecond.
- **HW timed** uses the cyclic transmission of the interface (python-can `send_periodic`), which is more precise
  where the hardware or driver supports it. These frames only appear in the trace when the interface reports
  own frames (*Self-Reception*).

Frames sent by CANExplorer appear in the trace as `Tx`. With *Self-Reception*, they appear when the interface
reports them instead.

## Signals

**Signals** sends database messages edited by signal instead of by byte (it needs a loaded
[signal database](signal-databases.md)). **Add message** adds a row for a message; ▸ shows its signals:

| Per signal | |
|---|---|
| Value | A physical value (`1000` rpm), or a value-table text from the list (`Second`); values outside the signal's range, or that do not fit into its bits, are refused |
| Role | *value*: sent as set; *counter*: counts for every frame (from the signal's minimum to its maximum, then again); *checksum*: CRC-8 SAE J1850 over the other bytes, for a signal of one whole byte |

Frames are built by the [restbus](restbus.md) code, the same way the restbus sends them: counters count (signals named
like `Counter` or `AliveCounter` are counters by default), checksums are computed, AUTOSAR E2E protected PDUs of an
ARXML get their counter and CRC, and SecOC secured PDUs a new freshness value and MAC (with the **SecOC** setting of
the byte mode). Unused bits are sent as ones.

A multiplexed message is edited one page at a time: choose the multiplexer value in the row; its signals are listed
and that page is sent.

| Per row | |
|---|---|
| **Send** | Send one frame |
| ms, **Cycle** / **Stop** | Send every so many milliseconds; edits apply to the next frame |
| count, **Burst** | Send that many frames back to back, each built afresh (counters count) |
| key | A key that sends the row once, e.g. ++f5++ or ++ctrl+1++, while the main window has focus and the connection is shown; choose keys the application does not use (see [Keyboard shortcuts](../reference/keyboard-shortcuts.md)) |
| ✕ | Remove the row |

The rows, their values, pages, cycle times, bursts and keys are saved in the [workspace](workspaces.md). Rows whose
message is not in the loaded database are kept aside and come back with a database that has it.

For sequences and reactions to received frames, use a [simulation script](simulation.md).

## From scripts

[Test scripts](test-automation.md) send with `t.send`, by database message name or as raw data:

```python
from can_explorer.testing import TestModule, testcase


class Stimulus(TestModule):
    @testcase
    async def ramp_engine_speed(self, t):
        for rpm in range(800, 3001, 200):  # A database message by name, every 100 ms
            t.send('EngineData', EngineSpeed=rpm, GearPosition='Second')
            await t.sleep(0.1)

    @testcase
    async def raw_frames(self, t):
        t.send(0x123, [0x01, 0x02])  # Raw data
        t.send(0x18FEF100, bytes(8), extended=True)
        t.send(0x7DF, [0x02, 0x01, 0x0D])
```

```bash
uv run can-test stimulus.py --database vehicle.dbc --interface socketcan --channel can0
```

Outside CANExplorer, python-can sends on the same interfaces, periodically too (the interface's cyclic transmission
where it has one, like **HW timed**):

```python
import time

import can

with can.Bus(interface='socketcan', channel='can0') as bus:
    task = bus.send_periodic(can.Message(arbitration_id=0x123, data=[1, 2], is_extended_id=False), period=0.1)
    time.sleep(1.0)
    task.stop()
    bus.send(can.Message(arbitration_id=0x7DF, data=[0x02, 0x01, 0x0D], is_extended_id=False))
```
