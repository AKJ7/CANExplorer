"""A columnar trace store: the frames in memory are numpy columns instead of one Python object per frame.

Same interface as `TraceStore`; frames are turned back into `Frame` objects only when they are read. This keeps the
number of long-lived Python objects independent of the trace length, so full garbage collections no longer have to
walk 100k frames (the cause of the receive pauses measured with tools/benchmark_socketcan.py), and it uses about a
tenth of the memory. Filtering by identifier and frame type runs vectorised over the columns.

Appended frames are first staged as objects and written to the columns in blocks (writing single values into numpy
arrays is slow); every read writes the staged frames first. Frames read are cached by page, so a frame that is
shown keeps its identity and its `details` cache while it stays in the cache.

Stores frames of the `Frame` type only: subclasses with extra fields (e.g. the multi-bus view's frames) need
`TraceStore`.
"""

from array import array
from collections import OrderedDict, deque
from pathlib import Path
from typing import Callable, Deque, Dict, Iterator, List, Optional

import can
import numpy as np

from can_explorer.core.filters import MessageFilter
from can_explorer.core.frames import Frame
from can_explorer.core.trace_store import (
    _BRS,
    _ERROR,
    _ESI,
    _EXTENDED,
    _FD,
    _REMOTE,
    _RX,
    CACHED_PAGES,
    PAGE_FRAMES,
    RECORD,
    SEGMENT_FRAMES,
    SPILL_CHUNK,
    _Segment,
)

STAGE_FRAMES = 1024  # Frames staged as objects before they are written to the columns
INITIAL_SLOTS = 4096  # The columns grow (doubling) up to the store's capacity
CLASSIC_WIDTH, FD_WIDTH = 8, 64  # Data bytes per slot: 8 until the first longer frame arrives
SCAN_RECORDS = 1 << 16  # Records read from disk at once when filtering

# The same layout as trace_store.RECORD, to read and write the temporary files without unpacking each record
RECORD_DTYPE = np.dtype(
    [
        ('timestamp', '<f8'),
        ('id', '<u4'),
        ('flags', 'u1'),
        ('dlc', 'u1'),
        ('length', 'u1'),
        ('pad', 'u1'),
        ('text_offset', '<u8'),
        ('text_length', '<u4'),
        ('data', 'u1', (64,)),
    ]
)
assert RECORD_DTYPE.itemsize == RECORD.size


def _flags(msg: can.Message) -> int:
    return (
        (_EXTENDED if msg.is_extended_id else 0)
        | (_RX if msg.is_rx else 0)
        | (_FD if msg.is_fd else 0)
        | (_BRS if msg.bitrate_switch else 0)
        | (_ESI if msg.error_state_indicator else 0)
        | (_REMOTE if msg.is_remote_frame else 0)
        | (_ERROR if msg.is_error_frame else 0)
    )


def filter_mask(message_filter: MessageFilter, ids: np.ndarray, flags: np.ndarray) -> np.ndarray:
    """`MessageFilter.matches` over columns of identifiers and flags (as stored by the trace)."""
    mask = np.ones(len(ids), dtype=bool)
    keywords = message_filter.keywords
    if 'std' in keywords or 'ext' in keywords:
        extended = (flags & _EXTENDED) != 0
        if 'std' not in keywords:
            mask &= extended
        elif 'ext' not in keywords:
            mask &= ~extended
    if 'rx' in keywords or 'tx' in keywords:
        rx = (flags & _RX) != 0
        if 'tx' not in keywords:
            mask &= rx
        elif 'rx' not in keywords:
            mask &= ~rx
    if 'fd' in keywords:
        mask &= (flags & _FD) != 0
    if message_filter.include:
        included = np.zeros(len(ids), dtype=bool)
        for low, high in message_filter.include:
            included |= (ids >= low) & (ids <= high)
        mask &= included
    for low, high in message_filter.exclude:
        mask &= ~((ids >= low) & (ids <= high))
    return mask


