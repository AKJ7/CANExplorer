# HIL I/O and variables

A hardware-in-the-loop (HIL) bench drives an ECU's pins and reads its outputs while the rest of the network is
simulated. CANExplorer builds such a bench from three parts:

- **Declared variables**: the bench's shared values, with a type, unit, range and namespace (like CANoe's system
  variables).
- **I/O devices**: DAQ cards, LabJacks, Modbus I/O modules or USB I/O adapters, opened in the **HIL I/O** tool.
- **Bindings**: connections between variables, bus signals and I/O channels, so a received signal can drive an
  analogue output and a measured input can be sent on the bus.

!!! warning "Outputs drive real hardware"
    Writing or forcing an output changes voltages on the bench. Check the wiring and the channel ranges before you
    connect an ECU, and keep **All outputs safe** in reach.

## Declared variables

The **Variables** list of the [Simulation](simulation.md) view shows every variable. Declared variables are grouped
by namespace. Undeclared ones are names that scripts, panels or you have set; they appear greyed.

**Declare…** (or **✎** on a row) opens the declaration:

| Field | Meaning |
|---|---|
| Name | `Namespace::Name`, e.g. `Bench::KL30`; letters, digits and `_`, namespaces separated by `::` |
| Type | `bool`, `int`, `float`, `string`, `enum` (an integer with value names) or `array` (a list of `int` or `float`) |
| Unit | Shown with the value and carried into plots and recordings |
| Minimum, Maximum | The allowed range (numbers and every array element) |
| Initial value | The value at declaration and when a workspace opens; empty for zero, `false` or the empty text |
| Value names | For `enum`: `0=Off, 1=Run` |
| Length, Elements | For `array`: the number of elements (empty for any) and their type |
| Read-only | A measured value: bindings, nodes and tests set it, panels, the GUI and MCP cannot |

A declared variable **refuses** a value of the wrong type or outside its range. The value is not clamped and the
variable keeps its previous value. Scripts get a `VariableError` (a `ValueError`), the GUI shows the reason.
Integer variables accept whole numbers given as floats (`3.0`). Enum variables also accept their value names.

Undeclared names keep working, as before declarations existed. Once a simulation declares any variable, the console
reports each undeclared name once, so typos show up.

**⋯ → Import declarations…** reads a file exported by CANExplorer (`.json`) or a CANoe system variable file
(`.vsysvar`). Namespaces, types (`int`, `float`, `string`, their array and 64-bit forms), units, ranges, start
values, read-only flags and value tables (which make an `int` an `enum`) are taken over. Struct and data variables,
and anything else the file contains, are listed in the console instead of being dropped silently. The `.vsysvar`
reader follows files written by CANoe that we have seen; it was not checked against a schema from Vector.
**Export declarations…** writes the declarations to a `.json` file, so several workspaces can share them.

The check box on a numeric row **plots** the variable as `var:NAME` in the [signal plots](signal-plots.md). While a
recording to an **MF4** file runs, every variable change is written into the same file as a channel `var:NAME` with
its unit, on the same time axis as the frames. Other log formats keep frames only.

## Bindings

**Bindings…** connects variables, signals and I/O channels. A binding copies its **source** to its **target** each
time the source changes, while the simulation runs:

| Endpoint | As a source | As a target |
|---|---|---|
| `var:NAME` | the variable changes | the variable is set |
| `Message.Signal` | a frame with the signal is received | the message is sent: by the [restbus](restbus.md) when it sends that message, else cyclically (its cycle time from the database, else 100 ms) |
| `io:ALIAS/CHANNEL` | an input reads a new value | the output is written |

On the way the value is converted with **scale** and **offset** (`value × scale + offset`), or with a **table** of
`x:y` points (`0:0, 5:100`), interpolated linearly between the points and held at the ends. Values written to `int`,
`enum` and `bool` variables are rounded to the nearest integer; a value outside the target's range is refused and
counted as an error of the binding. A change spreads along chains (a signal sets a variable that drives an output),
but each endpoint is written at most once per change, so two bindings in opposite directions do not loop.

