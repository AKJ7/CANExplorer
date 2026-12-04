# Building and testing

## Set-up

```bash
git clone https://github.com/AKJ7/CANExplorer.git
cd CANExplorer
uv sync            # Runtime, dev, test and packaging dependencies in .venv
uv run canexplorer        # Start the application
```

Dependencies are declared in `pyproject.toml` and locked in `uv.lock`. The dependency groups are `dev` (linters),
`test`, `packaging` (PyInstaller, Nuitka) and `docs` (MkDocs).

## Docker

`docker-compose.yml` runs the project in a container with Python, the Qt libraries for headless tests and the
Linux CAN tools. The source is mounted; the virtual environment lives in a volume of its own.

```bash
docker compose run --rm test        # The test suite
docker compose run --rm dev         # A shell, e.g. for `uv sync && uv run pytest` or virtual CAN buses:
                                    #   sudo ip link add vcan0 type vcan && sudo ip link set vcan0 up
CAN_SERVER_TOKEN=secret docker compose up -d can-server   # Share the host's can0, see Remote buses
```

The `can-server` service uses the host's network, so it sees the host's CAN interfaces and listens on port 8765;
`CAN_SERVER_BUS` (default `vehicle=socketcan:can0:500000`) and `CAN_SERVER_PORT` change the bus and the port, and
it does not start without `CAN_SERVER_TOKEN`. Set `UID` to your user id (`id -u`) when it is not 1000, so files
created in the source belong to you.

## Tests

```bash
uv run pytest
```

The tests run headless (Qt's `offscreen` platform) and use python-can's `virtual` interface, simulated ECUs and LIN
slaves, so no hardware is needed. They cover the core, the decoders and file formats, the scripting runtime, the Qt
models and controllers, and loading the QML user interface without warnings.

To test other Python versions without changing `.venv`:

```bash
UV_PROJECT_ENVIRONMENT=.venv-3.10 uv run --python 3.10 --no-default-groups --group test pytest
```

## Linting and formatting

```bash
uv run ruff check .
uv run ruff format .
```

CI fails on lint errors and on code that `ruff format` would reformat.

## Benchmark

```bash
QT_QPA_PLATFORM=offscreen uv run python tools/benchmark.py                  # all
QT_QPA_PLATFORM=offscreen uv run python tools/benchmark.py --memory-only    # the memory of a long capture
QT_QPA_PLATFORM=offscreen uv run python tools/benchmark.py --trace path/to/vehicle.dbc   # the trace's tiers
```

Measures the memory of a long capture (resident memory with nothing open, then after a session took in 1 million
frames with 10 plotted signals), the receive pipeline (frames per second, with and without decoding) and the trace
store with frame objects against the columnar one (memory per frame, full garbage collection, filtering, painting
rows, iterating). The frames are handed straight to the session, so this is the processing speed alone.

On a laptop (Intel Core Ultra 5 226V, Python 3.12):

| 1 000 000 frames, 10 plotted signals | One object per frame | Columns (default) |
|--------------------------------------|---------------------:|------------------:|
| Memory per frame, with the signals    | 356 bytes            | 54 bytes          |
| Pipeline, no decoding                 | 698 000 frames/s     | 747 000 frames/s  |
| Pipeline, J1939 and DBC               | 564 000 frames/s     | 606 000 frames/s  |

The process takes about 140 MB with nothing open. Before the batch pipeline the columnar store reached 528 000 and
440 000 frames/s, and a plotted signal took 64 bytes per point instead of 16. With the 24-byte rows (phase 3 of the
performance roadmap) the 1 million frames and signals take 43 bytes a frame, and the pipeline reaches about
810 000 frames/s without decoding and 570 000–580 000 with J1939 (and DBC); runs vary by about 5 %.

`--trace` measures the trace's compressed tiers on synthetic traffic generated from a signal database with its
messages' cycle times. With the powertrain DBC of a Ford Lincoln (150 periodic CAN FD messages, 10 800 frames/s,
13 % of them longer than 8 bytes; from the open DBC collection) on the same laptop:

| Measurement | Result |
|---|---|
| Compressed chunks, synthetic vehicle traffic | 7.8 bytes a frame (rows: 24) |
| Compressed chunks, random data (worst case) | 9.3 bytes a frame |
| 30 million frames (an hour of a fully loaded bus) with a 256 MB trace memory | 29.6 million kept in 256 MB |
| Filtering 10 million frames by one identifier | 109 ms; 24 ms with the chunk indices cached |

