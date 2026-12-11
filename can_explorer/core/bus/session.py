import asyncio
import enum
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

import can
import numpy as np

from can_explorer.core.analysis.busstats import BusSnapshot, BusStatistics
from can_explorer.core.databases.decoding import FrameDecoder
from can_explorer.core.trace.conditions import ConditionError
from can_explorer.core.bus.frame_batch import ERROR, FrameBatch
from can_explorer.core.bus.frames import Frame, clone_message
from can_explorer.core.bus.gc_control import capture_gc
from can_explorer.core.logs.recording import (
    Recorder,
    RecordingBlock,
    RecordingBlockError,
    Trigger,
    TriggeredRecorder,
    free_path,
)
from can_explorer.core.databases.signals import SignalTracker
from can_explorer.core.logs.canxl_logs import open_log_writer
from can_explorer.core.logs.log_formats import is_log_file, unsupported_message
from can_explorer.core.bus.sources import MessageSource, SourceError
from can_explorer.core.trace.store import SMALL_BATCH, IdStatistics
from can_explorer.core.trace.trace_columns import ColumnarTraceStore, filter_mask
from can_explorer.core.trace.trace_store import TraceStore
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

# After a small batch the pump waits this long before taking the next: under continuous traffic frames then arrive
# in batches of a millisecond instead of one wakeup of the event loop per frame or two, which costs more than the
# frames themselves. The first frame after a quiet moment is still handled at once.
PACE = 0.001
# Called with every new BusSession, at the end of its construction: the plugin manager (core/app/plugins.py) attaches
# the plugin receive listeners this way, whichever part of the application creates the session
SESSION_HOOKS: List[Callable[['BusSession'], None]] = []
PACED_BATCH = 256  # Frames; larger batches mean the loop is behind, so it continues at once


class SessionError(Exception):
    pass


@enum.unique
class SessionState(enum.Enum):
    CLOSED = 'closed'
    OPEN = 'open'
    FINISHED = 'finished'
    ERROR = 'error'


class PeriodicTransmit:
    """Base of the periodic transmissions of a session."""

    def __init__(
        self,
        session: 'BusSession',
        msg: can.Message,
        period: float,
        prepare: Optional[Callable[[can.Message], can.Message]] = None,
    ):
        if period <= 0:
            raise ValueError(f'Period must be positive: {period=}')
        self.message = msg
        self.period = period
        self.prepare = prepare  # Makes each frame before it is sent (e.g. a new SecOC freshness value and MAC)
        self._session = session
        self.finished = False  # Stopped, or ended by an error
        self.error = ''  # Why it ended by itself (a send error, a frame that cannot be prepared); '' otherwise

    @property
    def hardware(self) -> bool:
        return False

    def stop(self) -> None:
        raise NotImplementedError


class SoftwarePeriodicTransmit(PeriodicTransmit):
    """Sends from the event loop, scheduled against the loop clock so it does not drift.

    The frames go through the session, so they appear in the trace and recordings. The first frame is sent after
    `delay` seconds (0: at once), e.g. to spread the transmissions of many messages over their period.
    """

    def __init__(
        self,
        session: 'BusSession',
        msg: can.Message,
        period: float,
        prepare: Optional[Callable[[can.Message], can.Message]] = None,
        delay: float = 0.0,
    ):
        super().__init__(session, msg, period, prepare)
        self.delay = max(0.0, delay)
        self._task = asyncio.get_running_loop().create_task(self._run(), name=f'Periodic {msg.arbitration_id:#x}')

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.delay
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            while True:
                msg = clone_message(self.message)
                self._session.send(self.prepare(msg) if self.prepare is not None else msg)
                deadline += self.period
                await asyncio.sleep(max(0.0, deadline - loop.time()))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # A session error, or a frame that cannot be prepared (e.g. no SecOC key)
            self.error = str(e) or type(e).__name__
            logger.warning(f'Stopping periodic transmission of {self.message.arbitration_id:#x}: {e}')
        finally:
            self.finished = True
            self._session._periodic_finished(self)

    def stop(self) -> None:
        self._task.cancel()
        # A task cancelled before its first step never runs its `finally`: unregister here as well (idempotent)
        self.finished = True
        self._session._periodic_finished(self)


