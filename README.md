<p align="center"><img src="https://raw.githubusercontent.com/AKJ7/CANExplorer/develop/docs/assets/logo-banner.png" alt="CANExplorer logo" width="360"></p>

<h1 align="center">CANExplorer</h1>

<p align="center">
  CANBus monitoring for the modern man!
</p>

<p align="center">
  <a href="https://github.com/AKJ7/CANExplorer/actions/workflows/build.yaml"><img src="https://github.com/AKJ7/CANExplorer/actions/workflows/build.yaml/badge.svg?branch=develop" alt="Build"></a>
  <a href="https://github.com/AKJ7/CANExplorer/actions/workflows/docs.yaml"><img src="https://github.com/AKJ7/CANExplorer/actions/workflows/docs.yaml/badge.svg?branch=develop" alt="Docs"></a>
  <a href="https://github.com/AKJ7/CANExplorer/releases/latest"><img src="https://img.shields.io/github/v/release/AKJ7/CANExplorer" alt="Latest release"></a>
  <a href="https://pypi.org/project/canexplorer-full/"><img src="https://img.shields.io/pypi/v/canexplorer-full" alt="PyPI"></a>
  <a href="https://github.com/AKJ7/CANExplorer/releases"><img src="https://img.shields.io/github/downloads/AKJ7/CANExplorer/total" alt="Downloads"></a>
  <a href="https://snapcraft.io/canexplorer"><img src="https://snapcraft.io/canexplorer/badge.svg" alt="Snap"></a>
  <a href="https://apps.microsoft.com/detail/9P33J42GFBJR"><img src="https://img.shields.io/badge/Microsoft%20Store-Get%20it-0078D4?logo=microsoft&logoColor=white" alt="Microsoft Store"></a>
  <br>
  <img src="https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue" alt="Python 3.10–3.14">
  <img src="https://img.shields.io/badge/platform-Linux%20%7C%20Windows%20%7C%20macOS-lightgrey" alt="Platforms">
  <a href="https://github.com/AKJ7/CANExplorer/blob/develop/LICENSE.md"><img src="https://img.shields.io/github/license/AKJ7/CANExplorer" alt="License: MIT"></a>
  <a href="https://github.com/astral-sh/ruff"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff"></a>
  <a href="https://github.com/AKJ7/CANExplorer/stargazers"><img src="https://img.shields.io/github/stars/AKJ7/CANExplorer?style=flat" alt="Stars"></a>
</p>

<p align="center">
  Monitor, analyse, diagnose, simulate and test <b>CAN</b>, <b>CAN FD</b>, <b>CAN XL</b> and <b>LIN</b> buses —
  on Linux, Windows and macOS, with any adapter python-can supports, or without hardware on a virtual bus.
</p>

<p align="center">
  <a href="https://akj7.github.io/CANExplorer/">Documentation</a> ·
  <a href="https://akj7.github.io/CANExplorer/getting-started/quick-start/">Quick start</a> ·
  <a href="https://github.com/AKJ7/CANExplorer/releases">Downloads</a> ·
  <a href="https://github.com/AKJ7/CANExplorer/blob/develop/CHANGELOG.md">Changelog</a>
</p>

