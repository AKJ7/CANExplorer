"""ISOBUS object pools: the Virtual Terminal object pool of a working set (ISO 11783-6, the .iop file a VT receives)
and the device descriptor object pool (DDOP) of a Task Controller client (ISO 11783-10).

ISO 11783 is not public. The layouts here are those AgIsoStack++ (github.com/Open-Agriculture/AgIsoStack-plus-plus,
MIT) reads and writes: isobus_virtual_terminal_working_set_base.cpp (parse_next_object) for the VT objects,
isobus_device_descriptor_object_pool.cpp (deserialize_binary_object_pool) for the DDOP, isobus_virtual_terminal_objects
.cpp for the default colour palette. Only those are parsed:

- VT objects: the size of every object type AgIsoStack parses, the attributes it reads, the child objects (with
  their positions) and the objects referenced by attributes. An object type AgIsoStack does not parse (Animation,
  external object definitions and pointers, manufacturer-defined types) has no known size: the walk stops there and
  the rest of the pool is kept as raw bytes, labelled.
- DDOP: device (DVC), device element (DET), process data (DPD), property (DPT) and value presentation (DVP) objects.
  The device object has an extended structure label from TC version 4 on; the version is not in the pool, so both
  layouts are tried and the one after which the next object starts is used.

A pool is untrusted data: every count and length is checked against the bytes present, nothing is allocated from a
size the pool announces, and a malformed pool yields the objects before the damage plus a note.

render_svg draws a data mask, alarm mask or working set roughly (rectangles, ellipses, lines, polygons, strings and
numbers with their values, buttons, meters and bar graphs as their outlines) for debugging; it is not a VT: fonts,
pictures, clipping, scaling and the soft key area are not reproduced.
"""

import struct
from dataclasses import dataclass, field
from html import escape
from typing import Callable, Dict, List, Optional, Tuple

NULL_OBJECT_ID = 0xFFFF

OBJECT_TYPES = {
    0: 'WorkingSet',
    1: 'DataMask',
    2: 'AlarmMask',
    3: 'Container',
    4: 'SoftKeyMask',
    5: 'Key',
    6: 'Button',
    7: 'InputBoolean',
    8: 'InputString',
    9: 'InputNumber',
    10: 'InputList',
    11: 'OutputString',
    12: 'OutputNumber',
    13: 'OutputLine',
    14: 'OutputRectangle',
    15: 'OutputEllipse',
    16: 'OutputPolygon',
    17: 'OutputMeter',
    18: 'OutputLinearBarGraph',
    19: 'OutputArchedBarGraph',
    20: 'PictureGraphic',
    21: 'NumberVariable',
    22: 'StringVariable',
    23: 'FontAttributes',
    24: 'LineAttributes',
    25: 'FillAttributes',
    26: 'InputAttributes',
    27: 'ObjectPointer',
    28: 'Macro',
    29: 'AuxiliaryFunctionType1',
    30: 'AuxiliaryInputType1',
    31: 'AuxiliaryFunctionType2',
    32: 'AuxiliaryInputType2',
    33: 'AuxiliaryControlDesignatorType2',
    34: 'WindowMask',
    35: 'KeyGroup',
    36: 'GraphicsContext',
    37: 'OutputList',
    38: 'ExtendedInputAttributes',
    39: 'ColourMap',
    40: 'ObjectLabelReferenceList',
    41: 'ExternalObjectDefinition',
    42: 'ExternalReferenceNAME',
    43: 'ExternalObjectPointer',
    44: 'Animation',
    46: 'GraphicData',
    47: 'WorkingSetSpecialControls',
    48: 'ScaledGraphic',
}

