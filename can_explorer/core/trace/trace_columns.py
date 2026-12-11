"""The columnar trace store: the frames of a session as numpy columns, in three tiers.

- **Hot**: the newest `memory_frames` frames as rows of 24 bytes (timestamp, identifier, flags, DLC, channel and 8
  data bytes). The data length follows from the DLC (python-can's rules: remote frames carry no data, a CAN FD
  frame's DLC is its length, a classic frame has at most 8 bytes); payloads over 8 bytes, the rare frame whose
  length does not follow from its DLC, and CAN XL frames go into a byte ring (the *arena*): the row's DLC gets the
  ARENA bit (DLCs stay below 128) and its data column holds the offset. An arena entry is a 2-byte length, the CAN
  XL fields for a CAN XL frame (SDU type, CAN XL flags, acceptance field: 6 bytes), then the payload. Protocol
  descriptions are a 4-byte index into a table of distinct texts, allocated once a decoder describes a frame.
- **Warm**: older frames in compressed chunks of up to 65 536 frames, in memory up to `memory_budget` bytes. Each
  column is transformed so it compresses well (timestamps as differences of their bit patterns, so they come back
  exactly; identifiers through a dictionary; data bytes grouped by position) and then compressed with zlib on a
  background thread (zlib releases the GIL, so this uses another core). Each chunk keeps its identifiers and flags,
  so filters skip chunks that cannot match.
- **Cold**: chunks beyond the memory budget, written as they are to temporary files in `directory`, until
  `history_frames` frames are kept in total.

Same interface as `TraceStore`; frames become `Frame` objects only when they are read (cached by page, so a frame
on screen keeps its identity and its `details` cache). `batch(start, end)` reads frames as a FrameBatch for
consumers that work on columns. Single appended frames are staged as objects and written in blocks.

Stores frames of the `Frame` type only: subclasses with extra fields need `TraceStore`.
"""

import struct
import tempfile
import threading
import zlib
from array import array
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

import numpy as np

from can_explorer.core.trace.filters import MessageFilter
from can_explorer.core.bus.canxl import CANXL_MAX_DLEN, XL_ID
from can_explorer.core.bus.frame_batch import (
    CLASSIC_WIDTH,
    EXTENDED,
    FD,
    REMOTE,
    RX,
    XL,
    XL_DTYPE,
    FrameBatch,
    build_message,
    data_width,
    empty_batch,
)
from can_explorer.core.bus.frames import Frame
from can_explorer.core.trace.trace_store import CACHED_PAGES, PAGE_FRAMES, SPILL_CHUNK

STAGE_FRAMES = 1024  # Frames staged as objects before they are written to the columns
INITIAL_SLOTS = 4096  # The hot rows start with this room and double up to their capacity
CHUNK_FRAMES = 1 << 16  # Most frames per compressed chunk; smaller with a smaller hot tier
ARENA = 0x80  # DLC bit: the row's data column holds an offset into the arena
DLC_BITS = 0x7F
ENTRY_HEADER = 2  # Arena entry: payload length (little endian) ...
XL_FIELDS = 6  # ... then, for a CAN XL frame: SDU type, CAN XL flags, acceptance field (little endian) ...
MAX_ENTRY = ENTRY_HEADER + XL_FIELDS + CANXL_MAX_DLEN  # ... then the payload
CHUNK_MAGIC = b'CXCHUNK3'
ROW_BYTES = 24  # timestamp 8, identifier 4, flags 1, DLC 1, channel 2, data 8
DECODED_CHUNKS = 4  # Decompressed chunks kept for reading
DECODED_INDICES = 256  # Chunk indices (identifier codes and flags, about 2 bytes a frame) kept for filtering
FILE_CHUNKS = 64  # Chunks per temporary file; a file is deleted once all its chunks are dropped
TEXT_TABLE_MIN = 1 << 16  # Distinct texts kept before the table is compacted to those still in use
COMPRESSION_LEVEL = 1
UNLIMITED = 1 << 62

HOT_SHARE = 8  # Of a memory budget, this fraction (1/8) goes to the hot rows, the rest to compressed chunks
HOT_ROWS_RANGE = (10_000, 4_000_000)


