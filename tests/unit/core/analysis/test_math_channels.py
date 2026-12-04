import math

import numpy as np
import pytest

from can_explorer.core.analysis.math_channels import MathChannel, MathChannels, MathError, channel_key
from can_explorer.core.databases.signals import SignalTracker


def tracker_with(**series):
    tracker = SignalTracker()
    for key, (times, values) in series.items():
        tracker.track_external(key)
        tracker.series[key].extend(times, values)
    return tracker


def test_arithmetic_on_signals_holding_their_values():
    tracker = tracker_with(**{'A.x': ([0, 2], [1.0, 3.0]), 'B.y': ([1, 3], [10.0, 20.0])})
    channel = MathChannel('sum', 'A.x + B.y * 2')
    times, values = channel.evaluate(tracker.series)
    assert times.tolist() == [0, 1, 2, 3]
    assert math.isnan(values[0]) and values[1:].tolist() == [21.0, 23.0, 43.0]
    assert channel.inputs == ['A.x', 'B.y']
    assert channel.evaluate(tracker.series)[0].size == 0  # Nothing new


def test_functions_conditions_and_bit_field_keys():
    tracker = tracker_with(**{'1A0[0|8@1+]': ([0, 1, 2], [-4.0, 9.0, 16.0])})
    values = MathChannel('r', 'where(sig("1A0[0|8@1+]") > 0, sqrt(sig("1A0[0|8@1+]")), 0)').evaluate(tracker.series)[1]
    assert values.tolist() == [0.0, 3.0, 4.0]
    values = MathChannel('c', 'clip(sig("1A0[0|8@1+]"), 0, 10) if sig("1A0[0|8@1+]") != 9 else -1').evaluate(
        tracker.series
    )[1]
    assert values.tolist() == [0.0, -1.0, 10.0]


def test_stateful_functions_continue_across_evaluations():
    tracker = tracker_with(**{'E.rpm': ([0, 1, 2], [0.0, 100.0, 200.0])})
    channels = MathChannels()
    channels.add('speed', 'E.rpm * 0.5', 'km/h')
    channels.add('accel', 'der(speed)')
    channels.add('mean', 'avg(E.rpm, 2)')
    channels.add('total', 'integ(E.rpm)')
    channels.add('smooth', 'lowpass(E.rpm, 1)')
    assert channels.update(tracker)
    channels.update(tracker)  # The second pass computes accel from speed's points
    tracker.series['E.rpm'].extend([3], [300.0])
    channels.update(tracker)
    series = tracker.series
    assert series[channel_key('speed')].values.tolist() == [0, 50, 100, 150]
    assert (
        np.isnan(series[channel_key('accel')].values[0])
        and series[channel_key('accel')].values[1:].tolist() == [50] * 3
    )
    assert series[channel_key('mean')].values.tolist() == [0, 50, 150, 250]
    assert series[channel_key('total')].values.tolist() == [0, 0, 100, 300]
    assert series[channel_key('smooth')].values.tolist() == pytest.approx([0, 50, 125, 212.5])
    assert series[channel_key('speed')].unit == 'km/h'


@pytest.mark.parametrize(
    'expression',
    ['', 'import os', '__import__("os")', 'E.rpm.real()', 'unknown(E.rpm)', 'lowpass(E.rpm, 0)', '"text"', 'x[0]'],
)
def test_unsafe_or_invalid_expressions_are_refused(expression):
    with pytest.raises(MathError):
        MathChannel('bad', expression)


def test_names_and_self_reference():
    with pytest.raises(MathError):
        MathChannel('two words', '1')
    with pytest.raises(MathError):
        MathChannels().add('loop', 'loop + 1')
