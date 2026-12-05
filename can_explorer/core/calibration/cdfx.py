"""ASAM CDF 2.x (CDFX) calibration datasets: reading them, and writing new values into an existing CDFX file.

What is used, and why only this: the CDF schema (XSD/DTD) and its reference guide are available to ASAM members
only. The public parts (the ASAM CDF wiki and the reference guide's table of contents) name the elements but not
their order. So this module

- **reads** CDFX files by element name, in any order: every SW-INSTANCE with its SHORT-NAME, CATEGORY,
  SW-VALUE-CONT / SW-VALUES-PHYS (V numbers, VT texts, VG groups), UNIT-DISPLAY-NAME, the axes in SW-AXIS-CONTS /
  SW-AXIS-CONT, and the quality history SW-CS-HISTORY / CS-ENTRY (STATE, DATE, CSUS, REMARK);
- **updates** an existing CDFX file (one written by a calibration tool): the V values of the instances in a dataset
  are replaced, everything else — the document structure, other instances, maturity and history, special data,
  comments — is kept as it was;
- does **not** create CDFX files from scratch: without the schema the element order cannot be confirmed. Use JSON
  or DCM datasets for new files, or start from a CDFX file of your calibration tool.

Maps: CDF groups the values of a map in VG elements. Which axis a group runs along is defined in the members-only
reference guide; it is told here from the counts (as many groups as X points of as many values as Y points, or the
other way round). A square map whose orientation cannot be told that way is reported, not guessed.

Values are physical values (CDF stores physical values); hex (0x…) and binary (0b…) numbers are read. Empty V
elements (NaN, infinities) are read as None.
"""

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from xml.etree import ElementTree

from can_explorer.core.calibration.calibration import CalibrationError, Dataset

SCALAR_CATEGORIES = {'VALUE', 'DEPENDENT_VALUE', 'BOOLEAN'}
AXIS_CATEGORIES = {'COM_AXIS', 'CURVE_AXIS', 'RES_AXIS'}
KIND_OF_CATEGORY = {
    'VALUE': 'VALUE',
    'DEPENDENT_VALUE': 'VALUE',
    'BOOLEAN': 'VALUE',
    'ASCII': 'ASCII',
    'VAL_BLK': 'VAL_BLK',
    'CURVE': 'CURVE',
    'MAP': 'MAP',
    'COM_AXIS': 'AXIS_PTS',
    'CURVE_AXIS': 'AXIS_PTS',
    'RES_AXIS': 'AXIS_PTS',
}
_PROLOG = re.compile(r'^\s*(<\?xml[^>]*\?>)?\s*(<!DOCTYPE[^>]*>)?', re.DOTALL)


def _local(tag: Any) -> str:
    return tag.rsplit('}', 1)[-1] if isinstance(tag, str) else ''


def _child(element, name: str):
    return next((child for child in element if _local(child.tag) == name), None)


def _children(element, name: str) -> List:
    return [child for child in element if _local(child.tag) == name]


def _text(element, name: str) -> str:
    child = _child(element, name) if element is not None else None
    return (child.text or '').strip() if child is not None else ''


def _number(text: Optional[str]):
    text = (text or '').strip()
    if not text:
        return None
    lowered = text.lower()
    try:
        if lowered.startswith(('0x', '-0x')):
            return int(lowered, 16)
        if lowered.startswith(('0b', '-0b')):
            return int(lowered, 2)
        value = float(text)
    except ValueError as e:
        raise CalibrationError(f'{text!r} is not a number') from e
    return int(value) if value.is_integer() and 'e' not in lowered and '.' not in text else value


def _values(container) -> Tuple[List[Any], List[List[Any]]]:
    """The values of a SW-VALUES-PHYS: all of them in document order, and the VG groups (empty without groups)."""
    flat: List[Any] = []
    groups: List[List[Any]] = []
    if container is None:
        return flat, groups

    def walk(element, group: Optional[List[Any]]) -> None:
        for child in element:
            name = _local(child.tag)
            if name == 'V':
                value = _number(child.text)
            elif name == 'VT':
                value = child.text or ''
            elif name == 'VG':
                inner: List[Any] = []
                walk(child, inner)
                groups.append(inner)
                continue
            else:
                continue
            flat.append(value)
            if group is not None:
                group.append(value)

    walk(container, None)
    return flat, groups


def _instances(root) -> List:
    return [element for element in root.iter() if _local(element.tag) == 'SW-INSTANCE']