def split_budget(budget: int) -> Tuple[int, int]:
    """(hot rows, bytes for the rest) of a trace memory budget in bytes. The rest is the store's `memory_budget`:
    compressed chunks, the arena of long payloads and the description column."""
    rows = int(min(max(budget // (HOT_SHARE * ROW_BYTES), HOT_ROWS_RANGE[0]), HOT_ROWS_RANGE[1]))
    room = rows + CHUNK_FRAMES + STAGE_FRAMES  # The hot rows also hold the chunk being filled
    return rows, max(0, budget - room * ROW_BYTES)


_executor: Optional[ThreadPoolExecutor] = None
_executor_lock = threading.Lock()


def _compressor() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='TraceCompression')
        return _executor


def natural_length(flags: np.ndarray, dlc: np.ndarray) -> np.ndarray:
    """The data length a frame has by python-can's rules: none for remote frames, the DLC for CAN FD (python-can
    gives the length in bytes there), at most 8 bytes for classic frames (DLC 9–15 still carries 8)."""
    dlc = dlc.astype(np.int64) & DLC_BITS
    return np.where((flags & REMOTE) != 0, 0, np.where((flags & FD) != 0, dlc, np.minimum(dlc, CLASSIC_WIDTH)))


def filter_mask(message_filter: MessageFilter, ids: np.ndarray, flags: np.ndarray) -> np.ndarray:
    """`MessageFilter.matches` over columns of identifiers and flags (as stored by the trace)."""
    return keyword_mask(message_filter, flags) & id_mask(message_filter, ids)


def keyword_mask(message_filter: MessageFilter, flags: np.ndarray) -> np.ndarray:
    """The frame-type part of a filter (std/ext, rx/tx, fd) over a flags column."""
    mask = np.ones(len(flags), dtype=bool)
    keywords = message_filter.keywords
    if 'std' in keywords or 'ext' in keywords or 'xl' in keywords:
        xl = (flags & XL) != 0
        extended = ((flags & EXTENDED) != 0) & ~xl
        standard = ~extended & ~xl
        kinds = np.zeros(len(flags), dtype=bool)
        for keyword, rows in (('std', standard), ('ext', extended), ('xl', xl)):
            if keyword in keywords:
                kinds |= rows
        mask &= kinds
    if 'rx' in keywords or 'tx' in keywords:
        rx = (flags & RX) != 0
        if 'tx' not in keywords:
            mask &= rx
        elif 'rx' not in keywords:
            mask &= ~rx
    if 'fd' in keywords:
        mask &= (flags & FD) != 0
    return mask


def filter_ids(ids: np.ndarray) -> np.ndarray:
    """Identifiers as filters compare them: the priority of CAN XL identifiers (core/bus/canxl.py)."""
    xl = (ids & np.uint32(XL_ID)) != 0
    return np.where(xl, ids & np.uint32(0x7FF), ids) if xl.any() else ids


def id_mask(message_filter: MessageFilter, ids: np.ndarray) -> np.ndarray:
    """The identifier part of a filter (included and excluded ranges) over identifiers."""
    mask = np.ones(len(ids), dtype=bool)
    if message_filter.include or message_filter.exclude:
        ids = filter_ids(ids)
    if message_filter.include:
        included = np.zeros(len(ids), dtype=bool)
        for low, high in message_filter.include:
            included |= (ids >= low) & (ids <= high)
        mask &= included
    for low, high in message_filter.exclude:
        mask &= ~((ids >= low) & (ids <= high))
    return mask


def _entry_size(arena: np.ndarray, position: int, xl: bool) -> int:
    """Bytes of the arena entry at `position`."""
    return ENTRY_HEADER + (XL_FIELDS if xl else 0) + (int(arena[position]) | int(arena[position + 1]) << 8)


def _entry_payload(arena: np.ndarray, position: int, xl: bool) -> np.ndarray:
    length = int(arena[position]) | int(arena[position + 1]) << 8
    start = position + ENTRY_HEADER + (XL_FIELDS if xl else 0)
    return arena[start : start + length]


def _entry_xl(arena: np.ndarray, position: int) -> tuple:
    """(SDU type, CAN XL flags, acceptance field) of a CAN XL frame's arena entry."""
    fields = arena[position + ENTRY_HEADER : position + ENTRY_HEADER + XL_FIELDS].tobytes()
    return fields[0], fields[1], int.from_bytes(fields[2:6], 'little')


def _entry_positions(arena: np.ndarray, flags: np.ndarray, dlc: np.ndarray) -> np.ndarray:
    """The position of each arena row's entry in an arena holding them back to back in row order (-1: none)."""
    positions = np.full(len(flags), -1, np.int64)
    position = 0
    for row in np.flatnonzero(dlc & ARENA).tolist():
        positions[row] = position
        position += _entry_size(arena, position, bool(flags[row] & XL))
    return positions


class _Block:
    """Frames read from a tier, as columns: the hot rows of a range, or a decoded chunk.

    `arena` holds the payloads of the rows with the ARENA bit in their DLC at `positions` (see the module
    docstring for an entry); `codes` index `texts` (None: no descriptions).
    """

    __slots__ = ('timestamp', 'id', 'flags', 'dlc', 'channel', 'data', 'arena', 'positions', 'codes', 'texts')

    def __init__(self, timestamp, can_id, flags, dlc, channel, data, arena, positions, codes, texts):
        self.timestamp, self.id, self.flags, self.dlc, self.channel, self.data = (
            timestamp,
            can_id,
            flags,
            dlc,
            channel,
            data,
        )
        self.arena, self.positions, self.codes, self.texts = arena, positions, codes, texts

    def __len__(self) -> int:
        return len(self.id)

    def payloads(self, rows: np.ndarray) -> List[bytes]:
        flags, dlc = self.flags[rows], self.dlc[rows]
        lengths = natural_length(flags, dlc).tolist()
        raw = self.data[rows].tobytes()
        result = [raw[8 * i : 8 * i + length] for i, length in enumerate(lengths)]
        if self.arena is not None:
            arena, positions = self.arena, self.positions
            for i in np.flatnonzero(dlc & ARENA).tolist():
                result[i] = bytes(_entry_payload(arena, int(positions[rows[i]]), bool(flags[i] & XL)))
        return result

    def xl_fields(self, rows: np.ndarray) -> dict:
        """(SDU type, CAN XL flags, acceptance field) of the CAN XL frames among the rows, by position in `rows`."""
        flags = self.flags[rows]
        xl_rows = np.flatnonzero(flags & XL)
        if not xl_rows.size:
            return {}
        return {i: _entry_xl(self.arena, int(self.positions[rows[i]])) for i in xl_rows.tolist()}

    def text(self, rows: np.ndarray) -> List[str]:
        if self.codes is None:
            return [''] * len(rows)
        texts = self.texts
        return [texts[code] for code in self.codes[rows].tolist()]

    def frames(self, rows: np.ndarray, channels: list) -> List[Frame]:
        payloads = self.payloads(rows)
        texts = self.text(rows)
        xl = self.xl_fields(rows)
        return [
            Frame(build_message(timestamp, can_id, flags, dlc & DLC_BITS, data, channels[channel], xl.get(i)), text)
            for i, (timestamp, can_id, flags, dlc, channel, data, text) in enumerate(
                zip(
                    self.timestamp[rows].tolist(),
                    self.id[rows].tolist(),
                    self.flags[rows].tolist(),
                    self.dlc[rows].tolist(),
                    self.channel[rows].tolist(),
                    payloads,
                    texts,
                    strict=True,
                )
            )
        ]

    def batch(self, rows: np.ndarray, channels: list) -> FrameBatch:
        flags, dlc = self.flags[rows], self.dlc[rows]
        xl_fields = self.xl_fields(rows)
        lengths = natural_length(flags, dlc).astype(np.uint16 if xl_fields else np.uint8)
        in_arena = np.flatnonzero(dlc & ARENA)
        long_payloads = {}
        if in_arena.size:
            arena, positions = self.arena, self.positions
            for i in in_arena.tolist():
                long_payloads[i] = _entry_payload(arena, int(positions[rows[i]]), bool(flags[i] & XL))
                lengths[i] = len(long_payloads[i])
        width = data_width(int(lengths.max())) if len(lengths) else CLASSIC_WIDTH
        data = np.zeros((len(rows), width), np.uint8)
        data[:, :CLASSIC_WIDTH] = self.data[rows]
        for i, payload in long_payloads.items():
            data[i, :CLASSIC_WIDTH] = 0
            data[i, : len(payload)] = payload
        codes = self.channel[rows]
        same = len(codes) == 0 or bool((codes == codes[0]).all())
        batch = FrameBatch(
            self.timestamp[rows].copy(),
            self.id[rows].copy(),
            flags.copy(),
            (dlc & DLC_BITS).astype(np.uint8),
            lengths,
            data,
            channels[int(codes[0])] if same and len(codes) else None,
            None if same else [channels[code] for code in codes.tolist()],
        )
        if xl_fields:
            batch._xl = np.zeros(len(rows), XL_DTYPE)
            for i, fields in xl_fields.items():
                batch._xl[i] = fields
        if self.codes is not None:
            batch.info = self.text(rows)
        return batch


# Chunks


_HEADER = struct.Struct('<8sIIIIdI')  # magic, frames, distinct identifiers, arena bytes, texts bytes, first time, flags


def _shuffle(values: np.ndarray) -> bytes:
    """The bytes of fixed-width values grouped by position: the high bytes of similar values are mostly equal."""
    width = values.dtype.itemsize
    return np.ascontiguousarray(values.view(np.uint8).reshape(-1, width).T).tobytes()


def _unshuffle(raw: bytes, dtype, count: int) -> np.ndarray:
    width = np.dtype(dtype).itemsize
    return np.ascontiguousarray(np.frombuffer(raw, np.uint8).reshape(width, count).T).view(dtype).reshape(count)


def _runs(start: int, end: int, size: int) -> List[Tuple[int, int, int]]:
    """(first slot, last slot + 1, position in the range) of the runs of a ring of `size` holding rows [start, end)."""
    if end <= start:
        return []
    first, count = start % size, end - start
    run = min(count, size - first)
    return [(first, first + run, 0)] + ([(0, count - run, run)] if count > run else [])


def _encode(columns: dict) -> Tuple[bytes, np.ndarray, int]:
    """A chunk's columns as one compressed blob, with its distinct identifiers and the OR of its flags."""
    timestamp, can_id, flags, dlc = columns['timestamp'], columns['id'], columns['flags'], columns['dlc']
    channel, data, arena, codes, texts = (
        columns['channel'],
        columns['data'],
        columns['arena'],
        columns['codes'],
        columns['texts'],
    )
    count = len(can_id)
    bits = timestamp.view(np.int64)
    deltas = np.diff(bits, prepend=np.zeros(1, np.int64))  # The first is the first value itself
    identifiers, inverse = np.unique(can_id, return_inverse=True)
    index_type = np.uint8 if len(identifiers) <= 256 else np.uint16 if len(identifiers) <= 65536 else np.uint32
    text_blob = b''
    if codes is not None:
        encoded = [text.encode('utf-8') for text in texts]
        text_blob = np.array([len(item) for item in encoded], np.uint32).tobytes() + b''.join(encoded)
    # Two compressed parts: the index (identifiers and flags: all a filter needs), then the rest
    index = [
        _HEADER.pack(CHUNK_MAGIC, count, len(identifiers), len(arena), len(text_blob), float(timestamp[0]), 0),
        identifiers.astype(np.uint32).tobytes(),
        _shuffle(inverse.astype(index_type)),
        flags.tobytes(),
    ]
    parts = [
        _shuffle(deltas),
        dlc.tobytes(),
        _shuffle(channel),
        np.ascontiguousarray(data.T).tobytes(),
        arena,
        text_blob,
        b'' if codes is None else _shuffle(codes.astype(np.uint32)),
        struct.pack('<I', len(texts) if codes is not None else 0),
    ]
    index_blob = zlib.compress(b''.join(index), COMPRESSION_LEVEL)
    blob = struct.pack('<I', len(index_blob)) + index_blob + zlib.compress(b''.join(parts), COMPRESSION_LEVEL)
    return blob, identifiers.astype(np.uint32), int(np.bitwise_or.reduce(flags)) if count else 0


class _Index:
    """The index part of a chunk: what filters need."""

    __slots__ = ('count', 'identifiers', 'inverse', 'flags')

    def __init__(self, count, identifiers, inverse, flags):
        self.count, self.identifiers, self.inverse, self.flags = count, identifiers, inverse, flags


def index_size(blob_start: bytes) -> int:
    """Bytes of a blob's size prefix and index part, from its first 4 bytes."""
    return 4 + struct.unpack_from('<I', blob_start)[0]


def _decode_index(blob: bytes) -> Tuple[_Index, tuple]:
    """The index part of a blob, and its header fields."""
    size = struct.unpack_from('<I', blob)[0]
    raw = zlib.decompress(blob[4 : 4 + size])
    header = _HEADER.unpack_from(raw)
    magic, count, distinct = header[:3]
    if magic != CHUNK_MAGIC:
        raise ValueError('Not a trace chunk')
    offset = _HEADER.size
    identifiers = np.frombuffer(raw, np.uint32, distinct, offset)
    offset += 4 * distinct
    index_type = np.uint8 if distinct <= 256 else np.uint16 if distinct <= 65536 else np.uint32
    width = np.dtype(index_type).itemsize
    inverse = _unshuffle(raw[offset : offset + width * count], index_type, count)
    offset += width * count
    flags = np.frombuffer(raw, np.uint8, count, offset)
    return _Index(count, identifiers, inverse, flags), header


def _decode(blob: bytes) -> _Block:
    index, header = _decode_index(blob)
    _, count, distinct, arena_size, text_size, _, _ = header
    raw = zlib.decompress(blob[index_size(blob[:4]) :])
    offset = 0

    def take(size: int) -> bytes:
        nonlocal offset
        part = raw[offset : offset + size]
        offset += size
        return part

    deltas = _unshuffle(take(8 * count), np.int64, count)
    timestamp = np.cumsum(deltas).view(np.float64) if count else np.zeros(0)
    can_id = index.identifiers[index.inverse]
    flags = index.flags
    dlc = np.frombuffer(take(count), np.uint8)
    channel = _unshuffle(take(2 * count), np.uint16, count)
    data = np.ascontiguousarray(np.frombuffer(take(8 * count), np.uint8).reshape(8, count).T)
    arena = np.frombuffer(take(arena_size), np.uint8)
    text_blob = take(text_size)
    codes = None
    texts: List[str] = []
    if text_size:
        codes = _unshuffle(take(4 * count), np.uint32, count)
        (text_count,) = struct.unpack_from('<I', raw, offset)
        lengths = np.frombuffer(text_blob[: 4 * text_count], np.uint32).tolist()
        position = 4 * text_count
        for length in lengths:
            texts.append(text_blob[position : position + length].decode('utf-8'))
            position += length
    in_arena = np.flatnonzero(dlc & ARENA)
    positions = _entry_positions(arena, flags, dlc)  # The entries are in row order
    return _Block(
        timestamp, can_id, flags, dlc, channel, data, arena if in_arena.size else None, positions, codes, texts
    )


class _File:
    """A temporary file holding the blobs of up to FILE_CHUNKS chunks."""

    def __init__(self, directory: Optional[Path]):
        self.file = tempfile.TemporaryFile(prefix='canexplorer-trace-', dir=directory)
        self.size = 0
        self.chunks = 0  # Chunks written to it and not dropped yet
        self.written = 0  # Chunks written to it

    def write(self, blob: bytes) -> int:
        self.file.seek(self.size)
        self.file.write(blob)
        offset = self.size
        self.size += len(blob)
        self.chunks += 1
        self.written += 1
        return offset

    def read(self, offset: int, size: int) -> bytes:
        self.file.seek(offset)
        return self.file.read(size)

    def close(self) -> None:
        self.file.close()


class _Chunk:
    """Frames [start, start + count) compressed: in memory (`blob`), being compressed (`columns`, `future`), or on
    disk (`file`, `offset`, `size`)."""

    __slots__ = ('start', 'count', 'blob', 'columns', 'future', 'file', 'offset', 'size', 'identifiers', 'flags')

    def __init__(self, start: int, columns: dict):
        self.start, self.count = start, len(columns['id'])
        self.columns: Optional[dict] = columns
        self.blob: Optional[bytes] = None
        self.future: Optional[Future] = _compressor().submit(_encode, columns)
        self.file: Optional[_File] = None
        self.offset = self.size = 0
        self.identifiers: Optional[np.ndarray] = None
        self.flags = 0

    @property
    def end(self) -> int:
        return self.start + self.count

    def settle(self, wait: bool = False) -> bool:
        """Take the compressed blob once it is ready (waiting for it if `wait`). True when compressed."""
        if self.future is None:
            return True
        if not wait and not self.future.done():
            return False
        self.blob, self.identifiers, self.flags = self.future.result()
        self.size = len(self.blob)
        self.future = self.columns = None
        return True

    @property
    def memory(self) -> int:
        """Bytes this chunk takes in memory."""
        if self.columns is not None:
            return sum(getattr(value, 'nbytes', 0) for value in self.columns.values()) + len(self.columns['arena'])
        return len(self.blob) if self.blob is not None else 0

    def may_match(self, message_filter: MessageFilter) -> bool:
        """False when no frame of the chunk can match the filter (from its identifiers and flags)."""
        if self.identifiers is None:
            return True
        keywords = message_filter.keywords
        if 'fd' in keywords and not self.flags & FD:
            return False
        if 'ext' in keywords and not ({'std', 'xl'} & keywords) and not self.flags & EXTENDED:
            return False
        if 'xl' in keywords and not ({'std', 'ext'} & keywords) and not self.flags & XL:
            return False
        if message_filter.include or message_filter.exclude:
            ids = filter_ids(self.identifiers)
            mask = np.ones(len(ids), bool)
            if message_filter.include:
                included = np.zeros(len(ids), bool)
                for low, high in message_filter.include:
                    included |= (ids >= low) & (ids <= high)
                mask &= included
            for low, high in message_filter.exclude:
                mask &= ~((ids >= low) & (ids <= high))
            return bool(mask.any())
        return True


# The store


class ColumnarTraceStore:
    """Frames of a session: the newest `memory_frames` as rows, older ones compressed in memory up to
    `memory_budget` bytes, then on disk in `directory`, up to `history_frames` frames in total.

    Without a memory budget the older frames go to disk at once; with `history_frames` equal to `memory_frames` the
    store is a ring of the newest frames. `disk=False` keeps only what fits in memory. When writing fails, e.g.
    because the disk is full, the store continues with what fits in memory and calls `on_error` once.
    """

    def __init__(
        self,
        memory_frames: int = 100_000,
        history_frames: int = 0,
        directory: Optional[Path] = None,
        on_error: Optional[Callable[[str], None]] = None,
        memory_budget: int = 0,
        disk: bool = True,
    ):
        self._memory_limit = max(1, memory_frames)
        self._history_limit = max(self._memory_limit, history_frames)
        self._directory = Path(directory) if directory else None
        self._on_error = on_error
        self._budget = max(0, memory_budget)
        self._disk = disk
        self._chunk_frames = int(min(CHUNK_FRAMES, max(SPILL_CHUNK, self._memory_limit)))
        self._pages: OrderedDict = OrderedDict()  # Page number -> list of frames (the last page may be partial)
        self._decoded: OrderedDict = OrderedDict()  # Chunk start -> _Block
        self._indices: OrderedDict = OrderedDict()  # Chunk start -> _Index
        self._channels: List = [None]
        self._channel_codes: Dict = {None: 0}
        self._chunks: List[_Chunk] = []
        self._files: List[_File] = []
        self._reset()

    def _reset(self) -> None:
        self._allocate(min(INITIAL_SLOTS, self._capacity))
        self._staged: List[Frame] = []
        self._pages.clear()
        self._decoded.clear()
        self._indices.clear()
        for chunk in self._chunks:
            chunk.columns = None  # A compression still running finishes into nothing
        self._chunks = []
        for file in self._files:
            file.close()
        self._files = []
        self._first = 0  # Absolute index of the oldest retained frame
        self._memory_start = 0  # ... of the oldest hot row
        self._written = 0  # ... after the newest hot row; staged frames follow
        self._drained = 0
        self.total = 0  # Frames appended since the last clear; the absolute index of the next frame

    def _allocate(self, size: int) -> None:
        self._size = size
        self._timestamp = np.zeros(size, np.float64)
        self._id = np.zeros(size, np.uint32)
        self._flags = np.zeros(size, np.uint8)
        self._dlc = np.zeros(size, np.uint8)
        self._channel = np.zeros(size, np.uint16)
        self._data = np.zeros((size, 8), np.uint8)
        self._info: Optional[np.ndarray] = None  # Text codes, once a frame has a description
        self._texts: List[str] = ['']
        self._text_codes: Dict[str, int] = {'': 0}
        self._arena = np.zeros(0, np.uint8)
        self._arena_start = self._arena_end = 0  # Absolute offsets of the oldest live and the next arena byte

    @property
    def _capacity(self) -> int:
        # The hot rows hold up to one chunk more before it is compressed, plus one staged block written before that
        return self._memory_limit + (self._chunk_frames + STAGE_FRAMES if self._chunked else 0)

    @property
    def _chunked(self) -> bool:
        """Whether frames older than the hot rows are kept (compressed in memory, or on disk)."""
        return self._history_limit > self._memory_limit and (self._budget > 0 or self._disk)

    # Limits

    @property
    def maxlen(self) -> int:
        """Frames kept as hot rows."""
        return self._memory_limit

    @property
    def history_limit(self) -> int:
        """Frames kept in total."""
        return self._history_limit

    @property
    def memory_budget(self) -> int:
        return self._budget

    @property
    def uses_disk(self) -> bool:
        return self._disk and self._history_limit > self._memory_limit

    @property
    def disk_frames(self) -> int:
        self._flush()
        return sum(chunk.end - max(chunk.start, self._first) for chunk in self._chunks if chunk.file is not None)

    def storage(self) -> Dict[str, int]:
        """Frames and bytes per tier: hot rows, compressed in memory, on disk."""
        self._flush()
        self._settle()
        hot_frames = self._written - max(self._memory_start, self._first)
        hot_bytes = self._size * ROW_BYTES + self._arena.nbytes + (self._info.nbytes if self._info is not None else 0)
        warm = [chunk for chunk in self._chunks if chunk.file is None]
        cold = [chunk for chunk in self._chunks if chunk.file is not None]
        return {
            'hot_frames': max(0, hot_frames),
            'hot_bytes': hot_bytes,
            'warm_frames': sum(chunk.end - max(chunk.start, self._first) for chunk in warm),
            'warm_bytes': sum(chunk.memory for chunk in warm),
            'disk_frames': sum(chunk.end - max(chunk.start, self._first) for chunk in cold),
            'disk_bytes': sum(chunk.size for chunk in cold),
        }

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

    def append_batch(self, batch: FrameBatch) -> None:
        """Append the frames of a batch: written to the columns at once, without a `Frame` object per frame."""
        count = len(batch)
        if not count:
            return
        self._flush()
        self.total += count
        for start in range(0, count, STAGE_FRAMES):
            self._write_batch(batch.slice(start, start + STAGE_FRAMES) if count > STAGE_FRAMES else batch)

    def _flush(self) -> None:
        staged = self._staged
        if not staged:
            return
        self._staged = []
        batch = FrameBatch.from_messages([frame.message for frame in staged])
        batch.info = [frame.info for frame in staged]
        for start in range(0, len(staged), STAGE_FRAMES):
            self._write_batch(batch.slice(start, start + STAGE_FRAMES) if len(staged) > STAGE_FRAMES else batch)

    def _channel_code(self, channel) -> int:
        code = self._channel_codes.get(channel)
        if code is None:
            code = self._channel_codes[channel] = len(self._channels)
            self._channels.append(channel)
        return code

    def _text_code(self, text: str) -> int:
        code = self._text_codes.get(text)
        if code is None:
            code = self._text_codes[text] = len(self._texts)
            self._texts.append(text)
        return code

    def _write_batch(self, batch: FrameBatch) -> None:
        count = len(batch)
        if not self._chunked and count > self._memory_limit:
            skipped = count - self._memory_limit
            self._written += skipped
            self._memory_start = self._first = self._written
            self._arena_release()
            batch = batch.slice(skipped, count)
            count = len(batch)
        if not self._chunked:  # Ring: make room by dropping the oldest rows
            self._release(self._written + count - self._memory_limit)
        self._ensure_room(self._written - self._memory_start + count)
        flags = batch.flags.astype(np.uint8)
        lengths = batch.length.astype(np.int64)
        dlc = batch.dlc.astype(np.uint8) & DLC_BITS
        in_arena = (lengths > CLASSIC_WIDTH) | (lengths != natural_length(flags, dlc)) | ((flags & XL) != 0)
        data = np.zeros((count, CLASSIC_WIDTH), np.uint8)
        width = min(CLASSIC_WIDTH, batch.width)
        data[:, :width] = batch.data[:, :width]
        if in_arena.any():
            rows = np.flatnonzero(in_arena)
            dlc[rows] |= ARENA
            data[rows] = 0
            offsets = self._arena_write(batch, rows, lengths)
            data.view(np.uint64)[rows, 0] = offsets
        if batch.channels is None:
            channels = self._channel_code(batch.channel)
        else:
            channels = np.array([self._channel_code(channel) for channel in batch.channels], np.uint16)
        codes = None
        if batch.info is not None and (self._info is not None or any(batch.info)):
            if self._info is None:
                self._info = np.zeros(self._size, np.uint32)
            get = self._text_codes.get
            found = [get(text) for text in batch.info]  # Known texts: one dict lookup each
            if None in found:
                for row, code in enumerate(found):
                    if code is None:
                        found[row] = self._text_code(batch.info[row])
            codes = np.array(found, np.uint32)
        start = self._written % self._size
        first_run = min(count, self._size - start)
        for slot, low, high in ((start, 0, first_run), (0, first_run, count)):  # Up to the end, then from the start
            if high <= low:
                continue
            slots = slice(slot, slot + high - low)
            self._timestamp[slots] = batch.timestamp[low:high]
            self._id[slots] = batch.id[low:high]
            self._flags[slots] = flags[low:high]
            self._dlc[slots] = dlc[low:high]
            self._channel[slots] = channels if batch.channels is None else channels[low:high]
            self._data[slots] = data[low:high]
            if self._info is not None:
                self._info[slots] = 0 if codes is None else codes[low:high]
        self._written += count
        if self._chunked:
            while self._written - self._memory_start >= self._memory_limit + self._chunk_frames:
                self._make_chunk()
            self._keep_limits()
        if self._info is not None and len(self._texts) > max(TEXT_TABLE_MIN, 2 * self._size):
            self._compact_texts()

    # The arena

    def _arena_write(self, batch: FrameBatch, rows: np.ndarray, lengths: np.ndarray) -> np.ndarray:
        """Write the payloads of these rows into the arena; returns their absolute offsets."""
        flags, xl = batch.flags, batch.xl
        payloads = []
        for row in rows.tolist():
            length = int(lengths[row])
            entry = length.to_bytes(2, 'little')
            if flags[row] & XL:
                sdt, xl_flags, af = xl[row].tolist() if xl is not None else (0, 0, 0)
                entry += bytes([sdt, xl_flags]) + int(af).to_bytes(4, 'little')
            payloads.append(entry + batch.data[row, :length].tobytes())
        needed = sum(map(len, payloads))
        self._arena_reserve(needed + MAX_ENTRY)
        offsets = np.zeros(len(payloads), np.uint64)
        size = len(self._arena)
        for i, payload in enumerate(payloads):
            position = self._arena_end % size
            if position + len(payload) > size:  # Never wrap an entry: continue at the start of the ring
                self._arena_end += size - position
                position = 0
            offsets[i] = self._arena_end
            self._arena[position : position + len(payload)] = np.frombuffer(payload, np.uint8)
            self._arena_end += len(payload)
        return offsets

    def _arena_reserve(self, needed: int) -> None:
        live = self._arena_end - self._arena_start
        size = len(self._arena)
        if live + needed <= size:
            return
        new_size = max(4096, size)
        while new_size < live + needed:
            new_size *= 2
        arena = np.zeros(new_size, np.uint8)
        # Copy the live bytes to the same absolute offsets modulo the new size (entries never wrap in either)
        if size and live:
            for offset in range(self._arena_start, self._arena_end, 65536):
                end = min(offset + 65536, self._arena_end)
                source = np.arange(offset, end)
                arena[source % new_size] = self._arena[source % size]
        self._arena = arena

    def _ring_slices(self, start: int, end: int) -> List[Tuple[int, int, int]]:
        """(first slot, last slot + 1, position in the range) of the at most two runs of slots of rows [start, end)."""
        return _runs(start, end, self._size)

    def _arena_release(self) -> None:
        """Forget the arena bytes of rows no longer hot: the oldest live entry is that of the first hot arena row."""
        if self._arena_start == self._arena_end:
            return  # Nothing in the arena
        position = self._memory_start
        while position < self._written:  # The first arena row from the oldest hot row on, a window at a time
            stop = min(self._written, position + 65536)
            for low, high, _ in self._ring_slices(position, stop):
                rows = np.flatnonzero(self._dlc[low:high] & ARENA)
                if rows.size:
                    self._arena_start = int(self._data[low + rows[0]].view(np.uint64)[0])
                    return
            position = stop
        self._arena_start = self._arena_end

    def _release(self, new_start: int) -> None:
        """Drop hot rows before `new_start` (ring mode)."""
        if new_start <= self._memory_start:
            return
        self._memory_start = min(new_start, self._written)
        self._first = max(self._first, self._memory_start)
        self._arena_release()

    def _ensure_room(self, rows: int) -> None:
        if rows <= self._size:
            return
        size = self._size
        while size < rows:
            size *= 2
        size = min(size, self._capacity)
        old = {name: getattr(self, name) for name in ('_timestamp', '_id', '_flags', '_dlc', '_channel', '_data')}
        info, old_size = self._info, self._size
        texts, text_codes, arena = self._texts, self._text_codes, (self._arena, self._arena_start, self._arena_end)
        self._allocate(size)
        self._texts, self._text_codes = texts, text_codes
        self._arena, self._arena_start, self._arena_end = arena
        if info is not None:
            old['_info'] = info
            self._info = np.zeros(size, np.uint32)
        # The live rows, run by run from the old slots into the new ones (slices: fancy indexing is several times slower)
        start, end = self._memory_start, self._written
        old_runs, new_runs = _runs(start, end, old_size), _runs(start, end, size)
        for name, values in old.items():
            target = getattr(self, name)
            for old_low, old_high, old_offset in old_runs:
                for new_low, new_high, new_offset in new_runs:
                    begin = max(old_offset, new_offset)
                    finish = min(old_offset + old_high - old_low, new_offset + new_high - new_low)
                    if finish > begin:
                        target[new_low + begin - new_offset : new_low + finish - new_offset] = values[
                            old_low + begin - old_offset : old_low + finish - old_offset
                        ]

    def _compact_texts(self) -> None:
        """Keep only the texts the hot rows still use (chunks have their own)."""
        slots = np.arange(self._memory_start, self._written) % self._size
        used, inverse = np.unique(self._info[slots], return_inverse=True)
        if used.size == 0 or used[0] != 0:
            used = np.concatenate([[0], used])
            inverse = inverse + 1
        self._texts = [self._texts[code] for code in used.tolist()]
        self._text_codes = {text: code for code, text in enumerate(self._texts)}
        self._info[slots] = inverse.astype(np.uint32)

    # Chunks

    def _hot_block(self, start: int, end: int) -> _Block:
        runs = self._ring_slices(start, end)
        if len(runs) == 1:  # One run: slices (copied below where kept)
            slots = slice(runs[0][0], runs[0][1])
            return self._hot_block_of(slots, end - start)
        return self._hot_block_of(np.arange(start, end) % self._size, end - start)

    def _hot_block_of(self, slots, count: int) -> _Block:
        flags = self._flags[slots]
        positions = np.full(count, -1, np.int64)
        in_arena = np.flatnonzero(self._dlc[slots] & ARENA)
        arena = None
        if in_arena.size:
            arena = self._arena
            offsets = self._data[slots][in_arena].view(np.uint64)[:, 0]
            positions[in_arena] = (offsets % np.uint64(len(arena))).astype(np.int64)
        return _Block(
            self._timestamp[slots],
            self._id[slots],
            flags,
            self._dlc[slots],
            self._channel[slots],
            self._data[slots],
            arena,
            positions,
            self._info[slots] if self._info is not None else None,
            self._texts,
        )

    def _make_chunk(self) -> None:
        """Move the oldest chunk of hot rows into a compressed chunk."""
        start = self._memory_start
        end = start + self._chunk_frames
        block = self._hot_block(start, end)
        data = block.data.copy()
        arena = b''
        in_arena = np.flatnonzero(block.dlc & ARENA)
        if in_arena.size:  # The chunk's own arena: entries in row order
            entries = []
            for row in in_arena.tolist():
                position = int(block.positions[row])
                size = _entry_size(block.arena, position, bool(block.flags[row] & XL))
                entries.append(block.arena[position : position + size].tobytes())
            arena = b''.join(entries)
            data[in_arena] = 0
        codes, texts = None, []
        if block.codes is not None:
            used, inverse = np.unique(block.codes, return_inverse=True)
            codes, texts = inverse.astype(np.uint32), [self._texts[code] for code in used.tolist()]
        columns = {
            'timestamp': block.timestamp.copy(),
            'id': block.id.copy(),
            'flags': block.flags.copy(),
            'dlc': block.dlc.copy(),
            'channel': block.channel.copy(),
            'data': data,
            'arena': arena,
            'codes': codes,
            'texts': texts,
        }
        self._chunks.append(_Chunk(start, columns))
        self._memory_start = end
        self._arena_release()

    def _settle(self) -> None:
        for chunk in self._chunks:
            chunk.settle()

    def _keep_limits(self) -> None:
        """Drop the oldest frames beyond the history limit; move chunks beyond the memory budget to disk."""
        limit = self._written - self._history_limit
        while self._chunks and self._chunks[0].end <= limit:
            self._drop_chunk()
        if self._chunks:
            self._first = max(self._first, limit, self._chunks[0].start)
        else:
            self._first = max(self._first, limit, self._memory_start)
        self._settle()
        warm = [chunk for chunk in self._chunks if chunk.file is None]
        sizes = self._chunk_memory(warm)
        # The budget covers what grows besides the fixed hot rows: the chunks, the arena, the description column
        extra = self._arena.nbytes + (self._info.nbytes if self._info is not None else 0)
        excess = sum(sizes) + extra - self._budget
        for chunk, size in zip(warm, sizes, strict=True):
            if excess <= 0:
                break
            excess -= size
            if self._disk:
                try:
                    self._spill(chunk)
                except OSError as e:
                    self._disk_failed(e)
                    return
            else:
                self._drop_until(chunk)

    def _chunk_memory(self, chunks: List[_Chunk]) -> List[float]:
        """Memory of chunks in memory; one still being compressed counts at the size the others compressed to."""
        settled = [chunk for chunk in self._chunks if chunk.future is None and chunk.blob is not None]
        per_frame = sum(chunk.size for chunk in settled) / sum(chunk.count for chunk in settled) if settled else 10.0
        return [chunk.memory if chunk.future is None else chunk.count * per_frame for chunk in chunks]

    def _drop_until(self, chunk: _Chunk) -> None:
        while self._chunks and self._chunks[0] is not chunk:
            self._drop_chunk()
        if self._chunks:
            self._drop_chunk()
        self._first = max(self._first, self._chunks[0].start if self._chunks else self._memory_start)

    def _drop_chunk(self) -> None:
        chunk = self._chunks.pop(0)
        self._decoded.pop(chunk.start, None)
        self._indices.pop(chunk.start, None)
        self._pages.clear()
        chunk.columns = chunk.blob = None
        if chunk.file is not None:
            chunk.file.chunks -= 1
            if chunk.file.chunks == 0 and chunk.file.written >= FILE_CHUNKS:
                chunk.file.close()
                self._files.remove(chunk.file)
        self._first = max(self._first, chunk.end)

    def _spill(self, chunk: _Chunk) -> None:
        chunk.settle(wait=True)
        if self._directory is not None:
            self._directory.mkdir(parents=True, exist_ok=True)
        file = self._files[-1] if self._files and self._files[-1].written < FILE_CHUNKS else None
        if file is None:
            file = _File(self._directory)
            self._files.append(file)
        chunk.offset = file.write(chunk.blob)
        chunk.file, chunk.blob = file, None

    def _disk_failed(self, error: OSError) -> None:
        """Continue with what fits in memory: chunks on disk are dropped, and no more go there."""
        self._disk = False
        while any(chunk.file is not None for chunk in self._chunks):
            self._drop_chunk()
        for file in self._files:
            file.close()
        self._files = []
        if not self._chunked:  # No memory budget either: back to a ring of hot rows
            while self._chunks:
                self._drop_chunk()
            self._release(self._written - self._memory_limit)
        else:
            self._keep_limits()
        self._first = max(self._first, self._chunks[0].start if self._chunks else self._memory_start)
        self._pages.clear()
        if self._on_error is not None:
            self._on_error(f'The trace history on disk was turned off: {error}')

    def _block(self, chunk: _Chunk) -> _Block:
        block = self._decoded.get(chunk.start)
        if block is not None:
            self._decoded.move_to_end(chunk.start)
            return block
        if chunk.columns is not None:
            columns = chunk.columns
            in_arena = np.flatnonzero(columns['dlc'] & ARENA)
            arena = np.frombuffer(columns['arena'], np.uint8) if in_arena.size else None
            positions = _entry_positions(arena, columns['flags'], columns['dlc'])
            block = _Block(
                columns['timestamp'],
                columns['id'],
                columns['flags'],
                columns['dlc'],
                columns['channel'],
                columns['data'],
                arena,
                positions,
                columns['codes'],
                columns['texts'],
            )
        else:
            blob = chunk.blob if chunk.blob is not None else chunk.file.read(chunk.offset, chunk.size)
            block = _decode(blob)
        self._decoded[chunk.start] = block
        if len(self._decoded) > DECODED_CHUNKS:
            self._decoded.popitem(last=False)
        return block

    def _index(self, chunk: _Chunk) -> _Index:
        index = self._indices.get(chunk.start)
        if index is not None:
            self._indices.move_to_end(chunk.start)
            return index
        if chunk.columns is not None:
            columns = chunk.columns
            identifiers, inverse = np.unique(columns['id'], return_inverse=True)
            return _Index(chunk.count, identifiers, inverse, columns['flags'])
        if chunk.blob is not None:
            index, _ = _decode_index(chunk.blob)
        else:
            size = index_size(chunk.file.read(chunk.offset, 4))
            index, _ = _decode_index(chunk.file.read(chunk.offset, size))
        self._indices[chunk.start] = index
        if len(self._indices) > DECODED_INDICES:
            self._indices.popitem(last=False)
        return index

    def clear(self) -> None:
        self._reset()

    close = clear

    # Reading

    def get(self, index: int) -> Optional[Frame]:
        """The frame with this absolute index, or None when it is not retained."""
        if self._written <= index < self.total and (self._chunked or index >= self.total - self._memory_limit):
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

    def _blocks(self, start: int, end: int) -> Iterator[Tuple[int, _Block, np.ndarray]]:
        """(first index, block, rows of the block) covering the retained frames [start, end), oldest first."""
        index = max(start, self._first)
        for chunk in list(self._chunks):
            if index >= min(end, self._memory_start):
                break
            if chunk.end <= index:
                continue
            stop = min(end, chunk.end)
            block = self._block(chunk)
            yield index, block, np.arange(index - chunk.start, stop - chunk.start)
            index = stop
        index = max(index, self._memory_start)
        if index < min(end, self._written):
            stop = min(end, self._written)
            yield index, self._hot_block(index, stop), np.arange(stop - index)

    def _read(self, start: int, end: int) -> List[Frame]:
        """Frames [start, end) (all retained)."""
        frames: List[Frame] = []
        for _, block, rows in self._blocks(start, end):
            frames += block.frames(rows, self._channels)
        return frames

    def batch(self, start: int, end: Optional[int] = None) -> FrameBatch:
        """The retained frames [start, end) as one FrameBatch (columns; messages only when asked for)."""
        self._flush()
        end = self._written if end is None else min(end, self._written)
        parts = [block.batch(rows, self._channels) for _, block, rows in self._blocks(start, end)]
        if not parts:
            return empty_batch()
        return FrameBatch.concatenate(parts)

    def columns(self, start: int, end: Optional[int] = None) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        """(timestamp, identifier, flags) of the retained frames [start, end), without their payloads."""
        self._flush()
        end = self._written if end is None else min(end, self._written)
        parts = [
            (block.timestamp[rows], block.id[rows], block.flags[rows]) for _, block, rows in self._blocks(start, end)
        ]
        if not parts:
            return np.zeros(0, np.float64), np.zeros(0, np.uint32), np.zeros(0, np.uint8)
        return tuple(np.concatenate(column) for column in zip(*parts, strict=True))

    def drain(self) -> List[Frame]:
        """Frames appended since the last drain (at most `maxlen`)."""
        start = max(self._drained, self.first, self.total - self._memory_limit)
        self._drained = self.total
        return list(self.iter_from(start, self.total))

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
        """Absolute indices from `start` on of the retained frames that match the filter, ascending. Chunks whose
        identifiers and flags cannot match are skipped without decompressing them."""
        self._flush()
        index = max(start, self._first)
        result = array('Q')
        for chunk in list(self._chunks):
            if chunk.end <= index:
                continue
            if index >= self._memory_start:
                break
            chunk.settle()
            if not chunk.may_match(message_filter):
                index = chunk.end
                continue
            chunk_index = self._index(chunk)
            rows = slice(index - chunk.start, chunk.count)
            matching = id_mask(message_filter, chunk_index.identifiers)  # Once per distinct identifier
            mask = matching[chunk_index.inverse[rows]] & keyword_mask(message_filter, chunk_index.flags[rows])
            result.extend((np.flatnonzero(mask) + index).tolist())
            index = chunk.end
        index = max(index, self._memory_start)
        if index < self._written:
            slots = np.arange(index, self._written) % self._size
            mask = filter_mask(message_filter, self._id[slots], self._flags[slots])
            result.extend((np.flatnonzero(mask) + index).tolist())
        return result
