"""Declared variables: the shared data of a simulation and a bench, like CANoe system variables.

A **VariableDeclaration** gives a variable a namespaced name (`Bench::KL15`, `Plant::VehicleSpeed`; namespaces are
separated by `::`), a type, a unit, a range, an initial value, a description and an access flag:

- `bool`, `int`, `float`, `string`;
- `enum`: an integer with value names (`{0: 'Off', 1: 'On'}`), set by number or by name;
- `array`: a fixed number (`length`, 0: any) of `int` or `float` elements (`element`).

`minimum`/`maximum` apply to numbers and to every array element. A value of the wrong type or outside the range is
**refused** (`VariableError`), never clamped. `read_only` variables (measured inputs) are written by bindings, nodes
and tests, but not by panels, the GUI or MCP (`Variables.set_by_user`).

**Variables** holds the values. Declared names are checked on every write; undeclared names keep working as before
declarations existed (scripts set any name), and once any variable is declared each undeclared name is reported once
through `warn`.

Declarations are saved in the workspace and exported to / imported from a standalone JSON file
(`save_declarations`, `load_declarations`). `import_vsysvar` reads the XML variable files of CANoe.

Qt-free.
"""

import json
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

TYPES = ('bool', 'int', 'float', 'string', 'enum', 'array')
ELEMENT_TYPES = ('int', 'float')
SEPARATOR = '::'
FILE_FORMAT = 'canexplorer-variables'
FILE_VERSION = 1

_SEGMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*$')


class VariableError(ValueError):
    """A value or declaration that does not fit."""


def check_name(name: str) -> str:
    """The name, stripped, when it is `Segment(::Segment)*` with identifier segments; else VariableError."""
    name = str(name).strip()
    segments = name.split(SEPARATOR)
    if not name or not all(_SEGMENT.match(segment) for segment in segments):
        raise VariableError(
            f'{name!r} is not a variable name: use letters, digits and _, with namespaces separated by {SEPARATOR}'
        )
    return name


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    return None