def _history(instance) -> List[Dict[str, str]]:
    history = _child(instance, 'SW-CS-HISTORY')
    if history is None:
        return []
    return [
        {
            key: _text(entry, tag)
            for key, tag in (('state', 'STATE'), ('date', 'DATE'), ('user', 'CSUS'), ('remark', 'REMARK'))
            if _text(entry, tag)
        }  # fmt: skip
        for entry in _children(history, 'CS-ENTRY')
    ]


def _map_rows(name: str, groups: List[List[Any]], flat: List[Any], axes: List[List[Any]]) -> List[List[Any]]:
    """values[y][x] of a map from its VG groups and axis lengths."""
    if len(axes) < 2:
        raise CalibrationError(f'{name}: a map needs two axes')
    nx, ny = len(axes[0]), len(axes[1])
    if len(flat) != nx * ny:
        raise CalibrationError(f'{name}: {len(flat)} values for {nx} × {ny} axis points')
    if nx == ny and not groups:
        raise CalibrationError(f'{name}: a square map without VG groups: the orientation cannot be told')
    if groups and nx != ny:
        if len(groups) == nx and all(len(group) == ny for group in groups):  # A group per X point
            return [[groups[x][y] for x in range(nx)] for y in range(ny)]
        if len(groups) == ny and all(len(group) == nx for group in groups):  # A group per Y point
            return [list(group) for group in groups]
    raise CalibrationError(
        f'{name}: the orientation of the map cannot be told from its {len(groups)} value groups and its '
        f'{nx} × {ny} axis points'
    )


def parse_cdfx(text: Union[str, bytes]) -> Tuple[Dataset, Dict[str, str]]:
    """(dataset, problems by name) of a CDFX document. Dataset entries are like those of the JSON and DCM datasets
    ({'kind', 'value', 'axes'?, 'unit'?}), with 'maturity' (the STATE of the newest CS-ENTRY) and 'history'."""
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as e:
        raise CalibrationError(f'Not a readable CDFX file: {e}') from e
    if _local(root.tag) != 'MSRSW':
        raise CalibrationError(f'Not a CDFX file: the root element is {_local(root.tag)}, not MSRSW')
    dataset: Dataset = {}
    problems: Dict[str, str] = {}
    for instance in _instances(root):
        name = _text(instance, 'SHORT-NAME')
        if not name:
            continue  # An array element (SW-ARRAY-INDEX) inside another instance
        category = _text(instance, 'CATEGORY').upper()
        kind = KIND_OF_CATEGORY.get(category)
        if kind is None:
            problems[name] = f'category {category or "(none)"} is not supported'
            continue
        value_cont = _child(instance, 'SW-VALUE-CONT')
        flat, groups = _values(_child(value_cont, 'SW-VALUES-PHYS') if value_cont is not None else None)
        axes = []
        axis_conts = _child(instance, 'SW-AXIS-CONTS')
        for axis in _children(axis_conts, 'SW-AXIS-CONT') if axis_conts is not None else []:
            axes.append(_values(_child(axis, 'SW-VALUES-PHYS'))[0])
        entry: Dict[str, Any] = {'kind': kind}
        unit = _text(value_cont, 'UNIT-DISPLAY-NAME') if value_cont is not None else ''
        try:
            if kind == 'VALUE':
                if len(flat) != 1:
                    raise CalibrationError(f'{len(flat)} values for a {category}')
                entry['value'] = flat[0]
            elif kind == 'ASCII':
                entry['value'] = ''.join(str(value) for value in flat if value is not None)
            elif kind in ('VAL_BLK', 'AXIS_PTS'):
                entry['value'] = flat
            elif kind == 'CURVE':
                entry['value'] = flat
                entry['axes'] = axes[:1]
            else:
                entry['value'] = _map_rows(name, groups, flat, axes)
                entry['axes'] = axes[:2]
        except CalibrationError as e:
            problems[name] = str(e).removeprefix(f'{name}: ')
            continue
        if unit:
            entry['unit'] = unit
        history = _history(instance)
        if history:
            entry['history'] = history
            if history[0].get('state'):
                entry['maturity'] = history[0]['state']  # The newest entry comes first
        dataset[name] = entry
    return dataset, problems


def load_cdfx(path: Union[str, Path]) -> Dataset:
    """A CDFX file as a dataset; instances that cannot be read raise (see parse_cdfx for the problems instead)."""
    dataset, problems = parse_cdfx(Path(path).read_bytes())
    if problems and not dataset:
        details = '; '.join(f'{name}: {problem}' for name, problem in problems.items())
        raise CalibrationError(f'No readable values in {Path(path).name}: {details}')
    return dataset


