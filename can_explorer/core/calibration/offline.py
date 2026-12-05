"""Calibration without an ECU: an A2L together with a memory image (Intel HEX, S-record, or binary with a base
address), read and changed through the A2L with the same code as a live ECU (core/calibration/calibration.py).

- `ImageClient` is the calibration client of an image: `read`/`write` within its segments. Addresses outside the
  image raise; nothing is filled in.
- `OfflineCalibration` opens the pair, lists the characteristics whose memory is not (fully) in the image, reads and
  writes values, takes and applies datasets (JSON, DCM, CDFX), and saves the changed image **in its original
  format, changing only the records that hold changed bytes** (Intel HEX and S-record lines keep their layout;
  checksums of changed records are recomputed). Changes can be undone one by one.
- `compare_images` compares two images through the A2L, by characteristic, not by byte.

The saved image can be flashed with the existing XCP or UDS flashing. Qt-free.
"""

import asyncio
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from can_explorer.core.calibration.a2l import A2lDocument, A2lVariable, load_a2l
from can_explorer.core.calibration.calibration import (
    CalibrationError,
    CalibrationValue,
    Dataset,
    compare_datasets,
    read_dataset,
    read_value,
    write_dataset,
    write_value,
)
from can_explorer.core.diagnostics.flashing import INTEL_HEX_SUFFIXES, SREC_SUFFIXES, FlashImage, load_image

UNDO_LIMIT = 200


