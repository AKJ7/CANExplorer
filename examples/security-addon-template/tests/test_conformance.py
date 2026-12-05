"""The add-on passes CANExplorer's conformance kit, and its capabilities work end to end."""

from example_security_addon import create_addon


def test_conformance(addon_conformance):
    report = addon_conformance(create_addon())
    assert report.ok, report.text()
    assert not any(check.outcome == 'skipped' for check in report.checks), report.text()  # Every capability


def test_loads_like_an_installed_add_on():
    from can_explorer.core.security import security_addon

    addon = create_addon()
    assert security_addon.compatibility(addon) == ''
    # Everything but freshness(), which would replace the user's freshness choice for every PDU: the add-on offers
    # named managers (freshness_managers) to choose per PDU instead
    assert set(security_addon.capabilities(addon)) == set(security_addon.CAPABILITIES) - {'freshness'}