The synthetic signals are noisier than most real traffic (random walks, noise), so real recordings are likely to
compress better; none were available to measure. `--trace-memory 256` in `tools/benchmark_socketcan.py` runs the
sessions with the trace kept like the application's: no frames lost up to 200 000 frames/s for 20 s, 87 % of a
core at 200 000 (82 % with a plain ring of rows), event-loop lag at most 7.5 ms.

### End to end on SocketCAN

`tools/benchmark_socketcan.py` measures the whole path through the Linux SocketCAN stack, like a real adapter, on
virtual `vcan` interfaces. It needs Linux and can-utils (`cangen`, `candump`), and a `vcan` interface, created once
with root:

```bash
sudo modprobe vcan
sudo ip link add dev vcan0 type vcan && sudo ip link set up vcan0

uv run python tools/benchmark_socketcan.py                     # all three benchmarks on vcan0
uv run python tools/benchmark_socketcan.py --only receive --decoder j1939 --dbc tests/data/example.dbc --extended
uv run python tools/benchmark_socketcan.py --only receive --rates 50000,100000 --duration 20
uv run python tools/benchmark_socketcan.py --only latency
uv run python tools/benchmark_socketcan.py --channels vcan0,vcan1 --json results.json
uv run python tools/benchmark_socketcan.py --only receive --store objects    # one object per frame in the trace
uv run python tools/benchmark_socketcan.py --only receive --no-gc-control    # full collections left automatic
```

Without root, a private network namespace works as well, provided the `vcan` module is loaded:

```bash
unshare --user --map-root-user --net sh -c \
    'ip link add dev vcan0 type vcan && ip link set up vcan0 && uv run python tools/benchmark_socketcan.py'
```

`--store objects` runs the sessions with one object per frame in the trace instead of the columns;
`--no-gc-control` leaves Python's full garbage collections automatic while capturing, as they are on Python 3.14,
where `core/bus/gc_control.py` cannot defer them.

- **Receive**: `cangen`, a separate process, sends at increasing rates (1 000 to 200 000 frames/s, then as fast as
  possible). For each rate the tool reports the frames the session lost, how many of them the kernel dropped because
  the socket buffer was full, the CPU it used, the longest garbage collection pause, and the event-loop lag: how late
  a 2 ms timer on the event loop fires (99th percentile and worst). The event loop is the GUI thread in the
  application, so the lag is how long the GUI would freeze.
- **Transmit timing**: a 10 ms periodic frame with software timing and with the kernel's broadcast manager
  (`hardware=True`), on an idle bus and while receiving 5 000 frames/s. `candump` timestamps the frames in the
  kernel, independently of CANExplorer, and the tool reports the period, jitter, 99th percentile error, late frames
  and drift.
- **Reply latency**: `cangen` sends a request every 20 ms; a message listener of the session answers each with one
  frame, as an ISO-TP client answers a first frame with a flow control. `candump` timestamps both in the kernel;
  the tool reports the time from request to answer (median, 99th percentile, worst), idle and under 5 000 and 20 000
  frames/s of background traffic.

`vcan` has no bitrate and no arbitration, so the results are CANExplorer's software limits, not an adapter's. A
fully loaded 1 Mbit/s classic CAN bus carries about 8 000 to 9 000 frames/s.

#### Results

On a laptop (Intel Core Ultra 5 226V, Linux 7.0, Python 3.12), one channel, no decoder, 3 s per step:

| Frames/s | Lost (by the kernel) | CPU   | Event-loop lag p99 |
|---------:|---------------------:|------:|-------------------:|
| 10 000   | 0 %                  | 31 %  | 1.7 ms             |
| 20 000   | 0 %                  | 36 %  | 1.6 ms             |
| 50 000   | 0 %                  | 63 %  | 4.2 ms             |
| 100 000  | 0 %                  | 77 %  | 4.9 ms             |
| 200 000  | 0 %                  | 107 % | 12.7 ms            |
| as fast as possible (1.16 M/s) | 82 %, all by the kernel | 37 % | 17.6 ms |

No frames are lost up to 200 000 frames/s, more than twenty fully loaded 1 Mbit/s buses. Every lost frame is
counted, as dropped by the kernel. Over 20 s per rate, two runs each:

| Python | 50 000/s | 100 000/s | 200 000/s |
|--------|---------:|----------:|----------:|
| 3.12   | 0 %, 0 % | 0 %, 0 %  | 0 %, 0 %  |
| 3.14.4 | 0 %, 0 % | 0 %, 0 %  | 0.01 %, 0 % |