@dataclass
class VariableDeclaration:
    name: str
    type: str = 'float'
    unit: str = ''
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    initial: Any = None
    description: str = ''
    read_only: bool = False
    values: Dict[int, str] = field(default_factory=dict)  # enum: value -> name
    length: int = 0  # array: number of elements, 0 for any
    element: str = 'float'  # array: element type

    def __post_init__(self) -> None:
        self.name = check_name(self.name)
        if self.type not in TYPES:
            raise VariableError(f'{self.name}: the type is one of {", ".join(TYPES)}, not {self.type!r}')
        if self.type == 'array' and self.element not in ELEMENT_TYPES:
            raise VariableError(f'{self.name}: array elements are int or float, not {self.element!r}')
        if self.length < 0:
            raise VariableError(f'{self.name}: an array length cannot be negative')
        if self.type == 'enum' and not self.values:
            raise VariableError(f'{self.name}: an enum needs value names')
        self.values = {int(value): str(text) for value, text in self.values.items()}
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise VariableError(f'{self.name}: the minimum {self.minimum:g} is above the maximum {self.maximum:g}')
        if self.initial is not None:
            self.initial = self.coerce(self.initial)

    # Names

    @property
    def namespace(self) -> str:
        return self.name.rpartition(SEPARATOR)[0]

    @property
    def short_name(self) -> str:
        return self.name.rpartition(SEPARATOR)[2]

    # Values

    def default(self) -> Any:
        """The value a variable starts with: its initial value, else zero/empty within the range."""
        if self.initial is not None:
            return self.initial
        if self.type == 'bool':
            return False
        if self.type == 'string':
            return ''
        if self.type == 'enum':
            return min(self.values)
        if self.type == 'array':
            return [self._number_default(self.element)] * self.length
        return self._number_default(self.type)

    def _number_default(self, kind: str) -> Any:
        value = 0.0
        if self.minimum is not None and value < self.minimum:
            value = self.minimum
        elif self.maximum is not None and value > self.maximum:
            value = self.maximum
        return int(math.ceil(value)) if kind == 'int' else float(value)

    def _check_range(self, value: float, what: str = '') -> None:
        unit = f' {self.unit}' if self.unit else ''
        if math.isnan(value):
            raise VariableError(f'{self.name}{what}: not a number')
        if self.minimum is not None and value < self.minimum:
            raise VariableError(f'{self.name}{what}: {value:g}{unit} is below the minimum {self.minimum:g}{unit}')
        if self.maximum is not None and value > self.maximum:
            raise VariableError(f'{self.name}{what}: {value:g}{unit} is above the maximum {self.maximum:g}{unit}')

    def _scalar(self, kind: str, value: Any, what: str = '') -> Any:
        number = _number(value)
        if number is None:
            raise VariableError(f'{self.name}{what}: {value!r} is not a number')
        if kind == 'int':
            if not math.isfinite(number) or number != int(number):
                raise VariableError(f'{self.name}{what}: {value!r} is not an integer')
            self._check_range(number, what)
            return int(number)
        self._check_range(number, what)
        return float(number)

    def coerce(self, value: Any) -> Any:
        """`value` as this variable's type, or VariableError when it does not fit (type, range, enum names)."""
        if self.type == 'bool':
            if isinstance(value, bool):
                return value
            number = _number(value)
            if number in (0.0, 1.0):
                return bool(number)
            raise VariableError(f'{self.name}: {value!r} is not true/false (or 1/0)')
        if self.type == 'string':
            if not isinstance(value, str):
                raise VariableError(f'{self.name}: {value!r} is not a text')
            return value
        if self.type == 'enum':
            if isinstance(value, str):
                for number, text in self.values.items():
                    if text == value:
                        return number
                names = ', '.join(self.values.values())
                raise VariableError(f'{self.name}: {value!r} is not one of {names}')
            number = self._scalar('int', value)
            if number not in self.values:
                raise VariableError(f'{self.name}: {number} has no value name')
            return number
        if self.type == 'array':
            if not isinstance(value, (list, tuple)):
                raise VariableError(f'{self.name}: {value!r} is not a list')
            if self.length and len(value) != self.length:
                raise VariableError(f'{self.name}: {len(value)} elements instead of {self.length}')
            return [self._scalar(self.element, item, f'[{index}]') for index, item in enumerate(value)]
        return self._scalar(self.type, value)

    def value_text(self, value: Any) -> str:
        """A value for display: enum names, numbers with the unit."""
        if self.type == 'enum' and value in self.values:
            return f'{self.values[value]} ({value})'
        if isinstance(value, bool) or value is None:
            return str(value).lower()
        if isinstance(value, float):
            text = f'{value:.6g}'
        elif isinstance(value, list):
            text = '[' + ', '.join(f'{item:.6g}' if isinstance(item, float) else str(item) for item in value) + ']'
        else:
            text = str(value)
        return f'{text} {self.unit}' if self.unit and self.type in ('int', 'float', 'array') else text

    # Serialisation

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {'name': self.name, 'type': self.type}
        for key in ('unit', 'description'):
            if getattr(self, key):
                data[key] = getattr(self, key)
        for key in ('minimum', 'maximum', 'initial'):
            if getattr(self, key) is not None:
                data[key] = getattr(self, key)
        if self.read_only:
            data['read_only'] = True
        if self.type == 'enum':
            data['values'] = {str(value): text for value, text in self.values.items()}
        if self.type == 'array':
            data['length'] = self.length
            data['element'] = self.element
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'VariableDeclaration':
        if not isinstance(data, dict) or 'name' not in data:
            raise VariableError(f'Not a variable declaration: {data!r}')

        def optional_number(key: str) -> Optional[float]:
            value = data.get(key)
            if value is None:
                return None
            number = _number(value)
            if number is None:
                raise VariableError(f'{data["name"]}: {key} {value!r} is not a number')
            return number

        try:
            values = {int(value): str(text) for value, text in dict(data.get('values') or {}).items()}
            length = int(data.get('length', 0))
        except (TypeError, ValueError) as e:
            raise VariableError(f'{data["name"]}: {e}') from None
        return cls(
            name=str(data['name']),
            type=str(data.get('type', 'float')),
            unit=str(data.get('unit', '')),
            minimum=optional_number('minimum'),
            maximum=optional_number('maximum'),
            initial=data.get('initial'),
            description=str(data.get('description', '')),
            read_only=bool(data.get('read_only', False)),
            values=values,
            length=length,
            element=str(data.get('element', 'float')),
        )