# Fixed attributes per type: (name, offset, size; negative size: signed); 'ref' names are object references
U8, U16, U32, S16 = 1, 2, 4, -2
ATTRIBUTES: Dict[int, List[Tuple[str, int, int]]] = {
    0: [('background colour', 3, U8), ('selectable', 4, U8), ('active mask ref', 5, U16)],
    1: [('background colour', 3, U8), ('soft key mask ref', 4, U16)],
    2: [('background colour', 3, U8), ('soft key mask ref', 4, U16), ('priority', 6, U8), ('acoustic signal', 7, U8)],
    3: [('width', 3, U16), ('height', 5, U16), ('hidden', 7, U8)],
    4: [('background colour', 3, U8)],
    5: [('background colour', 3, U8), ('key code', 4, U8)],
    6: [
        ('width', 3, U16),
        ('height', 5, U16),
        ('background colour', 7, U8),
        ('border colour', 8, U8),
        ('key code', 9, U8),
        ('options', 10, U8),
    ],
    7: [
        ('background colour', 3, U8),
        ('width', 4, U16),
        ('foreground colour ref', 6, U16),
        ('variable ref', 8, U16),
        ('value', 10, U8),
        ('enabled', 11, U8),
    ],
    8: [
        ('width', 3, U16),
        ('height', 5, U16),
        ('background colour', 7, U8),
        ('font attributes ref', 8, U16),
        ('input attributes ref', 10, U16),
        ('options', 12, U8),
        ('variable ref', 13, U16),
        ('justification', 15, U8),
    ],
    9: [
        ('width', 3, U16),
        ('height', 5, U16),
        ('background colour', 7, U8),
        ('font attributes ref', 8, U16),
        ('options', 10, U8),
        ('variable ref', 11, U16),
        ('value', 13, U32),
        ('minimum', 17, U32),
        ('maximum', 21, U32),
        ('offset', 25, -4),
        ('number of decimals', 33, U8),
        ('format', 34, U8),
        ('justification', 35, U8),
        ('options 2', 36, U8),
    ],
    10: [('width', 3, U16), ('height', 5, U16), ('variable ref', 7, U16), ('value', 9, U8), ('options', 11, U8)],
    11: [
        ('width', 3, U16),
        ('height', 5, U16),
        ('background colour', 7, U8),
        ('font attributes ref', 8, U16),
        ('options', 10, U8),
        ('variable ref', 11, U16),
        ('justification', 13, U8),
    ],
    12: [
        ('width', 3, U16),
        ('height', 5, U16),
        ('background colour', 7, U8),
        ('font attributes ref', 8, U16),
        ('options', 10, U8),
        ('variable ref', 11, U16),
        ('value', 13, U32),
        ('offset', 17, -4),
        ('number of decimals', 25, U8),
        ('format', 26, U8),
        ('justification', 27, U8),
    ],
    13: [('line attributes ref', 3, U16), ('width', 5, U16), ('height', 7, U16), ('line direction', 9, U8)],
    14: [
        ('line attributes ref', 3, U16),
        ('width', 5, U16),
        ('height', 7, U16),
        ('line suppression', 9, U8),
        ('fill attributes ref', 10, U16),
    ],
    15: [
        ('line attributes ref', 3, U16),
        ('width', 5, U16),
        ('height', 7, U16),
        ('ellipse type', 9, U8),
        ('start angle', 10, U8),
        ('end angle', 11, U8),
        ('fill attributes ref', 12, U16),
    ],
    16: [
        ('width', 3, U16),
        ('height', 5, U16),
        ('line attributes ref', 7, U16),
        ('fill attributes ref', 9, U16),
        ('polygon type', 11, U8),
    ],
    17: [
        ('width', 3, U16),
        ('needle colour', 5, U8),
        ('border colour', 6, U8),
        ('arc and tick colour', 7, U8),
        ('options', 8, U8),
        ('number of ticks', 9, U8),
        ('start angle', 10, U8),
        ('end angle', 11, U8),
        ('minimum', 12, U16),
        ('maximum', 14, U16),
        ('variable ref', 16, U16),
        ('value', 18, U16),
    ],
    18: [
        ('width', 3, U16),
        ('height', 5, U16),
        ('colour', 7, U8),
        ('target line colour', 8, U8),
        ('options', 9, U8),
        ('number of ticks', 10, U8),
        ('minimum', 11, U16),
        ('maximum', 13, U16),
        ('variable ref', 15, U16),
        ('value', 17, U16),
        ('target value variable ref', 19, U16),
        ('target value', 21, U16),
    ],
    19: [
        ('width', 3, U16),
        ('height', 5, U16),
        ('colour', 7, U8),
        ('target line colour', 8, U8),
        ('options', 9, U8),
        ('start angle', 10, U8),
        ('end angle', 11, U8),
        ('bar graph width', 12, U16),
        ('minimum', 14, U16),
        ('maximum', 16, U16),
        ('variable ref', 18, U16),
        ('value', 20, U16),
        ('target value variable ref', 22, U16),
        ('target value', 24, U16),
    ],
    20: [
        ('width', 3, U16),
        ('actual width', 5, U16),
        ('actual height', 7, U16),
        ('format', 9, U8),
        ('options', 10, U8),
        ('transparency colour', 11, U8),
        ('raw data bytes', 12, U32),
    ],
    21: [('value', 3, U32)],
    23: [('colour', 3, U8), ('size', 4, U8), ('type', 5, U8), ('style', 6, U8)],
    24: [('colour', 3, U8), ('width', 4, U8), ('line art', 5, U16)],
    25: [('type', 3, U8), ('colour', 4, U8), ('pattern ref', 5, U16)],
    26: [('validation type', 3, U8)],
    27: [('value ref', 3, U16)],
    29: [('background colour', 3, U8), ('function type', 4, U8)],
    30: [('background colour', 3, U8), ('function type', 4, U8), ('input id', 5, U8)],
    31: [('background colour', 3, U8), ('function attributes', 4, U8)],
    32: [('background colour', 3, U8), ('function attributes', 4, U8)],
    33: [('pointer type', 3, U8), ('auxiliary object ref', 4, U16)],
    34: [
        ('width', 3, U8),
        ('height', 4, U8),
        ('window type', 5, U8),
        ('background colour', 6, U8),
        ('options', 7, U8),
        ('name ref', 8, U16),
        ('window title ref', 10, U16),
        ('window icon ref', 12, U16),
    ],
    35: [('options', 3, U8), ('name ref', 4, U16), ('icon ref', 6, U16)],
    36: [
        ('width', 3, U16),
        ('height', 5, U16),
        ('viewport x', 7, S16),
        ('viewport y', 9, S16),
        ('canvas width', 11, U16),
        ('canvas height', 13, U16),
        ('foreground colour', 23, U8),
        ('background colour', 24, U8),
        ('font attributes ref', 25, U16),
        ('line attributes ref', 27, U16),
        ('fill attributes ref', 29, U16),
        ('format', 31, U8),
        ('options', 32, U8),
        ('transparency colour', 33, U8),
    ],
    37: [('width', 3, U16), ('height', 5, U16), ('variable ref', 7, U16), ('value', 9, U8)],
    48: [('width', 3, U16), ('height', 5, U16), ('scale type', 7, U8), ('options', 8, U8), ('graphic ref', 9, U16)],
}


