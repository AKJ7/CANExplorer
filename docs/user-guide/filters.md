# Filters

The filter field in the top bar limits the frames shown in the trace and the overview. Recording, statistics,
plots, diagnostics and simulations always see all frames. An invalid filter is shown in red and has no effect;
hover it to see the error.

![The filter 100-1FF in the top bar: the trace shows only identifier 0x100](../assets/screenshots/filters.png)

## Syntax

Terms are separated by spaces or commas. An empty filter shows everything.

| Term | Meaning |
|---|---|
| `100` or `0x100` | Identifier 0x100 (identifiers are hexadecimal); for [CAN XL](can-xl.md) frames, priority 0x100 |
| `100-1FF` | Identifiers 0x100 to 0x1FF |
| `!123`, `!700-7FF` | Exclude identifiers or ranges |
| `std`, `ext` | Only CAN frames with standard or only with extended identifiers |
| `xl` | Only [CAN XL](can-xl.md) frames (with `std` or `ext`: those CAN frames too) |
| `rx`, `tx` | Only received or only transmitted frames |
| `fd` | Only CAN FD frames |
| `brs` | Only CAN FD frames with bit rate switch |
| `esi` | Only CAN FD frames with the error state indicator set (sent by an error passive node) |

Several identifiers and ranges are combined with *or*; keywords and exclusions further restrict the result.

## Conditions

Searching the trace, triggered recordings, the trace's [colour rules](trace-and-overview.md#colour-rules) and the
trigger of a [log overlay](signal-plots.md#overlaying-a-recorded-log) use *conditions*, which extend the filter
syntax:

| Condition | Matches |
|---|---|
| `7E8`, `100-1FF !123 ext rx` | Frames matching these filter terms |
| `data=01 ?? FF` | Frames whose data starts with 01, any byte, FF |
| `7E8 data=03 7F` | Filter terms and a data pattern together |
| `data[1] == 0x7F` | Frames whose byte 1 compares as given (`==`, `!=`, `<`, `<=`, `>`, `>=`; decimal, `0x` or `0b` values) |
| `7E8 data[0] & 0xF0 == 0x10` | A byte masked first (here: ISO-TP first frames of 0x7E8); several byte tests must all hold |
| `EngineData.EngineSpeed > 6000` | Frames of a database message whose signal compares as given: `==`, `!=`, `<`, `<=`, `>`, `>=` with physical values |
| `EngineData.GearPosition == Second` | Comparing the value table text of a signal (`==` and `!=` only) |

The message of a signal comparison can also be a contained PDU of an AUTOSAR container frame. Bytes count from 0;
in an ISO-TP single frame byte 0 is the length, so a UDS negative response is `data[1] == 0x7F`.

## Examples

| Filter | Shows |
|---|---|
| `7E0-7EF` | OBD/UDS diagnostic traffic |
| `ext rx` | Received frames with extended identifiers |
| `100-1FF !123` | 0x100–0x1FF except 0x123 |
| `tx fd` | CAN FD frames sent by CANExplorer |
| `18FEF100-18FEF1FF` | J1939 PGN 0xFEF1 from any source address |

## In scripts

The same syntaxes are available to Python scripts, e.g. to go through a log file
([example](recording-and-replay.md#logs-in-scripts)):

```python
from can_explorer.core.trace.conditions import condition_matcher
from can_explorer.core.databases.decoding import DbcDecoder
from can_explorer.core.trace.filters import MessageFilter

engine_frames = MessageFilter.parse('100-1FF !123')
engine_frames.matches(msg)  # True or False for a can.Message

database = DbcDecoder('vehicle.dbc')
hot = condition_matcher('EngineData.CoolantTemp > 110', lambda: database)
hot(msg)
```
