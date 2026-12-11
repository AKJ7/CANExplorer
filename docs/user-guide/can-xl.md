# CAN XL

CAN XL (ISO 11898-1:2024) carries payloads of up to 2048 bytes. Besides an 11-bit **priority** for arbitration,
each frame has an **SDU type** (SDT, what the payload is: tunnelled CAN, an Ethernet frame, a multi-PDU …), a
**VCID** (virtual CAN network, 0–255, so several logical networks share one bus) and a 32-bit **acceptance field**
that receivers filter on.

CANExplorer shows CAN XL frames in the trace and the overview, next to the CAN CC and CAN FD frames of the same bus:
live from Linux SocketCAN interfaces and replayed from candump logs. It records them to candump logs, sends them, and
reads pcap captures through the [MCP interface](mcp.md#can-xl-read-only) and scripts.

## Setting up an interface

CAN XL needs Linux 6.2 or later; receiving frames of every VCID needs 6.9 or later (older kernels deliver only
frames with VCID 0). An interface carries CAN XL when its MTU is 2060.

```bash
# A controller with a CAN XL driver: arbitration, CAN FD data and CAN XL data bit rates
sudo ip link set can0 type can bitrate 500000 dbitrate 2000000 fd on xbitrate 10000000 xl on
sudo ip link set can0 up

# A virtual CAN XL bus to try it
sudo ip link add vcan0 type vcan && sudo ip link set vcan0 mtu 2060 up
```

`ip -details link show can0` shows `mtu 2060` once CAN XL is on. Which controllers have a CAN XL driver depends on
the kernel; the CAN XL options of `ip` need iproute2 with CAN XL support.

Connect to it as usual with the *socketcan* interface: when the interface's MTU is 2060, CANExplorer also receives
its CAN XL frames, of every VCID.

## In the trace and the overview

| Column | A CAN XL frame shows |
|---|---|
| ID | The priority, and the VCID when it is not 0: `123 VCID 7` |
| Type | `XL`, with `SEC` and `RRS` when those flags are set |
| DLC | The payload length in bytes (1–2048) |
| Data | The first 64 bytes, then `…`; expand the row (▸) to see the rest, 64 bytes a row |
| Info | The SDU type and the acceptance field, e.g. `SDT 04 IEEE 802.3 (MAC frame) · AF CAFE0001` |

Copying rows copies the whole payload. The overview has a row per priority, VCID and direction, with count, cycle
time, jitter and changed bytes as for CAN frames. Where an identifier stands alone, e.g. in the bus health
events, a CAN XL identifier reads `XL 123 VCID 7`.

The display filter keyword `xl` shows only CAN XL frames, and identifiers in a filter match a CAN XL frame's
priority: `123` shows the CAN frame 0x123 and CAN XL frames of priority 0x123 (`123 xl` only the latter). `std` and
`ext` select CAN frames only. See [Filters](filters.md).

CAN XL payloads are not CAN signals: signal databases, the protocol decoders, reverse engineering and the security
checks leave CAN XL frames alone. The [bus gateway](bus-gateway.md) forwards them unchanged (identifier rewrites
apply to CAN frames). Bus load counts a CAN XL frame's data phase at the connection's CAN FD data bit rate, or the
nominal one, since the CAN XL data bit rate is not configured in CANExplorer: on a CAN XL bus the load shown is an
upper bound.

## Capturing and sending

With the [MCP interface](mcp.md):

- `canxl_capture` listens on an interface for a few seconds and summarises what it saw: the number of CAN XL, CAN
  FD and CAN CC frames, the streams by VCID, priority and SDU type with their payload lengths, and the frames.
  `save` writes them to a candump log or a pcap.
- `canxl_send` sends one frame (send tier).

From a script, `CanXlSocket` reads and writes frames directly:

```python
from can_explorer.core.bus.canxl import CanXlFrame
from can_explorer.core.bus.canxl_socket import CanXlSocket

with CanXlSocket('can0') as bus:
    bus.send(CanXlFrame(priority=0x123, vcid=7, sdt=0x04, acceptance_field=0xCAFE0001, data=bytes(300)))
    frame = bus.recv(timeout=1.0)  # CanXlFrame, or can.Message for CAN CC/FD frames, or None
    print(frame.describe() if frame else 'nothing')
```

The socket receives frames of every VCID and sends each frame with its own VCID; `set_vcid_options(tx_vcid=…,
rx_vcid=…, rx_vcid_mask=…)` sets a fixed VCID for sent frames or receives only some VCIDs.

In the trace a CAN XL frame is an `XlMessage` (a `can.Message` with `priority`, `vcid`, `sdt`, `acceptance_field`,
`sec` and `rrs`; `to_frame()` gives the `CanXlFrame`). A session on an interface that carries CAN XL sends one with
`session.send`.

## Log files

| Format | Replay and recording | MCP and scripts |
|---|---|---|
| candump log (`.log`, `.log.gz`) | Replayed into the trace, recorded and exported with CAN XL frames | Read and written |
| BLF, ASC, TRC, CSV, MF4, SQLite | Recorded and exported without the CAN XL frames (a warning says so) | – |
| pcap / pcapng with the SocketCAN link type (`tcpdump -i can0`, Wireshark) | – | Read; written as pcap |

To keep CAN XL frames in a recording, record to a candump log. A candump log stores a CAN XL frame as
`<vcid><priority>#<flags>:<sdt>:<acceptance field>#<data>`, e.g.
`(1700000000.001000) can0 45123#81:00:12345678#11223344 R`, as `candump -l` from can-utils writes it.

Comparing recordings, signal analysis and replaying a log onto a bus use the CAN CC and CAN FD frames of a mixed
log and skip its CAN XL frames.

## What is shown, and what is not

- **SDU types** are named (content-based addressing, CAN CC/CAN FD tunnelling, IEEE 802.3, multi-PDU, CANsec key
  agreement …, as Wireshark names them), but the payloads are not decoded. Their layouts are defined in CiA 611-1,
  which is not public.
- **SEC frames**: the SEC flag marks a CANsec (CiA 613-2) or segmentation (CiA 613-3) header in front of the payload.
  Such frames are labelled, not expanded or verified, because those specifications are not public either. See the
  [security manager](security-manager.md).
- **Timestamps** come from the kernel; on a virtual bus every frame counts as sent from this computer.
