"""A batch of frames as numpy columns: the unit the receive pipeline works in.

Sources deliver frames in batches; the session's worker thread turns them into columns and adds the protocol
descriptions, and the event loop then updates the trace, the statistics and the signals once per batch with numpy
instead of once per frame in Python (see BusSession).

`can.Message` objects exist only where something needs them: a python-can source delivers them anyway and the
batch keeps them, so listeners see the same objects; a source that reads straight into columns (core/bus/socketcan_reader.py)
delivers none, and they are built on first use of `messages` or `message(i)`.
"""

from typing import Iterable, List, Optional, Sequence

import can
import numpy as np

# Bits of the flags column; the same as in the trace files (core/trace/trace_store.py)
EXTENDED, RX, FD, BRS, ESI, REMOTE, ERROR = (1 << bit for bit in range(7))

CLASSIC_WIDTH, FD_WIDTH = 8, 64  # Data bytes per row: 8, or 64 when the batch has a longer frame
SMALL = 32  # Batches up to this size are handled frame by frame: numpy's cost per call outweighs its speed


def message_flags(msg: can.Message) -> int:
    return (
        (EXTENDED if msg.is_extended_id else 0)
        | (RX if msg.is_rx else 0)
        | (FD if msg.is_fd else 0)
        | (BRS if msg.bitrate_switch else 0)
        | (ESI if msg.error_state_indicator else 0)
        | (REMOTE if msg.is_remote_frame else 0)
        | (ERROR if msg.is_error_frame else 0)
    )


def build_message(timestamp, can_id, flags, dlc, data, channel) -> can.Message:
    return can.Message(
        timestamp=timestamp,
        arbitration_id=can_id,
        is_extended_id=bool(flags & EXTENDED),
        is_rx=bool(flags & RX),
        is_fd=bool(flags & FD),
        bitrate_switch=bool(flags & BRS),
        error_state_indicator=bool(flags & ESI),
        is_remote_frame=bool(flags & REMOTE),
        is_error_frame=bool(flags & ERROR),
        dlc=dlc,
        data=data,
        channel=channel,
        check=False,
    )


