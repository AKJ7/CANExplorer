# Which adapter do I pick

CANExplorer works with every adapter python-can supports and a few of its own. This page tells the common kinds apart
by what they are good for and what they cost, and shows how to connect them to a bus.
[Supported interfaces](../reference/interfaces.md) lists every adapter with its driver and channel syntax.

!!! tip "The short answer"
    For a car, buy a **CANable 2.0 or candleLight** (about $35) and an **OBD-II to D-sub 9 cable**. Add an
    **OBDLink** dongle if you mostly want to read fault codes from your phone. Professional interfaces pay off once
    you need CAN FD on Windows, galvanic isolation or a tool chain that already uses them.

## Decide in a minute

```mermaid
flowchart TD
    A[What do you want to do?] --> B{Read fault codes<br/>and live data only?}
    B -- yes --> OBD[OBD dongle<br/>ELM327 / OBDLink<br/>$20–140]
    B -- no --> C{Log or reverse-engineer<br/>a whole bus?}
    C -- yes --> D{Need CAN FD?}
    D -- "no, or Linux only" --> USB[USB CAN interface<br/>CANable / candleLight<br/>$15–40]
    D -- "yes, on Windows or macOS" --> PRO[Professional interface<br/>PEAK / Kvaser / Vector<br/>$300+]
    C -- "no: embedded / always-on logger" --> E{Raspberry Pi or<br/>microcontroller?}
    E -- Pi --> HAT[CAN HAT<br/>$15–100]
    E -- microcontroller --> MCU[ESP32 / Macchina M2<br/>with GVRET<br/>$15–150]
    A --> F{Truck, bus, tractor?}
    F -- yes --> G[Any CAN interface at 250/500 kbit/s<br/>or your RP1210 / J2534 adapter]
```

## By task

| You want to … | Pick | Budget | Why |
|---|---|---|---|
| Analyse and reverse-engineer a car's CAN buses, cheaply | A **CANable / candleLight** (gs_usb firmware) | $15–40 | Real CAN interface at full bus load; works without a driver on Linux (SocketCAN, with CAN FD on the FD versions) and through `gs_usb` on Windows and macOS (classic CAN) |
| Read OBD data and trouble codes, run diagnostics | An **ELM327 / OBDLink** adapter (USB, Bluetooth, WiFi or Bluetooth LE) | $20–140 | Plugs into the OBD port and does diagnostics well; not made for busy-bus analysis (it drops frames) |
| Work on trucks, buses, agricultural machines (J1939, ISOBUS) | Any CAN interface at 250 or 500 kbit/s; **RP1210** or **J2534** if you already own one | $15 and up | J1939, ISOBUS and RV-C are decoded on any CAN interface; you need a Deutsch 9-pin cable instead of OBD-II |
| Use the professional tools' hardware you already have | **PEAK**, **Vector**, **Kvaser**, **IXXAT**, **ETAS**, **Intrepid** | already paid | Supported through their vendor drivers, with CAN FD |
| Build something with a microcontroller | **ESP32 / Macchina M2** with GVRET firmware, or a **Raspberry Pi** CAN HAT | $15–150 | GVRET over USB or WiFi; HATs appear as SocketCAN interfaces |
| Spend the least | A CH340 **USB-CAN Analyzer** module | $10–25 | Cheap and common; classic CAN only, experimental support |
| Work on a LIN bus | **PEAK PLIN-USB**, **Kvaser LIN Leaf**, Vector LIN channels, or a serial LIN adapter | $250+ (serial adapters less) | See [LIN](lin.md) |

## The kinds of adapter

### USB CAN interfaces (CANable, candleLight, CANtact)

![Illustration of a USB CAN interface: USB plug, microcontroller, transceiver, termination jumper and a screw terminal for CAN-H, CAN-L and ground](../assets/adapters/usb-can-dongle.svg){ width="420" }

A small board with a USB plug, a microcontroller with a CAN controller, a transceiver and a screw terminal or D-sub 9
connector. Open-source hardware, sold by the original makers and cloned widely.

- **Firmware matters.** With **candleLight (gs_usb)** firmware the board is a native SocketCAN device on Linux and
  works through `gs_usb` on Windows and macOS. With **slcan** firmware it is a serial text-protocol device: easier on
  some systems, but slower on busy buses. Both can be flashed from a browser on the CANable site.
