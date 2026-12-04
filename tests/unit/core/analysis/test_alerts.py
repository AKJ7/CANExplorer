import pytest

from can_explorer.core.analysis.alerts import AlertMonitor, AlertRule


def test_alerts_fire_when_their_condition_becomes_true():
    monitor = AlertMonitor(
        [AlertRule('load', 50), AlertRule('error_rate', 10, action='record'), AlertRule('state', state='passive')]
    )
    assert monitor.check(0.4, 0, 'active') == []
    fired = monitor.check(0.6, 20, 'active')
    assert [alert.rule.kind for alert in fired] == ['load', 'error_rate'] and fired[1].rule.action == 'record'
    assert monitor.check(0.7, 30, 'active') == []  # Still above: no new alert
    assert monitor.check(0.4, 0, 'passive')[0].text == 'Error state passive'
    assert monitor.check(0.4, 0, 'bus-off') == []  # Still passive or worse
    assert [alert.rule.kind for alert in monitor.check(0.6, 0, 'active')] == ['load']


def test_state_change_alert_and_persistence():
    monitor = AlertMonitor([AlertRule('state')])
    assert monitor.check(None, 0, 'active') == []
    assert monitor.check(None, 0, 'warning')[0].text == 'Error state changed from active to warning'
    assert monitor.check(None, 0, 'warning') == []
    restored = AlertMonitor.from_list(monitor.to_list() + [{'kind': 'bogus'}, 'junk'])
    assert restored.to_list() == monitor.to_list()
    assert AlertRule('load', 80).describe() == 'bus load > 80 % → notify'
    with pytest.raises(ValueError):
        AlertRule('load', action='explode')