@dataclass
class VtObject:
    object_id: int
    object_type: int
    offset: int  # In the pool
    size: int
    attributes: Dict[str, object] = field(default_factory=dict)
    children: List[Tuple[int, int, int]] = field(default_factory=list)  # (object id, x, y)
    text: Optional[str] = None  # String of a string object or variable
    points: List[Tuple[int, int]] = field(default_factory=list)  # Polygon points
    macros: int = 0

    @property
    def type_name(self) -> str:
        return OBJECT_TYPES.get(self.object_type, f'type {self.object_type}')

    def references(self) -> List[int]:
        """Objects this one refers to: its children and the object references among its attributes."""
        refs = [child for child, _, _ in self.children]
        refs += [value for name, value in self.attributes.items() if name.endswith(' ref') and value != NULL_OBJECT_ID]
        return refs

    def to_dict(self) -> dict:
        result = {
            'id': self.object_id,
            'type': self.type_name,
            'offset': self.offset,
            'size': self.size,
            'attributes': dict(self.attributes),
        }
        if self.children:
            result['children'] = [{'id': child, 'x': x, 'y': y} for child, x, y in self.children]
        if self.text is not None:
            result['text'] = self.text
        if self.points:
            result['points'] = [list(point) for point in self.points]
        if self.macros:
            result['macros'] = self.macros
        return result


@dataclass
class ObjectPool:
    """A parsed VT object pool: its objects by ID, in pool order, and a note when the walk stopped early."""

    objects: Dict[int, VtObject] = field(default_factory=dict)
    order: List[int] = field(default_factory=list)
    unparsed: int = 0  # Bytes left after the walk stopped
    note: str = ''

    def roots(self) -> List[int]:
        """The working set(s), then the objects that are no other object's child (masks, attributes, variables …:
        objects only referred to by an attribute are listed at the top)."""
        referenced = {child for item in self.objects.values() for child, _, _ in item.children}
        working_sets = [i for i in self.order if self.objects[i].object_type == 0]
        return working_sets + [i for i in self.order if i not in referenced and i not in working_sets]

    def tree(self, object_id: int, depth: int = 0, seen: Optional[set] = None) -> dict:
        """One object with its children, recursively (an object already shown on the path is not repeated)."""
        seen = set() if seen is None else seen
        item = self.objects.get(object_id)
        if item is None:
            return {'id': object_id, 'type': 'missing'}
        node = item.to_dict()
        if object_id in seen or depth > 32:
            node['repeated'] = True
            return node
        children = [self.tree(child, depth + 1, seen | {object_id}) for child, _, _ in item.children]
        if children:
            node['children'] = children
        return node

    def summary(self) -> dict:
        counts: Dict[str, int] = {}
        for item in self.objects.values():
            counts[item.type_name] = counts.get(item.type_name, 0) + 1
        return {'objects': len(self.objects), 'types': counts, 'unparsed_bytes': self.unparsed, 'note': self.note}


class PoolError(ValueError):
    pass


def _u(data: bytes, offset: int, size: int) -> int:
    if offset + abs(size) > len(data):
        raise PoolError('truncated')
    return int.from_bytes(data[offset : offset + abs(size)], 'little', signed=size < 0)


def _children_xy(data: bytes, start: int, count: int) -> Tuple[List[Tuple[int, int, int]], int]:
    children = []
    for index in range(count):
        at = start + 6 * index
        children.append((_u(data, at, U16), _u(data, at + 2, S16), _u(data, at + 4, S16)))
    return children, start + 6 * count


def _ids(data: bytes, start: int, count: int) -> Tuple[List[Tuple[int, int, int]], int]:
    return [(_u(data, start + 2 * i, U16), 0, 0) for i in range(count)], start + 2 * count