def _run(coroutine):
    """Run a coroutine of the calibration functions (they never wait on I/O for an image)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    raise RuntimeError('Use the async methods (read_async, …) inside an event loop')


class ImageClient:
    """The calibration client (read, write, byte_order, address_granularity) of a memory image."""

    def __init__(self, image: FlashImage, byte_order: str = 'little', address_granularity: int = 1):
        self.image = image
        self.byte_order = byte_order
        self.address_granularity = address_granularity
        self.segments = [[segment.address, bytearray(segment.data)] for segment in image.segments]
        self.changed: Set[int] = set()  # Addresses of bytes that differ from the loaded image
        self._original = {segment.address: bytes(segment.data) for segment in image.segments}
        self.journal: List[List[Tuple[int, bytes]]] = []  # Per write: (address, previous bytes)

    def _segment(self, address: int, size: int):
        for segment in self.segments:
            start, data = segment
            if start <= address and address + size <= start + len(data):
                return segment
        raise CalibrationError(f'0x{address:08X} (+{size} bytes) is not in the image')

    def contains(self, address: int, size: int) -> bool:
        try:
            self._segment(address, size)
        except CalibrationError:
            return False
        return True

    async def read(self, address: int, extension: int, size: int) -> bytes:
        address *= self.address_granularity
        start, data = self._segment(address, size)
        return bytes(data[address - start : address - start + size])

    async def write(self, address: int, extension: int, data: bytes) -> None:
        address *= self.address_granularity
        start, memory = self._segment(address, len(data))
        offset = address - start
        previous = bytes(memory[offset : offset + len(data)])
        if previous == bytes(data):
            return
        memory[offset : offset + len(data)] = data
        if self.journal:
            self.journal[-1].append((address, previous))
        self._mark(start, address, len(data))

    def _mark(self, start: int, address: int, size: int) -> None:
        original = self._original[start]
        memory = self._segment(address, size)[1]
        for index in range(address, address + size):
            if memory[index - start] != original[index - start]:
                self.changed.add(index)
            else:
                self.changed.discard(index)

    def begin(self) -> None:
        """Start an undo step: the writes until the next begin() are undone together."""
        self.journal.append([])
        del self.journal[:-UNDO_LIMIT]

    def undo(self) -> bool:
        while self.journal and not self.journal[-1]:
            self.journal.pop()
        if not self.journal:
            return False
        for address, previous in reversed(self.journal.pop()):
            start, memory = self._segment(address, len(previous))
            memory[address - start : address - start + len(previous)] = previous
            self._mark(start, address, len(previous))
        return True

    def byte(self, address: int) -> int:
        start, data = self._segment(address, 1)
        return data[address - start]

    def to_image(self) -> FlashImage:
        from can_explorer.core.diagnostics.flashing import Segment

        return FlashImage(
            [Segment(start, bytes(data)) for start, data in self.segments],
            self.image.start_address,
            self.image.path,
            self.image.header,
        )


def _intel_hex_patched(text: str, client: ImageClient) -> str:
    """The Intel HEX text with the data records that hold changed bytes rewritten (same address and length)."""
    lines = text.splitlines(keepends=True)
    base = 0
    out = []
    for line in lines:
        body = line.strip()
        if not body.startswith(':'):
            out.append(line)
            continue
        record = bytes.fromhex(body[1:])
        kind, offset = record[3], int.from_bytes(record[1:3], 'big')
        if kind == 0x02:
            base = int.from_bytes(record[4:-1], 'big') << 4
        elif kind == 0x04:
            base = int.from_bytes(record[4:-1], 'big') << 16
        if kind == 0x00:
            address, length = base + offset, record[0]
            if any(address + index in client.changed for index in range(length)):
                data = bytes(client.byte(address + index) for index in range(length))
                new = record[:4] + data
                new += bytes([(-sum(new)) & 0xFF])
                ending = line[len(line.rstrip('\r\n')) :]
                indent = line[: len(line) - len(line.lstrip())]
                hex_text = new.hex()
                out.append(indent + ':' + (hex_text.upper() if body[1:] == body[1:].upper() else hex_text) + ending)
                continue
        out.append(line)
    return ''.join(out)


def _srec_patched(text: str, client: ImageClient) -> str:
    out = []
    for line in text.splitlines(keepends=True):
        body = line.strip()
        kind = int(body[1]) if len(body) > 1 and body[0] in 'Ss' and body[1].isdigit() else -1
        if kind in (1, 2, 3):
            record = bytes.fromhex(body[2:])
            size = {1: 2, 2: 3, 3: 4}[kind]
            address = int.from_bytes(record[1 : 1 + size], 'big')
            length = len(record) - 2 - size
            if any(address + index in client.changed for index in range(length)):
                data = bytes(client.byte(address + index) for index in range(length))
                new = record[: 1 + size] + data
                new += bytes([(sum(new) & 0xFF) ^ 0xFF])
                ending = line[len(line.rstrip('\r\n')) :]
                hex_text = new.hex()
                hex_text = hex_text.upper() if body[2:] == body[2:].upper() else hex_text
                out.append(line[: len(line) - len(line.lstrip())] + body[:2] + hex_text + ending)
                continue
        out.append(line)
    return ''.join(out)


class OfflineCalibration:
    """An A2L and a memory image, edited without an ECU."""

    def __init__(
        self,
        a2l: str | Path | A2lDocument,
        image_path: str | Path,
        base_address: int = 0,
        byte_order: Optional[str] = None,
    ):
        self.document = a2l if isinstance(a2l, A2lDocument) else load_a2l(a2l)
        self.image_path = Path(image_path)
        self.base_address = base_address
        self.image = load_image(self.image_path, base_address)
        self.client = ImageClient(self.image, byte_order or self.document.byte_order or 'little')

    # What the image holds

    def characteristics(self) -> List[A2lVariable]:
        return [v for v in self.document.variables if v.kind != 'MEASUREMENT' and not v.unsupported]

    async def missing_async(self) -> List[str]:
        """The characteristics whose memory is not (fully) in the image: listed, never filled in."""
        names = []
        for variable in self.characteristics():
            try:
                await self.read_async(variable.name)
            except CalibrationError as e:
                if 'not in the image' in str(e):
                    names.append(variable.name)
        return names

    def missing(self) -> List[str]:
        return _run(self.missing_async())

    def variable(self, name: str) -> A2lVariable:
        variable = self.document.variable(name)
        if variable is None:
            raise CalibrationError(f'{name} is not in the A2L')
        return variable

    # Values

    async def read_async(self, name: str) -> CalibrationValue:
        return await read_value(self.client, self.variable(name), self.document)

    async def write_async(self, name: str, value: Any, axes: Optional[List] = None) -> None:
        self.client.begin()
        await write_value(self.client, self.variable(name), value, self.document, axes)

    def read(self, name: str) -> CalibrationValue:
        return _run(self.read_async(name))

    def write(self, name: str, value: Any, axes: Optional[List] = None) -> None:
        _run(self.write_async(name, value, axes))

    def undo(self) -> bool:
        """Undo the last write (or dataset); False when there is nothing to undo."""
        return self.client.undo()

    @property
    def dirty(self) -> bool:
        return bool(self.client.changed)

    # Datasets

    async def take_dataset_async(self, names: Optional[Iterable[str]] = None) -> Tuple[Dataset, Dict[str, str]]:
        return await read_dataset(self.client, self.document, names)

    async def apply_dataset_async(self, dataset: Dataset) -> Dict[str, str]:
        self.client.begin()
        return await write_dataset(self.client, self.document, dataset)

    def take_dataset(self, names: Optional[Iterable[str]] = None) -> Tuple[Dataset, Dict[str, str]]:
        return _run(self.take_dataset_async(names))

    def apply_dataset(self, dataset: Dataset) -> Dict[str, str]:
        """Write a dataset (JSON, DCM or CDFX loaded with load_dataset); returns the errors by name."""
        return _run(self.apply_dataset_async(dataset))

    # Saving

    def save(self, path: Optional[str | Path] = None) -> Path:
        """Write the image in the format of the file it came from: HEX and S-record files with only the records of
        changed bytes rewritten; binary files whole."""
        target = Path(path) if path is not None else self.image_path
        suffix = self.image_path.suffix.lower()
        raw = self.image_path.read_bytes()
        if suffix in INTEL_HEX_SUFFIXES or (suffix not in SREC_SUFFIXES and raw[:1] == b':'):
            target.write_text(_intel_hex_patched(raw.decode('latin-1'), self.client), encoding='latin-1', newline='')
        elif suffix in SREC_SUFFIXES or raw[:1] in (b'S', b's'):
            target.write_text(_srec_patched(raw.decode('latin-1'), self.client), encoding='latin-1', newline='')
        else:
            ((start, data),) = self.client.segments
            target.write_bytes(bytes(data))
        if target == self.image_path:
            self.image = load_image(self.image_path, self.base_address)
            self.client = ImageClient(self.image, self.client.byte_order)
        return target


async def compare_images_async(
    a2l: str | Path | A2lDocument,
    reference: str | Path,
    other: str | Path,
    base_address: int = 0,
    tolerance: float = 1e-6,
) -> Dict[str, Any]:
    """The characteristics that differ between two images of the same A2L (as compare_datasets reports them), and
    the ones that could be read in only one of them."""
    document = a2l if isinstance(a2l, A2lDocument) else load_a2l(a2l)
    first = OfflineCalibration(document, reference, base_address)
    second = OfflineCalibration(document, other, base_address)
    dataset_a, errors_a = await first.take_dataset_async()
    dataset_b, errors_b = await second.take_dataset_async()
    return {
        'differences': compare_datasets(dataset_a, dataset_b, tolerance),
        'only_in_reference': sorted(set(dataset_a) - set(dataset_b)),
        'only_in_other': sorted(set(dataset_b) - set(dataset_a)),
        'unreadable': sorted(set(errors_a) & set(errors_b)),
    }


def compare_images(
    a2l: str | Path | A2lDocument,
    reference: str | Path,
    other: str | Path,
    base_address: int = 0,
    tolerance: float = 1e-6,
) -> Dict[str, Any]:
    """compare_images_async outside an event loop."""
    return _run(compare_images_async(a2l, reference, other, base_address, tolerance))
