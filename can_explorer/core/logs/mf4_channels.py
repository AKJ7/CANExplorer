"""Value channels next to the bus frames of an MF4 recording: variables and I/O values recorded with their units, in
the same file and on the same time axis as the frames.

python-can's MF4 writer stores frame times relative to the file header's start time; `append_channels` opens the
finished file, adds one channel group per value channel with times relative to the same start, and saves it again.
Numbers and Booleans only (a Boolean becomes 0/1); other values are skipped and counted. Needs the `mf4` extra.

Qt-free.
"""

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Tuple


@dataclass
class ValueSeries:
    unit: str = ''
    comment: str = ''
    times: List[float] = field(default_factory=list)  # Seconds since the epoch
    values: List[float] = field(default_factory=list)


class ValueCollector:
    """Collects value samples from any thread until `take` hands them over (for one file)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._series: Dict[str, ValueSeries] = {}
        self.skipped = 0

    def add(self, name: str, timestamp: float, value: Any, unit: str = '', comment: str = '') -> None:
        if isinstance(value, bool):
            value = float(value)
        if not isinstance(value, (int, float)):
            self.skipped += 1
            return
        with self._lock:
            series = self._series.get(name)
            if series is None:
                series = self._series[name] = ValueSeries(unit, comment)
            series.times.append(float(timestamp))
            series.values.append(float(value))

    def take(self) -> Dict[str, ValueSeries]:
        with self._lock:
            series, self._series = self._series, {}
        return series


def append_channels(path: str | Path, channels: Dict[str, ValueSeries]) -> Tuple[int, int]:
    """Add value channels to a finished MF4 file. Returns (channels added, samples before the file's start time,
    which are dropped)."""
    import numpy as np
    from asammdf import MDF, Signal

    path = Path(path)
    channels = {name: series for name, series in channels.items() if series.times}
    if not channels:
        return 0, 0
    mdf = MDF(str(path))
    try:
        start = mdf.header.start_time.timestamp()
        dropped = 0
        signals = []
        for name, series in channels.items():
            times = np.array(series.times) - start
            keep = times >= 0
            dropped += int((~keep).sum())
            if keep.any():
                signals.append(
                    Signal(
                        np.array(series.values)[keep],
                        times[keep],
                        name=name,
                        unit=series.unit,
                        comment=series.comment,
                    )
                )
        for signal in signals:
            mdf.append([signal], comment=f'Value {signal.name}')
        saved = mdf.save(path.with_name(path.name + '.tmp'), overwrite=True)
    finally:
        mdf.close()
    Path(saved).replace(path)
    return len(signals), dropped