class Declarations:
    """The declared variables of a simulation, by name, in declaration order."""

    def __init__(self, declarations: Iterable[VariableDeclaration] = ()):
        self._by_name: Dict[str, VariableDeclaration] = {}
        for declaration in declarations:
            self.add(declaration)

    def add(self, declaration: VariableDeclaration) -> None:
        """Add or replace the declaration of a name."""
        self._by_name[declaration.name] = declaration

    def remove(self, name: str) -> Optional[VariableDeclaration]:
        return self._by_name.pop(name, None)

    def get(self, name: str) -> Optional[VariableDeclaration]:
        return self._by_name.get(name)

    def __contains__(self, name: str) -> bool:
        return name in self._by_name

    def __iter__(self) -> Iterator[VariableDeclaration]:
        return iter(list(self._by_name.values()))

    def __len__(self) -> int:
        return len(self._by_name)

    def __bool__(self) -> bool:
        return bool(self._by_name)

    @property
    def names(self) -> List[str]:
        return list(self._by_name)

    def namespaces(self) -> List[str]:
        return sorted({declaration.namespace for declaration in self._by_name.values()})

    def clear(self) -> None:
        self._by_name.clear()

    def to_list(self) -> List[Dict[str, Any]]:
        return [declaration.to_dict() for declaration in self._by_name.values()]

    @classmethod
    def from_list(cls, entries: Iterable[Dict[str, Any]]) -> Tuple['Declarations', List[str]]:
        """Declarations from saved entries, and the problems of the entries that were skipped."""
        declarations, problems = cls(), []
        for entry in entries or []:
            try:
                declarations.add(VariableDeclaration.from_dict(entry))
            except VariableError as e:
                problems.append(str(e))
        return declarations, problems


def save_declarations(declarations: Iterable[VariableDeclaration], path: str | Path) -> Path:
    """Write declarations to a standalone JSON file, to share them between workspaces."""
    path = Path(path)
    data = {
        'format': FILE_FORMAT,
        'version': FILE_VERSION,
        'variables': [declaration.to_dict() for declaration in declarations],
    }
    path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    return path


def load_declarations(path: str | Path) -> Tuple[Declarations, List[str]]:
    """Declarations from a file written by `save_declarations` (or a `.vsysvar` file), and the problems found."""
    path = Path(path)
    if path.suffix.lower() == '.vsysvar':
        return import_vsysvar(path)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except OSError as e:
        raise VariableError(f'Cannot read {path.name}: {e}') from e
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise VariableError(f'{path.name} is not a variable declaration file') from None
    if not isinstance(data, dict) or data.get('format') != FILE_FORMAT:
        raise VariableError(f'{path.name} is not a variable declaration file')
    if int(data.get('version', 0)) > FILE_VERSION:
        raise VariableError(f'{path.name} was written by a newer CANExplorer (version {data["version"]})')
    return Declarations.from_list(data.get('variables', []))


# CANoe system variable files

# What we read from a <variable> element; every other attribute is reported, not silently dropped
_VSYSVAR_KNOWN = {
    'name',
    'type',
    'unit',
    'comment',
    'startValue',
    'minValue',
    'maxValue',
    'minValuePhys',
    'maxValuePhys',
    'readOnly',
    'arrayLength',
}
# Attributes that carry no meaning for CANExplorer's variables (storage and analysis options of CANoe)
_VSYSVAR_IGNORED = {'anlyzLocal', 'valueSequence', 'bitcount', 'isSigned', 'encoding', 'isPersistent', 'createdByUser'}


