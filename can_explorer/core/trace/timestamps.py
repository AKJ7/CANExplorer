"""How the trace shows the time of a frame.

- ``relative``: seconds since the start of the session (the default).
- ``delta``: seconds since the previous frame shown, so with a display filter the time between matching frames.
- ``delta_id``: seconds since the previous frame with the same identifier (empty for an identifier's first frame).
- ``delta_bookmark``: seconds since the nearest bookmarked frame at or before it, the usual way to measure a
  request -> response time: bookmark the request, read the time at the response (empty before the first bookmark).
- ``absolute``: the local wall-clock time of day, ``HH:MM:SS.ffffff``.
- ``unix``: the raw timestamp, seconds since 1970-01-01 UTC.

Absolute and Unix times are only meaningful when the source stamps frames with wall-clock time: a log file
whose timestamps start at zero shows times on 1970-01-01.
"""

import datetime
from typing import Dict, Optional, Tuple

RELATIVE = 'relative'
DELTA = 'delta'
DELTA_ID = 'delta_id'
DELTA_BOOKMARK = 'delta_bookmark'
ABSOLUTE = 'absolute'
UNIX = 'unix'

TIME_FORMATS: Tuple[str, ...] = (RELATIVE, DELTA, DELTA_ID, DELTA_BOOKMARK, ABSOLUTE, UNIX)
REFERENCE_FORMATS = frozenset((DELTA_ID, DELTA_BOOKMARK))  # Without a reference frame these show nothing
DEFAULT_TIME_FORMAT = RELATIVE

HEADERS: Dict[str, str] = {
    RELATIVE: 'Time [s]',
    DELTA: 'Δt [s]',
    DELTA_ID: 'Δt ID [s]',
    DELTA_BOOKMARK: 'Δt mark [s]',
    ABSOLUTE: 'Time',
    UNIX: 'Unix time [s]',
}


def normalize_time_format(name: object) -> str:
    """A known time format name, else the default."""
    return name if isinstance(name, str) and name in TIME_FORMATS else DEFAULT_TIME_FORMAT


def time_header(time_format: str) -> str:
    return HEADERS[normalize_time_format(time_format)]


def format_time(
    time_format: str,
    timestamp: float,
    start: Optional[float] = None,
    previous: Optional[float] = None,
) -> str:
    """Text of a frame's `timestamp` in `time_format`.

    `start` is the start of the session (relative times count from the timestamp itself without one, i.e. 0);
    `previous` is the timestamp of the reference frame: the previous frame shown (a delta is 0 without one), the
    previous frame of the identifier or the bookmark (empty without one).
    """
    match normalize_time_format(time_format):
        case 'delta':
            return f'{timestamp - (timestamp if previous is None else previous):.6f}'
        case 'delta_id' | 'delta_bookmark':
            return '' if previous is None else f'{timestamp - previous:.6f}'
        case 'absolute':
            try:
                return datetime.datetime.fromtimestamp(timestamp).strftime('%H:%M:%S.%f')
            except (OverflowError, OSError, ValueError):
                return f'{timestamp:.6f}'  # Out of the platform's time range
        case 'unix':
            return f'{timestamp:.6f}'
    return f'{timestamp - (timestamp if start is None else start):.6f}'