class _Columns:
    """Ring of frame slots; the frame with absolute index i is in slot i % size."""

    def __init__(self, size: int):
        self.size = size
        self.width = CLASSIC_WIDTH
        self.timestamp = np.zeros(size, np.float64)
        self.id = np.zeros(size, np.uint32)
        self.flags = np.zeros(size, np.uint8)
        self.dlc = np.zeros(size, np.uint8)
        self.length = np.zeros(size, np.uint8)
        self.channel = np.zeros(size, np.uint16)  # Index into ColumnarTraceStore._channels
        self.data = np.zeros((size, self.width), np.uint8)
        self.info: List[str] = [''] * size  # Strings are not tracked by the garbage collector

    def resized(self, size: int, start: int, end: int) -> '_Columns':
        """A copy with room for `size` slots, keeping the frames with absolute indices [start, end)."""
        other = _Columns(size)
        other.widen(self.width)
        old = np.arange(start, end) % self.size
        new = np.arange(start, end) % size
        for name in ('timestamp', 'id', 'flags', 'dlc', 'length', 'channel', 'data'):
            getattr(other, name)[new] = getattr(self, name)[old]
        for o, n in zip(old.tolist(), new.tolist(), strict=True):
            other.info[n] = self.info[o]
        return other

    def widen(self, width: int) -> None:
        if width > self.width:
            data = np.zeros((self.size, width), np.uint8)
            data[:, : self.width] = self.data
            self.data, self.width = data, width