def _text(data: bytes, start: int, length: int) -> str:
    if start + length > len(data):
        raise PoolError('truncated')
    raw = data[start : start + length]
    if raw[:2] == b'\xff\xfe':  # UTF-16 little endian with a byte order mark
        return raw[2:].decode('utf-16-le', errors='replace')
    return raw.decode('latin-1')


def _parse_object(data: bytes, at: int) -> VtObject:
    """The object starting at `at` of the pool `data` (a view from `at`)."""
    view = data[at:]
    object_id, object_type = _u(view, 0, U16), _u(view, 2, U8)
    item = VtObject(object_id, object_type, at, 0)
    for name, offset, size in ATTRIBUTES.get(object_type, []):
        item.attributes[name] = _u(view, offset, size)
    if object_type in (9, 12):  # Numbers: a 32-bit float scale after the offset
        scale_at = 29 if object_type == 9 else 21
        if scale_at + 4 > len(view):
            raise PoolError('truncated')
        item.attributes['scale'] = struct.unpack('<f', view[scale_at : scale_at + 4])[0]
    end = None  # Offset after the fixed part and lists, before the macro list
    macros = 0
    t = object_type
    with_children = {0: (7, 8, 10), 1: (6, 7, 8), 2: (8, 9, 10), 3: (8, 9, 10), 5: (5, 6, 7), 6: (11, 12, 13)}
    if t in with_children:
        count_at, macros_at, start = with_children[t]
        item.children, end = _children_xy(view, start, _u(view, count_at, U8))
        macros = _u(view, macros_at, U8)
        if t == 0:  # Working set: language codes after the macros
            languages = _u(view, 9, U8)
            end_macros = end + 2 * macros
            item.text = ', '.join(_text(view, end_macros + 2 * i, 2) for i in range(languages))
            item.macros = macros
            item.size = end_macros + 2 * languages
            return item
    elif t == 4:  # Soft key mask: key object IDs
        item.children, end = _ids(view, 6, _u(view, 4, U8))
        macros = _u(view, 5, U8)
    elif t == 35:  # Key group
        item.children, end = _ids(view, 10, _u(view, 8, U8))
        macros = _u(view, 9, U8)
    elif t == 34:  # Window mask: object references, then children
        references, after = _ids(view, 17, _u(view, 14, U8))
        children, end = _children_xy(view, after, _u(view, 15, U8))
        item.children = references + children
        macros = _u(view, 16, U8)
    elif t in (7, 9, 12, 17, 18, 19, 23, 24, 25, 48):  # Fixed size, the macro count last
        size = {7: 13, 9: 38, 12: 29, 17: 21, 18: 24, 19: 27, 23: 8, 24: 8, 25: 8, 48: 12}[t]
        macros, end = _u(view, size - 1, U8), size
    elif t in (13, 14, 15):  # Fixed size, then the macro count
        size = {13: 10, 14: 12, 15: 14}[t]
        macros, end = _u(view, size, U8), size + 1
    elif t == 8:  # Input string: string, enabled, macro count
        length = _u(view, 16, U8)
        item.text = _text(view, 17, length)
        item.attributes['enabled'] = _u(view, 17 + length, U8)
        macros, end = _u(view, 18 + length, U8), 19 + length
    elif t == 11:  # Output string: 2-byte length, string, macro count
        length = _u(view, 14, U16)
        item.text = _text(view, 16, length)
        macros, end = _u(view, 16 + length, U8), 17 + length
    elif t == 10:  # Input list: macro count before the items
        macros = _u(view, 12, U8)
        item.children, end = _ids(view, 13, _u(view, 10, U8))
    elif t == 37:  # Output list
        macros = _u(view, 11, U8)
        item.children, end = _ids(view, 12, _u(view, 10, U8))
    elif t == 16:  # Polygon: points
        points, macros = _u(view, 12, U8), _u(view, 13, U8)
        item.points = [(_u(view, 14 + 4 * i, U16), _u(view, 16 + 4 * i, U16)) for i in range(points)]
        end = 14 + 4 * points
    elif t == 20:  # Picture graphic: raw data, then macros
        raw = _u(view, 12, U32)
        macros, end = _u(view, 16, U8), 17 + raw
    elif t == 21:
        end = 7
    elif t == 22:  # String variable
        length = _u(view, 3, U16)
        item.text = _text(view, 5, length)
        end = 5 + length
    elif t == 27:  # Object pointer: its value is a reference
        if item.attributes['value ref'] != NULL_OBJECT_ID:
            item.children = [(item.attributes.pop('value ref'), 0, 0)]
        end = 5
    elif t == 26:  # Input attributes: validation string, macro count
        length = _u(view, 4, U8)
        item.text = _text(view, 5, length)
        macros, end = _u(view, 5 + length, U8), 6 + length
    elif t == 38:  # Extended input attributes: code planes of character ranges
        end = 5
        for _ in range(_u(view, 4, U8)):
            end += 2 + 4 * _u(view, end + 1, U8)
    elif t in (39, 28, 40, 47):  # 2-byte count of colour indexes, macro bytes, 7-byte labels, special control bytes
        count = _u(view, 3, U16)
        end = 5 + count * (7 if t == 40 else 1)
    elif t == 36:
        end = 34
    elif t in (29, 31, 32):  # Auxiliary function/input type 2, function type 1: positioned objects
        item.children, end = _children_xy(view, 6, _u(view, 5, U8))
    elif t == 30:
        item.children, end = _children_xy(view, 7, _u(view, 6, U8))
    elif t == 33:
        end = 6
    elif t == 46:  # Graphic data
        end = 8 + _u(view, 4, U32)
    else:
        raise PoolError(f'object {object_id} has type {object_type} ({item.type_name}), whose layout is not known')
    item.macros = macros
    item.size = end + 2 * macros
    if item.size > len(view):
        raise PoolError('truncated')
    return item


