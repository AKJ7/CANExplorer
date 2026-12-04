# Coming from TSMaster

This page is for people who know TOSUN's TSMaster. It shows where each TSMaster concept is found in
CANExplorer. It maps concepts only: CANExplorer does not read TSMaster project or panel files.

## Your TOSUN device

TOSUN devices connect through the `tosun` interface (CAN and CAN FD) and the `tosun_lin` interface (LIN), using TOSUN's
own libTSCAN library. See [TOSUN devices](../reference/interfaces.md#tosun-devices) for installing the library and
the channel names. **Detect** in the connection dialog lists the channels of the connected devices.

## Concepts

| In TSMaster | In CANExplorer |
|---|---|
| Channel mapping (application channel → device channel) | One [connection](connections.md) per bus: interface `tosun`, the device's serial number and channel (`A1B2C3D4E5F6:1`). Several connections can be open at once ([Several buses](multi-bus.md)) |
| Database assignment per channel | Load a DBC, LDF, ARXML … on the connection ([Signal databases](signal-databases.md)); the [workspace](workspaces.md) remembers it |
| Trace window | [Trace and overview](trace-and-overview.md), with [filters](filters.md) |
| Graphics window | [Signal plots](signal-plots.md), with cursors, math channels and limits |
| Transmit window, cyclic messages | [Transmitting](transmitting.md); whole simulated ECUs with the [restbus simulation](restbus.md) |
| System variables | The shared variables of the [simulation](simulation.md), readable by nodes, panels and test scripts |
| C script / Python mini programs | Simulation nodes in Python ([Writing nodes](simulation.md#writing-nodes)): handlers for messages, signals, variables and timers |
| Panels | [Panels](simulation.md#writing-panels), built in QML or with the [panel builder](simulation.md#building-panels-without-writing-qml) |
| Test system | [Test automation](test-automation.md) with `can-test`, HTML and JUnit reports |
| Logging (BLF, ASC) | [Recording, replay and export](recording-and-replay.md): BLF, ASC, MF4, TRC, candump and CSV |
| Diagnostics (UDS) | [Diagnostics](diagnostics.md) and [flashing](flashing.md) |
| Calibration (XCP/CCP with A2L) | [XCP/CCP](xcp.md) |
| Project file | A [workspace](workspaces.md): a text file that can live in git next to your DBC files |

## Things that work differently

- CANExplorer runs on Windows, Linux and macOS. TOSUN's library exists for Windows and Linux (x86-64), so TOSUN
  devices can't be used on macOS.
- Scripts are Python only. There is no C scripting.
- Listen-only on TOSUN devices uses the controller mode libTSCAN calls *ACK off*. A TOSUN LIN channel opened as
  slave only listens, because TOSUN's published library does not document setting slave responses. See
  [TOSUN devices](../reference/interfaces.md#tosun-devices).
