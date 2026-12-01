"""Throughput benchmark of the receive pipeline and the table models.

Usage: QT_QPA_PLATFORM=offscreen uv run python tools/benchmark.py
"""

import asyncio
import gc
import random
import statistics
import threading
import time
import tracemalloc
from pathlib import Path
from typing import Iterator

import can
from PyQt6.QtWidgets import QApplication

from can_explorer.core.decoding import DbcDecoder, FrameDecoder
from can_explorer.core.filters import MessageFilter
from can_explorer.core.protocols import create_protocol_decoder
from can_explorer.core.session import BusSession
from can_explorer.core.sources import BusConfig, LiveSource
from can_explorer.gui.models import OverviewModel, TraceModel

DBC = Path(__file__).resolve().parent.parent / 'tests' / 'data' / 'example.dbc'
MESSAGES = 200_000


def iter_messages(count: int, ids: int = 500) -> Iterator[can.Message]:
    rng = random.Random(1)
    for i in range(count):
        can_id = 0x100 if i % 5 == 0 else (0x18FEF100 | rng.randrange(256) if i % 5 == 1 else rng.randrange(ids))
        yield can.Message(
            arbitration_id=can_id,
            is_extended_id=can_id > 0x7FF,
            data=bytes(rng.randrange(256) for _ in range(8)),
            timestamp=1000.0 + i * 1e-4,
        )


def make_messages(count: int, ids: int = 500) -> list:
    return list(iter_messages(count, ids))


class InjectedSource(LiveSource):
    """A LiveSource whose 'notifier thread' is a thread pushing pre-built messages as fast as possible."""

    def __init__(self, messages):
        super().__init__(BusConfig(interface='virtual', channel='benchmark'))
        self._messages = messages

    def open(self, loop):
        super().open(loop)
        listener = self._notifier.listeners[0]
        self._notifier.stop()
        self._notifier = None
        threading.Thread(target=lambda: [listener.on_message_received(m) for m in self._messages], daemon=True).start()


STORES = [('objects', False), ('columns', True)]  # Name, BusSession(columnar_trace=...)


async def pipeline(messages, decoder: FrameDecoder, columnar: bool = False) -> float:
    session = BusSession(InjectedSource(messages), decoder, buffer_size=100_000, columnar_trace=columnar)
    started = time.perf_counter()
    session.start()
    while session.trace.total < len(messages):
        await asyncio.sleep(0.001)
    elapsed = time.perf_counter() - started
    session.stop()
    return len(messages) / elapsed


def best_of(function, repeat=3):
    return min(timeit_once(function) for _ in range(repeat))


def timeit_once(function):
    started = time.perf_counter()
    function()
    return time.perf_counter() - started


def full_gc_ms() -> float:
    gc.collect()
    started = time.perf_counter()
    gc.collect()
    return (time.perf_counter() - started) * 1e3


def compare_stores() -> None:
    """The trace store with frame objects against the columnar one, both holding 100k frames.

    Runs before the pipeline benchmark builds its message list, and with fresh messages like live reception, so
    that the memory and garbage collection figures are those of the trace alone.
    """
    new_frames = make_messages(103_000)[100_000:]
    print('Trace store, 100k frames in memory:      objects      columns')
    rows = {}
    baseline = full_gc_ms()
    for _name, columnar in STORES:
        session = BusSession(InjectedSource([]), FrameDecoder(), buffer_size=100_000, columnar_trace=columnar)
        gc.collect()
        tracemalloc.start()
        for msg in iter_messages(100_000):
            session._dispatch(msg)
        len(session.trace)  # The columnar store writes its staged frames
        gc.collect()
        memory = tracemalloc.get_traced_memory()[0]
        tracemalloc.stop()
        model = TraceModel(session.trace, lambda: 1000.0)
        model.rebuild()
        message_filter = MessageFilter.parse('100-1FF ext')
        visible = range(len(session.trace) - 50, len(session.trace))

        def grow_and_refresh(session=session, model=model, new_frames=new_frames):
            for msg in new_frames:
                session._dispatch(msg)
            model.refresh()

        def paint(model=model, visible=visible):  # What the view asks for 50 rows x 7 columns
            for row in visible:
                for column in range(7):
                    model.display(row, column)

        rows.setdefault('memory per frame (bytes)', []).append(f'{memory / 100_000:.0f}')
        rows.setdefault('full garbage collection (ms)', []).append(f'{full_gc_ms():.1f}')
        rows.setdefault('filter 100k, 100-1FF ext (ms)', []).append(
            f'{best_of(lambda model=model, f=message_filter: model.set_filter(f)) * 1e3:.1f}'
        )
        rows.setdefault('refresh, filtered, 3k new (ms)', []).append(f'{timeit_once(grow_and_refresh) * 1e3:.1f}')
        model.set_filter(MessageFilter())
        rows.setdefault('paint 50 rows, first time (ms)', []).append(f'{timeit_once(paint) * 1e3:.2f}')
        rows.setdefault('paint 50 rows, again (ms)', []).append(f'{best_of(paint) * 1e3:.2f}')
        rows.setdefault('iterate all frames (ms)', []).append(
            f'{best_of(lambda trace=session.trace: sum(1 for _ in trace)) * 1e3:.1f}'
        )
        session = model = None
        gc.collect()
    for label, values in rows.items():
        print(f'  {label:<36} {values[0]:>10} {values[1]:>12}')
    print(f'  (full garbage collection without a trace: {baseline:.1f} ms)')


def main():
    app = QApplication([])  # noqa: F841
    compare_stores()
    messages = make_messages(MESSAGES)
    print(f'Pipeline ({MESSAGES} messages, frames/s):     objects      columns')
    for name, decoder in [
        ('raw', FrameDecoder()),
        ('J1939', FrameDecoder(create_protocol_decoder('J1939'))),
        ('J1939 + DBC', FrameDecoder(create_protocol_decoder('J1939'), DbcDecoder(DBC))),
    ]:
        rates = [
            statistics.median(asyncio.run(pipeline(messages, decoder, columnar)) for _ in range(3))
            for _, columnar in STORES
        ]
        print(f'  {name:<36} {rates[0]:>10,.0f} {rates[1]:>12,.0f}')

    session = BusSession(InjectedSource(messages), FrameDecoder(), buffer_size=100_000)
    for msg in messages[:100_000]:
        session._dispatch(msg)
    frames = session.trace.drain()
    overview = OverviewModel(session.statistics)
    overview.rebuild()
    print(f'Overview model ({overview.rowCount()} ids, seconds):')
    for msg in messages[:500]:
        session._dispatch(msg)
    changes = session.statistics.drain_changes()
    print(f'  refresh after 500 updates       {best_of(lambda: overview.refresh(False, changes[1])):.4f}')
    describe = FrameDecoder(None, DbcDecoder(DBC)).full_description
    visible = frames[:50]
    print(f'  describe 50 visible rows (DBC)  {timeit_once(lambda: [describe(f) for f in visible]):.4f}')
    print(f'  rebuild                         {best_of(overview.rebuild):.4f}')


if __name__ == '__main__':
    main()
