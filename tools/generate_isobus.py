"""Generate the ISOBUS data dictionary (can_explorer/resources/protocols/isobus_ddis.json) from AgIsoStack++.

Source: isobus/src/isobus_data_dictionary.cpp of AgIsoStack++ (github.com/Open-Agriculture/AgIsoStack-plus-plus,
MIT, Copyright The Open-Agriculture Developers), whose DDI_ENTRIES table is generated from the public ISOBUS Data
Dictionary (isobus.net): per DDI its name, unit symbol, unit description, resolution and display range.

    uv run python tools/generate_isobus.py path/to/isobus_data_dictionary.cpp
"""

import json
import re
import sys
from pathlib import Path

OUTPUT = Path(__file__).resolve().parent.parent / 'can_explorer' / 'resources' / 'protocols' / 'isobus_ddis.json'
SOURCE = (
    'isobus_data_dictionary.cpp of github.com/Open-Agriculture/AgIsoStack-plus-plus (MIT, Copyright The '
    'Open-Agriculture Developers), generated from the ISOBUS Data Dictionary (isobus.net)'
)
ENTRY = re.compile(
    r'\{\s*(\d+),\s*"((?:[^"\\]|\\.)*)",\s*"((?:[^"\\]|\\.)*)",\s*"((?:[^"\\]|\\.)*)",\s*([-0-9.eE]+)f,'
    r'\s*std::make_pair\(\s*([-0-9.eE]+)f,\s*([-0-9.eE]+)f\s*\)\s*\}'
)


def convert(source: str) -> dict:
    table = {}
    for ddi, name, unit, _description, resolution, low, high in ENTRY.findall(source):
        table[ddi] = {
            'name': name.replace('\\"', '"'),
            'unit': unit.replace('\\"', '"'),
            'resolution': float(resolution),
            'range': [float(low), float(high)],
        }
    return {'source': SOURCE, 'ddis': table}


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    table = convert(Path(sys.argv[1]).read_text(encoding='utf-8', errors='replace'))
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(table, indent=0, ensure_ascii=False) + '\n', encoding='utf-8')
    print(f'{len(table["ddis"])} DDIs written to {OUTPUT}')


if __name__ == '__main__':
    main()
