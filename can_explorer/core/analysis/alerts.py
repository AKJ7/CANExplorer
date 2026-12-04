"""Alert thresholds of the bus health: a rule fires when its condition becomes true at a once-per-second sample
(not again while it stays true), and either notifies or starts a recording.

- ``load``: the bus load rises above `threshold` percent;
- ``error_rate``: more than `threshold` error frames in a second;
- ``state``: the error state changes (`state` 'change'), or reaches `state` ('warning', 'passive' or 'bus-off') or
  worse.
"""

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

from can_explorer.core.analysis.bushealth import STATE_RANK

KINDS = ('load', 'error_rate', 'state')
ACTIONS = ('notify', 'record')
STATE_TRIGGERS = ('change', 'warning', 'passive', 'bus-off')


@dataclass
class AlertRule:
    kind: str
    threshold: float = 0.0
    state: str = 'change'
    action: str = 'notify'
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f'Unknown alert {self.kind!r}')
        if self.action not in ACTIONS:
            raise ValueError(f'Unknown alert action {self.action!r}')
        if self.state not in STATE_TRIGGERS:
            raise ValueError(f'Unknown state trigger {self.state!r}')
        self.threshold = float(self.threshold)

    def describe(self) -> str:
        if self.kind == 'load':
            condition = f'bus load > {self.threshold:g} %'
        elif self.kind == 'error_rate':
            condition = f'error frames > {self.threshold:g}/s'
        else:
            condition = 'error state changes' if self.state == 'change' else f'error state {self.state} or worse'
        return f'{condition} → {"start recording" if self.action == "record" else "notify"}'

    def to_dict(self) -> Dict[str, Any]:
        return {
            'kind': self.kind,
            'threshold': self.threshold,
            'state': self.state,
            'action': self.action,
            'enabled': self.enabled,
        }


@dataclass(frozen=True)
class Alert:
    rule: AlertRule
    text: str


class AlertMonitor:
    def __init__(self, rules: Iterable[AlertRule] = ()):
        self.rules: List[AlertRule] = list(rules)
        self._active: Dict[int, bool] = {}  # id(rule) -> its condition held at the previous sample
        self._state: Optional[str] = None

    @classmethod
    def from_list(cls, entries: Any) -> 'AlertMonitor':
        rules = []
        for entry in entries if isinstance(entries, list) else []:
            try:
                rules.append(
                    AlertRule(
                        str(entry['kind']),
                        float(entry.get('threshold', 0)),
                        str(entry.get('state', 'change')),
                        str(entry.get('action', 'notify')),
                        bool(entry.get('enabled', True)),
                    )
                )
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        return cls(rules)

    def to_list(self) -> List[Dict[str, Any]]:
        return [rule.to_dict() for rule in self.rules]

    def reset(self) -> None:
        self._active.clear()
        self._state = None

    def check(self, load: Optional[float], errors_per_second: float, state: Optional[str]) -> List[Alert]:
        """Alerts firing at this sample; `load` is 0..1 (None when unknown)."""
        previous_state, self._state = self._state, state
        alerts = []
        for rule in self.rules:
            if not rule.enabled:
                continue
            if rule.kind == 'state':
                changed = state is not None and previous_state is not None and state != previous_state
                if rule.state == 'change':
                    holds = changed
                    text = f'Error state changed from {previous_state} to {state}'
                else:
                    holds = state is not None and STATE_RANK.get(state, 0) >= STATE_RANK[rule.state]
                    text = f'Error state {state}'
                if holds and (rule.state == 'change' or not self._active.get(id(rule), False)):
                    alerts.append(Alert(rule, text))
                self._active[id(rule)] = holds
                continue
            if rule.kind == 'load':
                holds = load is not None and load * 100 > rule.threshold
                text = f'Bus load {load * 100:.1f} % (over {rule.threshold:g} %)' if holds else ''
            else:
                holds = errors_per_second > rule.threshold
                text = f'{errors_per_second:g} error frames/s (over {rule.threshold:g}/s)'
            if holds and not self._active.get(id(rule), False):
                alerts.append(Alert(rule, text))
            self._active[id(rule)] = holds
        return alerts
