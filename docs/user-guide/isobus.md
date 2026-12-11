# ISOBUS

Connections with the **ISOBUS** protocol have an **ISOBUS** view in the sidebar, beside the [J1939 view](j1939.md)
(nodes, address claims and trouble codes work on ISOBUS as on any J1939 network). The trace decodes the ISOBUS
messages, see [Protocol decoding](protocols.md#isobus).

The view works with the two object pools of an ISOBUS network:

- the **VT object pool** a working set (an implement's ECU) uploads to a Virtual Terminal: its masks, soft keys,
  buttons, numbers, strings, graphics and their attributes (the `.iop` file of ISOBUS designers);
- the **device descriptor object pool** (DDOP) a Task Controller client uploads: its device, the device elements
  (functions, bins, sections, connectors …), their process data and properties.

## Finding pools

- **Scan trace** collects the pools transferred in the trace (VT object pool transfers and TC object-pool
  transfers, reassembled from TP/ETP). Start the capture before the implement connects, as a working set uploads
  its pool once (a VT that already stored it loads it from memory instead).
- **Open file…** reads an `.iop` file or a binary DDOP. A file starting with `DVC` is read as a DDOP.
- **Save pool…** writes the selected pool's bytes, for an ISOBUS designer or a later look.

## Objects

Selecting a pool lists its objects as a tree. A VT pool starts with the working set, then the masks and the other
objects no object has as child (attribute objects, variables …); each object shows its ID, type, attributes (with
the objects they refer to, `ref`) and its position in its parent. A DDOP shows the device, then its elements with
their process data (DDI, name, properties and trigger methods) and properties (value with its value
presentation, e.g. `-20 mm`).

A pool is untrusted data: if it is damaged, or contains an object type whose layout is not known, the tree shows the
objects up to that point and the note above the list says where and why it stopped.

## Drawing a mask

**Draw** (or a click on a working set, data mask, alarm mask, container or window mask in the tree) draws the object
roughly: rectangles, ellipses, lines and polygons with their line and fill colours, strings and numbers with their
values (scaled as a VT would), buttons, and meters, bar graphs and pictures as dashed outlines. Colours are the VT's
default palette. It is a debugging aid, not a VT: fonts, pictures, clipping, scaling and the soft key area are not
reproduced.

## Uploading to a VT

**Upload to VT** (experimental) takes part in the network as a minimal working set: it claims an address (0x80, or
a free self-configurable one) with an agricultural NAME, waits for a VT to announce itself, and uploads the selected
object pool following the connection sequence of AgIsoStack++'s VT client — working set master and maintenance, get
memory, the object pool transfer (TP or ETP) and end of object pool. When the VT accepts the pool, the working set
is shown on it and maintenance messages keep it alive until **Stop working set**; when it refuses, the reason and
the faulty object are shown. The view does not react to the VT's soft keys and buttons, and it does not scale a pool
to the VT's screen.

This has been tested against a simulated VT, not yet a real one. Use it on a bench, not on a machine at work.

## Limits

ISO 11783 is not public. The object layouts follow the open-source [AgIsoStack++](https://github.com/Open-Agriculture/AgIsoStack-plus-plus)
(MIT): every VT object type it parses (the animation, external object and manufacturer-defined types it does not
parse stop the tree) and the DDOP objects (DVC, DET, DPD, DPT, DVP). The device object's extended structure label
(TC version 4 and later) is recognised by the object that follows it. The pools in the tests are AgIsoStack++'s
own sample pools.

A Task Controller client (uploading a DDOP and exchanging process data) is not available yet.

The [MCP interface](mcp.md) offers the same with `isobus_object_pools`.