![CANExplorer dashboard](https://raw.githubusercontent.com/AKJ7/CANExplorer/develop/docs/assets/screenshots/dashboard.png)

## Features

**Monitoring and analysis**
- Live view of any [python-can](https://python-can.readthedocs.io/) interface: SocketCAN, PCAN, Vector, Kvaser,
  gs_usb, slcan and other serial adapters, virtual buses; CAN FD with a separate data bitrate, bit rate switch and
  error state indicator; channel detection. Not sure which adapter to buy? See
  [which adapter do I pick](https://akj7.github.io/CANExplorer/user-guide/adapters/)
- CAN XL on Linux SocketCAN: CAN XL frames received and sent next to CAN CC and CAN FD ones, shown in the trace and
  the overview with their priority, VCID and SDU type, and read from and written to candump logs and pcap captures
- Dashboard with frame rates, bus load, error frames, bus activity, traffic breakdown, the busiest identifiers and
  pinned signal or identifier tiles (gauges, numbers, sparklines)
- Trace and per-identifier overview (cycle times, changed bytes highlighted, sortable columns), display filters
  such as `100-1FF !123 ext rx fd`, search by text, data pattern or signal condition, and bookmarks
- Millions of frames per session: older frames are paged to disk
- Bus health: error state timeline, error frames, TEC/REC and bus load over up to an hour
- Remote buses: `can-server` shares the interfaces of e.g. a Raspberry Pi in a vehicle over the network
- MQTT: publish decoded signals (and frames) to a broker for dashboards and home automation, from the application or
  `can-server`, and optionally send frames requested over MQTT (from source: the `mqtt` extra)
- MCP: `can-mcp` exposes a bus to an AI agent over the Model Context Protocol — inspect identifiers, decode frames
  and protocols, run the reverse-engineering analysis, correlate fields, promote results to a DBC, read trouble
  codes over OBD-II/UDS, and optionally transmit; as tools, resources and prompts, behind permission tiers
- Agent skill: a Claude Code plugin teaches an agent the reverse-engineering workflow over `can-mcp`
  (`/plugin marketplace add AKJ7/CANExplorer`, then `/plugin install canexplorer@canexplorer`)
- Signal plots with zoom and pan over the whole buffer, two cursors with values and statistics, several signals per
  chart, the values under the mouse when hovering and CSV export; a state tracker below them shows value-table and bit signals, variables, conditions, error
  frames and diagnostic requests as a timing diagram
- Reverse engineering: bit and byte statistics per identifier and a notch; automatic detection of checksums,
  counters, multiplexers and values; matching fields to database signals, CSV/GPS logs or polled OBD-II values;
  grouping fields that carry the same signal across messages; event markers; frame-interval (Δt) and per-byte
  timing graphs; and bit fields to plot without a database or add to one
- Security analysis for authorised testing: passive cryptanalysis of payloads (randomness tests, MAC and
  keystream-reuse detection), recovery of SecOC and AUTOSAR E2E layouts, seed/key algorithm recovery from captured
  UDS SecurityAccess exchanges, gateway security analysis (topology, filtering, authentication and bypass patterns)
  with compliance and responsible-disclosure reports and a DBC of the findings, a security dashboard, and active
  bench tests with safety rails; OEM right-to-repair token providers for legitimate diagnostic access

**Recording and replay**
- ASC, BLF, CSV, candump LOG, PEAK TRC, SQLite, ASAM MF4 and gzip compressed text logs
- Splitting into numbered files by size or time, and triggered recording with conditions such as
  `EngineData.EngineSpeed > 6000`, keeping the time before and after the event
- Replay at 0.25× to 10× or as fast as possible, with pause and jumping to any position
- Breakpoints and single stepping in replays (also onto a bus): pause after a frame (identifiers and a data pattern
  such as `02 10 ??`), when a signal condition like `EngineData.EngineSpeed > 3000` becomes true, or at a time
- Camera video and GPS map in step with recordings: record a camera next to the log, attach a GPX/NMEA track, and
  replay the bus, the video and the position on a map together
- Replay of a recording onto a real bus, filtered and repeated
- Several buses on one timeline, and simulated gateways forwarding frames between them
- Comparison of two recordings: identifiers only in one of them, changed cycle times and payloads, and signal
  values, aligned by time, by a trigger identifier or by frame sequence

**Signal databases**
- Vector DBC, BUSMASTER DBF, AUTOSAR ARXML (including container PDUs), Kayak KCD, PCAN SYM and LIN LDF
- AUTOSAR E2E (profiles 2, 5, 22) and SecOC of the PDUs of an ARXML checked live in the trace
- Database editor for CAN and LIN databases (frames, signals, nodes, encodings, schedule tables) with a bit layout
  view and consistency checks, and conversion between the formats

**Diagnostics and protocols**
- UDS over ISO-TP and the LIN transport layer: sessions, reset, data identifiers, security access with your own
  seed/key algorithm, DTCs, routines; CANdelaStudio CDD and ASAM ODX/PDX descriptions for named and decoded identifiers
- OBD-II (SAE J1979): a dedicated page for the standard emissions diagnostics — scan for supported values, watch
  them live, read and clear trouble codes, and read the VIN
- ECU flashing over UDS (RequestDownload/TransferData) from Intel HEX, S-record or binary files, with progress
- DoIP (Diagnostics over IP, ISO 13400-2): finds DoIP entities, connects with routing activation (optionally over
  TLS) and runs diagnostics and flashing over Ethernet; a simulated entity works without a vehicle
- SOME/IP over automotive Ethernet: listens on UDP, discovers the services offered through SOME/IP-SD and shows the
  decoded messages; load a FIBEX or ARXML file to deserialize the payloads into named signals; E2E checks of
  protected methods and events (profiles 4, 6, 7)
- FlexRay: frames decoded with a FIBEX or ARXML cluster (PDUs with update bits, multiplexing), from a simulation,
  pcap, Vector BLF/ASC logs, or Vector and Intrepid interfaces (experimental) watching the bus or taking part and
  sending; checked against the schedule (missing, mistimed, A/B mismatches) and the bus health, signals plotted
- Automotive Ethernet capture: open a pcap/pcapng file (or capture live on Linux, macOS and Windows), dissect each
  packet field by field, and decode the stack (Ethernet, VLAN, 802.1CB R-TAG, IPv4/IPv6, ARP, ICMP, IGMP/MLD,
  UDP/TCP) and the protocols on top — SOME/IP, DoIP, gPTP, LLDP, the SRP/TSN control protocols (MVRP/MSRP/MMRP),
  MACsec and its key agreement (EAPOL-MKA), IPsec, TLS, DHCP/DNS/mDNS and UDP-NM, and AVTP (IEEE 1722):
  audio/video streams, and CAN, LIN and FlexRay tunnelled over Ethernet via ACF (exportable as a CAN log); IPsec,
  MACsec and TLS are decrypted with keys from the security manager
- UDS discovery: scan an ECU for the services, data identifiers, subfunctions and routines it exposes, classifying
  the answers, for reverse engineering diagnostics; and fuzz it with mutated requests, detecting hangs and crashes
- Bus gateway: forward frames between two connections with filtering, identifier rewriting and rate limiting
- Security manager: a password-protected key store for SecOC keys, TLS certificates, IPsec/MACsec keys, seed/key
  algorithms and UDS authentication and secured data keys — SecOC secured PDUs of an ARXML verified in the trace and
  secured when sent (restbus, transmit, test scripts, with replay and forgery tests; AUTOSAR trip/reset freshness
  values), DoIP over mutual TLS, UDS Authentication (0x29) by certificate exchange or challenge-response, UDS
  SecuredDataTransmission (0x84) with signed/encrypted envelopes and anti-replay counters, IPsec ESP, MACsec and TLS
  (with a key log) in Ethernet captures decrypted and decoded, security events for buses and captures, security
  access tests (seed quality, lockout), revocation lists, an HMAC-chained audit log, key bundles, test certificates
  and the OS keychain; security profiles and key servers supply manufacturer keys, seed/key and signatures without
  keeping the secrets on this computer
- XCP (CAN, CAN FD, Ethernet) and CCP measurement and calibration: measurements polled or by DAQ and plotted,
  calibration values, curves and maps by name from an A2L file, seed & key, calibration pages, checksums and
  datasets (JSON, DCM, CDFX), XCP STIM and flash programming, with simulated slaves for trying it without hardware;
  offline calibration of an Intel HEX, S-record or binary image with its A2L, without an ECU
- GMLAN (GMW3110) diagnostics for GM/Opel vehicles — data identifiers, modes, security access and trouble codes —
  over CAN, including single-wire (SWCAN, 33.3 kbit/s) buses; a simulated ECU works without hardware
- GM Class 2 (SAE J1850 VPW) for the pre-CAN GM vehicles of 1996–2007 (e.g. the 99–06 P01/P59 PCMs): monitor the
  10.4 kbit/s single-wire bus and run SAE J1979 diagnostics (PIDs, VIN, trouble codes) through an ELM327/OBDLink
  adapter; a simulated ECU works without hardware
- K-Line (ISO 9141-2 / ISO 14230 KWP2000) for the non-CAN OBD-II vehicles of roughly 1996–2008: monitor the
  10.4 kbit/s diagnostic bus through an ELM327/OBDLink adapter, with the service payloads decoded in the trace
- VW TP 2.0 and KWP2000 for Volkswagen-group vehicles (VW, Audi, Seat, Škoda) of roughly 2000–2011: open a
  channel to a module, scan for the modules on the bus, read measuring blocks once or live, edit coding records
  field by field (read back, with the previous coding kept as a backup), security access and raw requests — module
  names, scaling and coding layouts come from label files you supply; KWP2000 also over ISO-TP and K-Line, UDS
  coding records, and VW KW1281 on K-Line through a plain KKL cable (experimental)
- J1708: a live capture of the 9600-baud serial bus of older heavy trucks through a USB RS-485/J1708 adapter,
  decoded as J1587 in the trace
- J1939: nodes with their address claims, DM1/DM2 trouble codes and lamps, clearing codes, requests and sending
  parameter groups by name with BAM or RTS/CTS
- CANopen master: NMT, SDO access to object dictionaries from EDS/DCF files, PDO mappings with live values,
  emergency messages
- CANopen over EtherCAT (CoE): EtherCAT slaves with their states, object dictionaries (SDO information or EDS),
  PDO assignment and emergencies; real adapters need the `ethercat` extra, a simulated network works without
- Physical I/O: switch the digital outputs of a USB I/O adapter (aio_usb) and watch its inputs and analogue values,
  from the tool or test scripts; needs the `io` extra, a simulated device works without
- ISOBUS (ISO 11783, agricultural machines): Virtual Terminal and Task Controller messages decoded with Data
  Dictionary names and units, and an ISOBUS view that collects the VT object pools and DDOPs on the bus (or opens
  `.iop` files), shows them as trees and draws their masks
- RV-C (recreational vehicles): the 204 DGNs of the RV-C table decoded into tanks, lights, thermostats, generator,
  inverter, chargers and batteries, with an example DBC, simulation and control panel
- Decoding of ISO-TP, UDS, KWP2000, K-Line (ISO 9141-2 / ISO 14230), VW TP 2.0, J1939, J1939-22 (J1939 on
  CAN FD), ISOBUS, RV-C, NMEA 2000 (marine, with Fast Packet), CANopen, LIN, J1587, AUTOSAR Network Management, SecOC, XCP and
  CCP frames in the trace; VW BAP (infotainment and comfort units) with names from your label file
- LIN master schedule tables

**Simulation and test automation**
- Simulated ECUs written in Python, controlled from QML panels
- Restbus simulation: transmit a connection's database messages periodically at their cycle times — with per-message
  signal values and node exclusion — so an ECU on the bench sees the rest of the bus
- Transmit by signal: edit database messages by physical value and send them once, cyclically, in bursts or on a key
- Stimulus and faults: signal generators (steps, ramps, sine, square, random, tables …), FMI 2.0/3.0 co-simulation
  FMUs as simulation nodes (the `fmi` extra), AUTOSAR NM nodes, and fault injection — dropped, delayed, duplicated or
  reordered frames, forced signals, broken E2E counters and CRCs or SecOC MACs
- HIL benches: declared variables (namespaced, typed, with unit and range; CANoe `.vsysvar` import) recorded into
  MF4 files, I/O devices opened in the HIL I/O tool (NI-DAQmx, LabJack, Modbus TCP, aio_usb, or simulated) with
  ranges, safe values and forcing, and bindings between variables, bus signals and I/O channels with scaling and
  checks; the vendor drivers are experimental
- Measurement setup: one graph of the buses, everything that sends onto them, the filters, the recordings (several
  at once) and the views, to start, stop and edit them
- ECU test scripts with checks, timing measurements and UDS requests; pass/fail verdicts in the Tests view or
  headless with `can-test`, with HTML, JUnit and Markdown reports for CI; parametrised test cases and requirement
  traceability

**Plugins**
- Installable packages add protocol decoders, MCP tools, log and database formats, receive listeners, sidebar views,
  command palette and trace actions, translations and security add-ons through one versioned API; **⋮ → Plugins…**
  enables, disables and checks them (optionally signed plugins only), and a failing plugin is contained.
  `python -m can_explorer.plugins new NAME` creates a project from the template; see
  [writing a plugin](https://akj7.github.io/CANExplorer/development/writing-a-plugin/)

**Workspace**
- Connections, databases, filters, plots and scripts saved in one workspace file
- Dashboard-style interface with a collapsible sidebar, a wide choice of light and dark colour themes, a command
  palette (Ctrl+K), in-app help (F1) and English, German, French, Chinese and Japanese texts

See the [documentation](https://akj7.github.io/CANExplorer/) for a guide to every feature.

## Installation

### Installers

Download the installer for your platform from the [releases](https://github.com/AKJ7/CANExplorer/releases): a
`setup.exe` for Windows, an AppImage or `.deb` for Linux and a `.dmg` for macOS (Apple silicon). Portable zip
archives are attached as well. No Python installation is needed.

On Linux, CANExplorer is also a snap: `sudo snap install canexplorer`, then connect the hardware interfaces with
`sudo snap connect canexplorer:can-bus` (SocketCAN) and `sudo snap connect canexplorer:raw-usb` (USB adapters).

### From source

With [uv](https://docs.astral.sh/uv/getting-started/installation/) and Python 3.10 or newer:

```bash
git clone https://github.com/AKJ7/CANExplorer.git
cd CANExplorer
uv sync                  # Add --extra mf4 for ASAM MF4 log files (installs asammdf and pandas),
                         # --extra mqtt for MQTT (installs aiomqtt),
                         # --extra ethercat for EtherCAT adapters (installs pysoem),
                         # --extra io for USB I/O adapters (installs pyusb and libusb),
                         # --extra pkcs11 for PKCS#11 tokens in the security manager,
                         # --extra fmi for FMI co-simulation (installs FMPy),
                         # --extra daq, labjack or modbus for HIL I/O devices (NI-DAQmx, LabJack, Modbus TCP),
                         # --extra drivers for the python-can interfaces marked ¹ below
uv run canexplorer
```

On Linux, `uv run canexplorer --install-desktop-entry` adds CANExplorer with its icon to the application menu.

### Interfaces

CANExplorer supports every interface of [python-can](https://python-can.readthedocs.io/en/stable/interfaces.html)
4.6. Install the vendor's driver for your adapter; the
[supported interfaces](https://akj7.github.io/CANExplorer/reference/interfaces/) page lists the drivers, CAN FD
support and the Linux kernel drivers.

| Interface | Hardware | Platforms |
|---|---|---|
| SocketCAN (`socketcan`) | Any adapter with a Linux kernel driver: PEAK, Kvaser, candleLight/gs_usb (CANable), ETAS ES58x, 8devices, EMS, esd, MCP2515/MCP251xFD (Raspberry Pi hats), virtual `vcan`; CAN XL on interfaces set up for it; LIN through sllin | Linux |
| PEAK PCAN (`pcan`) | PCAN-USB, PCAN-USB FD, PCAN-PCI(e), PCAN-LAN | Windows, Linux, macOS |
| Vector (`vector`) | VN16xx, VN56xx and other XL Driver Library devices, Vector virtual channels | Windows |
| Kvaser (`kvaser`) | Leaf, U100, Memorator, USBcan | Windows, Linux |
| Kvaser Mac (`kvaser_mac`) | Leaf Light v2, Leaf Pro HS v2, U100P, Leaf v3 (MacCAN driver, bundled) | macOS |
| IXXAT (`ixxat`) | HMS IXXAT USB-to-CAN, CAN-IB | Windows |
| ETAS (`etas`) | ES581, ES582, ES584, ES891 (BOA) | Windows |
| Intrepid neoVI (`neovi`) ¹ | neoVI, ValueCAN, RAD-Galaxy | Windows, Linux, macOS |
| NI-XNET (`nixnet`) ¹ | National Instruments NI-XNET devices | Windows |
| NI-CAN (`nican`) | National Instruments NI-CAN devices | Windows |
| SYS TEC (`systec`) | USB-CANmodul | Windows |
| 8devices USB2CAN (`usb2can`) | USB2CAN (Korlan) | Windows |
| Thorsis isCAN (`iscan`) | isCAN | Windows |
| Neousys (`neousys`) | CAN ports of Neousys industrial computers | Windows, Linux |
| CANalyst-II (`canalystii`) ¹ | Chuangxin CANalyst-II | Windows, Linux, macOS |
| CANtact (`cantact`) ¹ | CANtact, CANable | Windows, Linux, macOS |
| gs_usb (`gs_usb`) ¹ | candleLight/gs_usb firmware adapters through libusb | Windows, Linux, macOS |
| slcan (`slcan`) | Lawicel CANUSB, CANable (slcan firmware), USBtin and other serial slcan adapters | Windows, Linux, macOS |
| GVRET (`gvret`) | ESP32RET boards, Macchina M2 (M2RET), CANDue: SavvyCAN's GVRET protocol over USB serial or WiFi | Windows, Linux, macOS |
| panda (`panda`) ¹ | comma.ai pandas on USB: red panda, comma three/3X/four; CAN and CAN FD (experimental) | Windows, Linux, macOS |
| panda UDP (`panda_udp`) | comma.ai panda (original white panda) CAN stream over WiFi UDP, receive only (experimental) | Windows, Linux, macOS |
| PEAK LIN (`plin`) | PLIN-USB and PCAN-USB Pro LIN channels, LIN master or slave (experimental) | Windows |
| Kvaser LIN (`kvaser_lin`) | Kvaser LIN Leaf, LIN master or slave (experimental) | Windows, Linux |
| Vector LIN (`vector_lin`) | LIN channels of Vector interfaces, LIN master or slave (experimental) | Windows |
| J2534 (`j2534`) | J2534 pass-thru devices: Mongoose, CarDAQ, OpenPort 2.0, Bosch, Autel …; 32-bit drivers through a bridge process | Windows |
| RP1210 (`rp1210`) | TMC RP1210 heavy-duty (truck/bus/off-highway) adapters: Nexiq USB-Link, DG DPA 5, Noregon DLA+, Cummins INLINE …; 32-bit Windows drivers | Windows |
| ZLG (`zlg`) | ZLG USBCAN-II, USBCAN-E-U and USBCANFD series (experimental) | Windows |
| TOSUN (`tosun`, `tosun_lin`) | TOSUN TC1011, TC1013, TC1016, TC1034, TC1026 …: CAN, CAN FD and LIN through libTSCAN (experimental) | Windows, Linux |
| Toomoss (`toomoss`) | Toomoss USB2CAN and USB2CANFD adapters (experimental) | Windows, Linux, macOS |
| ELM327 / OBDLink (`elm327`) | OBDLink MX+, LX, SX, EX and ELM327 compatible OBD adapters over USB, Bluetooth, Bluetooth Low Energy (`ble://`, experimental) or WiFi, for diagnostics | Windows, Linux, macOS |
| J1850 VPW / GM Class 2 (`elm327_vpw`) | GM "Class 2" 10.4 kbit/s single-wire bus of 1996–2007 GM vehicles, through an ELM327/OBDLink adapter (not CAN) | Windows, Linux, macOS |
| K-Line (`elm327_kline`) | ISO 9141-2 / ISO 14230 (KWP2000) K-Line diagnostic bus of non-CAN OBD-II vehicles (~1996–2008), through an ELM327/OBDLink adapter (not CAN); `@3`/`@4`/`@5` chooses the protocol | Windows, Linux, macOS |
| K-Line, plain KKL cable (`kline_raw`) | ISO 14230 KWP2000 or VW KW1281 on K-Line through a plain USB KKL cable (FTDI recommended): CANExplorer does the initialisation, timing and framing; `@kwp-fast`/`@kwp-slow`/`@kw1281[:baud]` channel suffix; experimental | Windows, Linux, macOS |
| J1708 (`j1708`) | SAE J1708 9600-baud serial (RS-485) bus of older heavy trucks, carrying J1587; through a USB RS-485/J1708 adapter (not CAN) | Windows, Linux, macOS |
| python-can serial (`serial`) | Adapters with python-can's serial protocol | Windows, Linux, macOS |
| Robotell (`robotell`) | Robotell USB-CAN | Windows, Linux, macOS |
| Seeed Studio (`seeedstudio`) | USB-CAN Analyzer | Windows, Linux, macOS |
| USB-CAN Analyzer (`usbcan_analyzer`) | CH340 "USB-CAN Analyzer" modules (Seeed Studio and unbranded), all bit rates, silent and loopback modes (experimental) | Windows, Linux, macOS |
| socketcand (`socketcand`) | SocketCAN buses of another Linux computer, over the network, CAN FD included | Windows, Linux, macOS |
| CANExplorer remote (`canexplorer_remote`) | Buses shared by `can-server` on another computer, e.g. a Raspberry Pi | Windows, Linux, macOS |
| UDP multicast (`udp_multicast`) ¹ | A software bus between computers over UDP multicast | Windows, Linux, macOS |
| Virtual (`virtual`) | A software bus inside CANExplorer, no hardware needed | Windows, Linux, macOS |

¹ Needs Python packages that the installers do not include: run from source with `uv sync --extra drivers`
(Python 3.13 or older: `cantact` has no build for 3.14 yet).

## Try it without hardware

Run the example ECU tests against the example engine simulation on a virtual bus:

```bash
uv run can-test examples/testing/vehicle_tests.py \
    --database examples/simulation/vehicle.dbc \
    --simulation examples/simulation/engine_simulation.py \
    --report report.html
```

In the application, connect to a *VirtualBus*, load `examples/simulation/vehicle.dbc` and run
`engine_simulation.py` in the Simulation view; the
[quick start](https://akj7.github.io/CANExplorer/getting-started/quick-start/) walks through it.

## Command line

| Command | Purpose |
|---|---|
| `uv run canexplorer` | The application. Options such as `--log_level DEBUG`, or `CANEXPLORER_*` environment variables |
| `uv run can-test SCRIPT …` | Run ECU test scripts on a bus; exit code and HTML/JUnit reports for CI |
| `uv run can-db-convert IN OUT` | Convert signal databases, e.g. `vehicle.dbc vehicle.dbf`, or one bus with `system.arxml powertrain.dbc --bus Powertrain` |
| `uv run can-server` | Share the local CAN interfaces over the network, for the `canexplorer_remote` interface |
| `uv run can-mcp` | Expose a bus to an AI agent over the Model Context Protocol; `--allow-send` to transmit, `--allow-io` to drive HIL I/O outputs |
| `uv run python -m can_explorer.plugins new NAME` | Create a plugin project from the template |

`canexplorer` and `can-mcp` take `--no-plugins` or `--plugins-only=NAMES`; `can-test --variables FILE` declares
variables for headless runs.

## Development

```bash
uv run pytest                                  # Tests (headless Qt, python-can virtual buses)
uv run ruff check . && uv run ruff format --check .  # Lint and formatting
uv run --group docs mkdocs serve               # Documentation preview on http://127.0.0.1:8000
uv run python packaging/build.py --archive     # Standalone bundle in dist/ (--backend nuitka to compile)
uv run python packaging/installer.py           # Installers of the platform in dist/installers
```

The core (`can_explorer/core`) is Qt-independent asyncio code; `can_explorer/gui` adapts it to the QML interface
in `can_explorer/gui/qt`, and Qt and asyncio share one event loop through
[qasync](https://github.com/CabbageDevelopment/qasync). The
[development guide](https://akj7.github.io/CANExplorer/development/) covers the architecture, testing,
packaging and contributing.

## Sponsor this project

CANExplorer is free and open source, developed in spare time. If it saves you time on the bench or replaces a tool
you would otherwise pay for, consider [sponsoring its development on GitHub](https://github.com/sponsors/AKJ7).
Sponsorships pay for adapters to test against and time for new protocols and features.

## License

MIT, as declared in [pyproject.toml](https://github.com/AKJ7/CANExplorer/blob/develop/pyproject.toml).
