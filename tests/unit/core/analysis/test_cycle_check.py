from pathlib import Path

from can_explorer.core.analysis.cycle_check import (
    LATE,
    MISSING,
    OK,
    Expectation,
    classify,
    coverage,
    expectations,
    missing_keys,
    node_presence,
)
from can_explorer.core.databases.decoding import DbcDecoder

DBC = """VERSION ""
NS_ :
BS_:
BU_: Engine Brakes
BO_ 256 EngineData: 8 Engine
 SG_ Speed : 0|16@1+ (1,0) [0|8000] "rpm" Vector__XXX
BO_ 512 BrakeData: 8 Brakes
 SG_ Pressure : 0|8@1+ (1,0) [0|255] "bar" Vector__XXX
BO_ 768 Event: 8 Engine
 SG_ Flag : 0|1@1+ (1,0) [0|1] "" Vector__XXX
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 10000;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 256 10;
BA_ "GenMsgCycleTime" BO_ 512 100;
"""


def database(tmp_path: Path) -> DbcDecoder:
    path = tmp_path / 'cycles.dbc'
    path.write_text(DBC)
    return DbcDecoder(path)


def test_expectations_from_the_database(tmp_path):
    expected = expectations(database(tmp_path))
    assert set(expected) == {(256, False), (512, False)}  # The event message has no cycle time
    assert expected[(256, False)] == Expectation(256, False, 'EngineData', 0.010, ('Engine',))
    assert expectations(None) == {}


def test_classify_late_and_missing():
    assert classify(0.010, 0.005, 0.010) == OK
    assert classify(0.010, 0.005, 0.016) == LATE
    assert classify(0.010, None, None) == MISSING
    assert classify(0.010, 0.4, 0.010) == OK  # Within the minimum age
    assert classify(0.010, 0.6, 0.010) == MISSING
    assert classify(1.0, 3.5, 1.0) == MISSING and classify(1.0, 2.5, 1.0) == OK


def test_node_presence_and_missing_keys(tmp_path):
    expected = expectations(database(tmp_path))
    nodes = node_presence(expected, {(256, False): 99.99}, now=100.0)
    assert [(node.name, node.state, node.missing) for node in nodes] == [
        ('Brakes', 'absent', ('BrakeData',)),
        ('Engine', 'present', ()),
    ]
    assert missing_keys(expected, [(256, False)]) == [(512, False)]


def test_coverage_counts_identifiers_once_over_both_directions():
    result = coverage([0x100, 0x100, 0x7E8, 0x7DF], [False] * 4, [10, 5, 3, 1], [(0x100, False)])
    assert (result.known_ids, result.total_ids, result.known_frames, result.total_frames) == (1, 3, 15, 19)
    assert result.unknown == ((0x7E8, False, 3), (0x7DF, False, 1))
    assert result.id_share == 1 / 3 and coverage([], [], [], []).traffic_share is None


def test_silent_identifiers():
    from can_explorer.core.analysis.cycle_check import is_silent

    assert not is_silent(0.04, 0.01) and is_silent(1.2, 0.01)  # At least a second
    assert is_silent(6.0, 1.0) and not is_silent(4.0, 1.0)
    assert is_silent(3.0, None) and not is_silent(None, 0.1)