class FrameBatch:
    """Frames in arrival order. The columns are read-only by convention once the batch is handed on.

    - `timestamp` (float64, seconds), `id` (uint32), `flags` (uint8, see the bit constants), `dlc` and `length`
      (uint8, the data length in bytes), `data` (uint8, one row of `width` bytes per frame, zero-padded);
    - `channel`: the channel of every frame when they share one (the usual case), else `channels` holds one per
      frame;
    - `info`: the protocol description of each frame, or None while all are empty.
    """

    __slots__ = (
        '_timestamp',
        '_id',
        '_flags',
        '_dlc',
        '_length',
        '_data',
        '_channel',
        '_channels',
        'info',
        '_messages',
    )

    def __init__(
        self,
        timestamp: np.ndarray,
        can_id: np.ndarray,
        flags: np.ndarray,
        dlc: np.ndarray,
        length: np.ndarray,
        data: np.ndarray,
        channel=None,
        channels: Optional[list] = None,
        messages: Optional[List[can.Message]] = None,
    ):
        self._timestamp = timestamp
        self._id = can_id
        self._flags = flags
        self._dlc = dlc
        self._length = length
        self._data = data
        self._channel = channel
        self._channels = channels
        self.info: Optional[List[str]] = None
        self._messages = messages

    def __len__(self) -> int:
        return len(self._messages) if self._id is None else len(self._id)

    # The columns of a batch made of messages are built on first use: small batches are handled frame by frame
    # (numpy's cost per call outweighs its speed for a few frames), and then never need them.

    @property
    def timestamp(self) -> np.ndarray:
        if self._id is None:
            self._build_columns()
        return self._timestamp

    @property
    def id(self) -> np.ndarray:
        if self._id is None:
            self._build_columns()
        return self._id

    @property
    def flags(self) -> np.ndarray:
        if self._id is None:
            self._build_columns()
        return self._flags

    @property
    def dlc(self) -> np.ndarray:
        if self._id is None:
            self._build_columns()
        return self._dlc

    @property
    def length(self) -> np.ndarray:
        if self._id is None:
            self._build_columns()
        return self._length

    @property
    def data(self) -> np.ndarray:
        if self._id is None:
            self._build_columns()
        return self._data

    @property
    def channel(self):
        if self._id is None:
            self._build_columns()
        return self._channel

    @property
    def channels(self) -> Optional[list]:
        if self._id is None:
            self._build_columns()
        return self._channels

    @property
    def has_columns(self) -> bool:
        return self._id is not None

    @property
    def width(self) -> int:
        return self.data.shape[1]

    # Building

    @classmethod
    def from_messages(cls, messages: Sequence[can.Message]) -> 'FrameBatch':
        """A batch of python-can messages, which it keeps; its columns are built when first used."""
        return cls(None, None, None, None, None, None, messages=list(messages))

    def _build_columns(self) -> None:
        built = self._columns_of(self._messages)
        self._timestamp, self._id, self._flags, self._dlc, self._length, self._data = built[:6]
        self._channel, self._channels = built[6:]

    @staticmethod
    def _columns_of(messages: Sequence[can.Message]) -> tuple:
        count = len(messages)
        timestamps, ids, flags, dlcs, datas = [], [], [], [], []
        channel = messages[0].channel if count else None
        mixed = False
        for msg in messages:
            timestamps.append(msg.timestamp)
            ids.append(msg.arbitration_id)
            flags.append(
                (EXTENDED if msg.is_extended_id else 0)
                | (RX if msg.is_rx else 0)
                | (FD if msg.is_fd else 0)
                | (BRS if msg.bitrate_switch else 0)
                | (ESI if msg.error_state_indicator else 0)
                | (REMOTE if msg.is_remote_frame else 0)
                | (ERROR if msg.is_error_frame else 0)
            )
            dlcs.append(msg.dlc)
            datas.append(msg.data)
            if msg.channel != channel:
                mixed = True
        lengths = np.fromiter(map(len, datas), np.uint8, count)
        width = FD_WIDTH if count and int(lengths.max()) > CLASSIC_WIDTH else CLASSIC_WIDTH
        if width == CLASSIC_WIDTH and count and int(lengths.min()) == CLASSIC_WIDTH:
            packed = b''.join(datas)
        else:
            packed = b''.join(bytes(data).ljust(width, b'\0') for data in datas)
        data = np.frombuffer(packed, np.uint8).reshape(count, width) if count else np.zeros((0, width), np.uint8)
        return (
            np.array(timestamps, np.float64),
            np.array(ids, np.uint32),
            np.array(flags, np.uint8),
            np.array(dlcs, np.uint8),
            lengths,
            data,
            None if mixed else channel,
            [msg.channel for msg in messages] if mixed else None,
        )

    @classmethod
    def concatenate(cls, batches: Sequence['FrameBatch']) -> 'FrameBatch':
        """One batch of several, in order."""
        if len(batches) == 1:
            return batches[0]
        if all(batch._messages is not None and not batch.has_columns for batch in batches):
            joined = cls.from_messages([msg for batch in batches for msg in batch._messages])
            if any(batch.info is not None for batch in batches):
                joined.info = [text for batch in batches for text in (batch.info or [''] * len(batch))]
            return joined
        width = max(batch.width for batch in batches)
        data = np.zeros((sum(map(len, batches)), width), np.uint8)
        row = 0
        for batch in batches:
            data[row : row + len(batch), : batch.width] = batch.data
            row += len(batch)
        channel = batches[0].channel
        same = all(batch.channels is None and batch.channel == channel for batch in batches)
        result = cls(
            np.concatenate([batch.timestamp for batch in batches]),
            np.concatenate([batch.id for batch in batches]),
            np.concatenate([batch.flags for batch in batches]),
            np.concatenate([batch.dlc for batch in batches]),
            np.concatenate([batch.length for batch in batches]),
            data,
            channel if same else None,
            None if same else [c for batch in batches for c in batch.channel_list()],
        )
        if all(batch._messages is not None for batch in batches):
            result._messages = [msg for batch in batches for msg in batch._messages]
        if any(batch.info is not None for batch in batches):
            result.info = [text for batch in batches for text in (batch.info or [''] * len(batch))]
        return result

    def select(self, rows: np.ndarray) -> 'FrameBatch':
        """The frames at these row indices (ascending), as a new batch."""
        rows = np.asarray(rows, np.intp)
        if not self.has_columns:
            batch = FrameBatch.from_messages([self._messages[i] for i in rows.tolist()])
            if self.info is not None:
                batch.info = [self.info[i] for i in rows.tolist()]
            return batch
        batch = FrameBatch(
            self.timestamp[rows],
            self.id[rows],
            self.flags[rows],
            self.dlc[rows],
            self.length[rows],
            self.data[rows],
            self.channel,
            [self.channels[i] for i in rows.tolist()] if self.channels is not None else None,
        )
        if self._messages is not None:
            batch._messages = [self._messages[i] for i in rows.tolist()]
        if self.info is not None:
            batch.info = [self.info[i] for i in rows.tolist()]
        return batch

    def slice(self, start: int, stop: int) -> 'FrameBatch':
        """The frames [start, stop), sharing the columns' memory."""
        if not self.has_columns:
            batch = FrameBatch.from_messages(self._messages[start:stop])
        else:
            batch = FrameBatch(
                self._timestamp[start:stop],
                self._id[start:stop],
                self._flags[start:stop],
                self._dlc[start:stop],
                self._length[start:stop],
                self._data[start:stop],
                self._channel,
                self._channels[start:stop] if self._channels is not None else None,
                self._messages[start:stop] if self._messages is not None else None,
            )
        if self.info is not None:
            batch.info = self.info[start:stop]
        return batch

    # Reading

    def channel_list(self) -> list:
        return self.channels if self.channels is not None else [self.channel] * len(self)

    @property
    def has_messages(self) -> bool:
        return self._messages is not None

    @property
    def messages(self) -> List[can.Message]:
        """The frames as python-can messages (built once, on first use)."""
        messages = self._messages
        if messages is None:
            messages = self._messages = self._build(range(len(self)))
        return messages

    def message(self, row: int) -> can.Message:
        """One frame as a python-can message; the same object as in `messages` once those exist."""
        if self._messages is not None:
            return self._messages[row]
        return self._build([row])[0]

    def _build(self, rows: Iterable[int]) -> List[can.Message]:
        rows = list(rows)
        if not rows:
            return []
        timestamps = self.timestamp[rows].tolist()
        ids = self.id[rows].tolist()
        flags = self.flags[rows].tolist()
        dlcs = self.dlc[rows].tolist()
        lengths = self.length[rows].tolist()
        width = self.width
        data = self.data[rows].tobytes()
        channels = self.channels
        return [
            build_message(
                timestamps[i],
                ids[i],
                flags[i],
                dlcs[i],
                data[i * width : i * width + lengths[i]],
                channels[row] if channels is not None else self.channel,
            )
            for i, row in enumerate(rows)
        ]

    def info_at(self, row: int) -> str:
        return self.info[row] if self.info is not None else ''

    # Masks

    def keys(self) -> np.ndarray:
        """The identifier with the extended flag in bit 29: one number per (identifier, extended)."""
        return self.id | ((self.flags & EXTENDED).astype(np.uint32) << np.uint32(29))

    def errors(self) -> np.ndarray:
        return (self.flags & ERROR) != 0

    def error_rows(self) -> List[int]:
        """Rows of the error frames (without building the columns of a small batch)."""
        if not self.has_columns and len(self) <= SMALL:
            return [row for row, msg in enumerate(self._messages) if msg.is_error_frame]
        return np.flatnonzero(self.errors()).tolist()


def identifier_key(can_id: int, extended: bool) -> int:
    """`FrameBatch.keys()` of one identifier."""
    return can_id | (1 << 29 if extended else 0)


def empty_batch() -> FrameBatch:
    return FrameBatch(
        np.zeros(0, np.float64),
        np.zeros(0, np.uint32),
        np.zeros(0, np.uint8),
        np.zeros(0, np.uint8),
        np.zeros(0, np.uint8),
        np.zeros((0, CLASSIC_WIDTH), np.uint8),
    )
