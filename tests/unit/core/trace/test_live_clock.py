import pytest

from can_explorer.core.trace.live_clock import LiveClock


class Wall:
    def __init__(self):
        self.time = 100.0

    def __call__(self):
        return self.time


def test_runs_on_from_the_frames_clock():
    wall = Wall()
    clock = LiveClock(wall)
    assert clock.now() is None
    clock.observe(5.0)
    assert clock.now() == pytest.approx(5.0)
    wall.time += 0.5  # No frames: time goes on
    assert clock.now() == pytest.approx(5.5)


def test_varying_delivery_delay_neither_jumps_nor_goes_back():
    wall = Wall()
    clock = LiveClock(wall, slew=0.05)
    clock.observe(0.0)
    previous = clock.now()
    # Frames stamped every 10 ms, each seen 0–30 ms late by the refresh: "newest + time since seen" moved by that
    for step in range(1, 300):
        wall.time += 0.033
        delay = (step * 7 % 4) * 0.01
        clock.observe(step * 0.033 - delay)
        now = clock.now()
        assert now > previous  # Always forward
        assert now - previous == pytest.approx(0.033, abs=0.033 * 0.05 + 1e-9)  # At a near-constant pace
        previous = now


def test_moves_to_the_least_delayed_offset_and_snaps_when_far_off():
    wall = Wall()
    clock = LiveClock(wall, slew=0.05, snap=1.0)
    clock.observe(10.0)  # Seen 20 ms late: the clock starts 20 ms behind
    wall.time += 0.1
    clock.observe(10.1 + 0.02)  # A frame seen at once: the estimate moves 20 ms ahead
    for _ in range(100):
        wall.time += 0.01
        clock.now()
    assert clock.now() == pytest.approx(10.12 + 1.0, abs=1e-6)  # Caught up (20 ms at 5 % of 1 s)

    clock.observe(500.0)  # A new session on another clock: jumps
    assert clock.now() == pytest.approx(500.0)
    clock.reset()
    assert clock.now() is None