def parse_object_pool(data: bytes) -> ObjectPool:
    """Walk a VT object pool. Stops at the first object it cannot size, keeping what came before."""
    data = bytes(data)
    pool = ObjectPool()
    at = 0
    while at < len(data):
        if len(data) - at < 3:
            pool.note = f'{len(data) - at} trailing byte(s)'
            break
        try:
            item = _parse_object(data, at)
        except PoolError as e:
            reason = str(e)
            pool.note = f'stopped at byte {at}: ' + (
                f'object {_u(data, at, U16)} is truncated' if reason == 'truncated' else reason
            )
            break
        if item.object_id not in pool.objects:
            pool.order.append(item.object_id)
        pool.objects[item.object_id] = item  # A later definition replaces an earlier one, as on a VT
        at += item.size
    pool.unparsed = len(data) - at
    return pool


# Default colour palette (ISO 11783-6, as AgIsoStack++ builds it)

_STANDARD = [
    (0, 0, 0),
    (255, 255, 255),
    (0, 153, 0),
    (0, 153, 153),
    (153, 0, 0),
    (153, 0, 153),
    (153, 153, 0),
    (204, 204, 204),
    (153, 153, 153),
    (0, 0, 255),
    (0, 255, 0),
    (0, 255, 255),
    (255, 0, 0),
    (255, 0, 255),
    (255, 255, 0),
    (0, 0, 153),
]


