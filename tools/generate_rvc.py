"""Generate the RV-C DGN table (can_explorer/resources/protocols/rvc_dgns.json) and the RV-C DBC
(examples/rvc/rvc.dbc) from rvc-spec.yml.

Source: rvc-spec.yml of rvc-monitor-py (github.com/linuxkidd/rvc-monitor-py, etc/rvc/rvc-spec.yml, Apache-2.0,
Copyright Wandertech LLC, from the CoachProxy project), a machine-readable transcription of the DGNs of the free RV-C
specification (RVIA). The scalings are those of the same project's decoder (usr/bin/rvc2mqtt.py, convert_unit), which
follow RV-C's standard data types; a unit with no scaling there keeps its raw count and is marked as raw.

    uv run python tools/generate_rvc.py path/to/rvc-spec.yml

The YAML gives bit-field value keys as binary digits ("01", "10"); they are read as strings (YAML would read "010"
as octal) and converted here; the 'uint' types with a bit range use decimal keys. Aliases (a DGN sharing another's parameters, first the alias's, then its own) are
resolved (a DGN's own fields replace the alias's fields they overlap), and the pseudo-DGNs Z0000… that only hold shared parameters are dropped.
"""

import json
import sys
from pathlib import Path

import yaml

OUTPUT = Path(__file__).resolve().parent.parent / 'can_explorer' / 'resources' / 'protocols' / 'rvc_dgns.json'
DBC = Path(__file__).resolve().parent.parent / 'examples' / 'rvc' / 'rvc.dbc'
SOURCE = 'rvc-spec.yml of github.com/linuxkidd/rvc-monitor-py (Apache-2.0, Copyright Wandertech LLC)'

# (type, unit) -> (scale, offset, display unit): rvc2mqtt.py's convert_unit
SCALINGS = {
    ('uint8', 'pct'): (0.5, 0, '%'),
    ('uint8', 'deg c'): (1, -40, '°C'),
    ('uint16', 'deg c'): (0.03125, -273, '°C'),
    ('uint8', 'v'): (1, 0, 'V'),
    ('uint16', 'v'): (0.05, 0, 'V'),
    ('uint8', 'a'): (1, 0, 'A'),
    ('uint16', 'a'): (0.05, -1600, 'A'),
    ('uint32', 'a'): (0.001, -2_000_000, 'A'),
    ('uint8', 'hz'): (1, 0, 'Hz'),
    ('uint16', 'hz'): (1 / 128, 0, 'Hz'),
    ('uint16', 'sec'): (2, 0, 's'),
    ('uint8', 'sec'): (1, 0, 's'),
    ('uint8', 'min'): (1, 0, 'min'),
    ('uint8', 'year'): (1, 0, ''),
}
TYPE_FIXES = {'unit16': 'uint16'}


def _range(text: str) -> tuple:
    first, _, last = str(text).partition('-')
    return int(first), int(last or first)


def _positions(parameter: dict) -> set:
    """The bit positions in the payload a field occupies."""
    first, last = parameter['bytes']
    low, high = parameter.get('bits') or (0, 8 * (last - first + 1) - 1)
    return set(range(first * 8 + low, first * 8 + high + 1))


def _key(text: str, bit_field: bool) -> int:
    """A value key: binary digits for the bit types; decimal otherwise, and where a bit field's key is not binary
    (one entry writes '02' for the value 2)."""
    return int(text, 2) if bit_field and set(text) <= {'0', '1'} else int(text)


def _parameter(raw: dict) -> dict:
    first_byte, last_byte = _range(raw['byte'])
    bits = _range(raw['bit']) if 'bit' in raw else None
    kind = TYPE_FIXES.get(raw.get('type', ''), raw.get('type', ''))
    unit = (raw.get('unit') or '').strip().lower()
    if not kind:
        kind = (
            'bit'
            if bits is not None
            else ('uint8' if first_byte == last_byte else f'uint{8 * (last_byte - first_byte + 1)}')
        )
    if unit in ('bit', 'uint8'):  # Units that are really types in a few entries
        unit = ''
    bit_field = bits is not None and kind.startswith('bit')
    parameter = {'name': raw.get('name', '').strip() or 'data', 'bytes': [first_byte, last_byte], 'type': kind}
    if bits is not None:
        parameter['bits'] = list(bits)
    if unit == 'bitmap':
        parameter['bitmap'] = True
    elif unit:
        scaling = SCALINGS.get((kind, unit))
        if scaling is None:
            parameter['unit'] = unit
            parameter['raw'] = True  # No published scaling in the source: the count is shown as it is
        else:
            scale, offset, display = scaling
            parameter.update(scale=scale, offset=offset, unit=display)
    values = raw.get('values')
    if values:
        parameter['values'] = {str(_key(key, bit_field)): str(text) for key, text in values.items()}
    return parameter


def convert(spec: dict) -> dict:
    dgns = {}
    for key, entry in spec.items():
        if not isinstance(entry, dict) or key.startswith('Z'):
            continue
        alias = entry.get('alias')
        inherited = [_parameter(p) for p in (spec[alias].get('parameters') or [])] if alias else []
        own = [_parameter(p) for p in entry.get('parameters') or []]
        # A DGN's own fields replace the alias's fields they overlap (e.g. byte 0 'instance' split into bit fields)
        taken = set().union(*(_positions(p) for p in own)) if own else set()
        parameters = [p for p in inherited if not _positions(p) & taken] + own
        parameters.sort(key=lambda p: (p['bytes'][0], (p.get('bits') or [0])[0]))
        dgns[key.upper()] = {'name': entry['name'], 'parameters': parameters}
    return {'source': SOURCE, 'dgns': dict(sorted(dgns.items()))}


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    spec = yaml.load(Path(sys.argv[1]).read_text(encoding='utf-8'), Loader=yaml.BaseLoader)  # All scalars as text
    table = convert(spec)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(table, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    print(f'{len(table["dgns"])} DGNs written to {OUTPUT}')
    from can_explorer.core.protocols.rvc import to_dbc  # Reads the table just written

    DBC.parent.mkdir(parents=True, exist_ok=True)
    DBC.write_text(to_dbc(), encoding='cp1252')  # The DBC convention, and what cantools reads
    print(f'DBC written to {DBC}')


if __name__ == '__main__':
    main()