- **CAN FD**: the CANable 2.0 and candleLight FD boards do CAN FD; CANExplorer uses it through SocketCAN on Linux.
- **Termination**: most have a 120 Ω jumper or switch. Leave it off on a car (see
  [termination](#termination-and-wiring-checks)).
- **Limits**: no galvanic isolation, hardware timestamps of varying quality on clones, no built-in OBD connector.

On Linux, bring it up and connect to `can0`:

```bash
sudo ip link set can0 up type can bitrate 500000            # classic CAN
sudo ip link set can0 up type can bitrate 500000 dbitrate 2000000 fd on   # CAN FD boards
```

### OBD dongles (ELM327, OBDLink, Bluetooth LE)

![Illustration of an OBD dongle: a small housing with status lights and a wireless symbol on top of a 16-pin OBD-II plug](../assets/adapters/obd-dongle.svg){ width="420" }

Plugs straight into the car's OBD-II socket and speaks the ELM327 text protocol over USB, classic Bluetooth, WiFi or
Bluetooth LE. It knows every OBD protocol (CAN, K-line, J1850), so it is the easiest way to read fault codes and
live data, also on older cars.

- **Good for** diagnostics, UDS and OBD requests, light monitoring of chosen identifiers.
- **Not for** logging a busy bus: the text protocol over a serial link carries a few hundred frames per second on
  ELM327 clones and more on STN-based OBDLink adapters, but less than a loaded bus sends, so monitoring a whole
  bus loses frames.
- **Genuine or clone?** Clones are $5–20, but many identify as "v2.1" while implementing only part of the command
  set, and some cannot listen silently. The **OBDLink** family (STN chips) is faster, has larger buffers and is
  reliably silent; vLinker and Veepeak dongles sit in between.
- **Bluetooth LE** dongles are the ones that work with iPhones; CANExplorer opens them with `ble://`, see
  [Bluetooth LE dongles](../reference/interfaces.md#bluetooth-low-energy-dongles).

### Professional interfaces (PEAK, Kvaser, Vector, IXXAT, ETAS, Intrepid)

![Illustration of a professional CAN interface: a metal housing with a USB cable, status lights, galvanic isolation and a D-sub 9 connector](../assets/adapters/pro-interface.svg){ width="420" }

Robust housings with a D-sub 9 connector, signed drivers for Windows, CAN FD, precise hardware timestamps and
often **galvanic isolation** (check the model), which protects your laptop from ground offsets on vehicles and test benches. They
are what the commercial tools use, so a lab or company often has some already.

- **PEAK PCAN-USB** is the cheapest of them and has a Linux kernel driver; the **FD** and **Pro FD** (two channels)
  versions add CAN FD.
- **Kvaser Leaf** interfaces are known for their driver quality and timing; the **U100** adds CAN FD.
- **Vector VN16xx** interfaces are the CANoe/CANalyzer hardware; channels can also be configured for LIN.
- On Linux, PEAK, Kvaser and ETAS ES58x have kernel drivers and work through SocketCAN without vendor software
  (see [Adapters through SocketCAN](../reference/interfaces.md#adapters-through-socketcan)).

### Raspberry Pi CAN HATs

![Illustration of a Raspberry Pi with a CAN HAT: the HAT sits on the 40-pin header and carries an MCP25xx controller and a screw terminal](../assets/adapters/pi-hat.svg){ width="420" }

A board on the Pi's 40-pin header with a CAN controller on SPI: the **MCP2515** for classic CAN or the
**MCP2518FD** for CAN FD. The kernel driver turns it into `can0`, so CANExplorer sees an ordinary SocketCAN interface.
A good base for an always-on logger or a bench gateway.

Enable it in `/boot/firmware/config.txt` (older systems: `/boot/config.txt`) and reboot; the oscillator is the crystal
frequency printed on the HAT or module:

```ini
dtparam=spi=on
dtoverlay=mcp2515-can0,oscillator=16000000,interrupt=25   # MCP2515 HAT
# dtoverlay=mcp251xfd,spi0-0,interrupt=25                 # MCP2518FD HAT
```

The MCP2515 is limited by SPI and its small receive buffer: it can drop frames on a heavily loaded 500 kbit/s bus. The MCP2518FD copes better. Check the HAT's own documentation for its interrupt pin.

### Microcontroller boards with GVRET (ESP32, Macchina M2)

![Illustration of an ESP32 board connected through CTX and CRX to a CAN transceiver module](../assets/adapters/esp32-gvret.svg){ width="420" }

An ESP32 has a CAN controller built in (Espressif calls it TWAI) and needs only a 3.3 V transceiver such as the
SN65HVD230. Flashed with **ESP32RET** it speaks the GVRET protocol over USB or WiFi; the **Macchina M2** is a
finished device with an OBD-II plug, two CAN channels and the M2RET firmware. Good for wireless logging in a car
or for your own firmware. Classic CAN only; see [GVRET devices](../reference/interfaces.md#gvret-devices).

### USB-CAN Analyzer modules (CH340)

![Illustration of a USB-CAN Analyzer module with a USB cable and a three-way screw terminal](../assets/adapters/usbcan-analyzer.svg){ width="420" }

The cheapest real CAN interface: a USB serial chip in front of a CAN controller, sold under many names. It listens
silently and handles 500 kbit/s buses, but has no CAN FD, no error frames and timestamps from the computer. Support
is experimental, see [USB-CAN Analyzer](../reference/interfaces.md#usb-can-analyzer-modules).

### Pass-thru and heavy-duty adapters (J2534, RP1210)

Adapters made for workshop software: **J2534** pass-thru devices (Tactrix OpenPort 2.0, Drew Technologies Mongoose …)
for cars and **RP1210** adapters (Nexiq USB-Link, DPA …) for trucks. They come with an OBD-II or Deutsch 9-pin cable.
Worth using if you already own one; on Windows only, through the vendor's DLL. See
[J2534](../reference/interfaces.md#j2534-pass-thru-devices) and [RP1210](../reference/interfaces.md#rp1210-heavy-duty-adapters).

## Prices and capabilities

Indicative prices for a new unit in US dollars, without tax, from manufacturers' shops and large resellers in
December 2026. They change, differ by region and are often lower for used units; clones are cheaper and vary in
quality. Check the shop before buying.

| Adapter | Interface | Connects | CAN FD | Isolated | Price (approx.) | Notes |
|---|---|---|---|---|---|---|
| CANable 2.0, candleLight, CANtact (gs_usb firmware) | `socketcan` (Linux), `gs_usb` | USB | FD versions, through SocketCAN only | – | $35 original, $10–25 clones | The usual choice for a first interface |
| CANable with slcan firmware, Lawicel CANUSB, USBtin | `slcan` | USB serial | FD-capable firmware | – | $30–120 | Text protocol: slower than gs_usb on busy buses |
| Macchina M2, ESP32 boards (GVRET / ESP32RET) | `gvret` | USB serial, WiFi | – | – | ESP32 + transceiver $10–20; M2 about $100–150 | See [GVRET devices](../reference/interfaces.md#gvret-devices) |
| Raspberry Pi CAN HATs (MCP2515, MCP2518FD) | `socketcan` | SPI | MCP2518FD | some | $15–100 (plus the Pi) | Set up with `ip link` |
| comma.ai panda | `panda`, `panda_udp` | USB, WiFi | red panda | – | see comma.ai's shop | Experimental |
| PEAK PCAN-USB | `pcan` | USB | – | optional | about $250–300 | PCAN-Basic driver |
| PEAK PCAN-USB FD / Pro FD | `pcan` | USB | ✓ | ✓ | about $350–650 | Pro FD has two channels |
| Kvaser Leaf Light v2, U100 | `kvaser` | USB | U100 | by model | $320–410 (Leaf Light v2), more for U100 | CANlib |
| Vector VN16xx | `vector` | USB | ✓ | by model | $1,500 and up, by quote | XL Driver Library |
| IXXAT USB-to-CAN, Intrepid ValueCAN | `ixxat`, `neovi` | USB | newer models | by model | $300–1,000 | Vendor drivers |
| ETAS ES58x | `etas` | USB | ✓ | by model | by quote | ETAS BOA; experimental replacement backend, see [ETAS devices](../reference/interfaces.md#etas-devices) |
| ELM327 clones | `elm327` | USB, Bluetooth, WiFi | – | – | $5–20 | Quality varies; see above |
| OBDLink SX / LX / EX / MX+ | `elm327` | USB, Bluetooth | – | – | $30–80; MX+ about $140 | Diagnostics, light traffic |
| Bluetooth LE OBD dongles (Veepeak BLE, vLinker …) | `elm327` with `ble://` | Bluetooth LE | – | – | $20–40 | Experimental, see [Bluetooth LE dongles](../reference/interfaces.md#bluetooth-low-energy-dongles) |
| CH340 USB-CAN Analyzer | `usbcan_analyzer` | USB serial | – | – | $10–25 | Experimental, see [USB-CAN Analyzer](../reference/interfaces.md#usb-can-analyzer-modules) |
| J2534 pass-thru (Mongoose, OpenPort 2.0, …) | `j2534` | USB | – | by model | $170–500; clones less | Windows |
| RP1210 truck adapters (Nexiq, DPA …) | `rp1210` | USB | – | by model | $500–1,000+ | Windows, 32-bit drivers |
| PEAK PLIN-USB, Kvaser LIN Leaf | `plin`, `kvaser_lin` | USB | LIN | by model | $250–500 | See [LIN](lin.md) |

**Experimental** means the backend was written from open sources and tested against a simulated device, not yet on
the hardware. Reports of it working or not — with the system report from **Copy System Report** — are welcome.

## Connecting to the bus

### The OBD-II socket

Cars since 1996 (US) and 2001/2004 (EU, petrol/diesel) have a J1962 socket under the dashboard. US cars since
model year 2008, and most European cars of that time, have the diagnostic CAN bus on pins 6 and 14. On many cars this is a **gateway**: it carries only diagnostic
traffic, and the busy powertrain or body buses are behind it. To see those, tap the bus at an ECU connector or use
a breakout harness.

![OBD-II socket pinout as seen looking into the car: 6 CAN-H, 14 CAN-L, 4 and 5 ground, 16 battery plus, 7 and 15 K- and L-line, 2 and 10 J1850; the remaining pins are manufacturer specific](../assets/adapters/obd2-pinout.svg)

### The D-sub 9 connector

Professional interfaces and many USB boards use the CiA 303-1 layout:

![D-sub 9 CAN pinout on the adapter's male connector: 7 CAN_H, 2 CAN_L, 3 CAN_GND, 6 optional ground, 5 shield, 9 optional supply](../assets/adapters/db9-can-pinout.svg)

An OBD-II to D-sub 9 cable connects the two. Ready-made cables cost $10–30; if you make one, use a twisted pair
for CAN-H and CAN-L:

![Cable wiring: OBD pin 6 to D-sub pin 7 (CAN-H), 14 to 2 (CAN-L), 5 to 3 (ground), and optionally 16 to 9 (+12 V) only for adapters that take vehicle power](../assets/adapters/obd-to-db9-cable.svg)

!!! warning "Check before you plug in"
    Cables with the same connectors are wired differently (some put CAN on pins 3/5 for other tools, some route +12 V
    to pin 9). Measure with a multimeter: +12 V on a pin your adapter uses for CAN can destroy it.

### Termination and wiring checks

A CAN bus is one twisted pair with a 120 Ω resistor at each end. A car's bus is already terminated inside its ECUs,
so your adapter's termination stays **off**. On a bench with one ECU and the adapter, switch it **on** and add a
second 120 Ω at the far end.

![CAN bus topology: CAN-H and CAN-L terminated with 120 ohms at each end, three ECUs and the adapter on short stubs; with the power off a meter reads about 60 ohms when both ends are terminated](../assets/adapters/can-bus-topology.svg)

With the power off, the resistance between CAN-H and CAN-L tells you what is there: about **60 Ω** means both
terminations are present, about **120 Ω** means one is missing, and an open circuit means you are not on the bus.
If CANExplorer shows only error frames or nothing at all, the usual causes are a wrong bitrate, swapped CAN-H/CAN-L
or missing termination; [Bus health](bus-health.md) shows the error counters.

### A bare MCP2515 module on a Raspberry Pi

A HAT needs no wiring. The blue MCP2515 modules sold for Arduino can be wired to the Pi's SPI pins instead:

![Wiring of a bare MCP2515 module: Pi pin 1 (3.3 V) to VCC, pin 6 to GND, pin 24 (CE0) to CS, pin 21 (MISO) to SO, pin 19 (MOSI) to SI, pin 23 (SCLK) to SCK, pin 22 (GPIO25) to INT](../assets/adapters/pi-mcp2515-wiring.svg)

!!! warning "TJA1050 modules and 5 V"
    Most of these modules carry a TJA1050 transceiver that needs 5 V, but the Pi's pins take only 3.3 V. Powering
    the whole module from 5 V puts 5 V on the Pi's MISO pin. Either power the MCP2515 from 3.3 V and the
    transceiver separately from 5 V (a trace cut on the module), or use a module with a 3.3 V transceiver
    (SN65HVD230), or buy a HAT. Most modules have an 8 MHz crystal: set `oscillator=8000000`.

## Things to check before buying

- **CAN FD**: only needed for newer vehicles' FD buses; classic CAN adapters cannot listen to them and may
  disturb an FD bus with error frames unless they are in listen-only mode.
- **Listen only**: to watch a vehicle bus without acknowledging frames, the adapter must support a silent mode
  (most real CAN interfaces do; ELM327 adapters have one too).
- **Throughput**: ELM327 and other text-protocol adapters lose frames on busy buses; use a real CAN interface for
  logging and reverse engineering.
- **Timestamps**: interfaces with hardware timestamps (PEAK, Vector, Kvaser, gs_usb …) are more accurate than
  serial adapters, whose frames are stamped on arrival at the computer.
- **Galvanic isolation**: protects the laptop and the adapter from ground offsets, which matter on trucks,
  test benches with their own supplies and anything with high voltage. Cheap adapters rarely have it.
- **Connector**: OBD-II for cars, Deutsch 9-pin for trucks and agricultural machines, D-sub 9 or screw terminals for
  benches. A cable is cheaper than a second adapter.
- **Operating system**: candleLight, PEAK, Kvaser and ETAS ES58x work without vendor software on Linux; J2534 and
  RP1210 adapters work only on Windows; on macOS, gs_usb, slcan, GVRET, ELM327 and PEAK (through its macOS
  library) are the usual choices.
- **Number of channels**: two channels let you watch both sides of a gateway or run a
  [bus gateway](bus-gateway.md).