class HardwarePeriodicTransmit(PeriodicTransmit):
    """Sends with python-can's cyclic task: timed by the interface hardware or driver where supported.

    The frames bypass the session, so they only appear in the trace when the bus echoes own messages.
    """

    def __init__(self, session: 'BusSession', msg: can.Message, period: float):
        super().__init__(session, msg, period)
        try:
            self._task = session.source.send_periodic(msg, period)
        except (AttributeError, SourceError) as e:
            raise SessionError(f'Hardware periodic transmission not available: {e}') from e

    @property
    def hardware(self) -> bool:
        return True

    def stop(self) -> None:
        try:
            self._task.stop()
        finally:
            self.finished = True
            self._session._periodic_finished(self)


class _Listener:
    """A message listener and the frames it wants: identifiers (any of `ids`), error frames only, and/or a
    vectorised condition."""

    __slots__ = ('callback', 'ids', 'id_set', 'error_frames', 'where', 'active')

    def __init__(self, callback, ids: Optional[Iterable[int]], error_frames: bool, where):
        self.callback = callback
        self.id_set = frozenset(ids) if ids is not None else None
        self.ids = np.array(sorted(self.id_set), np.uint32) if self.id_set is not None else None
        self.error_frames = error_frames
        self.where = where
        self.active = True

    @property
    def filtered(self) -> bool:
        return self.id_set is not None or self.error_frames or self.where is not None

    def mask(self, batch: FrameBatch):
        """Which frames of the batch the listener wants: a bool array, or a list for small batches."""
        if self.where is None and len(batch) <= SMALL_BATCH:
            ids, errors = self.id_set, self.error_frames
            if batch.has_messages and not batch.has_columns:
                return [
                    (ids is None or msg.arbitration_id in ids) and (not errors or msg.is_error_frame)
                    for msg in batch.messages
                ]
            wanted = [True] * len(batch)
            if ids is not None:
                wanted = [can_id in ids for can_id in batch.id.tolist()]
            if errors:
                wanted = [w and bool(flags & ERROR) for w, flags in zip(wanted, batch.flags.tolist(), strict=True)]
            return wanted
        mask = np.isin(batch.id, self.ids) if self.ids is not None else np.ones(len(batch), bool)
        if self.error_frames:
            mask &= batch.errors()
        if self.where is not None:
            mask &= np.asarray(self.where(batch), bool)
        return mask


class _RecordingThread:
    """Writes the frames of the batches put to it to a recorder, on its own thread, so file I/O never holds up
    receiving or the GUI. A failure is reported once with `on_failed(error)` (from the recording thread)."""

    def __init__(self, recorder, on_failed: Callable[[Exception], None]):
        self.recorder = recorder
        self._on_failed = on_failed
        self._items: deque = deque()
        self._event = threading.Event()
        self._waiting = False
        self._stopped = False
        self.failed = False
        self._thread = threading.Thread(target=self._run, name='Recorder', daemon=True)
        self._thread.start()

    @property
    def backlog(self) -> int:
        """Frames waiting to be written."""
        return sum(len(batch) for batch in list(self._items))

    def put(self, batch: FrameBatch) -> None:
        if self.failed:
            return
        self._items.append(batch)
        if self._waiting:
            self._event.set()

    def stop(self) -> None:
        """Write what is waiting, then return."""
        self._stopped = True
        self._event.set()
        self._thread.join()

    def _run(self) -> None:
        items = self._items
        while True:
            self._waiting = True
            if not items and not self._stopped:
                self._event.wait()
            self._waiting = False
            self._event.clear()
            while items:
                batch = items.popleft()
                if not self.failed:
                    self._write(batch)
            if self._stopped and not items:
                return

    def _write(self, batch: FrameBatch) -> None:
        recorder = self.recorder
        for msg in batch.messages:
            try:
                recorder.on_message_received(msg)
                continue
            except Exception as e:
                error = e
            if msg.channel is not None:
                # Some formats store the channel as a small integer derived from the channel name (e.g. BLF),
                # which fails for names like 'vcan123456'. A session records a single bus, so drop the channel.
                anonymous = clone_message(msg)
                anonymous.channel = None
                anonymous.timestamp, anonymous.is_rx = msg.timestamp, msg.is_rx
                try:
                    recorder.on_message_received(anonymous)
                    continue
                except Exception as e:
                    error = e
            self.failed = True
            self._items.clear()
            self._on_failed(error)
            return


