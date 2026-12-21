"""The current time on the frames' clock while frames arrive live, for views that move with it.

The views learn of new frames at their refresh, some time after the frames were stamped, and that delay varies
with each refresh and batch. Taking the newest timestamp plus the time since the refresh noticed it as "now" made
the live plot's time axis jump forward and back by that variation (tens of milliseconds at a few hundred frames
per second, now and then backwards): it judders even when nothing is slow.

LiveClock instead keeps an offset between the frames' clock and a steady wall clock. Each refresh offers a
candidate offset (newest timestamp minus the wall time it was seen); the one seen with the least delay, the
largest of the last `window` seconds, is the estimate. The offset shown moves towards it at no more than `slew`
seconds per second, so the clock always runs forward at a near-constant pace; when the estimate is more than
`snap` seconds off (a new session, a reset clock) it jumps.
"""

import time
from collections import deque
from typing import Callable, Deque, Optional, Tuple


class LiveClock:
    def __init__(
        self,
        wall: Callable[[], float] = time.perf_counter,
        slew: float = 0.05,
        window: float = 2.0,
        snap: float = 1.0,
    ):
        self._wall = wall
        self._slew = slew
        self._window = window
        self._snap = snap
        self._candidates: Deque[Tuple[float, float]] = deque()  # (wall time, offset), offsets decreasing
        self._target: Optional[float] = None  # The estimated offset
        self._offset: Optional[float] = None  # The offset shown
        self._last_wall = 0.0
        self._newest: Optional[float] = None

    def reset(self) -> None:
        self._candidates.clear()
        self._target = self._offset = self._newest = None

    def observe(self, newest: float) -> None:
        """The newest frame's timestamp, as a refresh sees it."""
        if newest == self._newest:
            return
        self._newest = newest
        wall = self._wall()
        candidate = newest - wall
        while self._candidates and self._candidates[-1][1] <= candidate:
            self._candidates.pop()
        self._candidates.append((wall, candidate))
        self._expire(wall)
        self._target = self._candidates[0][1]
        if self._offset is None:
            self._offset, self._last_wall = self._target, wall
            return
        self._advance(wall)
        if abs(self._target - self._offset) > self._snap:
            self._offset = self._target

    def now(self) -> Optional[float]:
        """The current time on the frames' clock; None before the first frame."""
        if self._offset is None:
            return None
        wall = self._wall()
        self._advance(wall)
        return wall + self._offset

    def _expire(self, wall: float) -> None:
        while len(self._candidates) > 1 and self._candidates[0][0] < wall - self._window:
            self._candidates.popleft()

    def _advance(self, wall: float) -> None:
        elapsed = wall - self._last_wall
        if elapsed <= 0:
            return
        self._last_wall = wall
        self._expire(wall)
        if self._candidates:
            self._target = self._candidates[0][1]
        step = self._slew * elapsed
        self._offset += min(max(self._target - self._offset, -step), step)
