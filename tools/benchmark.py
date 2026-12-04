"""Throughput benchmark of the receive pipeline and the table models, and the memory a long capture takes.

Usage: QT_QPA_PLATFORM=offscreen uv run python tools/benchmark.py [--memory-only]
       QT_QPA_PLATFORM=offscreen uv run python tools/benchmark.py --trace [DBC]   # the trace's compressed tiers

`--trace` generates synthetic traffic from a signal database (default tests/data/example.dbc; a real vehicle's DBC
gives realistic figures) with its messages' cycle times, and measures the compressed bytes per frame, the memory of
30 million frames (an hour of a fully loaded 1 Mbit/s bus) with a 256 MB trace budget, and filtering 10 million.
"""

import asyncio
import gc
import random
import resource
import statistics
import sys
import threading
import time
import tracemalloc
from pathlib import Path
from typing import Iterator

import can
from PyQt6.QtWidgets import QApplication

from can_explorer.core.databases.decoding import DbcDecoder, FrameDecoder
from can_explorer.core.trace.filters import MessageFilter
from can_explorer.core.bus.frame_batch import FrameBatch
from can_explorer.core.protocols import create_protocol_decoder
from can_explorer.core.reverse.fields import BitField
from can_explorer.core.bus.session import BusSession
from can_explorer.core.bus.sources import BusConfig, LiveSource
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


def rss_mb() -> float:
    """The process's resident memory now, in MB (Linux), or its peak elsewhere."""
    try:
        for line in Path('/proc/self/status').read_text().splitlines():
            if line.startswith('VmRSS:'):
                return int(line.split()[1]) / 1024
    except OSError:
        pass
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024 if sys.platform == 'darwin' else 1024)


MEMORY_FRAMES = 1_000_000


def memory_footprint() -> None:
    """Resident memory with nothing open, then after a session took in 1M frames into a trace that keeps them all
    in memory, with 10 plotted signals (4 database signals, 6 bit fields), fed in batches as live reception does."""
    gc.collect()
    idle = rss_mb()
    print(f'Memory (resident, MB): {idle:.0f} with nothing open')
    print(f'  {MEMORY_FRAMES:,} frames, 10 plotted signals:      objects      columns')
    rows = {}
    for _name, columnar in reversed(STORES):  # Columns first: freed objects may stay in the process and be reused
        gc.collect()
        before = rss_mb()
        session = BusSession(
            InjectedSource([]), FrameDecoder(None, DbcDecoder(DBC)), buffer_size=MEMORY_FRAMES, columnar_trace=columnar
        )
        signals = session.signals
        for message, signal in [
            ('EngineData', 'EngineSpeed'),
            ('EngineData', 'CoolantTemp'),
            ('EngineData', 'GearPosition'),
            ('VehicleSpeed', 'WheelSpeed'),
        ]:
            signals.track(message, signal)
        for can_id in range(0x10, 0x16):
            signals.track_field(BitField(can_id, False, 0, 16))
        chunk = []
        for msg in iter_messages(MEMORY_FRAMES):
            chunk.append(msg)
            if len(chunk) == 4096:
                session._ingest(chunk)
                chunk = []
        if chunk:
            session._ingest(chunk)
        len(session.trace)
        gc.collect()
        used = rss_mb() - before
        points = sum(len(series) for series in signals.series.values())
        rows.setdefault('trace + signals (MB)', []).insert(0, f'{used:.0f}')
        rows.setdefault('per frame (bytes)', []).insert(0, f'{used * 1024 * 1024 / MEMORY_FRAMES:.0f}')
        rows.setdefault('signal points held', []).insert(0, f'{points:,}')
        session = signals = None
        gc.collect()
    for label, values in rows.items():
        print(f'  {label:<36} {values[0]:>10} {values[1]:>12}')


def synthetic_batch(dbc: Path, seconds: float) -> FrameBatch:
    from can_explorer.core.databases.decoding import open_signal_database
    from can_explorer.core.reverse.synthetic import generate

    traffic = generate(open_signal_database(dbc), duration=seconds, seed=1)
    return FrameBatch.from_messages(traffic.messages)


def tiled(batch, frames: int):
    """`frames` frames: the batch repeated, later copies shifted in time (chunks are compressed on their own, so a
    repeat does not compress better than the original)."""
    span = float(batch.timestamp[-1] - batch.timestamp[0]) + 1e-3
    copy = 0
    while frames > 0:
        count = min(frames, len(batch))
        part = batch.slice(0, count)
        yield FrameBatch(
            part.timestamp + copy * span, part.id, part.flags, part.dlc, part.length, part.data, part.channel
        )
        frames -= count
        copy += 1


def trace_tiers(dbc: Path) -> None:
    from can_explorer.core.trace.trace_columns import UNLIMITED, ColumnarTraceStore, split_budget

    def fill(store, source, frames):
        started = time.perf_counter()
        for part in tiled(source, frames):
            for start in range(0, len(part), 4096):
                store.append_batch(part.slice(start, start + 4096))
        for chunk in store._chunks:
            chunk.settle(wait=True)
        store._keep_limits()
        return time.perf_counter() - started

    print(f'Trace tiers, synthetic traffic from {dbc.name}:')
    for label, source in [('synthetic', synthetic_batch(dbc, 120)), ('random data', None)]:
        if source is None:
            source = FrameBatch.from_messages(make_messages(300_000))
        store = ColumnarTraceStore(65_536, UNLIMITED, None, memory_budget=1 << 40, disk=False)
        seconds = fill(store, source, 2_000_000)
        tiers = store.storage()
        rate = len(source) / max(1e-9, float(source.timestamp[-1] - source.timestamp[0]))
        print(
            f'  {label:<12} {rate:>8,.0f} frames/s source: {tiers["warm_bytes"] / tiers["warm_frames"]:.2f} bytes a '
            f'compressed frame (rows: 24), 2M frames appended in {seconds:.1f} s'
        )
    source = synthetic_batch(dbc, 120)
    rows, compressed = split_budget(256 * 1024 * 1024)
    store = ColumnarTraceStore(rows, UNLIMITED, None, memory_budget=compressed, disk=False)
    fill(store, source, 30_000_000)
    tiers = store.storage()
    kept = tiers['hot_frames'] + tiers['warm_frames']
    print(
        f'  30M frames, 256 MB budget: {kept:,} kept in memory ({(tiers["hot_bytes"] + tiers["warm_bytes"]) / 2**20:.0f}'
        f' MB: {tiers["hot_frames"]:,} rows, {tiers["warm_frames"]:,} compressed)'
    )
    store = ColumnarTraceStore(65_536, UNLIMITED, None, memory_budget=1 << 40, disk=False)
    fill(store, source, 10_000_000)
    wanted = int(source.id[len(source) // 2])
    message_filter = MessageFilter.parse(f'{wanted:X}' + (' ext' if wanted > 0x7FF else ''))
    store._indices.clear()
    started = time.perf_counter()
    found = store.matching_indices(message_filter, 0)
    first = time.perf_counter() - started
    started = time.perf_counter()
    store.matching_indices(message_filter, 0)
    again = time.perf_counter() - started
    print(
        f'  filter 10M frames by one identifier ({len(found):,} found): {first * 1e3:.0f} ms, '
        f'{again * 1e3:.0f} ms with the chunk indices cached'
    )


def main():
    app = QApplication([])  # noqa: F841
    if '--trace' in sys.argv:
        position = sys.argv.index('--trace')
        trace_tiers(Path(sys.argv[position + 1]) if len(sys.argv) > position + 1 else DBC)
        return
    memory_footprint()
    if '--memory-only' in sys.argv:
        return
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