class ColumnarTraceStore:
    """Frames of a session: the newest `memory_frames` in memory, up to `history_frames` in total.

    See `TraceStore` for the meaning of the arguments; the temporary files have the same format.
    """

    def __init__(
        self,
        memory_frames: int = 100_000,
        history_frames: int = 0,
        directory: Optional[Path] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ):
        self._memory_limit = max(1, memory_frames)
        self._history_limit = max(self._memory_limit, history_frames)
        self._directory = Path(directory) if directory else None
        self._on_error = on_error
        self._segments: Deque[_Segment] = deque()
        self._pages: OrderedDict = OrderedDict()  # Page number -> list of frames (the last page may be partial)
        self._channels: List[Optional[str]] = [None]
        self._channel_codes: Dict[Optional[str], int] = {None: 0}
        self._reset()

    def _reset(self) -> None:
        self._columns = _Columns(min(INITIAL_SLOTS, self._capacity))
        self._staged: List[Frame] = []
        self._pages.clear()
        self._first = 0  # Absolute index of the oldest retained frame
        self._memory_start = 0  # ... of the oldest frame in the columns
        self._written = 0  # ... after the newest frame in the columns; staged frames follow
        self._drained = 0
        self.total = 0  # Frames appended since the last clear; the absolute index of the next frame

    @property
    def _capacity(self) -> int:
        # With a history on disk the columns hold up to SPILL_CHUNK frames more before they are spilled,
        # plus one staged block written before the spill
        return self._memory_limit + (SPILL_CHUNK + STAGE_FRAMES if self.uses_disk else 0)

    # Limits

    @property
    def maxlen(self) -> int:
        """Frames kept in memory."""
        return self._memory_limit

    @property
    def history_limit(self) -> int:
        """Frames kept in total."""
        return self._history_limit

    @property
    def uses_disk(self) -> bool:
        return self._history_limit > self._memory_limit

    @property
    def disk_frames(self) -> int:
        self._flush()
        return max(0, self._memory_start - self._first) if self._segments else 0

    # Indices

    @property
    def first(self) -> int:
        """Absolute index of the oldest retained frame."""
        self._flush()
        return self._first

    def __len__(self) -> int:
        self._flush()
        return self.total - self._first

    def __bool__(self) -> bool:
        return self.total > 0 and len(self) > 0

    # Adding

    def append(self, frame: Frame) -> None:
        self._staged.append(frame)
        self.total += 1
        if len(self._staged) >= STAGE_FRAMES:
            self._flush()

    def _flush(self) -> None:
        staged = self._staged
        if not staged:
            return
        self._staged = []
        if not self.uses_disk and len(staged) > self._memory_limit:
            # Only the newest ones stay; the others pass through the store without being written
            skipped = len(staged) - self._memory_limit
            self._written += skipped
            self._memory_start = self._first = self._written
            staged = staged[skipped:]
        block = STAGE_FRAMES if self.uses_disk else min(STAGE_FRAMES, self._memory_limit)
        for start in range(0, len(staged), block):
            self._write(staged[start : start + block])

    def _write(self, frames: List[Frame]) -> None:
        if not self.uses_disk and len(frames) > self._memory_limit:
            skipped = len(frames) - self._memory_limit
            self._written += skipped
            self._memory_start = self._first = self._written
            frames = frames[skipped:]
        count = len(frames)
        if not self.uses_disk:  # Ring buffer: make room by dropping the oldest frames
            drop = max(0, self._written - self._memory_start + count - self._memory_limit)
            self._memory_start += drop
            self._first = max(self._first, self._memory_start)
        self._ensure_room(self._written - self._memory_start + count)
        columns = self._columns
        messages = [frame.message for frame in frames]
        datas = [bytes(msg.data) for msg in messages]
        width = max(map(len, datas))
        if width > columns.width:
            columns.widen(FD_WIDTH)
        slots = np.arange(self._written, self._written + count) % columns.size
        columns.timestamp[slots] = [msg.timestamp for msg in messages]
        columns.id[slots] = [msg.arbitration_id for msg in messages]
        columns.flags[slots] = [_flags(msg) for msg in messages]
        columns.dlc[slots] = [msg.dlc for msg in messages]
        columns.length[slots] = [len(data) for data in datas]
        codes = self._channel_codes
        channels = []
        for msg in messages:
            code = codes.get(msg.channel)
            if code is None:
                code = codes[msg.channel] = len(self._channels)
                self._channels.append(msg.channel)
            channels.append(code)
        columns.channel[slots] = channels
        packed = b''.join(data.ljust(columns.width, b'\0') for data in datas)
        columns.data[slots] = np.frombuffer(packed, np.uint8).reshape(count, columns.width)
        info = columns.info
        for slot, frame in zip(slots.tolist(), frames, strict=True):
            info[slot] = frame.info
        self._written += count
        if self.uses_disk:
            while self._written - self._memory_start >= self._memory_limit + SPILL_CHUNK:
                try:
                    self._spill(SPILL_CHUNK)
                except OSError as e:
                    self._disk_failed(e)
                    break

    def _ensure_room(self, frames: int) -> None:
        columns = self._columns
        if frames <= columns.size:
            return
        size = columns.size
        while size < frames:
            size *= 2
        self._columns = columns.resized(min(size, self._capacity), self._memory_start, self._written)

    def _disk_failed(self, error: OSError) -> None:
        """Continue with the frames in memory only."""
        self._history_limit = self._memory_limit
        self._pages.clear()
        while self._segments:
            self._segments.popleft().close()
        self._memory_start = max(self._memory_start, self._written - self._memory_limit)
        self._first = self._memory_start
        if self._on_error is not None:
            self._on_error(f'The trace history on disk was turned off: {error}')

    def _spill(self, count: int) -> None:
        if self._directory is not None:
            self._directory.mkdir(parents=True, exist_ok=True)
        start = self._memory_start
        records = self._records(start, start + count)
        columns = self._columns
        slots = (np.arange(start, start + count) % columns.size).tolist()
        texts = [columns.info[slot].encode('utf-8') if columns.info[slot] else b'' for slot in slots]
        done = 0
        while done < count:
            segment = self._segments[-1] if self._segments else None
            if segment is None or segment.count >= SEGMENT_FRAMES:
                segment = _Segment(start + done, self._directory)
                self._segments.append(segment)
            room = min(SEGMENT_FRAMES - segment.count, count - done)
            _append_records(segment, records[done : done + room], texts[done : done + room])
            done += room
        self._memory_start += count  # Only removed from memory once they are on disk
        # Drop the oldest frames beyond the history limit; whole files are deleted once all their frames are gone
        self._first = max(self._first, self._written - self._history_limit)
        while self._segments and self._segments[0].end <= self._first:
            self._segments.popleft().close()
            self._pages.clear()

    def _records(self, start: int, end: int) -> np.ndarray:
        """The frames [start, end) in memory as records of the temporary files (without the text fields)."""
        columns = self._columns
        slots = np.arange(start, end) % columns.size
        records = np.zeros(end - start, RECORD_DTYPE)
        records['timestamp'] = columns.timestamp[slots]
        records['id'] = columns.id[slots]
        records['flags'] = columns.flags[slots]
        records['dlc'] = columns.dlc[slots]
        records['length'] = columns.length[slots]
        records['data'][:, : columns.width] = columns.data[slots]
        return records

    def drain(self) -> List[Frame]:
        """Frames appended since the last drain (at most `maxlen`)."""
        start = max(self._drained, self.first, self.total - self._memory_limit)
        self._drained = self.total
        return list(self.iter_from(start, self.total))

    def clear(self) -> None:
        while self._segments:
            self._segments.popleft().close()
        self._reset()

    close = clear

    # Reading

    def get(self, index: int) -> Optional[Frame]:
        """The frame with this absolute index, or None when it is not retained."""
        if self._written <= index < self.total and (self.uses_disk or index >= self.total - self._memory_limit):
            return self._staged[index - self._written]
        self._flush()
        if index < self._first or index >= self.total:
            return None
        page_number, offset = divmod(index, PAGE_FRAMES)
        page = self._pages.get(page_number)
        if page is None:
            page = self._pages[page_number] = []
            if len(self._pages) > CACHED_PAGES:
                self._pages.popitem(last=False)
        else:
            self._pages.move_to_end(page_number)
        if offset >= len(page):  # Not read yet, or the page has grown since
            page_start = page_number * PAGE_FRAMES
            if not page and page_start < self._first:
                page += [None] * (self._first - page_start)  # Keeps offsets aligned; never returned
            page += self._read(page_start + len(page), min(page_start + PAGE_FRAMES, self._written))
        return page[offset] if offset < len(page) else None

    def _read(self, start: int, end: int) -> List[Frame]:
        """Frames [start, end), from disk and memory (both must be retained)."""
        frames: List[Frame] = []
        index = start
        for segment in self._segments:
            if index >= min(end, self._memory_start):
                break
            if segment.end <= index:
                continue
            chunk = segment.read(index, min(end, self._memory_start) - index)
            frames += chunk
            index += len(chunk)
        if index < end:
            frames += self._materialize(max(index, self._memory_start), end)
        return frames

    def _materialize(self, start: int, end: int) -> List[Frame]:
        columns = self._columns
        if end <= start:
            return []
        slots = np.arange(start, end) % columns.size
        width = columns.width
        data = columns.data[slots].tobytes()
        channels = self._channels
        info = columns.info
        frames = []
        for i, (slot, timestamp, can_id, flags, dlc, length, channel) in enumerate(
            zip(
                slots.tolist(),
                columns.timestamp[slots].tolist(),
                columns.id[slots].tolist(),
                columns.flags[slots].tolist(),
                columns.dlc[slots].tolist(),
                columns.length[slots].tolist(),
                columns.channel[slots].tolist(),
                strict=True,
            )
        ):
            msg = can.Message(
                timestamp=timestamp,
                arbitration_id=can_id,
                is_extended_id=bool(flags & _EXTENDED),
                is_rx=bool(flags & _RX),
                is_fd=bool(flags & _FD),
                bitrate_switch=bool(flags & _BRS),
                error_state_indicator=bool(flags & _ESI),
                is_remote_frame=bool(flags & _REMOTE),
                is_error_frame=bool(flags & _ERROR),
                dlc=dlc,
                data=data[i * width : i * width + length],
                channel=channels[channel],
                check=False,
            )
            frames.append(Frame(msg, info[slot]))
        return frames

    def iter_from(self, index: int, end: Optional[int] = None) -> Iterator[Frame]:
        """Retained frames from absolute index `index` on (up to `end`), oldest first."""
        self._flush()
        index = max(index, self._first)
        while True:
            self._flush()  # Frames may be added while iterating
            stop = self.total if end is None else min(end, self.total)
            index = max(index, self._first)
            if index >= stop:
                return
            chunk = self._read(index, min(index + PAGE_FRAMES, stop))
            if not chunk:
                return
            yield from chunk
            index += len(chunk)

    def __iter__(self) -> Iterator[Frame]:
        return self.iter_from(self._first)

    def matching_indices(self, message_filter: MessageFilter, start: int) -> array:
        """Absolute indices from `start` on of the retained frames that match the filter, ascending."""
        self._flush()
        index = max(start, self._first)
        result = array('Q')
        for segment in list(self._segments):
            while index < min(segment.end, self._memory_start):
                if index < segment.start:
                    index = segment.start
                    continue
                count = min(SCAN_RECORDS, min(segment.end, self._memory_start) - index)
                records = _read_records(segment, index, count)
                mask = filter_mask(message_filter, records['id'], records['flags'])
                result.extend((np.flatnonzero(mask) + index).tolist())
                index += len(records)
                if not len(records):
                    break
        index = max(index, self._memory_start)
        if index < self._written:
            columns = self._columns
            slots = np.arange(index, self._written) % columns.size
            mask = filter_mask(message_filter, columns.id[slots], columns.flags[slots])
            result.extend((np.flatnonzero(mask) + index).tolist())
        return result


def _append_records(segment: _Segment, records: np.ndarray, texts: List[bytes]) -> None:
    lengths = np.fromiter(map(len, texts), np.uint64, len(texts))
    offsets = np.cumsum(lengths) - lengths + segment._text_size
    records['text_offset'] = offsets
    records['text_length'] = lengths
    segment._records.seek(0, 2)
    segment._records.write(records.tobytes())
    segment._texts.seek(0, 2)
    segment._texts.write(b''.join(texts))
    segment._text_size += int(lengths.sum())
    segment.count += len(records)


def _read_records(segment: _Segment, start: int, count: int) -> np.ndarray:
    first = start - segment.start
    count = min(count, segment.count - first)
    if count <= 0:
        return np.zeros(0, RECORD_DTYPE)
    segment._records.seek(first * RECORD.size)
    return np.frombuffer(segment._records.read(count * RECORD.size), RECORD_DTYPE)
