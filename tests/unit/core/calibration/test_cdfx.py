"""CDFX datasets. The sample below is written for this test from the element names of ASAM's public CDF material
(the reference guide's table of contents and the CDF wiki); it is not a file exported by a calibration tool, and its
element order is not checked against the members-only schema."""

import pytest

from can_explorer.core.calibration.calibration import CalibrationError, load_dataset, save_dataset
from can_explorer.core.calibration.cdfx import parse_cdfx, update_cdfx

SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE MSRSW PUBLIC "-//ASAM//DTD CALIBRATION DATA FORMAT:V2.0.0:LAI:IAI:XML:CDF200.XSD//EN" "cdf_v2.0.0.sl.dtd">
<MSRSW>
  <SHORT-NAME>Demo</SHORT-NAME>
  <CATEGORY>CDF20</CATEGORY>
  <SW-SYSTEMS><SW-SYSTEM><SHORT-NAME>ECU</SHORT-NAME>
    <SW-INSTANCE-SPEC><SW-INSTANCE-TREE><SHORT-NAME>Data</SHORT-NAME><CATEGORY>NO_VCD</CATEGORY>
      <SW-INSTANCE>
        <SHORT-NAME>IdleTarget</SHORT-NAME><CATEGORY>VALUE</CATEGORY>
        <SW-VALUE-CONT><UNIT-DISPLAY-NAME>rpm</UNIT-DISPLAY-NAME><SW-VALUES-PHYS><V>800</V></SW-VALUES-PHYS></SW-VALUE-CONT>
        <SW-CS-HISTORY>
          <CS-ENTRY><STATE>checked</STATE><DATE>2026-11-02</DATE><CSUS>alice</CSUS><REMARK>bench run 4</REMARK></CS-ENTRY>
          <CS-ENTRY><STATE>prelimCalibrated</STATE><DATE>2026-10-01</DATE><CSUS>bob</CSUS></CS-ENTRY>
        </SW-CS-HISTORY>
      </SW-INSTANCE>
      <!-- kept on update -->
      <SW-INSTANCE>
        <SHORT-NAME>VariantCode</SHORT-NAME><CATEGORY>ASCII</CATEGORY>
        <SW-VALUE-CONT><SW-VALUES-PHYS><VT>EU-1</VT></SW-VALUES-PHYS></SW-VALUE-CONT>
      </SW-INSTANCE>
      <SW-INSTANCE>
        <SHORT-NAME>GearRatios</SHORT-NAME><CATEGORY>VAL_BLK</CATEGORY>
        <SW-VALUE-CONT><SW-VALUES-PHYS><V>3.5</V><V>2</V><V>0x1</V></SW-VALUES-PHYS></SW-VALUE-CONT>
      </SW-INSTANCE>
      <SW-INSTANCE>
        <SHORT-NAME>IgnitionCurve</SHORT-NAME><CATEGORY>CURVE</CATEGORY>
        <SW-VALUE-CONT><SW-VALUES-PHYS><V>5</V><V>10</V><V>15</V></SW-VALUES-PHYS></SW-VALUE-CONT>
        <SW-AXIS-CONTS><SW-AXIS-CONT><CATEGORY>STD_AXIS</CATEGORY><SW-VALUES-PHYS><V>1000</V><V>2000</V><V>3000</V></SW-VALUES-PHYS></SW-AXIS-CONT></SW-AXIS-CONTS>
      </SW-INSTANCE>
      <SW-INSTANCE>
        <SHORT-NAME>FuelMap</SHORT-NAME><CATEGORY>MAP</CATEGORY>
        <SW-VALUE-CONT><SW-VALUES-PHYS>
          <VG><V>1</V><V>2</V></VG><VG><V>3</V><V>4</V></VG><VG><V>5</V><V>6</V></VG>
        </SW-VALUES-PHYS></SW-VALUE-CONT>
        <SW-AXIS-CONTS>
          <SW-AXIS-CONT><SW-VALUES-PHYS><V>10</V><V>20</V><V>30</V></SW-VALUES-PHYS></SW-AXIS-CONT>
          <SW-AXIS-CONT><SW-VALUES-PHYS><V>0</V><V>50</V></SW-VALUES-PHYS></SW-AXIS-CONT>
        </SW-AXIS-CONTS>
      </SW-INSTANCE>
      <SW-INSTANCE>
        <SHORT-NAME>SquareMap</SHORT-NAME><CATEGORY>MAP</CATEGORY>
        <SW-VALUE-CONT><SW-VALUES-PHYS><V>1</V><V>2</V><V>3</V><V>4</V></SW-VALUES-PHYS></SW-VALUE-CONT>
        <SW-AXIS-CONTS>
          <SW-AXIS-CONT><SW-VALUES-PHYS><V>1</V><V>2</V></SW-VALUES-PHYS></SW-AXIS-CONT>
          <SW-AXIS-CONT><SW-VALUES-PHYS><V>1</V><V>2</V></SW-VALUES-PHYS></SW-AXIS-CONT>
        </SW-AXIS-CONTS>
      </SW-INSTANCE>
      <SW-INSTANCE><SHORT-NAME>Things</SHORT-NAME><CATEGORY>STRUCTURE</CATEGORY></SW-INSTANCE>
    </SW-INSTANCE-TREE></SW-INSTANCE-SPEC>
  </SW-SYSTEM></SW-SYSTEMS>