With J1939 and DBC decoding and 29-bit identifiers no frames are lost up to 100 000 frames/s (75 % of a core).

Before the batch pipeline (one object per frame on the event loop, python-can's receive, the kernel's default
socket buffer) frames were lost from 50 000 frames/s on (3.1 %, 19 % at 100 000, 31 % at 200 000), 44 % with J1939
and DBC at 50 000, and the session needed 51 % of a core at 10 000 frames/s.

| Reply latency | Background | Median  | 99th percentile | Worst    |
|---------------|-----------:|--------:|----------------:|---------:|
| Now           | idle       | 0.98 ms | 1.56 ms         | 1.62 ms  |
| Now           | 5 000 fps  | 1.00 ms | 1.76 ms         | 1.87 ms  |
| Now           | 20 000 fps | 1.15 ms | 3.02 ms         | 17.4 ms  |
| Before        | idle       | 0.49 ms | 1.44 ms         | 2.32 ms  |
| Before        | 5 000 fps  | 0.26 ms | 1.13 ms         | 2.52 ms  |
| Before        | 20 000 fps | 0.21 ms | 4.62 ms         | 8.87 ms  |

Under load the readers gather a millisecond of frames before handing them on (`PACE` in `core/bus/socketcan_reader.py`
and `core/bus/session.py`): that costs up to a millisecond of reply latency and saves a fifth to a quarter of the CPU at moderate
rates. Idle figures vary by about half a millisecond from run to run, as the CPU wakes from its idle states.

| 10 ms periodic transmit | Background | Jitter σ | Longest interval | 99th percentile error |
|-------------------------|-----------:|---------:|-----------------:|----------------------:|
| Software                | idle       | 0.79 ms  | 13.4 ms          | 1.86 ms               |
| Software                | 5 000 fps  | 0.21 ms  | 12.9 ms          | 0.81 ms               |
| Kernel (`hardware=True`)| idle       | 0.03 ms  | 10.2 ms          | 0.16 ms               |
| Kernel (`hardware=True`)| 5 000 fps  | 0.01 ms  | 10.1 ms          | 0.04 ms               |

(Transmit timing measured before the batch pipeline.) The kernel-timed transmission is far more regular, but its
period runs slightly long, by up to 0.04 ms per period (37 ms over 10 s), more on an idle CPU. This drift is the
kernel's, not CANExplorer's.

#### Trace stores compared

Measured before the batch pipeline (receive only, same laptop, one channel, no decoder, 3 s per step, two runs per
row). On Python 3.14 full collections cannot be deferred, so `--no-gc-control` on 3.12 shows the same situation:

| Python, GC                 | Store   | Lost at 10 000/s | Lost at 20 000/s | Longest GC (10–100k/s) |
|----------------------------|---------|-----------------:|-----------------:|-----------------------:|
| 3.12, deferred (default)   | objects | 0 %, 0 %         | 0 %, 0.18 %      | ≤ 2.1 ms               |
| 3.12, deferred (default)   | columns | 0 %, 0 %         | 0 %, 0.04 %      | ≤ 3.1 ms               |
| 3.12, `--no-gc-control`    | objects | 0.59 %, 0.47 %   | 1.97 %, 1.09 %   | 36–94 ms               |
| 3.12, `--no-gc-control`    | columns | 0 %, 0 %         | 0 %, 0 %         | ≤ 3.5 ms               |
| 3.14.4 (automatic)         | objects | 0 %, 0 %         | 0.33 %, 0.92 %   | 20–71 ms               |
| 3.14.4 (automatic)         | columns | 0 %, 0 %         | 0.02 %, 0.04 %   | ≤ 3.8 ms               |

With frame objects, automatic full collections pause for 20 to 94 ms and lose frames; with columns the trace no
longer counts for the collector and pauses stay below 4 ms on every version. That is why the columns are the
default.

## Documentation

The documentation is built with [MkDocs](https://www.mkdocs.org/) and [Material for MkDocs](https://squidfunk.github.io/mkdocs-material/);
the scripting API reference is generated from the docstrings with [mkdocstrings](https://mkdocstrings.github.io/).

```bash
uv run --group docs mkdocs serve           # Live preview on http://127.0.0.1:8000
uv run --group docs mkdocs build --strict  # Build into site/, failing on warnings such as broken links
```

The screenshots in `docs/assets/screenshots` are generated by driving the application with simulated buses:

```bash
QT_QPA_PLATFORM=offscreen uv run python tools/docs_screenshots.py
```