class BlockRecording:
    """A recording block being recorded: its own file, filter and trigger, written on its own thread."""

    def __init__(self, ident: int, block: RecordingBlock, path: Path, recorder, thread: _RecordingThread):
        self.ident = ident
        self.block = block
        self.path = path
        self.recorder = recorder
        self.thread = thread
        self.message_filter = block.message_filter
        self.frames = 0  # Frames passed to the recorder (before a trigger decides what to keep)

    def put(self, batch: FrameBatch) -> None:
        if self.message_filter.is_empty:
            self.frames += len(batch)
            self.thread.put(batch)
            return
        rows = np.flatnonzero(filter_mask(self.message_filter, batch.id, batch.flags))
        if rows.size:
            self.frames += int(rows.size)
            self.thread.put(batch if rows.size == len(batch) else batch.select(rows))

    def describe(self) -> str:
        return self.recorder.describe()


class BusSession:
    """Pumps frames from a source into the trace, the statistics, the signal tracker, the message listeners and an
    optional recorder.

    The source delivers frames in batches on the event loop. Each batch is applied at once: large batches with numpy
    (core/bus/frame_batch.py), small ones frame by frame, where that is cheaper. Recording runs on its own thread.
    """

    def __init__(
        self,
        source: MessageSource,
        decoder: Optional[FrameDecoder] = None,
        buffer_size: int = 100_000,
        history_size: int = 0,
        history_directory: Optional[Path] = None,
        columnar_trace: bool = True,
        memory_budget: int = 0,
        disk: bool = True,
    ):
        """`buffer_size` frames of the trace are kept as rows in memory, up to `history_size` in total. The older ones
        are compressed in memory up to `memory_budget` bytes, then written to temporary files in `history_directory`
        (unless `disk` is false). `columnar_trace` keeps them in numpy columns (core/trace/trace_columns.py, the default);
        false keeps one object per frame (core/trace/trace_store.py, without the compressed tier)."""
        self.source = source
        self.decoder = decoder or FrameDecoder()
        if columnar_trace:
            self.trace = ColumnarTraceStore(
                buffer_size, history_size, history_directory, self._report_error, memory_budget, disk
            )
        else:
            self.trace = TraceStore(buffer_size, history_size, history_directory, on_error=self._report_error)
        self.statistics = IdStatistics()
        self.signals = SignalTracker()
        self.bus_statistics = BusStatistics(source.bitrates, getattr(source, 'lin_baudrate', None))
        self.state = SessionState.CLOSED
        self.error: Optional[str] = None
        self.start_time: Optional[float] = None
        self._task: Optional[asyncio.Task] = None
        self._recorder: Optional[can.Listener] = None
        self.recording_path: Optional[Path] = None
        # Wall-clock time minus frame timestamp while recording: the smallest difference seen, i.e. with the least
        # delivery delay. Ties the interface's clock to the wall clock, e.g. to synchronise a camera video.
        self.recording_clock_offset: Optional[float] = None
        self.last_recorder: Optional['Recorder | TriggeredRecorder'] = None  # The latest one, also once stopped
        self._periodic: List[PeriodicTransmit] = []
        self._listeners: List[_Listener] = []
        self._batch_listeners: List[Callable[[FrameBatch], None]] = []
        self._listeners_version = 0  # Changes whenever a listener is added or removed
        self._recording: Optional[_RecordingThread] = None
        self._blocks: Dict[int, BlockRecording] = {}  # Recording blocks running next to the main recording
        self._next_block = 1
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._state_listeners: List[Callable[['BusSession'], None]] = []
        self._error_listeners: List[Callable[[str], None]] = []
        self._periodic_listeners: List[Callable[['BusSession'], None]] = []
        # Fault injection (core/bench/manipulation.py): changes every frame the application sends; None: off
        self.manipulator = None
        self._manipulator_listeners: List[Callable[['BusSession'], None]] = []
        self.manipulation_events: deque = deque(maxlen=100_000)  # (Unix time, rule, action, identifier)
        for hook in list(SESSION_HOOKS):
            try:
                hook(self)
            except Exception as e:  # noqa: BLE001 - a plugin hook must not stop the connection
                logger.error(f'Session hook {hook} failed: {e}')

    def set_manipulator(self, manipulator) -> None:
        """Send every frame through `manipulator` (a core.bench.manipulation.Manipulator), or stop with None. Frames
        on the bus are shown to it so that its start and stop conditions can fire."""
        if self.manipulator is not None:
            self.remove_message_listener(self.manipulator.observe)
        self.manipulator = manipulator
        if manipulator is not None:
            manipulator.on_event = self.manipulation_events.append
            self.add_message_listener(manipulator.observe)
        for callback in list(self._manipulator_listeners):
            callback(self)

    def add_manipulator_listener(self, callback: Callable[['BusSession'], None]) -> None:
        """Called when a manipulator is set or removed (the GUI's warning banner)."""
        self._manipulator_listeners.append(callback)

    def add_state_listener(self, callback: Callable[['BusSession'], None]) -> None:
        self._state_listeners.append(callback)

    def add_periodic_listener(self, callback: Callable[['BusSession'], None]) -> None:
        self._periodic_listeners.append(callback)

    def add_error_listener(self, callback: Callable[[str], None]) -> None:
        """Errors that do not end the session, e.g. a failing recording."""
        self._error_listeners.append(callback)

    def add_message_listener(
        self,
        callback: Callable[[can.Message], None],
        ids: Optional[Iterable[int]] = None,
        error_frames: bool = False,
        where: Optional[Callable[[FrameBatch], Sequence[bool]]] = None,
    ) -> None:
        """`callback(msg)` for every received and transmitted message, in order, on the event loop.

        Filters, all optional: `ids`, only frames with one of these identifiers (standard or extended: check
        `is_extended_id` where it matters); `error_frames`, only error frames; `where`, only the frames of a batch for
        which `where(batch)` (a vectorised condition on the FrameBatch's columns) is true. A filtered listener costs
        nothing for the other frames; an unfiltered one needs a `can.Message` for every frame.
        """
        self._listeners.append(_Listener(callback, ids, error_frames, where))
        self._listeners_version += 1

    def remove_message_listener(self, callback: Callable[[can.Message], None]) -> None:
        for listener in self._listeners:
            if listener.callback == callback:
                listener.active = False
                self._listeners.remove(listener)
                self._listeners_version += 1
                return

    def add_batch_listener(self, callback: Callable[[FrameBatch], None]) -> None:
        """`callback(batch)` with every FrameBatch of received and transmitted frames, in order, on the event loop:
        for consumers that process frames with numpy (see core/bus/frame_batch.py)."""
        self._batch_listeners.append(callback)

    def remove_batch_listener(self, callback: Callable[[FrameBatch], None]) -> None:
        if callback in self._batch_listeners:
            self._batch_listeners.remove(callback)

    def _report_error(self, message: str) -> None:
        logger.error(message)
        for callback in self._error_listeners:
            callback(message)

    def _set_state(self, state: SessionState, error: Optional[str] = None) -> None:
        self.state, self.error = state, error
        for callback in self._state_listeners:
            callback(self)

    @property
    def is_open(self) -> bool:
        return self.state is SessionState.OPEN

    @property
    def bus_state(self) -> Optional[str]:
        state = getattr(self.source, 'bus_state', None)
        return state if self.is_open else None

    def start(self) -> None:
        """Open the source and start receiving. Must be called with a running event loop."""
        if self.is_open:
            return
        loop = self._loop = asyncio.get_running_loop()
        self.decoder.reset()
        try:
            self.source.open(loop)
        except SourceError as e:
            self._set_state(SessionState.ERROR, str(e))
            raise SessionError(str(e)) from e
        self._task = loop.create_task(self._pump(), name=f'BusSession {self.source.description}')
        capture_gc.session_started(self)  # Full garbage collections wait for quiet moments while capturing
        self._set_state(SessionState.OPEN)

    async def _pump(self) -> None:
        try:
            async for batch in self.source.batches():
                count = len(batch)
                if count:
                    self._ingest(batch)
                # With continuous traffic a new batch is always ready, so getting it never suspends: yield so the GUI
                # and other tasks keep running, and wait a moment after a small batch so the next one is larger
                await asyncio.sleep(PACE if 0 < count < PACED_BATCH and self._paced else 0)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._failed(e)
            return
        self._finished()

    @property
    def _paced(self) -> bool:
        return getattr(self.source, 'paced', True)

    def _failed(self, error: Exception) -> None:
        logger.error(f'Session failed: {error}')
        self._shutdown()
        self._set_state(SessionState.ERROR, str(error))

    def _finished(self) -> None:
        if self.is_open:
            self._shutdown()
            self._set_state(SessionState.FINISHED)

    def _ingest(self, frames: 'Sequence[can.Message] | FrameBatch') -> None:
        """Describe frames (a list of messages or a FrameBatch) and apply them."""
        batch = frames if isinstance(frames, FrameBatch) else FrameBatch.from_messages(frames)
        batch.info = self.decoder.describe_batch(batch)
        self._apply(batch)

    def _dispatch(self, msg: can.Message) -> None:
        """One frame, at once (as if received now)."""
        self._ingest([msg])

    def _apply(self, batch: FrameBatch) -> None:
        """A described batch into the trace, statistics, signals, recording and listeners. On the event loop."""
        count = len(batch)
        if not count:
            return
        small = count <= SMALL_BATCH
        if self.start_time is None:
            self.start_time = batch.messages[0].timestamp if small else float(batch.timestamp[0])
        if small:
            info = batch.info or [''] * count
            frames = [Frame(msg, text) for msg, text in zip(batch.messages, info, strict=True)]
            for frame in frames:
                self.trace.append(frame)
        else:
            frames = self.trace.append_batch(batch)  # Frame objects only from the object store
        self.statistics.update_batch(batch, frames)
        self.bus_statistics.update_batch(batch)
        self.signals.update_batch(batch, self.decoder.database)
        if self._recording is not None:
            newest = max(msg.timestamp for msg in batch.messages) if small else float(batch.timestamp.max())
            offset = time.time() - newest
            if self.recording_clock_offset is None or offset < self.recording_clock_offset:
                self.recording_clock_offset = offset
            self._recording.put(batch)
        if self._blocks:
            for block in list(self._blocks.values()):
                block.put(batch)
        for callback in list(self._batch_listeners):
            callback(batch)
        if self._listeners:
            self._deliver(batch)

    def _deliver(self, batch: FrameBatch) -> None:
        """Each frame to the listeners that want it, in order, as if delivered one at a time: a listener added by a
        callback gets the frames after the current one, a removed one no more."""
        count = len(batch)
        row = 0
        while row < count:
            version = self._listeners_version
            plan = [(listener, listener.mask(batch) if listener.filtered else None) for listener in self._listeners]
            if not plan:
                return
            if any(mask is None for _, mask in plan):
                rows: Iterable[int] = range(row, count)
                messages: Optional[List[can.Message]] = batch.messages
            else:
                wanted = np.zeros(count, bool)
                for _, mask in plan:
                    wanted |= np.asarray(mask, bool)
                rows = (np.flatnonzero(wanted[row:]) + row).tolist()
                messages = batch.messages if batch.has_messages or len(rows) * 4 > count else None
            for current in rows:
                msg = messages[current] if messages is not None else batch.message(current)
                for listener, mask in plan:
                    if listener.active and (mask is None or mask[current]):
                        listener.callback(msg)
                if self._listeners_version != version:  # A callback added or removed listeners: plan again
                    row = current + 1
                    break
            else:
                return

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        was_open = self.is_open
        self._shutdown()
        if was_open:
            self._set_state(SessionState.CLOSED)

    def _shutdown(self) -> None:
        self.stop_periodic()
        self.stop_recording()
        self.stop_blocks()
        self.source.close()
        capture_gc.session_stopped(self)

    def clear(self) -> None:
        self.trace.clear()
        self.statistics.clear()
        self.signals.clear()
        self.bus_statistics.reset()
        self.start_time = None

    def sample_bus_statistics(self) -> BusSnapshot:
        return self.bus_statistics.sample(time.perf_counter(), self.dropped_frames)

    @property
    def dropped_frames(self) -> Optional[int]:
        """Frames lost before the session read them (the kernel's count on SocketCAN), or None where unknown."""
        return getattr(self.source, 'kernel_drops', None)

    # Transmission

    def send(self, msg: can.Message) -> None:
        if not self.source.can_send:
            raise SessionError('This source cannot transmit')
        if not self.is_open:
            raise SessionError('Session is not open')
        manipulator = self.manipulator
        if manipulator is not None:
            for delay, frame in manipulator.process(msg):
                if delay > 0:
                    self._send_later(delay, frame)
                else:
                    self._send_now(frame)
            return
        self._send_now(msg)

    def _send_later(self, delay: float, msg: can.Message) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # Sent from a thread without an event loop: no delay possible
            self._send_now(msg)
            return

        def send() -> None:
            if self.is_open:
                try:
                    self._send_now(msg)
                except SessionError as e:
                    self._report_error(f'A delayed (manipulated) frame could not be sent: {e}')

        loop.call_later(delay, send)

    def _send_now(self, msg: can.Message) -> None:
        msg.timestamp = time.time()
        msg.is_rx = False
        try:
            self.source.send(msg)
        except SourceError as e:
            raise SessionError(str(e)) from e
        if not self.source.echoes_tx:
            self._ingest([msg])

    def start_periodic(
        self,
        msg: can.Message,
        period: float,
        hardware: bool = False,
        prepare: Optional[Callable[[can.Message], can.Message]] = None,
        delay: float = 0.0,
    ) -> PeriodicTransmit:
        """Send `msg` every `period` seconds, the first after `delay` seconds. `prepare` makes each frame from a
        copy of `msg` before it is sent; it needs software timing, since the hardware repeats one fixed frame (and
        starts at once, so a delay needs software timing too)."""
        if not self.source.can_send:
            raise SessionError('This source cannot transmit')
        if not self.is_open:
            raise SessionError('Session is not open')
        if hardware and prepare is not None:
            raise SessionError(
                'This frame changes every period (e.g. a SecOC freshness value and MAC); send it with software timing'
            )
        if hardware and delay > 0:
            raise SessionError(
                'Hardware periodic transmission starts at once; send a delayed start with software timing'
            )
        if hardware:
            periodic: PeriodicTransmit = HardwarePeriodicTransmit(self, msg, period)
        else:
            periodic = SoftwarePeriodicTransmit(self, msg, period, prepare, delay)
        self._periodic.append(periodic)
        self._notify_periodic()
        return periodic

    @property
    def periodic(self) -> List[PeriodicTransmit]:
        return list(self._periodic)

    def stop_periodic(self) -> None:
        for periodic in list(self._periodic):
            periodic.stop()

    def _periodic_finished(self, periodic: PeriodicTransmit) -> None:
        if periodic in self._periodic:
            self._periodic.remove(periodic)
            self._notify_periodic()

    def _notify_periodic(self) -> None:
        for callback in self._periodic_listeners:
            callback(self)

    # Recording and export

    @property
    def recording(self) -> bool:
        return self._recorder is not None

    @property
    def recording_backlog(self) -> int:
        """Frames received but not written to the recording yet."""
        return self._recording.backlog if self._recording is not None else 0

    def _recording_failed(self, error: Exception) -> None:
        """From the recording thread: stop the recording on the event loop and report why."""

        def stop() -> None:
            recording = self._recording
            if recording is None or recording.recorder is not self._recorder:
                return  # Already stopped, or a newer recording
            path = self.recording_path
            self.stop_recording()
            self._report_error(f'Recording to {path} stopped: {error}')

        self._call_on_loop(stop)

    def _call_on_loop(self, function: Callable[[], None]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            if threading.current_thread() is threading.main_thread() and loop.is_running():
                loop.call_soon(function)
            else:
                loop.call_soon_threadsafe(function)
        except RuntimeError:  # The loop closed meanwhile
            pass

    @staticmethod
    def _check_log_format(path: Path) -> None:
        if not is_log_file(path):
            raise SessionError(unsupported_message(path))

    def start_recording(
        self,
        path: str | Path,
        split_bytes: int = 0,
        split_seconds: float = 0.0,
        trigger: Optional[Trigger] = None,
        on_event: Optional[Callable[[str], None]] = None,
    ) -> None:
        """Record every frame from now on, optionally split into numbered files (`split_bytes`, `split_seconds`),
        or around the events of a `trigger`. `on_event` is told about trigger events."""
        path = Path(path)
        self._check_log_format(path)
        self.stop_recording()
        try:
            if trigger is not None:
                if not path.parent.is_dir():
                    raise FileNotFoundError(f'No directory {path.parent}')
                if on_event is not None:  # Events happen on the recording thread; tell about them on the loop
                    notify = on_event

                    def on_event(text: str) -> None:
                        self._call_on_loop(lambda: notify(text))

                self._recorder = TriggeredRecorder(
                    path, trigger, lambda: self.decoder.database, split_bytes, split_seconds, on_event
                )
            else:
                recorder = Recorder(path, split_bytes, split_seconds)
                recorder._open()  # At once, so that a bad path is reported now
                self._recorder = recorder
            self.last_recorder = self._recorder
        except ConditionError as e:
            raise SessionError(f'Invalid trigger condition: {e}') from e
        except Exception as e:
            raise SessionError(f'Could not record to {path}: {e}') from e
        self.recording_path = path
        self.recording_clock_offset = None
        self._recording_started = time.time()
        self._recording = _RecordingThread(self._recorder, self._recording_failed)
        logger.info(f'Recording to {path}')

    @property
    def recorder(self) -> Optional['Recorder | TriggeredRecorder']:
        return self._recorder

    def stop_recording(self) -> None:
        if self._recording is not None:
            self._recording.stop()  # Writes the frames still waiting
            self._recording = None
        if self._recorder is not None:
            self._recorder.stop()
            logger.info(f'Stopped recording to {self.recording_path}')
            self._recorder = None
            self._write_manipulations()

    def _write_manipulations(self) -> None:
        """Next to a recording made while fault injection rules changed frames, a CSV file of the changes (Unix time,
        rule, action, identifier): the log formats have no place for such marks."""
        started = getattr(self, '_recording_started', None)
        events = [event for event in self.manipulation_events if started is not None and event[0] >= started]
        if not events or self.recording_path is None:
            return
        path = self.recording_path.with_name(self.recording_path.name + '.manipulations.csv')
        try:
            with open(path, 'w', encoding='utf-8') as file:
                file.write('time,rule,action,identifier\n')
                for timestamp, rule, action, identifier in events:
                    name = rule.replace('"', '""')
                    file.write(f'{timestamp:.6f},"{name}",{action},{identifier:X}\n')
        except OSError as e:
            self._report_error(f'The list of manipulated frames could not be written to {path}: {e}')

    # Recording blocks: further recordings, each with its own filter and trigger

    @property
    def blocks(self) -> Dict[int, BlockRecording]:
        """The recording blocks running, by their identifier."""
        return dict(self._blocks)

    def record_value(self, name: str, timestamp: float, value, unit: str = '', comment: str = '') -> None:
        """A variable or I/O value for the running MF4 recordings (main recording and blocks; triggered recordings
        keep frames only)."""
        recorders = [self._recorder] + [running.recorder for running in self._blocks.values()]
        for recorder in recorders:
            if recorder is not None and hasattr(recorder, 'record_value'):
                recorder.record_value(name, timestamp, value, unit, comment)

    def start_block(self, block: RecordingBlock, on_event: Optional[Callable[[str], None]] = None) -> int:
        """Start recording a block (next to the main recording and other blocks); returns its identifier. An
        existing file is not overwritten: the next free numbered name is used."""
        path = free_path(Path(block.path))
        self._check_log_format(path)
        try:
            if block.trigger is not None:
                if not path.parent.is_dir():
                    raise FileNotFoundError(f'No directory {path.parent}')
                notify = None
                if on_event is not None:
                    handler = on_event

                    def notify(text: str) -> None:
                        self._call_on_loop(lambda: handler(text))

                recorder = TriggeredRecorder(
                    path, block.trigger, lambda: self.decoder.database, block.split_bytes, block.split_seconds, notify
                )
            else:
                recorder = Recorder(path, block.split_bytes, block.split_seconds)
                recorder._open()  # At once, so that a bad path is reported now
        except (ConditionError, RecordingBlockError) as e:
            raise SessionError(f'Invalid recording {block.name}: {e}') from e
        except Exception as e:
            raise SessionError(f'Could not record {block.name} to {path}: {e}') from e
        ident = self._next_block
        self._next_block += 1
        thread = _RecordingThread(recorder, lambda error: self._block_failed(ident, error))
        self._blocks[ident] = BlockRecording(ident, block, path, recorder, thread)
        logger.info(f'Recording block {block.name} to {path}')
        return ident

    def stop_block(self, ident: int) -> None:
        running = self._blocks.pop(ident, None)
        if running is not None:
            running.thread.stop()  # Writes the frames still waiting
            running.recorder.stop()
            logger.info(f'Stopped recording block {running.block.name} to {running.path}')

    def stop_blocks(self) -> None:
        for ident in list(self._blocks):
            self.stop_block(ident)

    def _block_failed(self, ident: int, error: Exception) -> None:
        def stop() -> None:
            running = self._blocks.get(ident)
            if running is None:
                return
            self.stop_block(ident)
            self._report_error(f'Recording {running.block.name} to {running.path} stopped: {error}')

        self._call_on_loop(stop)

    @classmethod
    def export(cls, frames: Iterable[Frame], path: str | Path) -> int:
        """Write frames to a log file. Returns the number of frames written."""
        path = Path(path)
        cls._check_log_format(path)
        count = 0
        try:
            with open_log_writer(path) as writer:
                for frame in frames:
                    try:
                        writer.on_message_received(frame.message)
                    except Exception:
                        anonymous = clone_message(frame.message)  # See _record()
                        anonymous.channel = None
                        anonymous.timestamp, anonymous.is_rx = frame.message.timestamp, frame.message.is_rx
                        writer.on_message_received(anonymous)
                    count += 1
        except Exception as e:
            raise SessionError(f'Could not export to {path}: {e}') from e
        return count