def colour(index: int) -> str:
    """The default palette colour of an index, as #rrggbb. 232-255 are proprietary: shown as the greys
    AgIsoStack++ uses."""
    if index < 16:
        red, green, blue = _STANDARD[index]
    elif index <= 231:
        value = index - 16
        red, green, blue = 51 * (value // 36), 51 * ((value // 6) % 6), 51 * (value % 6)
    else:
        red = green = blue = round(255 * (0.039 + (index - 232) * 0.0417))
    return f'#{red:02x}{green:02x}{blue:02x}'


# Rough rendering


def _variable_value(pool: ObjectPool, item: VtObject) -> Optional[int]:
    ref = item.attributes.get('variable ref', NULL_OBJECT_ID)
    variable = pool.objects.get(ref)
    if variable is not None and variable.object_type == 21:
        return variable.attributes['value']
    return item.attributes.get('value')


def _string_value(pool: ObjectPool, item: VtObject) -> str:
    variable = pool.objects.get(item.attributes.get('variable ref', NULL_OBJECT_ID))
    if variable is not None and variable.object_type == 22:
        return variable.text or ''
    return item.text or ''


def _number_text(pool: ObjectPool, item: VtObject) -> str:
    """(value + offset) · scale with the object's decimals, as a VT shows a number."""
    raw = _variable_value(pool, item) or 0
    decimals = min(int(item.attributes.get('number of decimals', 0)), 7)
    value = (raw + item.attributes.get('offset', 0)) * item.attributes.get('scale', 1.0)
    return f'{value:.{decimals}f}'


def _font_colour(pool: ObjectPool, item: VtObject) -> str:
    font = pool.objects.get(item.attributes.get('font attributes ref', NULL_OBJECT_ID))
    return colour(font.attributes['colour']) if font is not None else '#000000'


def _line_colour(pool: ObjectPool, item: VtObject) -> str:
    line = pool.objects.get(item.attributes.get('line attributes ref', NULL_OBJECT_ID))
    return colour(line.attributes['colour']) if line is not None else '#000000'


def _fill(pool: ObjectPool, item: VtObject) -> str:
    fill = pool.objects.get(item.attributes.get('fill attributes ref', NULL_OBJECT_ID))
    if fill is None or fill.attributes['type'] == 0:  # No fill
        return 'none'
    return colour(fill.attributes['colour'])


def _draw(pool: ObjectPool, object_id: int, x: int, y: int, out: List[str], path: frozenset) -> None:
    item = pool.objects.get(object_id)
    if item is None or object_id in path or len(path) > 32:
        return
    path = path | {object_id}
    a = item.attributes
    width, height = a.get('width', 0), a.get('height', 0)
    t = item.object_type
    if t in (3,) and a.get('hidden'):
        return
    if t in (11, 8):  # Strings
        if 'background colour' in a and not a.get('options', 0) & 0x01:  # Option bit 0: transparent
            out.append(
                f'<rect x="{x}" y="{y}" width="{width}" height="{height}" fill="{colour(a["background colour"])}"/>'
            )
        out.append(
            f'<text x="{x + 1}" y="{y + min(height, 14) - 2}" font-size="12" fill="{_font_colour(pool, item)}">'
            f'{escape(_string_value(pool, item))}</text>'
        )
    elif t in (12, 9):  # Numbers
        if not a.get('options', 0) & 0x01:
            out.append(
                f'<rect x="{x}" y="{y}" width="{width}" height="{height}" fill="{colour(a["background colour"])}"/>'
            )
        out.append(
            f'<text x="{x + 1}" y="{y + min(height, 14) - 2}" font-size="12" fill="{_font_colour(pool, item)}">'
            f'{escape(_number_text(pool, item))}</text>'
        )
    elif t == 14:
        out.append(
            f'<rect x="{x}" y="{y}" width="{width}" height="{height}" fill="{_fill(pool, item)}" '
            f'stroke="{_line_colour(pool, item)}"/>'
        )
    elif t == 15:
        out.append(
            f'<ellipse cx="{x + width / 2}" cy="{y + height / 2}" rx="{width / 2}" ry="{height / 2}" '
            f'fill="{_fill(pool, item)}" stroke="{_line_colour(pool, item)}"/>'
        )
    elif t == 13:
        y1, y2 = (y, y + height) if a.get('line direction', 0) == 0 else (y + height, y)
        out.append(f'<line x1="{x}" y1="{y1}" x2="{x + width}" y2="{y2}" stroke="{_line_colour(pool, item)}"/>')
    elif t == 16 and item.points:
        points = ' '.join(f'{x + px},{y + py}' for px, py in item.points)
        out.append(f'<polygon points="{points}" fill="{_fill(pool, item)}" stroke="{_line_colour(pool, item)}"/>')
    elif t == 6:  # Button
        out.append(
            f'<rect x="{x}" y="{y}" width="{width}" height="{height}" fill="{colour(a["background colour"])}" '
            f'stroke="{colour(a["border colour"])}" stroke-width="2"/>'
        )
    elif t in (17, 18, 19, 20, 48, 7, 10, 37, 36):  # Meters, bar graphs, pictures, booleans, lists: outlines
        size_y = height or width
        out.append(
            f'<rect x="{x}" y="{y}" width="{width}" height="{size_y}" fill="none" stroke="#888888" '
            f'stroke-dasharray="3,2"><title>{escape(item.type_name)} {object_id}</title></rect>'
        )
    for child, child_x, child_y in item.children:
        _draw(pool, child, x + child_x, y + child_y, out, path)


def render_svg(pool: ObjectPool, object_id: int, size: int = 480) -> str:
    """A rough SVG of a data mask, alarm mask, container or working set object (see the module notes)."""
    item = pool.objects.get(object_id)
    if item is None:
        raise KeyError(f'no object {object_id} in the pool')
    background = colour(item.attributes.get('background colour', 1))
    out = [f'<rect x="0" y="0" width="{size}" height="{size}" fill="{background}"/>']
    _draw(pool, object_id, 0, 0, out, frozenset())
    body = '\n'.join(out)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 {size} {size}" '
        f'font-family="sans-serif">\n{body}\n</svg>\n'
    )


# Task Controller device descriptor object pool (DDOP)

ELEMENT_TYPES = {
    1: 'Device',
    2: 'Function',
    3: 'Bin',
    4: 'Section',
    5: 'Unit',
    6: 'Connector',
    7: 'NavigationReference',
}
DDOP_TAGS = (b'DVC', b'DET', b'DPD', b'DPT', b'DVP')
PROPERTY_BITS = {0x01: 'member of default set', 0x02: 'settable', 0x04: 'control source'}
TRIGGER_BITS = {
    0x01: 'time interval',
    0x02: 'distance interval',
    0x04: 'threshold limits',
    0x08: 'on change',
    0x10: 'total',
}


@dataclass
class DdopObject:
    tag: str
    object_id: int
    offset: int
    size: int
    fields: Dict[str, object] = field(default_factory=dict)
    children: List[int] = field(default_factory=list)

    def to_dict(self) -> dict:
        result = {'tag': self.tag, 'id': self.object_id, 'offset': self.offset, 'size': self.size, **self.fields}
        if self.children:
            result['children'] = list(self.children)
        return result