def _vsysvar_type(text: str) -> Tuple[str, str]:
    """(type, array element type) of a vsysvar type attribute, or ('', '') when unsupported."""
    text = text.strip().lower()
    if text in ('int', 'longlong', 'uint', 'ulonglong'):
        return 'int', ''
    if text in ('float', 'double'):
        return 'float', ''
    if text == 'string':
        return 'string', ''
    if text in ('intarray', 'longlongarray'):
        return 'array', 'int'
    if text in ('floatarray', 'doublearray'):
        return 'array', 'float'
    return '', ''


def import_vsysvar(path: str | Path) -> Tuple[Declarations, List[str]]:
    """Declarations from a CANoe system variable file (`.vsysvar`, XML), and what could not be taken over.

    Read: nested <namespace name=…> elements (joined with ::), <variable> with name, type (int, float, string and
    their array and 64-bit forms), unit, comment, startValue, min/maxValue, readOnly, arrayLength, and a <valuetable>
    with <valuetableentry value=… description=…> entries (an int variable with one becomes an enum). Struct and data
    variables, other elements and unknown attributes are reported. This reader follows files written by CANoe that
    we have seen; it was not checked against a schema from Vector.
    """
    path = Path(path)
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as e:
        raise VariableError(f'Cannot read {path.name}: {e}') from e
    declarations, problems = Declarations(), []
    unknown_attributes: Dict[str, int] = {}

    def number(text: Optional[str]) -> Optional[float]:
        if text is None or text == '':
            return None
        try:
            return float(text)
        except ValueError:
            return None

    def visit(element: ET.Element, namespace: List[str]) -> None:
        for child in element:
            tag = child.tag.rpartition('}')[2]
            if tag == 'namespace':
                name = child.get('name', '').strip()
                visit(child, namespace + [name] if name else namespace)
            elif tag == 'variable':
                read_variable(child, namespace)
            elif tag not in ('valuetable',):
                problems.append(f'<{tag}> elements are not read')

    def read_variable(element: ET.Element, namespace: List[str]) -> None:
        short = element.get('name', '').strip()
        full = SEPARATOR.join(namespace + [short])
        for attribute in element.attrib:
            if attribute not in _VSYSVAR_KNOWN and attribute not in _VSYSVAR_IGNORED:
                unknown_attributes[attribute] = unknown_attributes.get(attribute, 0) + 1
        kind, element_type = _vsysvar_type(element.get('type', ''))
        if not kind:
            problems.append(f'{full}: type {element.get("type")!r} is not supported; skipped')
            return
        values: Dict[int, str] = {}
        for table in element.iter():
            if table.tag.rpartition('}')[2] == 'valuetableentry':
                value, text = table.get('value'), table.get('description') or table.get('name') or ''
                try:
                    values[int(float(value))] = text
                except (TypeError, ValueError):
                    problems.append(f'{full}: value table entry {value!r} is not a number')
        if values and kind == 'int':
            kind = 'enum'
        minimum = number(element.get('minValuePhys', element.get('minValue')))
        maximum = number(element.get('maxValuePhys', element.get('maxValue')))
        if minimum is not None and maximum is not None and minimum == maximum:
            minimum = maximum = None  # CANoe writes 0/0 for "no range"
        initial: Any = element.get('startValue')
        if initial is not None and kind in ('int', 'float', 'enum'):
            initial = number(initial)
        elif initial is not None and kind == 'array':
            initial = None  # Array start values are not read
        try:
            declaration = VariableDeclaration(
                name=full,
                type=kind,
                unit=element.get('unit', ''),
                minimum=minimum if kind != 'enum' else None,
                maximum=maximum if kind != 'enum' else None,
                initial=initial,
                description=element.get('comment', ''),
                read_only=element.get('readOnly', 'false').lower() == 'true',
                values=values,
                length=int(element.get('arrayLength', 0) or 0) if kind == 'array' else 0,
                element=element_type or 'float',
            )
        except (VariableError, ValueError) as e:
            problems.append(f'{full}: {e}')
            return
        declarations.add(declaration)

    visit(root, [])
    for attribute, count in sorted(unknown_attributes.items()):
        problems.append(f'Attribute {attribute!r} ({count} variable{"s" if count != 1 else ""}) is not read')
    return declarations, problems


