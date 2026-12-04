import can

from can_explorer.core.trace.color_rules import DEFAULT_COLOR, ColorRule, ColorRules
from can_explorer.core.trace.conditions import ByteTest, FrameCondition, parse_condition


def msg(can_id, data):
    return can.Message(arbitration_id=can_id, is_extended_id=False, data=data)


def test_byte_tests_in_conditions():
    condition = parse_condition('7E8 data[1] == 0x7F')
    assert isinstance(condition, FrameCondition) and condition.bytes == (ByteTest(1, '==', 0x7F),)
    assert condition.matches(msg(0x7E8, [0x03, 0x7F, 0x22, 0x31]))
    assert not condition.matches(msg(0x7E9, [0x03, 0x7F])) and not condition.matches(msg(0x7E8, [0x03]))
    first_frame = parse_condition('data[0] & 0xF0 == 0x10 data[1] >= 8')
    assert first_frame.matches(msg(1, [0x10, 0x14])) and not first_frame.matches(msg(1, [0x10, 0x04]))


def test_first_matching_rule_decides_the_colour():
    rules = ColorRules.from_list(
        [
            {'condition': 'data[1] == 0x7F', 'color': '#ff0000'},
            {'condition': '7E8', 'color': '#00ff00'},
            {'condition': 'not a condition !!', 'color': '#0000ff'},
            {'condition': '', 'color': '#123456'},  # Skipped
        ]
    )
    assert len(rules.rules) == 3 and rules.rules[2].error
    assert rules.color_of(msg(0x7E8, [0x03, 0x7F])) == '#ff0000'
    assert rules.color_of(msg(0x7E8, [0x02, 0x50])) == '#00ff00'
    assert rules.color_of(msg(0x100, [0x00])) is None
    rules.rules[1].enabled = False
    assert rules.color_of(msg(0x7E8, [0x02, 0x50])) is None
    assert ColorRule('7E8', 'green').color == DEFAULT_COLOR  # Only #rrggbb colours
    assert ColorRules.from_list(rules.to_list()).to_list() == rules.to_list()