The dialog shows how often each binding wrote and its last error, and checks the whole set:

- variables that are not declared (once any is), signals missing from the database, I/O channels that are not open;
- an output used as a source, or an input as a target;
- two writers on one target, including FMU node outputs and signal generators;
- units that differ without a conversion, and source ranges that do not fit the target's range.

The problems are also written to the console when the simulation starts. Bindings, declarations and plotted
variables are saved in the [workspace](workspaces.md).

In scripts and tests the same variables are `self.variables` and `t.variables`; `variables.declaration(name)` returns a
declaration (type, unit, range), or `None` for an undeclared name. FMU nodes and signal generators keep their own
`'var:name'` targets; they appear in the binding checks.

## The HIL I/O tool

**HIL I/O** in the sidebar opens the I/O devices of the bench. Choose a **driver**, pick or type the **device id**,
give the device an **alias** and press **Open**. Bindings and tests name the channels as `io:ALIAS/CHANNEL`. Each
channel shows its kind, value, range and whether its timing runs in the device. Some drivers need **options**, a
JSON object (see below).

| Channel kind | Value | Unit |
|---|---|---|
| `digital_out`, `digital_in` | a level | high/low |
| `analog_out`, `analog_in` | a voltage | V |
| `pwm_out` | the duty cycle; the frequency is set next to it | % |
| `pwm_in` | the measured duty cycle | % |
| `frequency_in` | the measured frequency | Hz |
| `resistance_out` | a resistance | Ω |
| `current_in` | a current | A |

Outputs are written with the switch or the value field. A value outside the channel's range is refused before anything
is sent. **force…** overrides a channel. A forced output is written once and then ignores bindings until **Release**.
A forced input reports the forced value to bindings and tests, which helps to try a bench before it is wired. While
anything is forced, a banner says so and the sidebar marks the tool.

**All outputs safe** releases every force and writes each output's **safe value**: low, 0 V, 0 %, or the channel's
minimum (the simulated resistance output: its maximum). The same happens when a device is closed and when CANExplorer
quits. If the program crashes, nothing writes them, so use devices with a hardware watchdog where it matters.

Inputs are read every 50 ms on a worker thread per device. Timestamps are taken from the computer's clock when the
value is read. While an MF4 recording runs, every input change and every written output goes into it as
`io:ALIAS/CHANNEL`, next to the frames.

The I/O devices are saved in the workspace and opened again when it opens. A missing device is reported and the rest
of the workspace opens anyway.

### Drivers

| Driver | Devices | Install | Status |
|---|---|---|---|
| `simulated` | Every channel kind, no hardware | built in | — |
| `aio_usb` | Digital lines and analogue inputs of aio_usb adapters (the [Physical I/O](physical-io.md) devices) | `io` extra | experimental |
| `nidaqmx` | NI-DAQmx multifunction DAQ (USB, PCIe, PXI) | `daq` extra and NI's NI-DAQmx driver | experimental |
| `labjack` | LabJack T4, T7, T8 | `labjack` extra and LabJack's LJM library | experimental |
| `modbus` | Modbus TCP I/O modules | `modbus` extra | experimental |

*Experimental* means the driver was written from the vendor's published Python package and tested against fakes of
it, but not yet on a real device. Please report what works on yours.

**simulated** — outputs are wired back to inputs, so bindings and tests run on a desk: `do0…do3 → di0…di3`,
`ao0, ao1 → ai0, ai1`, `pwm0 → pwm_in0` (duty) and `freq_in0` (frequency), `res0` (a resistance) → `ai2` (the
voltage of a 10 kΩ divider from 5 V), `cur0` reads `ao0` through a 10 Ω load. The option `wiring` replaces the table:
`{"wiring": {"di0": "do3"}}`.

