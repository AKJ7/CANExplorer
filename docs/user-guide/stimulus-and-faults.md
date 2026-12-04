# Stimulus and fault injection

The **Stimulus & faults** page of a connection that can transmit drives signals with waveforms, and changes the frames the
connection sends in order to test how ECUs react to a broken network. It also runs an AUTOSAR network management
node and breaks the E2E protection or SecOC of restbus messages on purpose. The same features are available in
[simulation scripts](simulation.md), [test scripts](test-automation.md) and through the [MCP server](mcp.md).

!!! danger "Use on benches you are allowed to disturb"
    Fault injection sends wrong, late, missing or repeated frames, and a network management node can keep a
    network awake or let it fall asleep. Use these features on a bench or vehicle you are authorised to test, never
    on a vehicle in traffic.

## Signal generators

A generator drives a **target** with a waveform:

- a database signal, written `Message.Signal`. When the [restbus](restbus.md) is running and sends that message,
  the restbus sends the value with its own timing. Otherwise the message is sent every cycle time of the database
  (100 ms without one), with the database's initial values for its other signals;
- a simulation variable, written `var:name` (shared with nodes and panels, see [Simulation](simulation.md)).

| Waveform | Values |
|---|---|
| `constant` | `offset` |
| `steps` | the `values` one after the other, each held `period / number of values` |
| `ramp` | from `offset` to `offset + amplitude` over `period`, then held (or repeated `repetitions` times) |
| `sine` | `offset + amplitude · sin(2π t / period + phase)` |
| `square` | `offset + amplitude` for the first `duty` (0 … 1) of each period, `offset − amplitude` for the rest |
| `triangle`, `sawtooth` | between `offset − amplitude` and `offset + amplitude`, starting at the minimum |
| `random_uniform` | a new value in `offset ± amplitude` every `period` |
| `random_gaussian` | a new value with mean `offset` and standard deviation `amplitude` every `period` |
| `table` | `points` `[[time, value], …]`, with `interpolation` `linear` or `step`; one repetition lasts until the last point |

Every waveform also has `phase` (degrees), `delay` (seconds before the first value) and `repetitions` (0: forever).
After its last repetition a waveform keeps its final value. Random waveforms take a `seed`: the same seed gives the
same values, so a failing run can be repeated.

Values outside the signal's range (its minimum and maximum, else what its bits can hold) are **clamped**, and the
page shows how many were clamped. Values are never silently cut.

Add generators with **Add**: the target, the waveform, its parameters, and any further ones as JSON (for example
`{"points": [[0, 20], [60, 90]]}`). The preview shows two periods (or the whole waveform). **Start generators**
runs them all. The generators are saved in the [workspace](workspaces.md).

### Replaying recorded signals

A recording can drive chosen signals instead of a waveform. The values change at their recorded times, so a logged drive becomes the
stimulus for one ECU while the restbus simulates the others. From scripts and MCP:

```python
t.replay_signals('drive.blf', ['EngineData.EngineSpeed', 'VehicleSpeed.WheelSpeed'], start=30, end=90, speed=2,
                 loop=True)
```

`start` and `end` select a window in seconds from the first frame. `speed` makes the replay faster (2) or slower (0.5). Signals that are not in the
recording are left out and reported.

## Plant and controller models (FMI)

A **Functional Mock-up Unit** (FMU, the free [FMI standard](https://fmi-standard.org), versions 2.0 and 3.0, for
co-simulation) runs as a node of the simulation: the model steps at a fixed step size, its inputs come from
received signals or simulation variables, and its outputs are sent in their messages or written to variables. Install
the `fmi` extra (`uv sync --extra fmi`, which installs FMPy).

```python
from can_explorer.scripting import FmuNode


class Vehicle(FmuNode):
    fmu = 'models/vehicle.fmu'            # Relative to the script
    step = 0.001                          # Seconds; default: the FMU's default experiment
    inputs = {'throttle': 'EngineControl.Throttle', 'grade': 'var:road_grade'}
    outputs = {'speed': 'VehicleSpeed.WheelSpeed', 'rpm': 'var:engine_rpm'}
    parameters = {'mass': 1500}           # Set before initialisation
    scaling = {'speed': (3.6, 0)}         # m/s → km/h: value · scale + offset
```

When the simulation starts, the mapping is checked against the model description and the database: unknown
variables, inputs that are not inputs (or tunable parameters), unknown signals, and units that differ without a
scaling are logged. A step that starts more than one step size late is an **overrun**. Overruns are counted, together with the
largest lateness, and shown when the node stops. When the model falls more than ten steps behind, the schedule is
moved (a *resync*, also counted); the model's time then runs behind the wall clock. Model exchange FMUs (which
need a solver) are refused with a message.