def _format(value: Any) -> str:
    if isinstance(value, bool):
        return '1' if value else '0'
    if isinstance(value, float):
        return repr(value) if not value.is_integer() else str(int(value))
    return str(value)


def _replace(container, values: List[Any], name: str) -> None:
    """Write `values` into the V elements of a SW-VALUES-PHYS, in document order (VG groups kept)."""
    elements = [element for element in container.iter() if _local(element.tag) == 'V']
    if len(elements) != len(values):
        raise CalibrationError(f'{name}: the file has {len(elements)} values, the dataset {len(values)}')
    for element, value in zip(elements, values, strict=True):
        element.text = _format(value)


def update_cdfx(template: Union[str, Path], dataset: Dataset, target: Union[str, Path]) -> Dict[str, str]:
    """Write the values of a dataset into a copy of an existing CDFX file (`template`), keeping everything else.
    Returns the problems by name (instances not in the file, or with a different number of values)."""
    raw = Path(template).read_text(encoding='utf-8')
    root = ElementTree.fromstring(raw, ElementTree.XMLParser(target=ElementTree.TreeBuilder(insert_comments=True)))
    if _local(root.tag) != 'MSRSW':
        raise CalibrationError(f'{Path(template).name} is not a CDFX file')
    namespace = root.tag[1:].split('}')[0] if root.tag.startswith('{') else ''
    if namespace:
        ElementTree.register_namespace('', namespace)
    by_name = {_text(instance, 'SHORT-NAME'): instance for instance in _instances(root)}
    problems: Dict[str, str] = {}
    for name, entry in dataset.items():
        instance = by_name.get(name)
        if instance is None:
            problems[name] = 'not in the CDFX file'
            continue
        try:
            value_cont = _child(instance, 'SW-VALUE-CONT')
            values_phys = _child(value_cont, 'SW-VALUES-PHYS') if value_cont is not None else None
            if values_phys is None:
                raise CalibrationError(f'{name}: no SW-VALUES-PHYS')
            value = entry.get('value')
            category = _text(instance, 'CATEGORY').upper()
            if category == 'ASCII':
                texts = [element for element in values_phys.iter() if _local(element.tag) == 'VT']
                if len(texts) != 1:
                    raise CalibrationError(f'{name}: the file has {len(texts)} texts')
                texts[0].text = str(value)
                continue
            if category == 'MAP':
                current, _ = parse_cdfx(ElementTree.tostring(_wrap(instance)))
                if name not in current:
                    raise CalibrationError(f'{name}: the map in the file cannot be read')
                flat = _map_flat_like(instance, value)
            elif isinstance(value, list):
                flat = value
            else:
                flat = [value]
            _replace(values_phys, flat, name)
            axis_conts = _child(instance, 'SW-AXIS-CONTS')
            for axis_cont, points in zip(
                _children(axis_conts, 'SW-AXIS-CONT') if axis_conts is not None else [],
                entry.get('axes') or [],
                strict=False,  # Axes the dataset does not give stay as they are
            ):
                axis_values = _child(axis_cont, 'SW-VALUES-PHYS')
                if axis_values is not None and points is not None:
                    _replace(axis_values, list(points), name)
        except CalibrationError as e:
            problems[name] = str(e).removeprefix(f'{name}: ')
    prolog = ''.join(part + '\n' for part in _PROLOG.match(raw).groups() if part)
    body = ElementTree.tostring(root, encoding='unicode')
    Path(target).write_text((prolog or '<?xml version="1.0" encoding="UTF-8"?>\n') + body + '\n', encoding='utf-8')
    return problems


def _wrap(instance):
    root = ElementTree.Element('MSRSW')
    root.append(instance)
    return root


def _map_flat_like(instance, rows: List[List[Any]]) -> List[Any]:
    """The values of map rows (values[y][x]) in the document order of the file's VG groups."""
    value_cont = _child(instance, 'SW-VALUE-CONT')
    _, groups = _values(_child(value_cont, 'SW-VALUES-PHYS'))
    ny, nx = len(rows), len(rows[0]) if rows else 0
    if groups and len(groups) == nx and all(len(group) == ny for group in groups) and nx != ny:
        return [rows[y][x] for x in range(nx) for y in range(ny)]
    return [value for row in rows for value in row]
