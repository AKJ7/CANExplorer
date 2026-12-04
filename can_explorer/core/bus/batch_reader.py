"""Receiving in batches from python-can buses of our own that read many frames per driver call.

Several adapter libraries hand over an array of received frames per call (ZLG's `ZCAN_Receive`, Toomoss's
`CANFD_GetMsg`). Such a bus (a `can.BusABC` of this package) can offer `recv_batch(timeout) -> Optional[FrameBatch]`,
decoding the driver's array with numpy into columns instead of building a `can.Message` per frame. LiveSource then
reads with a `BatchReader` instead of python-can's notifier. The adapter's documented python-can `recv` keeps
working, built on the same decoding.
"""

import threading
import time
from typing import Callable, Optional

import numpy as np

from can_explorer.core.bus.frame_batch import (
    BRS,
    CLASSIC_WIDTH,
    ERROR,
    ESI,
    EXTENDED,
    FD,
    FD_WIDTH,
    REMOTE,
    RX,
    FrameBatch,
)
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

WAIT = 0.1  # Seconds a `recv_batch` call waits for frames before the reader checks whether to stop


def make_batch(
    timestamp: np.ndarray,
    can_id: np.ndarray,
    data: np.ndarray,
    length: np.ndarray,
    channel,
    *,
    extended: np.ndarray,
    rx: np.ndarray,
    remote=False,
    fd=False,
    brs=False,
    esi=False,
    error=False,
    dlc: Optional[np.ndarray] = None,
    keep: Optional[np.ndarray] = None,
) -> FrameBatch:
    """A FrameBatch of decoded driver columns: `data` has one row per frame (at least `length` bytes), the flags are
    bool arrays or scalars. Rows where `keep` is false are left out (e.g. own frames that were not asked for)."""
    count = len(can_id)

    def flag(values, bit: int) -> np.ndarray:
        return np.where(np.broadcast_to(np.asarray(values, bool), (count,)), bit, 0)

    flags = (
        flag(extended, EXTENDED)
        | flag(rx, RX)
        | flag(fd, FD)
        | flag(brs, BRS)
        | flag(esi, ESI)
        | flag(remote, REMOTE)
        | flag(error, ERROR)
    ).astype(np.uint8)
    length = np.asarray(length, np.uint8)
    width = FD_WIDTH if count and int(length.max()) > CLASSIC_WIDTH else CLASSIC_WIDTH
    rows = np.zeros((count, width), np.uint8)
    columns = min(width, data.shape[1])
    rows[:, :columns] = data[:, :columns]
    rows[np.arange(width) >= length[:, None]] = 0  # Bytes past each frame's length
    batch = FrameBatch(
        np.asarray(timestamp, np.float64),
        np.asarray(can_id, np.uint32),
        flags,
        length.copy() if dlc is None else np.asarray(dlc, np.uint8),
        length,
        rows,
        channel,
    )
    if keep is not None and not np.all(keep):
        batch = batch.select(np.flatnonzero(keep))
    return batch


class BatchReader:
    """Calls `bus.recv_batch` on its own thread and hands each FrameBatch to `put`, and an exception if reading
    fails. `stop` before shutting the bus down."""

    def __init__(self, bus, put: Callable[[object], None], name: str = 'BatchReader'):
        self._bus = bus
        self._put = put
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=2 * WAIT + 1.0)

    def _run(self) -> None:
        try:
            while not self._stopped.is_set():
                started = time.monotonic()
                batch = self._bus.recv_batch(WAIT)
                if batch is not None and len(batch) and not self._stopped.is_set():
                    self._put(batch)
                elif time.monotonic() - started < WAIT / 10:
                    self._stopped.wait(WAIT / 10)  # A bus that returns at once without frames must not spin
        except Exception as e:
            if not self._stopped.is_set():
                logger.error(f'Receiving failed: {e}')
                self._put(e)
