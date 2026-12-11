# Variables and bindings

The file formats and Python API of [declared variables and bindings](../user-guide/hil-io.md). Both are stored in
workspaces under the connection's `simulation` entry; declarations can also be exported to a file of their own.

## Declaration files

```json
{
  "format": "canexplorer-variables",
  "version": 1,
  "variables": [
    {"name": "Bench::KL30", "type": "float", "unit": "V", "minimum": 0, "maximum": 16, "initial": 12.0,
     "description": "Battery voltage"},
    {"name": "Bench::Mode", "type": "enum", "values": {"0": "Off", "1": "Run"}, "read_only": true},
    {"name": "Plant::Temperatures", "type": "array", "length": 4, "element": "float", "unit": "degC"}
  ]
}
```

| Key | Type | Default | Meaning |
|---|---|---|---|
| `name` | text | required | `Segment(::Segment)*`, segments are identifiers |
| `type` | text | `float` | `bool`, `int`, `float`, `string`, `enum`, `array` |
| `unit` | text | `""` | |
| `minimum`, `maximum` | number | none | Range of numbers and of every array element |
| `initial` | value | none | Start value; must fit the declaration |
| `description` | text | `""` | |
| `read_only` | bool | `false` | Not writable from panels, the GUI and MCP |
| `values` | object | — | `enum` only: value (as text) → name; required |
| `length` | integer | `0` | `array` only: number of elements, 0 for any |
| `element` | text | `float` | `array` only: `int` or `float` |

Entries that do not fit are skipped and reported; the others load.

## Bindings in workspaces

```json
"simulation": {
  "scripts": ["nodes.py"],
  "variables": [ … declarations as above … ],
  "bindings": [
    {"source": "EngineData.EngineSpeed", "target": "var:Plant::Rpm"},
    {"source": "var:Plant::Rpm", "target": "io:daq/ao0", "scale": 0.001, "name": "rpm to volts"},
    {"source": "io:daq/ai0", "target": "var:Bench::Coolant", "table": [[0.5, 120], [4.5, -40]]},
    {"source": "var:Bench::KL15", "target": "io:relays/K1", "enabled": false}
  ],
  "plotted_variables": ["Plant::Rpm"]
}
```

| Key | Default | Meaning |
|---|---|---|
| `source`, `target` | required | `var:NAME`, `Message.Signal` or `io:ALIAS/CHANNEL`; not the same endpoint |
| `scale`, `offset` | 1, 0 | target = source × scale + offset |
| `table` | none | `[x, y]` points (at least two, distinct x) used instead of scale and offset |
| `name` | `""` | Shown instead of `source → target` |
| `enabled` | `true` | |

The I/O devices are saved at the top level of the workspace:

```json
"io": [{"alias": "daq", "driver": "nidaqmx", "device_id": "Dev1", "options": {"channels": [ … ]}}]
```

## Python

```python
from can_explorer.core.hil.variables import VariableDeclaration, Variables, load_declarations
from can_explorer.core.hil.bindings import Binding, BindingEngine, check_bindings
from can_explorer.core.hil.io_manager import IoManager
```

| Name | What it does |
|---|---|
| `Variables.declare(declaration, reset=True)` | Declare or redeclare; the value becomes the initial one (with `reset=False`: kept if it still fits) |
| `Variables.declaration(name)` | The `VariableDeclaration`, or `None` |
| `Variables.set(name, value)` / `variables[name] = value` | Raises `VariableError` (a `ValueError`) for a declared variable and a value that does not fit |
| `Variables.set_by_user(name, value)` | Also refuses read-only variables |
| `VariableDeclaration.coerce(value)` | The value as stored, or `VariableError` |
| `load_declarations(path)` | `(Declarations, problems)` from a `.json` or `.vsysvar` file |
| `IoManager.open(alias, driver, device_id, **options)` | Open an I/O device; `write`, `force`, `release`, `safe_state`, `poll_sync`, `value` |
| `check_bindings(bindings, declarations, database, io_channels, other_writers)` | The problems of a set of bindings |

`ScriptRuntime.bindings` is the `BindingEngine` of a simulation and `ScriptRuntime.io` its `IoManager`; the bindings
run while the simulation runs.
