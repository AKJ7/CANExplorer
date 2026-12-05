"""Measurement and calibration in one MF4 file: DAQ (or polled) measurements and the calibration changes made during
a session, with timestamps, so a calibration session can be reviewed afterwards. Needs the `mf4` extra (asammdf).

The file has one channel group per measurement (its samples, with the A2L unit and description) and the calibration
changes as:

- one channel per changed scalar characteristic, a sample at each change (its value after the change);
- a text channel `CalibrationEvents` with one entry per change ("name = value", for curves, maps, blocks and texts as
  well), so every change is in the file, whatever its shape.

Times are seconds since the recording started; the file's start time is the wall-clock start. Qt-free.
"""

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from can_explorer.core.logs.log_formats import mf4_available

EVENTS_CHANNEL = 'CalibrationEvents'


class RecordingError(Exception):
    pass


@dataclass
class _Series:
    unit: str = ''
    comment: str = ''
    times: List[float] = field(default_factory=list)
    values: List[float] = field(default_factory=list)


class CalibrationRecorder:
    """Collects samples and calibration changes until `save` writes them to an MF4 file."""

    def __init__(self, clock=time.monotonic):
        if not mf4_available():
            raise RecordingError('MF4 files need asammdf: install CANExplorer with the "mf4" extra')
        self.clock = clock
        self.started = clock()
        self.started_wall = datetime.now(timezone.utc)
        self.measurements: Dict[str, _Series] = {}
        self.calibrations: Dict[str, _Series] = {}
        self.events: List[Tuple[float, str]] = []

    def _now(self) -> float:
        return self.clock() - self.started

    def sample(self, name: str, value: float, unit: str = '', comment: str = '', at: Optional[float] = None) -> None:
        series = self.measurements.setdefault(name, _Series(unit, comment))
        series.times.append(self._now() if at is None else at - self.started)
        series.values.append(float(value))

    def calibration(self, name: str, value: Any, unit: str = '') -> None:
        now = self._now()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            series = self.calibrations.setdefault(name, _Series(unit))
            series.times.append(now)
            series.values.append(float(value))
        text = value if isinstance(value, str) else json.dumps(value)
        self.events.append((now, f'{name} = {text}' + (f' {unit}' if unit and not isinstance(value, str) else '')))

    def save(self, path: str | Path) -> Path:
        import numpy as np
        from asammdf import MDF, Signal

        path = Path(path)
        mdf = MDF(version='4.10')
        mdf.header.start_time = self.started_wall
        for name, series in self.measurements.items():
            if series.times:
                mdf.append(
                    [
                        Signal(
                            np.array(series.values),
                            np.array(series.times),
                            name=name,
                            unit=series.unit,
                            comment=series.comment,
                        )
                    ],
                    comment=f'Measurement {name}',
                )
        for name, series in self.calibrations.items():
            mdf.append(
                [
                    Signal(
                        np.array(series.values),
                        np.array(series.times),
                        name=name,
                        unit=series.unit,
                        comment='Calibration value after each change',
                    )
                ],
                comment=f'Calibration {name}',
            )
        if self.events:
            texts = np.array([text.encode('utf-8') for _, text in self.events])
            times = np.array([at for at, _ in self.events])
            mdf.append(
                [Signal(texts, times, name=EVENTS_CHANNEL, comment='Calibration changes', encoding='utf-8')],
                comment='Calibration',
            )
        mdf.save(path, overwrite=True)
        mdf.close()
        return path