@dataclass
class Ddop:
    objects: Dict[int, DdopObject] = field(default_factory=dict)
    order: List[int] = field(default_factory=list)
    unparsed: int = 0
    note: str = ''

    def tree(self, ddi_name: Callable[[int], str] = lambda ddi: f'DDI {ddi}') -> List[dict]:
        """The device elements as a tree (by parent), each with its process data and properties."""
        elements = [self.objects[i] for i in self.order if self.objects[i].tag == 'DET']

        def node(element: DdopObject, depth: int) -> dict:
            result = element.to_dict()
            result['objects'] = []
            for child in element.children:
                target = self.objects.get(child)
                if target is None:
                    result['objects'].append({'id': child, 'tag': 'missing'})
                elif target.tag in ('DPD', 'DPT'):
                    entry = target.to_dict()
                    entry['ddi_name'] = ddi_name(target.fields['ddi'])
                    result['objects'].append(entry)
            result['elements'] = [
                node(other, depth + 1)
                for other in elements
                if other.fields.get('parent') == element.object_id and other is not element and depth < 32
            ]
            return result

        ids = {element.object_id for element in elements}
        tops = [
            element
            for element in elements
            if element.fields.get('parent') not in ids or element.fields.get('type') == 'Device'
        ]
        return [node(element, 0) for element in tops if element.fields.get('type') == 'Device'] or [
            node(element, 0) for element in tops
        ]


def _ddop_text(data: bytes, start: int, length: int) -> str:
    return _text(data, start, length)


def _ddop_object(data: bytes, at: int, extended_label: Optional[bool]) -> DdopObject:
    view = data[at:]
    tag = view[:3]
    object_id = _u(view, 3, U16)
    if tag == b'DVC':
        n = _u(view, 5, U8)
        designator = _ddop_text(view, 6, n)
        m = _u(view, 6 + n, U8)
        version = _ddop_text(view, 7 + n, m)
        name = _u(view, 7 + n + m, 8)
        o = _u(view, 15 + n + m, U8)
        serial = _ddop_text(view, 16 + n + m, o)
        structure = view[16 + n + m + o : 23 + n + m + o]
        localization = view[23 + n + m + o : 30 + n + m + o]
        size = 30 + n + m + o
        fields = {
            'designator': designator,
            'software version': version,
            'NAME': f'{name:016X}',
            'serial number': serial,
            'structure label': structure.hex(' ').upper(),
            'localization label': localization.hex(' ').upper(),
        }
        if extended_label:
            length = _u(view, size, U8)
            fields['extended structure label'] = view[size + 1 : size + 1 + length].hex(' ').upper()
            size += 1 + length
        if size > len(view):
            raise PoolError('truncated')
        return DdopObject('DVC', object_id, at, size, fields)
    if tag == b'DET':
        n = _u(view, 6, U8)
        count = _u(view, 11 + n, U16)
        children = [_u(view, 13 + n + 2 * i, U16) for i in range(count)]
        fields = {
            'type': ELEMENT_TYPES.get(_u(view, 5, U8), f'type {view[5]}'),
            'designator': _ddop_text(view, 7, n),
            'element number': _u(view, 7 + n, U16),
            'parent': _u(view, 9 + n, U16),
        }
        return DdopObject('DET', object_id, at, 13 + n + 2 * count, fields, children)
    if tag == b'DPD':
        n = _u(view, 9, U8)
        properties, triggers = _u(view, 7, U8), _u(view, 8, U8)
        fields = {
            'ddi': _u(view, 5, U16),
            'properties': [text for bit, text in PROPERTY_BITS.items() if properties & bit],
            'triggers': [text for bit, text in TRIGGER_BITS.items() if triggers & bit],
            'designator': _ddop_text(view, 10, n),
            'presentation': _u(view, 10 + n, U16),
        }
        return DdopObject('DPD', object_id, at, 12 + n, fields)
    if tag == b'DPT':
        n = _u(view, 11, U8)
        fields = {
            'ddi': _u(view, 5, U16),
            'value': _u(view, 7, -4),
            'designator': _ddop_text(view, 12, n),
            'presentation': _u(view, 12 + n, U16),
        }
        return DdopObject('DPT', object_id, at, 14 + n, fields)
    if tag == b'DVP':
        n = _u(view, 14, U8)
        if 13 >= len(view):
            raise PoolError('truncated')
        fields = {
            'offset': _u(view, 5, -4),
            'scale': struct.unpack('<f', view[9:13])[0],
            'decimals': _u(view, 13, U8),
            'unit': _ddop_text(view, 15, n),
        }
        return DdopObject('DVP', object_id, at, 15 + n, fields)
    raise PoolError(f'unknown object tag {tag!r}')