**aio_usb** — every line is an input unless listed in `outputs`: `{"outputs": [0, 1], "reference": 3.3}`
(`reference`: the analogue reference voltage). Close the adapter in the Physical I/O tool first.

**nidaqmx** — the device id is the NI-MAX name (`Dev1`). Without options, every analogue input and output (with the
widest range the device reports) and every digital line **as an input** is opened. Outputs and counters are only
opened when listed, so opening a device never drives a pin by surprise:

```json
{"channels": [
  {"name": "kl15", "physical": "port0/line0", "kind": "digital_out"},
  {"name": "ntc", "physical": "ai0", "kind": "analog_in", "minimum": 0, "maximum": 5},
  {"name": "fan", "physical": "ctr0", "kind": "pwm_out", "frequency": 200},
  {"name": "wheel", "physical": "ctr1", "kind": "frequency_in", "max_frequency": 5000},
  {"name": "load", "physical": "ai3", "kind": "current_in", "shunt": 0.1, "minimum": 0, "maximum": 0.02}
]}
```

Analogue and digital values are single on-demand samples (software timed). PWM generation and frequency and duty
measurement run in the device's counters. Changing a PWM output's duty or frequency restarts its counter; 0 % stops it.

**labjack** — the device id is `ANY` or a serial number or IP address; `device_type` (`T4`, `T7`, `T8`) and
`connection` (`USB`, `ETHERNET`, `WIFI`) narrow the search. The models differ in which registers exist and what
range they have, so the channels are always listed, by register name:

```json
{"device_type": "T7", "channels": [
  {"name": "AIN0", "kind": "analog_in", "minimum": -10, "maximum": 10},
  {"name": "DAC0", "kind": "analog_out", "minimum": 0, "maximum": 5},
  {"name": "ignition", "register": "FIO4", "kind": "digital_out"}
]}
```

Analogue and digital channels only; PWM and frequency through the DIO extended features are not supported yet.

**modbus** — the device id is `host` or `host:port` (default 502); `unit` is the Modbus device id (default 1).
Modbus does not say what a register means, so each channel names its table and address from the module's manual:

```json
{"unit": 1, "channels": [
  {"name": "K1", "kind": "digital_out", "table": "coil", "address": 0},
  {"name": "IN3", "kind": "digital_in", "table": "discrete", "address": 2},
  {"name": "AI0", "kind": "analog_in", "table": "input", "address": 0, "scale": 0.001, "signed": true},
  {"name": "AO0", "kind": "analog_out", "table": "holding", "address": 16, "scale": 0.001, "maximum": 10}
]}
```

`table` is `coil`, `discrete`, `input` or `holding`. Addresses count from 0 as sent on the wire; manuals that count
from 1 or write 40001 need that subtracted. A register is one 16-bit word: value = raw × `scale` + `offset`
(`signed` for two's complement). Writes are converted back, rounded, and refused when they do not fit 16 bits.

Not supported (yet): EtherCAT I/O terminals (the [EtherCAT tool](ethercat.md) does not exchange process data), the
Vector VT System (its protocol is not published), and firmware for an open I/O board.

## Agents (MCP)

The [MCP server](mcp.md#hil-variables-and-io) offers `list_variables`, `get_variable`, `declare_variables`,
`list_io_devices`, `open_io_device`, `read_io`, `close_io_device` and `io_safe_state` in every tier, and
`set_variable` in the control tier. Writing and forcing outputs (`write_io`, `force_io`) needs `can-mcp --allow-io`,
which no other flag grants. The in-app server works on the connection's variables and the HIL I/O tool's devices;
it has no I/O tier, so agents there can read I/O but not drive outputs.

## Command line

`can-test --variables bench.json` declares the variables of a file (repeatable; `.vsysvar` too) before the test
scripts run, so headless runs refuse the same wrong values as the application.
