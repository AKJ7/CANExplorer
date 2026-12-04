"""Colour rules of the trace: rows matching a condition get a colour, e.g. ``7E8`` in green or ``data[1] == 0x7F``
(a UDS negative response in an ISO-TP single frame) in red.

A rule's condition uses the syntax of the trace search and the recording triggers (core/trace/conditions.py): frame
terms, data patterns, byte tests or signal comparisons. The first enabled rule that matches decides the colour.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

import can

from can_explorer.core.trace.conditions import Condition, ConditionError, parse_condition

_COLOR = re.compile(r'^#[0-9a-fA-F]{6}$')
DEFAULT_COLOR = '#2ecc71'


@dataclass
class ColorRule:
    condition: str
    color: str = DEFAULT_COLOR
    enabled: bool = True
    error: str = ''  # Why the condition cannot be used ('' when it parses)
    _parsed: Optional[Condition] = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.condition = self.condition.strip()
        if not _COLOR.match(self.color):
            self.color = DEFAULT_COLOR
        try:
            self._parsed = parse_condition(self.condition)
            self.error = ''
        except ConditionError as e:
            self._parsed, self.error = None, str(e)

    def matches(self, msg: can.Message, database) -> bool:
        return self.enabled and self._parsed is not None and self._parsed.matches(msg, database)

    def to_dict(self) -> Dict[str, Any]:
        return {'condition': self.condition, 'color': self.color, 'enabled': self.enabled}


class ColorRules:
    """An ordered list of colour rules."""

    def __init__(self, rules: Iterable[ColorRule] = ()):
        self.rules: List[ColorRule] = list(rules)

    @classmethod
    def from_list(cls, entries: Any) -> 'ColorRules':
        """Rules from their saved form (a list of dicts); unusable entries are skipped."""
        rules = []
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and isinstance(entry.get('condition'), str) and entry['condition'].strip():
                rules.append(
                    ColorRule(
                        entry['condition'], str(entry.get('color', DEFAULT_COLOR)), bool(entry.get('enabled', True))
                    )
                )
        return cls(rules)

    def to_list(self) -> List[Dict[str, Any]]:
        return [rule.to_dict() for rule in self.rules]

    @property
    def active(self) -> bool:
        return any(rule.enabled and rule.error == '' for rule in self.rules)

    def color_of(self, msg: can.Message, database=None) -> Optional[str]:
        """The colour of the first enabled rule matching the frame, or None."""
        for rule in self.rules:
            try:
                if rule.matches(msg, database):
                    return rule.color
            except Exception:  # noqa: BLE001 - e.g. a frame that does not decode: the rule does not match
                continue
        return None