## Fault injection

Fault injection rules change **every frame CANExplorer sends on the connection**: from the restbus, the
[gateway](bus-gateway.md), simulation nodes, the transmit list and test scripts. While a rule is active, a red
banner at the top of the connection says so on every page. Click it to open the rules.

A rule selects frames by identifiers in the [filter syntax](filters.md) (`100`, `100-1FF ext`) or by a database
message name, optionally only every n-th frame (`every`) or with a `probability`. It then applies one action:

| Action | Parameters | What is sent |
|---|---|---|
| `drop` | — | nothing |
| `delay` | `delay`, `delay_max` | the frame `delay` seconds later (a random time up to `delay_max` when given) |
| `min_cycle` | `cycle` | at most one frame per identifier every `cycle` seconds: a longer cycle time |
| `burst` | `count`, `gap` | the frame `count` times, `gap` seconds apart |
| `duplicate` | `count` | the frame `count` times at once |
| `reorder` | `window` | `window` frames held, then sent in reverse order |
| `set_signal` / `offset_signal` | `signal`, `value` | a signal set to `value`, or offset by it (the selector is a message name) |
| `freeze_signal` | `signal` | a signal kept at the first value the rule saw, e.g. a frozen alive counter |
| `flip_bits` | `bits` | the frame with these bits inverted (bit 0 is the least significant bit of byte 0) |
| `set_dlc` | `dlc` | the frame cut or padded with zeros to `dlc` bytes (the next CAN FD length for FD frames) |

**Triggers**: a rule starts `start_after` seconds after it is added, or when a frame matches its `start_condition`
(the [trigger condition](recording-and-replay.md) syntax, e.g. `EngineData.EngineSpeed > 3000`). It stops after
`duration` seconds, or when a frame matches its `stop_condition`. Each rule counts the frames it matched and changed. A
`seed` makes random choices repeatable.

On the page, enter the name, action and selector, and the other parameters as JSON, for example
`{"probability": 0.1, "seed": 7}`. Rules are saved in the workspace, but they come back **disabled**: tick a rule
to arm it. A workspace never starts fault injection by itself.

While rules are set, the restbus times every message in software, so that the hardware does not repeat a frame past
the rules. When a [recording](recording-and-replay.md) is made while frames are changed, a file
`<recording>.manipulations.csv` next to it lists each changed frame (time, rule, action, identifier), because the
log formats have no place for such marks.

### Breaking E2E and SecOC on purpose

For restbus messages with AUTOSAR E2E protection (profiles 2, 5 and 22) or SecOC, **Break E2E / SecOC** computes
each frame correctly and then breaks it in exactly one way, so a test checks the one fault it means to:

| Fault | Frames sent |
|---|---|
| `freeze_counter` | the same alive counter in every frame, with a correct CRC over it |
| `skip_counter` | the counter jumping by more than 1, with correct CRCs |
| `wrong_crc` | a counting counter with an inverted CRC |
| `wrong_data_id` | a CRC that is correct for another Data ID |
| `repeat_freshness` | the same SecOC freshness value in every frame, with a correct MAC over it |
| `corrupt_mac` | a fresh freshness value with every MAC bit inverted |
| `truncate_mac` | a correctly secured frame with its last byte cut off |

Choose **(protect correctly)** to send correct frames again.

## Network management node

The page runs an **AUTOSAR CAN NM** node: the state machine of the AUTOSAR CAN Network Management specification
(Bus-Sleep, Repeat Message, Normal Operation, Ready Sleep, Prepare Bus-Sleep) with its timers. The node sends its NM
PDU (node identifier in byte 0, control bit vector in byte 1) every cycle time while it keeps the network awake, and
listens to the NM PDUs of the network (identifiers 0x500–0x5FF by default). **Request network** wakes the network
or keeps it awake, **Release network** lets it go to sleep when no other node needs it. A received Repeat Message
Request bit sends every node back to Repeat Message. The last state changes are shown below the buttons.

In simulation scripts, an `NmNode` is controlled by a shared variable, so panels can wake and release the network:

```python
from can_explorer.scripting import NmNode


class BodyNm(NmNode):
    node_id = 0x21
    nm_id = 0x521
    request_variable = 'body_awake'   # 1: requested, 0: released
    cycle_time, timeout = 0.5, 2.0
```

Not implemented: OSEK/VDX direct NM (the token ring), immediate transmissions, bus load reduction, the coordinator
sleep bit and the car wake-up bit.

## Error frames

Sending error frames and provoking bus-off are not part of fault injection in this version.
