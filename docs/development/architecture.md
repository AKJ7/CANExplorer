# Architecture

CANExplorer has three layers:

| Layer | Package | Depends on Qt |
|---|---|---|
| Core: sources, sessions, storage, decoding, protocols, diagnostics | `can_explorer/core` | no |
| Scripting: simulation nodes and their runtime | `can_explorer/scripting` | no |
| GUI adapters: models and controllers exposed to QML | `can_explorer/gui` | yes |
| User interface | `can_explorer/gui/qt` (QML) | yes |

The core is plain asyncio and is tested without Qt. Qt and asyncio share one event loop through
[qasync](https://github.com/CabbageDevelopment/qasync) (`can_explorer/__main__.py`), so coroutines, timers and Qt
signals all run on the GUI thread.

## Receive pipeline

```mermaid
flowchart LR
    sock[SocketCAN socket] -->|reader thread, recvmsg into columns| bridge[ThreadBridge]
    vendor[ZLG / Toomoss driver arrays] -->|BatchReader thread| bridge
    bus[Other python-can buses] -->|notifier thread| bridge
    file[Log file reader thread] --> bridge
    bridge -->|batches| session[BusSession, event loop]
    session --> trace[Trace store]
    session --> stats[IdStatistics / BusStatistics]
    session --> signals[SignalTracker]
    session -->|own thread| recorder[Recorder]
    session --> listeners[Message listeners, filtered by identifier]
    trace -->|every 33 ms| models[Trace and overview models] --> qml[QML views]
```

- **Batches** (`core/bus/frame_batch.py`): the pipeline works on `FrameBatch`es, frames as numpy columns (timestamp,
  identifier, flags, DLC, length, data, channel). A batch made of python-can messages keeps them and builds its
  columns only when something asks for them; a batch read straight into columns builds `can.Message` objects only
  for the frames a consumer asks for.
- **Sources** (`core/bus/sources.py`): `LiveSource` reads SocketCAN with `SocketCanReader` (`core/bus/socketcan_reader.py`):
  it takes the socket python-can opened, waits once, drains everything queued with non-blocking `recvmsg` calls and
  decodes the raw `can_frame` structures of the whole batch with numpy, interpreting them exactly as python-can does.
  Our own backends that read arrays of frames from their driver (ZLG, Toomoss) offer `recv_batch` and are read by a
  `BatchReader` (`core/bus/batch_reader.py`); every other bus is read in python-can's notifier thread. `FileSource` reads
  a log file in a worker thread. All hand their batches to the event loop through a `ThreadBridge`, which wakes the
  loop once per batch. The readers pause 1 ms after reading few frames, so under steady traffic they read a
  millisecond of frames at once instead of waking for every frame; the first frame after a quiet moment is read at
  once. On SocketCAN the session asks for an 8 MB socket receive buffer (the kernel caps it at
  `net.core.rmem_max`) and polls the kernel's count of dropped frames (`SO_MEMINFO`, `core/bus/socket_tuning.py`).
- **BusSession** (`core/bus/session.py`) applies each batch on the event loop: the protocol decoder describes the frames
  (stateful, hence in arrival order; without a protocol decoder only error frames are looked at), then the trace,
  the per-identifier and bus statistics and the tracked signals are updated once per batch with numpy. Batches of
  up to 32 frames are handled frame by frame instead, where numpy's cost per call outweighs its speed. Message
  listeners can ask for frames of some identifiers or for error frames only (`add_message_listener(callback,
  ids=..., error_frames=...)`); frames nobody asked for never become `can.Message` objects. Batch listeners
  (`add_batch_listener`) get the batches themselves, e.g. the security monitor, which narrows the frames down with
  numpy. The recorder writes on its own thread. After a small batch from python-can's notifier the session waits
  1 ms before the next, for the same reason as the readers.
- **No worker thread for the per-frame work.** A session thread that converted and described the frames off the
  event loop was measured and rejected: under the GIL it cost more CPU (68 % instead of 45 % of a core at 10 000
  frames/s) and lengthened the event loop's waits, because every handover between Python threads costs and the loop
  waits for the GIL while another thread works. Less work per frame on one thread helps more than moving it.
- **Decoding** (`core/databases/decoding.py`): the protocol decoder describes every frame on arrival; signal databases are
  stateless, so frames are only decoded with them when displayed, and the result is cached in the frame.
- **GUI adapters** (`gui/connection_manager.py`, `gui/models.py`): a `CanConnection` per connection reads the counts,
  the visible rows and the changed overview rows on a timer (33 ms by default); it never handles single frames.
- **Garbage collection** (`core/bus/gc_control.py`): while a session is open, Python's automatic full collections are
  suspended. A full collection walks every object and stops all threads, long enough for the kernel's socket buffer
  to overflow. `CaptureGc` runs the full collection itself when all buses together are below 500 frames/s, at most
  once a minute, or after 30 minutes regardless. Python 3.14's incremental collector ignores the generation 2
  threshold, so there `CaptureGc` stays inactive.
- **Columnar trace** (`core/trace/trace_columns.py`, used by every session): `ColumnarTraceStore` keeps a session's
  frames in three tiers, with no Python object per frame (one object per frame, `core/trace/trace_store.py`, took ~320
  bytes and remains for benchmarks):
  - *hot rows* of 24 bytes (timestamp, identifier, flags, DLC, channel, 8 data bytes; the length follows from the
    DLC by python-can's rules). Payloads over 8 bytes, and frames whose length does not follow from their DLC, go
    into a byte ring (the *arena*) whose offset the row holds. Descriptions are a 4-byte index into a table of
    distinct texts, compacted when it outgrows the rows;
  - *compressed chunks* of up to 65 536 frames in memory, up to the memory budget: each column transformed to
    compress well (timestamps as differences of their bit patterns, so they come back exactly; identifiers through
    a dictionary; data bytes grouped by position) and compressed with zlib on a background thread (zlib releases the
    GIL). Each chunk has an index part (identifier codes, flags) compressed separately, plus its distinct
    identifiers and the OR of its flags: filters skip chunks that cannot match and read only the index of the
    others;
  - *disk*: chunks beyond the budget, written as they are to temporary files of 64 chunks, up to the history limit.
  `split_budget` divides the *trace memory* preference: an eighth for hot rows, the rest for chunks. Batches are
  written with slices; single frames are staged as objects and written in blocks of 1024. Reads turn frames back
  into `Frame` objects, cached per page of 256, so a frame on screen keeps its identity and its decoded-signal
  cache; `batch(start, end)` and `columns(start, end)` read frames as columns for consumers that do not need
  objects (the multi-bus view, the MCP server's analyses).
- **One copy of the trace**: the multi-bus view (`gui/multibus.py`) keeps a `MergedStore`, an index of
  (connection, frame number) pairs ordered by time with the identifier and flags for filtering (15 bytes a row),
  and reads the frames from the connections' own traces when they are shown. The MCP server finds recent frames
  in the trace's columns and builds only those it returns; its analyses read a FrameBatch
  (`reverse/analysis.py:collect_batch`) instead of a message per frame.
- **Per-identifier statistics** (`core/trace/store.py`): `IdStatistics` keeps the overview's table in numpy arrays, one
  slot per (identifier, extended, direction): count, cycle time, the last frame's columns and the previous data,
  about 200 bytes an identifier (an object per entry took ~1.5 KB). `entries` is a mapping view; `IdEntry.last`
  builds the `Frame` when asked for and caches the most recent 2 048, so rows on screen keep their identity. At
  most 65 536 identifiers are kept; frames of further ones are counted in `other_frames` (the overview's *Other*
  row), so random identifiers cannot grow the memory without bound. Batches update the arrays with numpy; single
  frames are queued and applied in blocks of 1 024, or before anything reads the table.
- **Signal series** (`core/databases/signals.py`): the plotted values are two numpy arrays per signal, 16 bytes per point
  (Python lists of floats took 64).

`tools/benchmark.py` measures the pipeline (about 750 000 frames per second without decoding, 600 000 with J1939
and DBC decoding, on a laptop) and the memory of a long capture. `tools/benchmark_socketcan.py` measures the whole
path through SocketCAN, the event loop's lag and the time a listener takes to answer a frame: on a laptop (Intel
Core Ultra 5 226V) no frames are lost up to 200 000 frames/s for 20 s, more than twenty fully loaded 1 Mbit/s buses
([Building and testing](building.md#end-to-end-on-socketcan)).

## Modules

| Module | Purpose |
|---|---|
| `core/bus/frames.py` | `Frame`, hex parsing and formatting |
| `core/trace/filters.py` | Display filter syntax |
| `core/trace/store.py` | Trace ring buffer and per-identifier statistics |
| `core/analysis/busstats.py` | Frame rates and bus load |
| `core/databases/signals.py` | Time series of tracked signals and bit fields |
| `core/databases/database_io.py`, `core/databases/dbf.py` | Loading, saving and converting signal databases; BUSMASTER DBF |
| `core/databases/database_editor.py`, `core/lin/ldf_editor.py`, `core/lin/ldf_writer.py` | Editing CAN databases and LDF files; writing LDF files |
| `core/databases/decoding.py`, `core/lin/ldf.py` | Signal decoding with cantools databases and LDF files |
| `core/protocols/` | Passive ISO-TP, J1939 and CANopen decoders |
| `core/lin/lin.py`, `core/lin/lin_tp.py`, `core/lin/lin_schedule.py` | LIN frames and decoder, LIN transport client, LIN master |
| `core/diagnostics/isotp_client.py`, `core/diagnostics/uds.py` | Active ISO-TP client and UDS client and decoder |
| `core/diagnostics/flashing.py` | Intel HEX, S-record and binary images; UDS download sequence |
| `core/diagnostics/uds_scan.py` | Interactive UDS discovery: service, DID, subfunction and routine scans and a one-byte sweep over a UDS transport, with the answers classified |
| `core/diagnostics/uds_fuzz.py` | UDS mutation fuzzing: mutated requests from seeds or random ones, with a periodic liveness check that detects the ECU hanging or crashing |
| `core/calibration/can_command.py` | Request/response over a CAN session for command protocols (XCP, CCP) |
| `core/calibration/xcp.py`, `core/calibration/ccp.py` | XCP and CCP masters (memory access, seed & key, pages, checksum, DAQ; XCP also static DAQ, STIM and programming); `core/calibration/ccp.py` also its simulated slave |
| `core/calibration/xcp_flash.py` | Flash programming over XCP: the erase, program, verify and reset sequence for an image |
| `core/calibration/xcp_protocol.py`, `core/calibration/xcp_slave.py`, `core/calibration/xcp_ethernet.py` | XCP packet codes and checksums, the simulated XCP slave, XCP on UDP/TCP |
| `core/calibration/a2l.py`, `core/calibration/calibration.py`, `core/calibration/calibration_session.py` | A2L reader (variables, layouts, conversions, IF_DATA), reading/writing values by name and datasets (JSON, DCM), the session of the MCP `xcp_*` tools |
| `core/calibration/a2l.py` | A minimal A2L (ASAM MCD-2 MC) reader: measurements and scalar characteristics with address, data type and linear conversion |
| `core/ethernet/someip.py` | SOME/IP and SOME/IP-SD parsing, and a UDP monitor tracking discovered services |
| `core/ethernet/someip_serialization.py`, `core/ethernet/someip_fibex.py` | SOME/IP payload serialization (type model and deserializer) and a FIBEX reader that builds it |
| `core/diagnostics/doip.py` | Diagnostics over IP (ISO 13400-2): vehicle discovery, entity status and power mode over UDP; the tester's TCP connection with routing activation and alive checks; the UDS transport per target address; the simulated DoIP entity |
| `core/networks/j1939_tools.py` | J1939 NAME, DM1/DM2, transport reassembly, network tracking and sending with BAM or RTS/CTS |
| `core/networks/canopen_tools.py` | EDS/DCF object dictionaries, SDO client, NMT, PDO mappings, network tracking, simulated node |
| `core/bench/physical_io.py` | Digital lines and analogue inputs: aio_usb (pyusb) and simulated devices, polled on a worker thread |
| `core/hil/variables.py`, `core/hil/bindings.py` | Declared simulation variables (types, units, ranges, `.vsysvar` import) and bindings between variables, signals and I/O channels; `ScriptRuntime` owns the binding engine |
| `core/hil/io.py`, `core/hil/io_manager.py`, `core/hil/io_*.py`, `gui/hil_io.py` | HIL I/O devices (simulated, aio_usb, NI-DAQmx, LabJack, Modbus TCP): channel kinds and checks, one worker thread per device, force and safe state; the HIL I/O tool |
| `core/interfaces/gvret.py` | `GvretBus`, the python-can interface for GVRET devices (SavvyCAN protocol) |
| `core/interfaces/panda_usb.py` | `PandaBus`, the python-can interface for comma.ai pandas on USB (CAN and CAN FD) |
| `core/interfaces/lin_adapter.py` | `LinAdapterBus`, the base of the LIN adapter interfaces: master/slave, sllin-convention frames |
| `core/interfaces/plin.py`, `core/interfaces/kvaser_lin.py`, `core/interfaces/vector_lin.py` | The LIN adapter interfaces for PEAK (PLIN-API), Kvaser (LINlib) and Vector (XL Driver Library) |
| `core/interfaces/panda_udp.py` | `PandaUdpBus`, the receive-only python-can interface for the WiFi UDP stream of a comma.ai panda |
| `core/interfaces/j2534.py`, `core/interfaces/j2534_driver.py`, `core/interfaces/j2534_bridge.py` | `J2534Bus`, the python-can interface for J2534 pass-thru drivers: registry lookup and DLL architecture check; the ctypes driver calls (standard library only); the 32-bit bridge process that runs them for 32-bit drivers, over JSON lines on stdin/stdout |
| `core/interfaces/elm327.py` | `Elm327Bus`, the python-can interface for ELM327 and OBDLink OBD adapters (text commands, monitoring on a worker thread) |
| `core/networks/ethercat.py` | EtherCAT master for CoE: SOEM (pysoem) and simulated backends on a worker thread, states, SDO, SDO information, PDO assignment |
| `core/bench/mqtt.py`, `gui/mqtt.py` | MQTT bridge of a bus (aiomqtt on a thread of its own): signals, frames and status out, allow-listed send requests in; the connection's MQTT controller |
| `core/logs/compare.py` | Comparing two recordings |
| `core/bench/gateway.py` | Bus gateway: forwarding rules between sessions, with filtering, identifier rewriting, rate limiting and an echo guard |
| `core/reverse/reactions.py` | Reverse engineering: baseline-vs-action diffing (Capture reaction) |
| `core/reverse/timeline.py` | Reverse engineering: the frames of one identifier over time, for the Bits-tab replay scrubber |
| `core/reverse/` | Reverse engineering: bit fields (`fields.py`), bit and byte statistics with the notch (`bitstats.py`), checksum detection (`checksums.py`), the automatic analysis of fields, their kinds and multiplexers (`analysis.py`), correlation with reference signals (`reference.py`) and OBD-II polling (`obd.py`), grouping fields that carry the same signal (`related.py`), event markers (`markers.py`), synthetic traffic with known signals and scoring of found fields (`synthetic.py`) |
| `core/analysis/bushealth.py` | Error frame decoding, error states and the bus health history |
| `core/app/updates.py`, `gui/updates.py` | Finding, downloading, verifying and installing new releases from GitHub |
| `core/interfaces/remote.py` | `RemoteBus`, the python-can interface for buses shared by `can-server` |
| `core/diagnostics/diagnostic_description.py`, `core/diagnostics/odx.py` | ECU diagnostic descriptions: CANdelaStudio CDD; ASAM ODX and packaged ODX (PDX) |
| `core/trace/trace_store.py` | Trace frames in memory and in temporary files on disk, by absolute index |
| `core/trace/trace_columns.py` | The trace store of every session: rows, compressed chunks in memory, chunk files on disk |
| `core/bus/frame_batch.py` | `FrameBatch`: a batch of frames as numpy columns, with python-can messages built on demand |
| `core/bus/socketcan_reader.py`, `core/bus/batch_reader.py`, `core/bus/socket_tuning.py` | Receiving SocketCAN and driver arrays straight into columns; socket receive buffer size and the kernel's drop count |
| `core/trace/conditions.py`, `core/logs/recording.py` | Conditions on frames; split and triggered recordings |
| `core/bench/simulation.py` | Simulated UDS ECU and LIN slaves (tests, demos) |
| `scripting/` | Simulation node API and runtime |
| `gui/connection_manager.py` | Connections, preferences and channel detection for QML |
| `gui/models.py` | Trace (a paged view of the trace store) and overview table models |
| `gui/trace_tools.py`, `gui/workspace.py` | Trace search and bookmarks; workspace files |
| `gui/diagnostics.py`, `gui/simulation.py` | Diagnostics and simulation controllers, panel bridge |
| `gui/flashing.py`, `gui/j1939.py`, `gui/canopen.py`, `gui/uds_scan.py`, `gui/xcp.py` | Flashing, J1939, CANopen, UDS discovery and XCP/CCP measurement & calibration controllers of a connection |
| `gui/database_editor.py`, `gui/compare.py`, `gui/multibus.py`, `gui/ethercat.py`, `gui/physical_io.py`, `gui/doip.py`, `gui/gateway.py` | Database editor, recording comparison, multi-bus trace, EtherCAT, Physical I/O, DoIP and bus gateway tools (the DoIP tool reuses the diagnostics and flashing controllers with its own transport) |
| `gui/bushealth.py` | Bus health page of a connection |
| `gui/reverse.py`, `gui/reverse_tools.py` | Reverse engineering page of a connection; its analysis, reference and marker tools (run in a worker thread) |
| `gui/translations.py` | Translations from Qt Linguist files |
| `gui/file_picker.py`, `core/app/file_dialog_filters.py` | File open/save dialogs of the QML views (the `FileChooser` QML type, shown with QtWidgets' `QFileDialog`); the default suffix of a name filter |
| `gui/plot_view.py`, `gui/signal_plot.py` | Time range, cursors and charts of the signal plots; plot item (QQuickPaintedItem) |
| `gui/app_state.py` | Persistent settings (QSettings) |
| `gui/qt/CanExplorer/` | QML views, dialogs and dashboard components; `Theme.qml` holds the colours of the themes, `GlassPanel.qml` the frosted glass of dialogs, menus and popups |
| `gui/qt/CanExplorerStyle/` | Qt Quick Controls style drawing buttons, inputs, dialogs, menus etc. with the theme colours (Fusion for the rest) |
| `build_info.py` | The running build: version, commit, build date and packaging backend |
| `core/interfaces/channel_detection.py` | Channel detection of every python-can backend, with the outcome of each (found, none, unavailable, unsupported, error, timeout) and a retry alone of those that failed |
| `core/interfaces/interface_check.py` | `canexplorer --check-interfaces`: loads CANExplorer's python-can interfaces, gs_usb, CANalyst-II and libusb, and reports each; run on every release bundle |
| `core/interfaces/usb_backend.py` | The libusb library for pyusb (from `libusb-package`, bundled in the installers), also for gs_usb and CANalyst-II, which look it up themselves |
| `core/security/e2e_check.py` | Live AUTOSAR E2E checks (profiles 2, 5, 22) of signal PDUs, configured from the E2E protections of an ARXML |
| `core/security/keystore.py` | The security manager's encrypted key store (scrypt and AES-256-GCM): SecOC keys, TLS certificates, IPsec/MACsec associations |
| `core/security/secoc.py`, `core/security/secoc_check.py` | SecOC primitives (CMAC/AES); live checks and securing of the secured PDUs of an ARXML, with freshness value managers |
| `core/security/tls.py` | TLS client contexts for DoIP from key store entries |
| `core/security/packet_decryption.py` | Decrypting IPsec ESP and MACsec frames of an Ethernet capture |
| `gui/security.py` | The Security Manager: the key store and the SecOC verifiers, packet decryptor and TLS contexts handed to the other tools |
| `sys/system_report.py` | The system report for bug reports (versions, Qt setup, channel detection, crash report) |
| `sys/config.py`, `sys/environment.py`, `sys/crash_log.py` | Application settings; clean-up of snap environments; crash reports (`faulthandler` writing to a per-user file, kept when the run crashed) |
| `can_server/` | `can-server`: shares local CAN interfaces over WebSocket |
| `can_explorer/mcp/` | `can-mcp`: exposes a bus to an agent over the Model Context Protocol (`service.py` the logic, `server.py` the MCP tools) |