def parse_ddop(data: bytes) -> Ddop:
    """Parse a binary DDOP. Stops at the first object it cannot read, keeping what came before."""
    data = bytes(data)
    pool = Ddop()
    at = 0
    while at < len(data):
        try:
            if data[at : at + 3] == b'DVC':
                item = _device(data, at)
            else:
                item = _ddop_object(data, at, None)
        except PoolError as e:
            pool.note = f'stopped at byte {at}: {e}'
            break
        if item.object_id not in pool.objects:
            pool.order.append(item.object_id)
        pool.objects[item.object_id] = item
        at += item.size
    pool.unparsed = len(data) - at
    return pool


def _device(data: bytes, at: int) -> DdopObject:
    """A device object: with the version 4 extended structure label when the next object then starts right after
    it (or the pool ends), otherwise without."""
    candidates = []
    for extended in (True, False):
        try:
            item = _ddop_object(data, at, extended)
        except PoolError:
            continue
        after = at + item.size
        if after == len(data) or data[after : after + 3] in DDOP_TAGS:
            return item
        candidates.append(item)
    if candidates:
        return candidates[-1]
    raise PoolError('truncated device object')


def looks_like_ddop(data: bytes) -> bool:
    return bytes(data[:3]) == b'DVC'


# For the views: pools as indented rows

MASK_TYPES = (0, 1, 2, 3, 34)  # Working set, data mask, alarm mask, container, window mask: what render_svg draws


def _object_detail(item: VtObject) -> str:
    shown = {
        name: value for name, value in item.attributes.items() if not name.endswith(' ref') or value != NULL_OBJECT_ID
    }
    parts = [f'{name} {value:g}' if isinstance(value, float) else f'{name} {value}' for name, value in shown.items()]
    if item.text:
        parts.insert(0, f'"{item.text}"')
    return ', '.join(parts)


def pool_rows(pool: ObjectPool, limit: int = 20000) -> List[dict]:
    """The objects of a VT pool as indented rows, from its roots down (an object used in several places is listed
    under each; at most `limit` rows)."""
    rows: List[dict] = []

    def visit(object_id: int, depth: int, path: frozenset, x: int = 0, y: int = 0) -> None:
        if len(rows) >= limit:
            return
        item = pool.objects.get(object_id)
        if item is None:
            rows.append({'depth': depth, 'id': object_id, 'type': 'missing', 'detail': '', 'mask': False})
            return
        position = f' at {x},{y}' if depth and (x or y) else ''
        rows.append(
            {
                'depth': depth,
                'id': object_id,
                'type': item.type_name,
                'detail': _object_detail(item) + position,
                'mask': item.object_type in MASK_TYPES,
            }
        )
        if object_id in path or depth > 32:
            return
        for child, child_x, child_y in item.children:
            visit(child, depth + 1, path | {object_id}, child_x, child_y)

    for root in pool.roots():
        visit(root, 0, frozenset())
    return rows


def ddop_rows(ddop: Ddop, ddi_name: Callable[[int], str]) -> List[dict]:
    """The device and its elements of a DDOP as indented rows, each element followed by its process data and
    properties."""
    rows: List[dict] = []
    device = next((item for item in ddop.objects.values() if item.tag == 'DVC'), None)
    if device is not None:
        fields = device.fields
        rows.append(
            {
                'depth': 0,
                'id': device.object_id,
                'type': 'Device',
                'detail': f'"{fields["designator"]}", software {fields["software version"]}, '
                f'serial {fields["serial number"]}, NAME {fields["NAME"]}',
                'mask': False,
            }
        )
    presentations = {item.object_id: item for item in ddop.objects.values() if item.tag == 'DVP'}

    def presented(value: int, presentation: int) -> str:
        shown = presentations.get(presentation)
        if shown is None:
            return str(value)
        scaled = (value + shown.fields['offset']) * shown.fields['scale']
        return f'{scaled:.{shown.fields["decimals"]}f} {shown.fields["unit"]}'.rstrip()

    def visit(node: dict, depth: int) -> None:
        rows.append(
            {
                'depth': depth,
                'id': node['id'],
                'type': node['type'],
                'detail': f'"{node["designator"]}", element {node["element number"]}',
                'mask': False,
            }
        )
        for entry in node['objects']:
            if entry.get('tag') == 'DPD':
                detail = f'{entry["ddi_name"]}, "{entry["designator"]}"'
                if entry['properties'] or entry['triggers']:
                    detail += ' (' + ', '.join(entry['properties'] + entry['triggers']) + ')'
                rows.append(
                    {'depth': depth + 1, 'id': entry['id'], 'type': 'Process data', 'detail': detail, 'mask': False}
                )
            elif entry.get('tag') == 'DPT':
                detail = (
                    f'{entry["ddi_name"]} = {presented(entry["value"], entry["presentation"])}, "{entry["designator"]}"'
                )
                rows.append(
                    {'depth': depth + 1, 'id': entry['id'], 'type': 'Property', 'detail': detail, 'mask': False}
                )
        for element in node['elements']:
            visit(element, depth + 1)

    for top in ddop.tree(ddi_name):
        visit(top, 1 if device is not None else 0)
    return rows
