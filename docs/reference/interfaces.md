# Supported interfaces

CANExplorer talks to CAN hardware through [python-can](https://python-can.readthedocs.io/en/stable/interfaces.html)
(version 4.6). Every interface python-can supports can be used; the connection dialog lists them by the names in
the first column. Install the vendor's driver or library for your adapter first; python-can only uses it.

## All interfaces

| In CANExplorer | python-can name | Hardware | Platforms | Driver or library to install | CAN FD |
|---|---|---|---|---|---|
| *SocketcanBus* | `socketcan` | Any adapter with a Linux kernel driver (see [below](#adapters-through-socketcan)), virtual `vcan` buses, LIN through [sllin](../user-guide/lin.md) | Linux | Part of the Linux kernel; set up with `ip link` ([installation](../getting-started/installation.md#setting-up-interfaces)) | ✓ |
| *PcanBus* | `pcan` | PEAK-System PCAN-USB, PCAN-USB FD, PCAN-PCI(e), PCAN-LAN … | Windows, Linux, macOS | PCAN-Basic (Windows, Linux) or [PCBUSB / MacCAN](https://mac-can.com) (macOS) | ✓ |
| *VectorBus* | `vector` | Vector VN1610, VN1630, VN1640, VN5610 … and the Vector virtual channels | Windows | Vector XL Driver Library (`vxlapi64.dll`) and the device driver | ✓ |
| *KvaserBus* | `kvaser` | Kvaser Leaf, U100, Memorator, USBcan … | Windows, Linux | Kvaser CANlib (Windows) or linuxcan (Linux) | ✓ |
| *KvaserMacBus* | `kvaser_mac` | Kvaser Leaf Light v2, Leaf Pro HS v2, U100P, Leaf v3 (see [below](#kvaser-on-macos)) | macOS | [MacCAN-KvaserCAN](https://github.com/mac-can/KvaserCAN-Library) (`libUVCANKVL.dylib`), bundled in the macOS app | ✓ |
| *IXXATBus* | `ixxat` | HMS IXXAT USB-to-CAN, CAN-IB … | Windows | IXXAT VCI 3 or VCI 4 (VCI 4 for CAN FD) | ✓ |
| *EtasBus* | `etas` | ETAS ES581, ES582, ES584, ES891 … and other BOA devices (see [below](#etas-devices)) | Windows | ETAS BOA (Basic Open API), installed with the ETAS device drivers | ✓ |
| *NeoViBus* | `neovi` | Intrepid Control Systems neoVI, ValueCAN, RAD-Galaxy … | Windows, Linux, macOS | Intrepid's driver and the Python package `python-ics` ¹ | ✓ |
| *NiXNETcanBus* | `nixnet` | National Instruments NI-XNET devices | Windows | NI-XNET driver and the Python package `nixnet` ¹ | ✓ |
| *NicanBus* | `nican` | National Instruments NI-CAN devices (older series) | Windows | NI-CAN driver | – |
| *UcanBus* | `systec` | SYS TEC electronic USB-CANmodul | Windows | SYS TEC USB-CANmodul driver (`usbcan64.dll`) | – |
| *Usb2canBus* | `usb2can` | 8devices USB2CAN (Korlan) | Windows | 8devices USB2CAN driver (`usb2can.dll`); on Linux use *SocketcanBus* | – |
| *IscanBus* | `iscan` | Thorsis isCAN | Windows | isCAN driver (`iscandrv`) | – |
| *NeousysBus* | `neousys` | CAN ports of Neousys industrial computers | Windows, Linux | Neousys WDT_DIO library | – |
| *CANalystIIBus* | `canalystii` | Chuangxin Technology CANalyst-II (and compatible) | Windows, Linux, macOS | libusb and the Python package `canalystii` ² | – |
| *CantactBus* | `cantact` | CANtact, CANable with candleLight firmware | Windows, Linux, macOS | The Python package `cantact` ¹ | – |
| *GsUsbBus* | `gs_usb` | Adapters with gs_usb / candleLight firmware (CANable, candleLight, CANtact …) without a kernel driver; channel: the device number (empty or `0` for the first adapter) or the USB bus and address (`1:5`) | Windows, macOS, Linux | libusb (WinUSB on Windows) and the Python package `gs_usb` ²; on Linux the kernel driver and *SocketcanBus* are simpler | – |
| *slcanBus* | `slcan` | Lawicel CANUSB, CANable with slcan firmware, USBtin, … (serial adapters with the slcan protocol) | Windows, Linux, macOS | None: a serial port (`COM3`, `/dev/ttyACM0`); FD-capable slcan firmware also takes a data bitrate | ✓ |
| *GvretBus* | `gvret` | Devices with SavvyCAN's GVRET protocol: ESP32RET boards, Macchina M2 (M2RET), CANDue (GVRET firmware) | Windows, Linux, macOS | None: a serial port, with `@1` for the device's second bus (`COM5@1`), or `socket://IP:23` for ESP32RET on WiFi (see [below](#gvret-devices)) | – |
| *PandaBus* | `panda` | comma.ai pandas on USB: red panda, and the panda of comma three/3X and comma four (see [below](#commaai-panda-on-usb)); **experimental** | Windows, Linux, macOS | pyusb and libusb ² (WinUSB on Windows) | ✓ |
| *PandaUdpBus* | `panda_udp` | comma.ai panda (original white panda) on WiFi: its UDP CAN stream, **receive only** (see [below](#commaai-panda-on-wifi)) | Windows, Linux, macOS | None: the panda's address (`192.168.0.10`), with `@1` for a single bus | – |
| *J2534Bus* | `j2534` | J2534 pass-thru devices: Drew Technologies Mongoose and CarDAQ, Tactrix OpenPort 2.0, J2534 drivers of Bosch, Autel, Kvaser, PEAK, Intrepid … (see [below](#j2534-pass-thru-devices)) | Windows | The device's J2534 (04.04) driver; 32-bit drivers run in the J2534 bridge ([below](#32-bit-drivers)) | – |
| *Rp1210Bus* | `rp1210` | TMC RP1210 heavy-duty (truck, bus, off-highway) adapters: Nexiq USB-Link, DG Technologies DPA 5, Noregon DLA+, Cummins INLINE … (see [below](#rp1210-heavy-duty-adapters)) | Windows | The adapter's RP1210 driver; the driver is 32-bit, so run CANExplorer as 32-bit Python ([below](#rp1210-heavy-duty-adapters)) | – |
| *ZlgBus* | `zlg` | ZLG (周立功) USBCAN-II, USBCAN-E-U series and USBCANFD-100U/200U/400U/800U/MINI (see [below](#zlg-interfaces)); **experimental** | Windows | ZLG's driver and its development library (`zlgcan.dll` with `kerneldlls`) | ✓ |
| *ToomossBus* | `toomoss` | Toomoss (图莫斯) USB2CAN and USB2CANFD adapters (see [below](#toomoss-adapters)); **experimental** | Windows, Linux, macOS | Toomoss's USB2XXX library (`USB2XXX.dll`, `libUSB2XXX.so`, `libUSB2XXX.dylib`) with its libusb | ✓ |
| *TosunBus* | `tosun` | TOSUN (同星) TC1011, TC1013, TC1016, TC1034, TC1026 and the other libTSCAN devices, CAN and CAN FD (see [below](#tosun-devices)); **experimental** | Windows, Linux (x86-64) | TOSUN's libTSCAN (`pip install tscan.lib`, or `libTSCAN.dll` / `libTSCANApiOnLinux.so`) | ✓ |
| *PlinBus* | `plin` | **LIN**: PEAK PLIN-USB and the LIN channels of the PCAN-USB Pro (FD), as master or slave (see [below](#lin-adapters)); **experimental** | Windows | PEAK's LIN driver setup (PLIN-API, `PLinApi.dll`) | – |
| *KvaserLinBus* | `kvaser_lin` | **LIN**: Kvaser LIN Leaf, as master or slave (see [below](#lin-adapters)); **experimental** | Windows, Linux | Kvaser's drivers with LINlib (`linlib.dll`; `liblinlib.so` of the Linux SDK) | – |
| *VectorLinBus* | `vector_lin` | **LIN**: LIN channels of Vector interfaces (VN1611, VN1630/VN1640 with LINpiggy, VN7640 …), as master or slave (see [below](#lin-adapters)); **experimental** | Windows | Vector XL Driver Library (`vxlapi64.dll`) and the device driver | – |
| *TosunLinBus* | `tosun_lin` | **LIN**: LIN channels of TOSUN devices, as master or listener (see [below](#tosun-devices)); **experimental** | Windows, Linux (x86-64) | TOSUN's libTSCAN, as for `tosun` | – |
| *Elm327Bus* | `elm327` | OBD adapters with the ELM327 command set: OBDLink MX+, LX, SX, EX and ELM327 compatibles, over USB, Bluetooth or WiFi; made for diagnostics, with limits (see [below](#elm327-and-obdlink-adapters)) | Windows, Linux, macOS | None: a serial port (`COM7`, `/dev/rfcomm0`), or `socket://IP:35000` for WiFi adapters | – |
| *Elm327VpwBus* | `elm327_vpw` | **SAE J1850 VPW / GM Class 2** (not CAN): the 10.4 kbit/s bus of 1996–2007 GM vehicles, through an ELM327/OBDLink adapter (see [below](#gm-class-2-sae-j1850-vpw)) | Windows, Linux, macOS | None: the adapter's serial port, as for `elm327` | – |
| *Elm327KLineBus* | `elm327_kline` | **K-Line** (ISO 9141-2 / ISO 14230 KWP, not CAN): the 10.4 kbit/s diagnostic bus of non-CAN OBD-II vehicles (~1996–2008), through an ELM327/OBDLink adapter (see [below](#k-line-iso-9141-2-iso-14230)) | Windows, Linux, macOS | None: the adapter's serial port, as for `elm327`, with an optional `@3`/`@4`/`@5` protocol suffix | – |
| *KLineRawBus* | `kline_raw` | **K-Line** (ISO 14230 KWP2000 or VW KW1281, not CAN) through a plain KKL cable — a USB serial chip with a K-Line level shifter and no protocol logic; CANExplorer does the initialisation, timing and framing (see [below](#k-line-through-a-plain-kkl-cable)); **experimental** | Windows, Linux, macOS | None: the cable's serial port, with an optional `@kwp-fast`/`@kwp-slow`/`@kw1281[:baud]` suffix; an FTDI-based cable | – |
| *J1708Bus* | `j1708` | **SAE J1708** (not CAN): the 9600-baud serial bus of older heavy trucks, carrying J1587; through a USB RS-485/J1708 adapter (see [below](#sae-j1708)) | Windows, Linux, macOS | None: a serial port, with an optional `@<baud>` suffix | – |
| *SerialBus* | `serial` | Adapters speaking python-can's own serial protocol | Windows, Linux, macOS | None: a serial port | – |
| *robotellBus* | `robotell` | Robotell USB-CAN adapters | Windows, Linux, macOS | None: a serial port | – |
| *SeeedBus* | `seeedstudio` | Seeed Studio USB-CAN Analyzer (python-can's backend; see *UsbCanAnalyzerBus*) | Windows, Linux, macOS | None: a serial port | – |
| *UsbCanAnalyzerBus* | `usbcan_analyzer` | The CH340 "USB-CAN Analyzer" modules (Seeed Studio and many unbranded ones) (see [below](#usb-can-analyzer-modules)); **experimental** | Windows, Linux, macOS | The CH340 serial driver (built into Linux and macOS; Windows installs it from Windows Update or the chip maker) | – |
| *SocketCanDaemonBus* | `socketcand` | A SocketCAN bus on another Linux computer, shared by the [socketcand](https://github.com/linux-can/socketcand) daemon (see [below](#socketcand)) | Windows, Linux, macOS | None on this computer; socketcand on the other | ✓ |
| *RemoteBus* | `canexplorer_remote` | A bus on another computer, shared by CANExplorer's [can-server](../user-guide/remote-buses.md) | Windows, Linux, macOS | None on this computer; can-server on the other | ✓ |
| *UdpMulticastBus* | `udp_multicast` | A software bus between computers or programs over UDP multicast | Windows, Linux, macOS (some socket options only on Linux) | The Python package `msgpack` ¹ | ✓ |
| *VirtualBus* | `virtual` | A software bus inside CANExplorer: all connections with the same channel name share it | Windows, Linux, macOS | None | ✓ |

¹ These Python packages are not installed with CANExplorer and not part of the installers. Run CANExplorer
[from source](../getting-started/installation.md#from-source) with the `drivers` extra, which installs all of them:

```bash
uv sync --extra drivers     # neoVI, NI-XNET, CANalyst-II, CANtact, gs_usb, UDP multicast and pyusb (panda)
uv run canexplorer
```

The `drivers` extra needs Python 3.13 or older: the `cantact` package has no build for Python 3.14 yet.

² Part of the installers. From source, sync the `usb` extra (`uv sync --extra usb`: `gs_usb`, `canalystii`, pyusb
and the libusb library of `libusb-package`) or the `drivers` extra, which includes them. On Windows the adapter
uses the WinUSB driver: current candleLight firmware has Windows install it by itself, for other devices install it
with [Zadig](https://zadig.akeo.ie/).

!!! tip "A USB adapter that appears as a serial port"
    gs_usb (candleLight) adapters do not create a serial port. An adapter that does (`COM3` on Windows,
    `/dev/ttyACM0` on Linux, `/dev/cu.usbmodem…` on macOS) runs a firmware with a serial protocol, most often
    slcan: connect it with *slcanBus* (`slcan`) and the port as channel, not with `gs_usb`. **Detect** lists such
    ports under *SerialBus*, *GvretBus* and *Elm327Bus*, as it cannot tell the protocol before opening the port;
    the adapter's documentation says which firmware it has.

CAN FD (✓) means the interface can send and receive CAN FD frames with python-can, if the adapter supports them;
enable **Flexible Data (CAN FD)** and the data bitrate in the connection dialog. *VirtualBus* and *RemoteBus*
carry FD frames as they are.

**Detect** in the connection dialog asks every installed driver for its channels and offers them in the channel
field. The drivers of *CANalystIIBus*, *GsUsbBus*, *slcanBus*, *robotellBus*, *SeeedBus*, *IscanBus* and
*NicanBus* cannot list their channels: type the channel (e.g. the serial port) instead. *GvretBus* lists the USB
serial ports, and *Elm327Bus* the USB and Bluetooth serial ports; whether a port has such a device is only known
when it is opened. *PandaBus* lists the pandas on USB by serial number. *PlinBus* lists the LIN channels of the PLIN-API by hardware
handle, and *VectorLinBus* the channels of the Vector driver configuration that have LIN. *KvaserLinBus* cannot list
its channels: type the CANlib channel number. *PandaUdpBus* offers the panda's address `192.168.0.10` when this computer is in the panda's
WiFi network (192.168.0.x). *J2534Bus* lists the registered J2534 drivers with CAN that CANExplorer can load, itself or
through the J2534 bridge. *Rp1210Bus* lists the installed RP1210 drivers that offer the CAN protocol, read from
`RP121032.INI`. LIN buses use *SocketcanBus* with a LIN driver; see [LIN](../user-guide/lin.md).

## GVRET devices

*GvretBus* opens one bus of a device running GVRET firmware, the binary protocol of
[SavvyCAN](https://www.savvycan.com/): [ESP32RET](https://github.com/collin80/ESP32RET) boards (e.g. the
A0 / EVTV ESP32 boards), the Macchina M2 with M2RET, and the CANDue with GVRET.

| Channel | Bus |
|---|---|
| `/dev/ttyACM0`, `COM5`, `/dev/cu.usbmodem1101` | The device's first bus (0) on a USB serial port |
| `COM5@1` | The second bus (1) of the same device |
| `socket://192.168.4.1:23` | An ESP32RET board on WiFi (its access point, or its address in your network) |

When the connection opens, the bus is enabled at the connection's bitrate; the device's other bus keeps its
settings. A device is used by one connection at a time (two would read each other's data from the port), so
open one of its buses per device. GVRET devices carry
classic CAN frames: CAN FD and remote frames are not supported. The device does not echo sent frames;
**Receive own messages** adds them to the trace locally. SavvyCAN must not have the device open at the same time.

CANExplorer sends a keepalive to the device once a second, as SavvyCAN does; some GVRET firmware stops streaming
frames when the host goes quiet, so without it capturing would stop after a while.

## comma.ai panda on USB

*PandaBus* opens a comma.ai panda on USB: the red panda, and the panda inside a comma three, 3X or four. It
needs pyusb and libusb (run [from source](../getting-started/installation.md#from-source) with
`uv sync --extra drivers`); on Windows the panda needs the WinUSB driver (e.g. installed with Zadig).

| Channel | Buses |
|---|---|
| *(empty)* | The first panda found, all three buses; each frame's bus number is its channel in the trace |
| `@1` | Bus 1 only |
| `0123456789abcdef01234567@2` | Bus 2 of the panda with that serial number (Detect lists them) |

The connection's bitrate is set on the chosen bus, or on all three. The panda takes 10, 20, 50, 100, 125, 250, 500
and 1000 kbit/s, and CAN FD data bitrates up to 5 Mbit/s. Without a bus in the channel, a frame is sent on the bus
of its channel field (bus 0 when it has none).

**Safety modes.** A panda sends only what its safety mode allows:

- **Listen only** puts it in *SILENT*: its CAN controllers do not acknowledge frames.
- Otherwise CANExplorer asks for *ALLOUTPUT*, which sends anything. Only debug builds of the panda firmware
  have it. Release firmware stays silent, so CANExplorer then uses *ELM327*. That mode sends only OBD/UDS
  diagnostic frames: 8 bytes, to 0x7DF, 0x6xx, 0x7xx, 0x18DB33F1 or 0x18DAxxF1. The log says which mode is
  used, and frames the panda refused are reported there.

The panda's heartbeat check is turned off, as panda's own Python library does outside openpilot; without it the
panda would fall silent after a few seconds. On closing, the panda is put back into SILENT.

Limits: timestamps are this computer's time of arrival. The CAN packet format must match the panda firmware. If
the firmware reports a packet version other than the one CANExplorer was written for, the log warns: update the
panda firmware. Older black and grey pandas (STM32F4) are not supported, since current panda firmware no
longer supports them. Written from panda's open-source firmware and library; not yet tested on a real panda.

## comma.ai panda on WiFi

*PandaUdpBus* receives the CAN stream that the original comma.ai panda (the white panda, with an ESP8266 WiFi
chip) sends over UDP. Join the panda's WiFi access point and connect to its address:

| Channel | Buses |
|---|---|
| `192.168.0.10` | All buses of the panda; each frame's bus number is its channel in the trace |
| `192.168.0.10@1` | Bus 1 only |
| `192.168.0.10:1338` | An explicit port (1338 is the default) |

CANExplorer subscribes to the stream by sending a datagram to port 1338 once a second; the panda stops streaming
five seconds after the last one. The stream is one way, so this interface is **receive only**: sending frames
fails, and the bitrate and silent mode are not set through it (the panda keeps its own). To send, connect the
panda over USB. Frames the panda transmitted itself (bus number 128 + bus) are only shown with
**Receive own messages**.

Limits: classic CAN only. Timestamps are this computer's time of arrival, so they carry WiFi jitter: the panda's
16-bit time value in each frame is not used, because its unit is not documented. WiFi streaming exists only in
older panda firmware (comma.ai removed it in August 2020), and the UDP server runs only when the panda's WiFi is
in its secure (not pairing) mode. The format was taken from panda's open source; it has not been tested against a
real panda, so treat this interface as **experimental**.

## Kvaser on macOS

The macOS application ships the [MacCAN-KvaserCAN](https://github.com/mac-can/KvaserCAN-Library) driver (CAN API V3,
`libUVCANKVL.dylib`), built from MacCAN 0.3.4 with CANExplorer's Leaf v3 patch: nothing needs to be installed. Select
**KvaserMacBus** (`kvaser_mac`), click **Detect** or enter the channel number (usually `0`), select your bus bitrate and
turn on CAN FD with the appropriate data bitrate if the adapter supports it. A channel that is already open (by this
or another program) is still detected, marked *in use*.

Supported adapters: Leaf Light v2 (classic CAN), Leaf Pro HS v2, U100P and, with the patch, the Leaf v3.

**Running from source**, the backend looks for the library in this order: the absolute path in
`CANEXPLORER_KVASER_MAC_LIBRARY`, the bundled copy (`can_explorer/core/interfaces/maccan/`), then `/usr/local/lib` and
`/opt/homebrew/lib`. To build the patched library the way the application build does, run in a CANExplorer source
checkout with git and Apple's command-line developer tools (`xcode-select --install`) installed:

```bash
uv run python packaging/maccan.py    # builds build/maccan/libUVCANKVL.dylib (arm64 and x86_64)
export CANEXPLORER_KVASER_MAC_LIBRARY="$PWD/build/maccan/libUVCANKVL.dylib"
uv run canexplorer
```

It fetches the pinned MacCAN commit, applies `tools/maccan-leaf-v3.patch` and builds it; a stock MacCAN installation
in `/usr/local/lib` works too, but without the Leaf v3.

Notes:

- MacCAN exposes only the first physical CAN channel of a multi-channel adapter.
- `listen_only=True` is available to Python callers on compatible hardware; the GUI opens a normal active connection.
- Receive-own-messages is a software echo of accepted writes.
- `send()` retries while the adapter's transmit queue is full, until its timeout (`None` waits until the frame is
  queued or the bus is closed); the driver's write never waits for the bus acknowledge.
- Frames dropped because the driver's receive queue was full are counted in the log, and undecodable frames are logged
  and skipped: reception goes on.
- Unplugging the adapter ends reception with an error; reconnect after plugging it in again.
- Classic frames with a DLC of 9 to 15 are shown with 8 data bytes. Error frames are shown without a cause, as the
  meaning of the identifier the driver gives them is not documented.
- Device timestamps are anchored to the host's wall clock at the first received frame.
- Leaf v3 USB discovery, initialisation, listen-only start/stop and classic CAN receive and transmit at 500 kbit/s
  have been checked on physical hardware; on-wire CAN FD and sustained bus load are untested.

## LIN adapters

*PlinBus* (PEAK), *KvaserLinBus* (Kvaser), *VectorLinBus* (Vector) and *TosunLinBus* (TOSUN) open the LIN channel of an adapter through
the vendor's API, so LIN works on Windows (and with Kvaser on Linux) without sllin. Create a connection with bus
type **LIN**, one of these interfaces, and the **Baud rate** of the bus (1000 to 20000; 19200 by default): the
adapter is set to it. Everything else works as described in [LIN](../user-guide/lin.md).

| Interface | Channel |
|---|---|
| `plin` | The PLIN-API hardware handle: `1`, `2`, … (Detect lists them; a PCAN-USB Pro has two LIN channels) |
| `kvaser_lin` | The CANlib channel number of the LIN Leaf: `0`, `1`, … (as Kvaser Device Guide numbers them) |
| `vector_lin` | The channel's index in the Vector driver configuration (Detect lists the channels with LIN) |
| `tosun_lin` | `[SERIAL:]CHANNEL` as for [TOSUN devices](#tosun-devices); Detect lists the LIN channels. `@slave` only listens (see there) |

The adapter is the LIN **master** by default. Add `@slave` to the channel (`1@slave`) to make it a slave:

- **Master**: a sent data frame is a header with its response; a sent remote frame is a header only, which a slave
  answers. The LIN Schedule view runs schedule tables this way.
- **Slave**: a sent data frame sets the response the adapter gives from then on when the master sends that
  frame's header. A slave whose responses have not been set only listens. **Listen only** opens the adapter as
  such a silent slave.

Received frames are data frames; a header that no slave answered is a remote frame, and a frame with a checksum,
parity or sync error is an error frame. The adapter's own responses are shown with **Receive own messages**.
Checksums are the enhanced (LIN 2.x) model, with the classic one for the diagnostic frames 0x3C and 0x3D.

Details per adapter:

- **PEAK** (Windows only; PEAK has no PLIN-API for Linux or macOS): when PLIN-View Pro or another program already
  runs the adapter in the same mode and baud rate, CANExplorer joins it without re-initialising it.
- **Kvaser** needs the LIN transceiver powered from the LIN side. LIN 2.x checksums need firmware 2.5.1 or later.
  With older firmware the stored settings apply.
- **Vector** needs init access to the channel, so close CANoe and other programs that configure it. The XL
  Driver Library wants each frame's response length before the channel starts. CANExplorer leaves lengths
  undefined and expects the device to take them from the bus. If the device reports errors instead, the lengths
  can be fixed from a script: `can.Bus(interface='vector_lin', channel='1', dlc={0x10: 4})`. A master's own
  response stays set for its identifier, so later headers for that identifier are answered with it again.

All three were written from the vendors' published APIs: PEAK's PLIN-API, Kvaser's open-source LINlib wrapper
and Vector's `vxlapi.h`. They have been tested against simulated libraries, not yet on real adapters. Lipowsky
Baby-LIN adapters are not supported: their library is only available to Lipowsky's customers.

## J2534 pass-thru devices

*J2534Bus* opens the CAN bus of a vehicle interface through its SAE J2534 (version 04.04) driver, the standard
programming interface of workshop and flashing tools: Drew Technologies Mongoose and CarDAQ, Tactrix OpenPort 2.0,
and the J2534 drivers of Bosch, Autel, Kvaser, PEAK, Intrepid and many others.

The channel is the device's name as its driver registers it (**Detect** lists them), or the path of the driver's
library (`C:\Program Files\Vendor\j2534_64.dll`) for drivers that are not registered.

### 32-bit drivers

CANExplorer is a 64-bit program, and a 64-bit program cannot load a 32-bit driver, which many J2534 drivers are.
These drivers run in the **J2534 bridge**, a small 32-bit program that CANExplorer starts for the connection and
talks to through a pipe (no network port). The connection then shows *(32-bit bridge)*. CANExplorer finds the
bridge:

1. The program or the 32-bit Python named by the environment variable `CANEXPLORER_J2534_BRIDGE`
   (e.g. `C:\Python312-32\python.exe`).
2. `j2534-bridge32\j2534-bridge32.exe` next to CANExplorer: the Windows installer contains it.
3. When run from source, a 32-bit Python installed from [python.org](https://www.python.org/downloads/windows/)
   (*Windows installer (32-bit)*), found by the `py` launcher. It needs no packages.

Without a bridge, **Detect** leaves 32-bit drivers out, and opening one by name says how to get one. Drivers of
other architectures, such as 64-bit drivers for a 32-bit program, are not supported.

The bus runs at the connection's bitrate, if the device supports it, and receives 11 and 29 bit identifiers with
the device's timestamps. **Receive own messages** uses the device's loopback. J2534 04.04 has no listen only mode,
no CAN FD and no error frames. A device is used by one program at a time.

## RP1210 heavy-duty adapters

*Rp1210Bus* opens a CAN bus through a TMC **RP1210** adapter — the data-link adapters of the heavy-duty world
(trucks, buses, agricultural and construction equipment): the Nexiq USB-Link, DG Technologies DPA 5, Noregon DLA+,
Cummins INLINE and others. These are the adapters you reach a J1939 bus with; CANExplorer uses their RP1210 CAN
protocol, so you see the raw frames (decode them with the [J1939 protocol](../user-guide/j1939.md) decoder).

The channel is the driver's API name and a device id, `API:DeviceID`:

| Channel | Bus |
|---|---|
| `NULN2R32:1` | Device 1 of a Nexiq USB-Link 2 (the API name is the driver's, from `RP121032.INI`) |
| `DGDPA5MA:1` | Device 1 of a DG Technologies DPA 5 |
| `NULN2R32` | The driver's first device (the id may be left off) |

**Detect** lists the installed drivers and their devices, read from `RP121032.INI` in the Windows directory and
each vendor's own `<API>.INI`. The bus runs at the connection's bitrate and receives 11 and 29 bit identifiers;
**Receive own messages** adds sent frames locally. RP1210 (04.00) here is classic CAN only — no CAN FD, no
listen-only mode.

The RP1210 specification is sold by the TMC and not public. CANExplorer's message layout (a type byte, then the
identifier in 2 bytes for 11-bit and 4 bytes for 29-bit identifiers) follows open RP1210 code: the University of
Tulsa's [PyRP1210](https://github.com/Heavy-Vehicle-Networking-At-U-Tulsa/PyRP1210) and
[dfieschko/RP1210](https://github.com/dfieschko/RP1210). It has not been checked against an adapter here: if 11-bit
frames show wrong identifiers or lose data bytes, please [report it](https://github.com/AKJ7/CANExplorer/issues/new/choose).
J1939 uses 29-bit identifiers only.

RP1210 drivers are **32-bit** Windows DLLs. A 64-bit program cannot load them, so to use an RP1210 adapter run
CANExplorer as 32-bit Python (from [python.org](https://www.python.org/downloads/windows/), *Windows installer
(32-bit)*); opening an adapter from a 64-bit build says so plainly.

## ETAS devices

*EtasBus* opens one CAN channel of an ETAS interface through ETAS BOA (the Basic Open API), which the ETAS device
drivers install. The channel is the BOA URI that **Detect** lists, such as `ETAS://USB/ES582.1:12345/CAN:1`; BOA's
virtual channels (`ETAS://VIRTUAL:VXL/CANCARD:100/CAN:1`) work too.

CANExplorer has its own backend under the python-can name `etas`, in place of python-can's. It uses python-can's
binding of BOA and differs where python-can's backend kept devices from working:

- Before opening a channel it reads what the controller supports. CAN FD is refused with a plain message when the
  controller has no CAN FD or the data bit rate is above its maximum. In CAN FD mode the controller samples once
  per bit; in classic CAN it samples three times where the controller offers it, otherwise once. python-can always
  asked for three, which some drivers refuse in CAN FD mode.
- When opening fails, the controller is released. Before, one failed attempt left the channel held until
  CANExplorer was restarted.
- An error shows the driver's own description next to its code.
- **Detect** lists the `CAN:` nodes of each device. python-can listed a device whose name contains `CAN:`
  (`SuperCAN:3c04469d`) instead of its channels.
- Filters given to the bus (in scripts or a python-can configuration) are applied.

The bit timing is python-can's: sample point 80 %, 10 time quanta per bit and a synchronisation jump width of 1, in
both phases. Scripts and python-can configurations can change it with `sample_point`, `btl_cycles`, `sjw`,
`data_sample_point`, `data_btl_cycles` and `data_sjw` (`can.Bus(interface='etas', channel=…, fd=True,
data_bitrate=2_000_000, data_btl_cycles=20)`).

`canexplorer --check-interfaces` says whether BOA is found and how many channels it lists.

!!! note "Experimental"
    Written from ETAS's BOA headers and python-can's binding, and tested against a simulated BOA library — not yet
    on a device. If a channel does not open, the error message and the system report (**Copy System Report**)
    say why; please include both in a report.

## USB-CAN Analyzer modules

*UsbCanAnalyzerBus* opens the widely sold "USB-CAN Analyzer" modules: a CH340 USB serial chip (USB ID `1A86:7523`)
in front of a CAN controller, sold by Seeed Studio and many others. The channel is the module's serial port (`COM5`,
`/dev/ttyUSB0`, `/dev/cu.usbserial-…`); **Detect** lists the ports of CH340 chips — the same chip is in many other
devices (Arduino clones, programmers), so a port listed is not necessarily a USB-CAN module.

The module takes bit rates of 1 Mbit/s, 800, 500, 400, 250, 200, 125, 100, 50, 20, 10 and 5 kbit/s, standard and
extended identifiers, and the modes normal, **Listen only** (silent) and, from scripts, `mode='loopback'` or
`'loopback_silent'`. It does not show sent frames; **Receive own messages** adds them to the trace locally.

The serial protocol (2 000 000 baud, a 20-byte settings frame with a checksum, data frames framed by AA … 55) was
checked byte by byte against the open-source [kobolt/usb-can](https://github.com/kobolt/usb-can) driver and
python-can's `seeedstudio` backend, which drive the same modules. Compared with `seeedstudio`, this backend reads the
stream in blocks, resynchronises on the next frame after garbage or an impossible frame, lists the modules in
Detect and hands frames over in batches.

Limits: no CAN FD, no identifier filter, no error frames or error counters (the module's status answer is not
documented), and remote frames are not sent; received remote frames are read as python-can reads them, which is not
confirmed. Timestamps are taken on arrival at the computer.

!!! note "Experimental"
    Tested against a simulated module (a serial loopback), not yet on hardware.

## ZLG interfaces

*ZlgBus* opens one channel of a ZLG CAN or CAN FD interface through ZLG's development library. The channel is
`DEVICE[:INDEX[:CHANNEL]]`:

| Channel | Bus |
|---|---|
| `USBCANFD-200U:0:1` | The second channel of the first USBCANFD-200U |
| `USBCAN-2E-U` | The first channel of the first USBCAN-2E-U |
| `USBCAN2:1:0` | The first channel of the second USBCAN-II (or ZLG's device type number instead of the name: `4:1:0`) |

Device names: `USBCAN1`, `USBCAN2` (USBCAN-II), `USBCAN-2E-U`, `USBCAN-4E-U`, `USBCAN-8E-U`, `USBCANFD-100U`,
`USBCANFD-200U`, `USBCANFD-400U`, `USBCANFD-800U`, `USBCANFD-800H`, `USBCANFD-MINI`. The USBCANFD series takes the
bit rates 1000, 800, 500, 250, 125, 100 and 50 kbit/s and the data bit rates 5, 4, 2 and 1 Mbit/s, 800, 500, 250,
125 and 100 kbit/s (ISO CAN FD; its 120 Ω termination is switched on); the classic devices 1000 down to 50 kbit/s.
These are the standard rates of ZLG's property tables. **Receive own messages** uses the devices' self-reception;
**Listen only** their listen-only mode.

Install ZLG's driver, and the development library (*ZLGCAN上位机二次开发库*, `CAN_lib.zip` from zlg.cn): put
`zlgcan.dll` with its `kerneldlls` folder on `PATH`, or set `CANEXPLORER_ZLGCAN` to the DLL's path. The library is
Windows-only, so is this interface.

!!! note "Experimental"
    Written from ZLG's published header files and its interface manual (V1.21), with the structure layouts checked
    against the headers, and tested against a simulated library — not yet on a device. Reports of it working, or
    not, on your interface are welcome.

## Toomoss adapters

*ToomossBus* opens one CAN channel of a Toomoss USB2XXX adapter (the USB2CAN and USB2CANFD products) through
Toomoss's USB2XXX library. The channel is `DEVICE[:CHANNEL]`: the adapter, numbered from 0 in the order the library
finds them, and its CAN channel, 0 for CAN1 and 1 for CAN2 — `0:1` is CAN2 of the first adapter. **Detect** lists
the channels of the connected adapters.

Turn on **CAN FD** for USB2CANFD adapters, which use Toomoss's CAN FD functions (ISO CRC, automatic
retransmission); the bit timing comes from the library, or else from Toomoss's 40 MHz formula at a 75 % sample
point. Classic USB2CAN adapters take the bit timing from the library for the connection's bitrate and have a
listen-only mode; CAN FD adapters do not. The adapter's 120 Ω termination is switched on.

Install Toomoss's driver and put its USB2XXX library (with the `libusb` it comes with, from Toomoss's
*USB2XXX_Example* or its software download) where the system finds libraries, or set `CANEXPLORER_TOOMOSS` to its
path.

!!! note "Experimental"
    Written from Toomoss's published C headers (`usb_device.h`, `usb2can.h`, `usb2canfd.h`), with the structure
    layouts checked against them, and tested against a simulated library — not yet on a device. Where Toomoss's own
    Python and C headers differ (the size of `CANFD_INIT_CONFIG.Mode`), the C header is followed.

## TOSUN devices

*TosunBus* opens one CAN or CAN FD channel of a TOSUN device (TC1011, TC1013, TC1016, TC1034, TC1026 and the other
devices TSMaster and TOSUN's libTSCAN drive), and *TosunLinBus* one of its LIN channels. The channel is
`[SERIAL:]CHANNEL`, with channels numbered from 0:

| Channel | Meaning |
|---|---|
| `0` (or empty) | The first CAN channel of the first TOSUN device |
| `1` | The second channel of the first device |
| `A1B2C3D4E5F6:1` | The second channel of the device with that serial number |

**Detect** lists the channels of the connected devices with their serial numbers, and whether they have CAN FD.
Several connections can use different channels of one device at the same time.

- **CAN FD**: ISO CAN FD; add `fd_non_iso=True` (in a python-can configuration or a script) for non-ISO CAN FD. The
  bitrate and data bitrate are passed to the library as they are, so any rate the device supports works.
- **Termination**: the device's 120 Ω resistor is switched on; `termination=False` switches it off.
- **Listen only**: libTSCAN has no listen-only mode. CANExplorer selects the controller mode TOSUN calls *ACK off*,
  in which the device sends no acknowledgements, and refuses to send. Whether the controller also stays silent on
  errors in that mode is not documented.
- **Receive own messages** uses the device's TX echo; the echoed frames are marked as sent.
- **Timestamps** come from the device's hardware clock.
- **Error frames** received by the device appear in the trace. Sending error frames is not possible: libTSCAN
  documents no way to do it.
- **LIN**: as master, a sent data frame is published with its response and a sent remote frame is a header only,
  which a slave answers. TOSUN's published sources do not show how a slave sets its response, so `@slave` opens the
  channel as a listener (TOSUN's *monitor* node) and sending on it is refused. Frames with a non-zero error status
  are shown as error frames with the device's code; TOSUN publishes no list of these codes.

**Installing the library**: `pip install tscan.lib` (TOSUN's own package, Apache-2.0) into the Python that runs
CANExplorer brings the Windows and Linux libraries; CANExplorer finds them there without loading the rest of the
package. Otherwise put TOSUN's `libTSCAN.dll` (Windows) or `libTSCANApiOnLinux.so` with its `libTSH.so` (Linux)
where the system finds libraries, or set `CANEXPLORER_TOSUN` to the library's path. On Linux the system needs
`libusb-1.0` and `libudev`, and USB access for your user: install the udev rule TOSUN ships (`99-tosun.rules`), or
the connection fails with error 2. `canexplorer --check-interfaces` reports whether the library was found and how
many channels it sees.

!!! note "Experimental"
    Written from TOSUN's own Python binding of libTSCAN (`tscan.lib` 1.5.9: function signatures, frame structures
    and constants) and TOSUN's LIN demo, and tested against a simulated library — not yet on a device.

## ELM327 and OBDLink adapters

*Elm327Bus* opens the CAN bus at a vehicle's OBD port through an OBD adapter with the ELM327 command set: the
OBDLink MX+, LX, SX and EX (STN chips) and ELM327 compatible adapters. Use it for
[diagnostics](../user-guide/diagnostics.md), reading OBD data and watching light traffic; for analysing a busy bus,
use a CAN interface.

| Channel | Adapter |
|---|---|
| `COM4`, `/dev/ttyUSB0`, `/dev/cu.usbserial-…` | A USB adapter (OBDLink SX, EX) |
| `COM7`, `/dev/rfcomm0`, `/dev/cu.OBDLinkMXP-STN-SPP` | A Bluetooth adapter (OBDLink MX+, LX), paired with the computer |
| `bt://00:11:22:33:44:55` | A Bluetooth adapter by its address, with no serial port to bind first (Linux only) |
| `ble://00:11:22:33:44:55`, `ble://OBDII` | A Bluetooth Low Energy dongle by its address or advertised name (see [below](#bluetooth-low-energy-dongles)); **experimental** |
| `socket://192.168.0.10:35000` | A WiFi adapter (its address and port) |

**Bluetooth**: pair the adapter in the system's Bluetooth settings first. Windows then creates a serial port
(*Standard Serial over Bluetooth link*, use the outgoing one), macOS a `/dev/cu.…` device. On Linux, either bind the
paired adapter to a serial port with `sudo rfcomm bind 0 <adapter address>` and open `/dev/rfcomm0`, or skip that and
give the address directly as `bt://<address>` (optionally `bt://<address>/<channel>`; CANExplorer opens an RFCOMM
connection itself). Bluetooth Low Energy dongles have a channel of their own, `ble://`, see below.

The adapter is found at 115200, 38400 or 9600 baud; *serial_baudrate* sets one. It is reset when the connection
opens and runs at the connection's bitrate: 500 kbit/s divided by a whole number (500, 250, 125, 100, 83.3, 50 …
kbit/s, not 1 Mbit/s). ELM327 compatibles without the `AT PB` command support only 500 and 250 kbit/s.

These adapters are made for diagnostics, not as CAN interfaces:

- They print every frame as text, and the serial link carries a few hundred frames per second. On a busy bus frames
  are lost; the adapter reports *BUFFER FULL* in the log. On many vehicles the OBD port is behind a gateway and only
  carries diagnostic traffic.
- Sending a frame interrupts monitoring and takes some tens of milliseconds; frames on the bus in the meantime are
  lost, but the responses to the frame are received. Cyclic transmission at short intervals is not possible.
- Classic CAN data frames with 1 to 8 bytes only: no CAN FD, no remote frames to send, no error frames. Timestamps
  are taken when a frame reaches the computer.
- **Listen only** keeps the adapter from acknowledging frames; sending is then not possible. The adapter does not
  show sent frames; **Receive own messages** adds them to the trace locally.

An adapter is used by one program at a time.

### Bluetooth Low Energy dongles

Many cheap OBD dongles (Veepeak BLE, vLinker, unbranded ELM327 clones) use Bluetooth Low Energy: they speak the same
ELM327 commands, over a GATT service instead of a serial port. They work out of the box on Windows (10 and later),
macOS and Linux (BlueZ, with the computer's Bluetooth on), through [bleak](https://github.com/hbldh/bleak), which the
installers include. macOS asks once for permission to use Bluetooth; the snap needs
`sudo snap connect canexplorer:bluez`. Do not pair the dongle in the system settings.

- **Detect** in the connection dialog scans for 5 seconds and lists the dongles in range that advertise a known OBD
  service or an OBD-like name (`ble://<address>`).
- The channel is `ble://<address>` or `ble://<advertised name>`. On macOS the address is the device UUID
  CoreBluetooth gives (as Detect lists it).
- The dongle's service is found by itself: the known layouts (service FFF0 with notify FFF1 and write FFF2, FFE0
  with FFE1 for both, 18F0 with 18F1/18F2, as the open-source
  [ha-elm327-ble](https://github.com/andrewgould/ha-elm327-ble) uses them), otherwise the first service with a
  notifying and a writable characteristic. For a dongle that needs others, name them:
  `ble://OBDII?notify=FFE4&write=FFE9` (16-bit or full UUIDs).

Some cheap dongles are dual-mode: classic Bluetooth (SPP, for Android) and BLE (for iPhones) under one address.
BlueZ may connect such a dongle over classic Bluetooth, which fails with
`org.bluez.Error.BREDR.ProfileUnavailable`. CANExplorer then opens it over RFCOMM at the same address, as with
`bt://<address>`. If that fails too, pair the dongle first (`bluetoothctl`, `pair <address>`; the PIN is usually
1234 or 0000) and connect with `bt://<address>`.

Everything else is as for the other ELM327 adapters above. A BLE link carries fewer frames per second than USB, so
monitoring a busy bus loses more frames. Tested against a simulated dongle, not yet on real ones: reports are
welcome.

## GM Class 2 (SAE J1850 VPW)

*Elm327VpwBus* (`elm327_vpw`) opens a **GM "Class 2" / SAE J1850 VPW** bus — the 10.4 kbit/s single-wire bus of
1996–2007 GM vehicles, not CAN — through an ELM327/OBDLink adapter put into protocol 2. The channel is the
adapter's serial port, exactly as for the [ELM327 CAN interface](#elm327-and-obdlink-adapters) (USB, Bluetooth or
`socket://IP:35000` for WiFi). The bitrate is fixed at 10.4 kbit/s.

Each VPW frame is presented as a python-can frame whose extended identifier holds the three header bytes
(priority, target, source) and whose data is the payload, so the trace, dashboard, reverse engineering and
recording work on it like on any bus. Monitoring and diagnostics share the one adapter, which is half-duplex, so a
frame on the bus during a diagnostic request is missed. See [J1850 VPW / GM Class 2](../user-guide/j1850.md) for
the diagnostics page and scripting.

## K-Line (ISO 9141-2 / ISO 14230)

*Elm327KLineBus* (`elm327_kline`) opens a **K-Line** bus — the 10.4 kbit/s single-wire diagnostic bus of OBD-II
vehicles that do not use CAN (roughly 1996–2008: many European and Asian cars, and US cars before CAN was
mandated) — through an ELM327/OBDLink adapter put into one of its K-Line protocols. K-Line is not CAN; the bitrate
is fixed at 10.4 kbit/s.

The channel is the adapter's serial port, exactly as for the [ELM327 CAN interface](#elm327-and-obdlink-adapters)
(USB, Bluetooth or `socket://IP:35000` for WiFi), with an optional `@<protocol>` suffix choosing the K-Line
protocol:

| Suffix | Protocol |
|---|---|
| `@3` | ISO 9141-2 (5-baud slow initialisation) |
| `@4` | ISO 14230-4 KWP (5-baud slow initialisation) |
| `@5` (default) | ISO 14230-4 KWP (fast initialisation) |

For example `/dev/ttyUSB0@3` or `socket://192.168.0.10:35000@5`; without a suffix the default is ISO 14230-4 fast
init. Each K-Line frame is presented as a python-can frame whose extended identifier holds the three header bytes
(format, target, source) and whose data is the payload, so the trace, dashboard, reverse engineering and recording
work on it like on any bus, and the **K-Line** [protocol decoder](../user-guide/protocols.md) describes the service
payloads (KWP2000 and OBD-II/J1979).

K-Line is a request/response bus with no free-running traffic, so the trace usually shows frames only once a
tester has started a session — open the [OBD-II](../user-guide/obd.md) or [diagnostics](../user-guide/diagnostics.md)
page, or send a request; the ELM327 performs the slow or fast initialisation itself on the first request. The
adapter is half-duplex, so a frame on the bus during a request can be missed.

## K-Line through a plain KKL cable

*KLineRawBus* (`kline_raw`) opens a K-Line through a plain **KKL cable**: a USB serial chip with a K-Line level
shifter and nothing else (the cheap "VAG KKL 409.1" style cables). Unlike an [ELM327](#k-line-iso-9141-2-iso-14230),
such a cable has no protocol logic, so CANExplorer initialises the K-Line, times every byte and frames the messages
itself — so it also speaks K-Line protocols an ELM327 cannot:

| Suffix | Protocol and initialisation |
|---|---|
| `@kwp-fast` (default) | KWP2000 on K-Line (ISO 14230-2), fast init: the line held low 25 ms and high 25 ms, then StartCommunication (0x81) |
| `@kwp-slow` | KWP2000, 5-baud init: the target address sent at 5 bit/s, then the sync byte 0x55, two keywords and their handshake; about 2.5 s |
| `@kw1281`, `@kw1281:9600` | [VW KW1281](../user-guide/kwp2000-tp20.md#vw-kw1281): the module address with odd parity at 5 bit/s, keywords 01 8A, then blocks with a complement for every byte; 10400 baud unless given (some modules answer at 9600 or 4800) |

**KW1281 mode** differs from the KWP2000 modes: the backend runs the whole link — it wakes the module up on the first
request to its address (a request to another address ends the link and wakes that one), acknowledges the module's
blocks, and exchanges ACK blocks while you ask nothing, so the module does not drop the link. Each block is one
frame (extended identifier `0x12810000 | address`, data = title and block data; blocks a module sends on its own
after the wake-up have `0x100` added); keep-alive ACKs are not shown, but the ACK or NAK that ends an answer is. Every
byte is answered with its complement, so a block takes about 5 ms per byte (the pause before each byte, `byte_delay`) plus the USB chip's latency: set an FTDI
cable's latency timer to 1 ms for faster blocks. Timing is in `Kw1281Timing`
(`can_explorer.core.interfaces.kw1281_link`); block counter mismatches are counted (`counter_errors`), not refused.

The rest of this section is about the KWP2000 modes.

For example `/dev/ttyUSB0@kwp-slow` or `COM5`. Frames are presented exactly as `elm327_kline` presents them — the
format, target and source bytes in the extended identifier, the payload as the data — so the
[KWP2000 & coding page](../user-guide/kwp2000-tp20.md) (transport **K-Line**), the **K-Line** decoder and
recordings work the same on both.

How it behaves:

- **Initialisation** runs on the first request to a target, again when the target changes, and after more than
  5 s without traffic (P3max: the module has ended the session). Keep a session open with TesterPresent — the
  KWP2000 page does this by itself.
- **Timing**: requests go out at least 55 ms (P3min) after the last byte on the line, their bytes 5 ms apart (P4);
  10400 bit/s. The values are in `KLineTiming` and can be changed from a script.
- **Echo**: the K-Line is a single wire, so every byte sent comes back; the backend checks it and reports a
  mismatch (a collision, or a cable that does not echo).
- **Checksum**: frames with a wrong checksum are dropped and counted (`checksum_errors`).
- **Sending does not block**: a request is queued and sent from the backend's own thread. A failed initialisation
  (no module at that address) is logged, and the client sees no answer.

Limits: **experimental** — checked against a simulated cable and module, not yet against real hardware. The bit
timing comes from user space, so it is only as good as the USB serial chip and its driver: **FTDI cables** are the
recommended path; cables with a CH340 chip are known to be unreliable for the 5-baud initialisation on macOS and
Linux. ISO 9141-2 OBD framing and other K-Line protocols (such as VW KW1281) are not implemented yet. The
initialisation, StartCommunication request, checksum and header layout follow the open-source OBD9141 library and
agree with what the ELM327 prints for ISO 14230.

## SAE J1708

*J1708Bus* (`j1708`) opens a live **SAE J1708** bus — the 9600-baud two-wire (RS-485) serial bus of older heavy
trucks and buses — through a USB RS-485/J1708 adapter. J1708 is not CAN; it carries the
[J1587](../user-guide/protocols.md) application layer. The channel is the serial port, with an optional `@<baud>`
suffix for a non-standard rate (`/dev/ttyUSB0`, `COM5`, `/dev/ttyUSB0@9600`); the default is 9600 baud.

Each J1708 message — a MID (the transmitting module), its data and the trailing checksum — is presented as a
python-can frame whose identifier is the MID and whose data is the whole message, so the trace, dashboard,
recording and reverse engineering work on it; select the **J1587** [protocol decoder](../user-guide/protocols.md)
to describe the parameters.

Limitations:

- **Framing is by idle gaps.** The adapter delivers a byte stream with no explicit message boundaries, so messages
  are split where the line falls idle or at the 21-byte J1708 maximum. Two messages sent back to back with no
  detectable gap can be merged into one frame. An adapter that frames J1708 messages itself avoids this.
- **Sending is best-effort.** J1708 arbitrates by MID priority and bus timing, which a plain UART cannot reproduce,
  so a sent message may collide on a busy bus; the checksum is computed and appended automatically.
- **Detect** lists nothing: an ordinary serial port cannot be told from a J1708 adapter, so type the port.

## socketcand

*SocketCanDaemonBus* connects to a [socketcand](https://github.com/linux-can/socketcand) daemon over TCP (port
`29536` unless you set another) and uses its raw mode, so every frame of the remote SocketCAN interface reaches
CANExplorer.

**CAN FD** works when two things are true:

- the socketcand is recent enough to pass CAN FD frames (its raw mode answers `< fdframe … >` and accepts
  `< fdsend … >`), and
- the remote CAN interface is in FD mode, e.g. `ip link set can0 type can bitrate 500000 dbitrate 2000000 fd on`
  (or `ip link set vcan0 mtu 72` for a virtual bus). Change these settings while the interface is down.

The bit rates are set on the remote computer: socketcand does not take them from the connection dialog. The
bit-rate-switch (BRS) and error-state (ESI) flags are carried in both directions. CANExplorer also understands the
older CAN FD format of socketcand's 2020 `rawmode-canfd` branch (frames without flags, sent with `< sendfd … >`)
and switches to it once it receives such a frame. That format has no flags, so BRS and ESI are lost there.

!!! note
    When the remote interface is not in FD mode, socketcand drops CAN FD frames you send without reporting an
    error. Sending them looks successful, but nothing reaches the bus. Classic CAN frames are not affected.

## Adapters through SocketCAN

On Linux, most adapters have kernel drivers and appear as network interfaces (`can0`, `can1` …) that CANExplorer
opens with *SocketcanBus*. Among the drivers in the kernel:

| Kernel driver | Adapters |
|---|---|
| `peak_usb`, `peak_pci`, `peak_pciefd` | PEAK-System PCAN-USB, PCAN-USB FD, PCAN-PCI(e) |
| `kvaser_usb`, `kvaser_pci`, `kvaser_pciefd` | Kvaser USB, PCI and PCIe adapters |
| `gs_usb` | candleLight / gs_usb firmware: CANable, candleLight, CANtact, Geschwister Schneider USB/CAN |
| `ems_usb`, `esd_usb`, `etas_es58x`, `mcba_usb`, `ucan`, `usb_8dev` | EMS, esd, ETAS ES58x, Microchip CAN BUS Analyzer, Theobroma Systems, 8devices adapters |
| `mcp251x`, `mcp251xfd` | Microchip MCP2515 and MCP2517FD/MCP2518FD, e.g. on Raspberry Pi CAN hats |
| `m_can`, `flexcan`, `c_can`, `rcar_canfd` … | CAN controllers built into processors (embedded boards) |
| `slcan` (with `slcand`) | Serial slcan adapters as a network interface |
| `vcan`, `vxcan` | Virtual buses on one computer, and between network namespaces |

Which drivers a distribution includes varies; `ip -details link show can0` shows the driver of an interface.
On an interface set up for CAN XL (MTU 2060), *socketcan* also receives and sends its
[CAN XL](../user-guide/can-xl.md) frames.

### Busy SocketCAN buses

CANExplorer reads SocketCAN interfaces straight into compact columns, without python-can's per-frame message
objects; on a laptop no frames are lost up to 200 000 frames/s ([measurements](../development/building.md#results)).
It asks the kernel for an 8 MB receive buffer per connection, so short pauses of the application do not lose
frames. Without root the kernel grants at most `net.core.rmem_max` (often 208 KB or 4 MB); to allow the full size:

```bash
sudo sysctl -w net.core.rmem_max=8388608    # add net.core.rmem_max=8388608 to /etc/sysctl.d/ to keep it
```

Frames the kernel still had to drop are counted: the status bar shows *N frames lost* when there are any.