</MSRSW>
"""


def test_reading():
    dataset, problems = parse_cdfx(SAMPLE)
    assert dataset['IdleTarget'] == {
        'kind': 'VALUE',
        'value': 800,
        'unit': 'rpm',
        'maturity': 'checked',
        'history': [
            {'state': 'checked', 'date': '2026-11-02', 'user': 'alice', 'remark': 'bench run 4'},
            {'state': 'prelimCalibrated', 'date': '2026-10-01', 'user': 'bob'},
        ],
    }
    assert dataset['VariantCode']['value'] == 'EU-1'
    assert dataset['GearRatios']['value'] == [3.5, 2, 1]
    assert dataset['IgnitionCurve']['value'] == [5, 10, 15] and dataset['IgnitionCurve']['axes'] == [[1000, 2000, 3000]]
    # Three groups for three X points of two Y points: values[y][x]
    assert dataset['FuelMap']['value'] == [[1, 3, 5], [2, 4, 6]]
    assert 'square' in problems['SquareMap'] and 'not supported' in problems['Things']


def test_not_cdfx():
    with pytest.raises(CalibrationError, match='MSRSW'):
        parse_cdfx('<ROOT/>')
    with pytest.raises(CalibrationError, match='readable'):
        parse_cdfx('<MSRSW>')


def test_update_keeps_everything_else(tmp_path):
    template = tmp_path / 'in.cdfx'
    template.write_text(SAMPLE, encoding='utf-8')
    problems = update_cdfx(
        template,
        {
            'IdleTarget': {'kind': 'VALUE', 'value': 850.5},
            'VariantCode': {'kind': 'ASCII', 'value': 'US-2'},
            'FuelMap': {'kind': 'MAP', 'value': [[10, 30, 50], [20, 40, 60]], 'axes': [[11, 21, 31]]},
            'GearRatios': {'kind': 'VAL_BLK', 'value': [1, 2]},
            'Missing': {'kind': 'VALUE', 'value': 1},
        },
        tmp_path / 'out.cdfx',
    )
    assert problems == {'GearRatios': 'the file has 3 values, the dataset 2', 'Missing': 'not in the CDFX file'}
    text = (tmp_path / 'out.cdfx').read_text()
    assert text.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE MSRSW')
    assert '<!-- kept on update -->' in text and '<REMARK>bench run 4</REMARK>' in text
    dataset = load_dataset(tmp_path / 'out.cdfx')
    assert dataset['IdleTarget']['value'] == 850.5 and dataset['IdleTarget']['maturity'] == 'checked'
    assert dataset['VariantCode']['value'] == 'US-2'
    assert dataset['FuelMap']['value'] == [[10, 30, 50], [20, 40, 60]]
    assert dataset['FuelMap']['axes'] == [[11, 21, 31], [0, 50]]
    assert dataset['GearRatios']['value'] == [3.5, 2, 1]  # Unchanged after its problem


def test_new_cdfx_files_are_refused(tmp_path):
    with pytest.raises(CalibrationError, match='update_cdfx'):
        save_dataset(tmp_path / 'new.cdfx', {'X': {'kind': 'VALUE', 'value': 1}})


def test_cdfx_values_match_the_dcm_path(tmp_path):
    from can_explorer.core.calibration.calibration import load_dcm, save_dcm

    dataset, _ = parse_cdfx(SAMPLE)
    plain = {
        name: {k: v for k, v in entry.items() if k not in ('history', 'maturity')} for name, entry in dataset.items()
    }
    save_dcm(tmp_path / 'same.dcm', plain)
    reread = load_dcm(tmp_path / 'same.dcm')
    for name in ('IdleTarget', 'GearRatios', 'IgnitionCurve', 'FuelMap'):
        assert reread[name]['value'] == plain[name]['value']