# Values


class Variables:
    """Shared variables of a simulation: set by nodes, panels, tests, bindings or the user.

    `on_change(name, value)` is called when a value changes. `warn(text)` reports undeclared names once each, as soon
    as any variable is declared."""

    def __init__(self, on_change: Callable[[str, Any], None], warn: Optional[Callable[[str], None]] = None):
        self._values: Dict[str, Any] = {}
        self._on_change = on_change
        self._warn = warn
        self.declarations = Declarations()
        self._warned: set = set()

    # Declarations

    def declare(self, declaration: VariableDeclaration, reset: bool = True) -> None:
        """Declare (or redeclare) a variable. Its value becomes the initial value when `reset` or when the current
        value does not fit the declaration."""
        self.declarations.add(declaration)
        self._warned.discard(declaration.name)
        current = self._values.get(declaration.name)
        if not reset and declaration.name in self._values:
            try:
                value = declaration.coerce(current)
            except VariableError:
                value = declaration.default()
        else:
            value = declaration.default()
        self._store(declaration.name, value)

    def undeclare(self, name: str) -> None:
        """Remove a declaration; the variable keeps its value as an undeclared one."""
        self.declarations.remove(name)

    def set_declarations(self, declarations: Iterable[VariableDeclaration]) -> None:
        """Replace all declarations (e.g. from a workspace); declared variables start at their initial values."""
        self.declarations.clear()
        for declaration in declarations:
            self.declare(declaration)

    def declaration(self, name: str) -> Optional[VariableDeclaration]:
        return self.declarations.get(name)

    # Values

    def get(self, name: str, default: Any = None) -> Any:
        """Value of a variable, or `default` when it was never set."""
        return self._values.get(name, default)

    def __getitem__(self, name: str) -> Any:
        return self._values[name]

    def __setitem__(self, name: str, value: Any) -> None:
        self.set(name, value)

    def __contains__(self, name: str) -> bool:
        return name in self._values

    def check(self, name: str, value: Any) -> Any:
        """The value a write of `value` would store (converted to the declared type); VariableError if refused."""
        declaration = self.declarations.get(name)
        if declaration is not None:
            return declaration.coerce(value)
        return value

    def set(self, name: str, value: Any) -> None:
        """Set a variable; `@on_variable` handlers and panels are notified when the value changes. A declared
        variable refuses values of the wrong type or outside its range (VariableError)."""
        declaration = self.declarations.get(name)
        if declaration is not None:
            value = declaration.coerce(value)
        elif self.declarations and name not in self._warned:
            self._warned.add(name)
            if self._warn is not None:
                self._warn(f'Variable {name!r} is not declared')
        self._store(name, value)

    def set_by_user(self, name: str, value: Any) -> None:
        """Set from a panel, the GUI or MCP: read-only variables are refused."""
        declaration = self.declarations.get(name)
        if declaration is not None and declaration.read_only:
            raise VariableError(f'{name} is read-only')
        self.set(name, value)

    def _store(self, name: str, value: Any) -> None:
        changed = name not in self._values or self._values[name] != value
        self._values[name] = value
        if changed:
            self._on_change(name, value)

    def items(self):
        return self._values.items()

    def clear(self) -> None:
        self._values.clear()

    def text(self, name: str) -> str:
        """The value of a variable for display (enum names and units of declared variables)."""
        value = self._values.get(name)
        declaration = self.declarations.get(name)
        return declaration.value_text(value) if declaration is not None else _plain_text(value)


def _plain_text(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return str(value).lower()
    if isinstance(value, float):
        return f'{value:.6g}'
    return str(value)


def parse_value_text(text: str) -> Any:
    """A value typed by a user: true/false, an integer (decimal or 0x hex), a number, a [list], else the text."""
    text = text.strip()
    if text.lower() in ('true', 'false'):
        return text.lower() == 'true'
    if text.startswith('[') and text.endswith(']'):
        items = [item for item in text[1:-1].split(',') if item.strip()]
        return [parse_value_text(item) for item in items]
    try:
        return int(text, 0)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text
