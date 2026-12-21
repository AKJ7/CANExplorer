"""CAN XL frames in log files: can-utils candump logs (.log) and pcap/pcapng captures (LINKTYPE_CAN_SOCKETCAN).

python-can's candump reader fails on the first CAN XL line (`45123#81:00:12345678#11…`), so a log recorded on a
CAN XL bus could not be replayed at all. `CandumpLogReader` reads such logs: python-can parses the CAN CC and CAN FD
lines, this module the CAN XL ones. As a python-can reader it yields only `can.Message`s and counts the CAN XL frames
it skips (`canxl_frames`); with `include_canxl=True` it yields the CAN XL frames too, as `CanXlFrame`, in file order,
and with `as_messages` as XlMessages (core/bus/canxl.py) for the trace. `open_log_reader` is the reader every log
consumer in CANExplorer uses, `open_log_writer` the writer of recordings and exports: CAN XL frames go into candump
logs, and are skipped (and counted) in the other formats, which python-can writes without CAN XL.

A LINKTYPE_CAN_SOCKETCAN record carries a CAN CC, CAN FD or CAN XL frame; the CAN CC/FD header is big-endian
(identifier with flags, length, FD flags, reserved, len8_dlc) per tcpdump.org's LINKTYPE_CAN_SOCKETCAN page.
"""

import gzip
import struct
from pathlib import Path
from typing import Iterable, Iterator, List, Optional, Union

import can
from can.io.canutils import CanutilsLogReader

from can.io.canutils import CanutilsLogWriter

from can_explorer.core.bus import canxl
from can_explorer.core.bus.canxl import CanXlError, CanXlFrame, XlMessage
from can_explorer.core.logs.log_formats import GZIP, log_suffix
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

LINKTYPE_CAN_SOCKETCAN = 227
CAN_EFF_FLAG, CAN_RTR_FLAG, CAN_ERR_FLAG = 0x80000000, 0x40000000, 0x20000000
CANFD_BRS, CANFD_ESI, CANFD_FDF = 0x01, 0x02, 0x04
_CC_HEADER = struct.Struct('>IBBBB')  # LINKTYPE_CAN_SOCKETCAN CAN CC/FD header

Frame = Union[CanXlFrame, can.Message]


def _frame_token(line: str) -> Optional[str]:
    """The frame field of a candump log line `(timestamp) channel frame [R|T]`."""
    parts = line.split()
    return parts[2] if len(parts) >= 3 else None


def parse_candump_line(line: str) -> Optional[CanXlFrame]:
    """The CAN XL frame of a candump log line, or None when the line holds another frame or none."""
    parts = line.split()
    if len(parts) < 3 or not canxl.is_candump_frame(parts[2]):
        return None
    try:
        timestamp = float(parts[0].strip('()'))
    except ValueError:
        raise CanXlError(f'Invalid timestamp in candump line: {line.strip()!r}') from None
    frame = canxl.parse_candump(parts[2])
    is_rx = not (len(parts) > 3 and parts[3].upper() == 'T')
    return CanXlFrame(**{**frame.__dict__, 'timestamp': timestamp, 'channel': parts[1], 'is_rx': is_rx})


def format_candump_line(frame: Frame) -> str:
    """A candump log line (no newline) for a CAN XL frame or a can.Message, as `candump -l` writes them."""
    if isinstance(frame, CanXlFrame):
        direction = ' R' if frame.is_rx else ' T'
        return f'({frame.timestamp:f}) {frame.channel or "can0"} {canxl.format_candump(frame)}{direction}'
    msg = frame
    channel = msg.channel if msg.channel not in (None, '') else 'can0'
    if isinstance(channel, int) or str(channel).isdigit():
        channel = f'can{channel}'
    if msg.is_error_frame:
        return f'({msg.timestamp:f}) {channel} {CAN_ERR_FLAG | 0x80:08X}#'
    ident = f'{msg.arbitration_id:08X}' if msg.is_extended_id else f'{msg.arbitration_id:03X}'
    direction = ' R' if msg.is_rx else ' T'
    if msg.is_remote_frame:
        return f'({msg.timestamp:f}) {channel} {ident}#R{direction}'
    if msg.is_fd:
        fd_flags = (CANFD_BRS if msg.bitrate_switch else 0) | (CANFD_ESI if msg.error_state_indicator else 0)
        return f'({msg.timestamp:f}) {channel} {ident}##{fd_flags:X}{bytes(msg.data).hex().upper()}{direction}'
    return f'({msg.timestamp:f}) {channel} {ident}#{bytes(msg.data).hex().upper()}{direction}'


class CandumpLogReader(CanutilsLogReader):
    """A candump log reader that understands CAN XL lines. Yields can.Messages (and, with `include_canxl`, CanXlFrames)."""

    def __init__(self, file, include_canxl: bool = False, as_messages: bool = False, **kwargs):
        path = Path(file) if isinstance(file, (str, Path)) else None
        if path is not None and path.name.lower().endswith(GZIP):
            file = gzip.open(path, mode='rt')
        super().__init__(file, **kwargs)
        self._yield_canxl = include_canxl or as_messages
        self._as_messages = as_messages
        self.canxl_frames = 0  # CAN XL frames met so far (skipped unless `include_canxl`)

    def __iter__(self) -> Iterator[Frame]:  # type: ignore[override]
        original = self.file
        pending: List[CanXlFrame] = []

        def other_lines():
            for line in original:
                token = _frame_token(line)
                if token is not None and canxl.is_candump_frame(token):
                    self.canxl_frames += 1
                    if self._yield_canxl:
                        frame = parse_candump_line(line)
                        pending.append(frame.to_message() if self._as_messages else frame)
                    continue
                yield line

        self.file = other_lines()
        try:
            for msg in super().__iter__():  # Ends with stop(), which closes the generator only
                if pending:  # The CAN XL frames that came before this line in the file
                    yield from pending
                    pending.clear()
                yield msg
            yield from pending
        finally:
            self.file = original
            original.close()


def open_log_reader(path: Union[str, Path], canxl: bool = False):
    """A python-can reader for a log file: python-can's own, except for candump logs, which may hold CAN XL lines:
    with `canxl` read as XlMessages, else skipped and counted (see CandumpLogReader)."""
    if log_suffix(path) in ('.log', '.log' + GZIP):
        return CandumpLogReader(str(path), as_messages=canxl)
    return can.LogReader(str(path))


class CandumpLogWriter(CanutilsLogWriter):
    """python-can's candump log writer, which also writes CAN XL frames (XlMessages)."""

    def on_message_received(self, msg: can.Message) -> None:
        if not isinstance(msg, XlMessage):
            super().on_message_received(msg)
            return
        if self.last_timestamp is None:
            self.last_timestamp = msg.timestamp or 0.0
        frame = msg.to_frame()
        if not frame.timestamp or frame.timestamp < self.last_timestamp:  # As python-can does for the others
            frame = CanXlFrame(**{**frame.__dict__, 'timestamp': self.last_timestamp})
        channel = msg.channel if msg.channel is not None else self.channel
        if isinstance(channel, int) or str(channel).isdigit():
            channel = f'can{channel}'
        frame = CanXlFrame(**{**frame.__dict__, 'channel': str(channel)})
        self.file.write(format_candump_line(frame) + '\n')


class SkippingCanXl(can.Listener):
    """A python-can writer for a format without CAN XL: CAN XL frames are left out and counted (`skipped`)."""

    def __init__(self, writer: can.Listener, path: Union[str, Path]):
        self._writer = writer
        self._path = Path(path)
        self.skipped = 0

    def __getattr__(self, name):
        return getattr(self._writer, name)

    def __enter__(self) -> 'SkippingCanXl':
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def on_message_received(self, msg: can.Message) -> None:
        if isinstance(msg, XlMessage):
            if not self.skipped:
                logger.warning(
                    f'{self._path.name}: CAN XL frames are left out; record to a candump log (.log) to keep them'
                )
            self.skipped += 1
            return
        self._writer.on_message_received(msg)

    def stop(self) -> None:
        self._writer.stop()


def open_log_writer(path: Union[str, Path]) -> can.Listener:
    """A python-can writer for a log file that handles CAN XL frames: written to candump logs, skipped elsewhere."""
    suffix = log_suffix(path)
    if suffix == '.log':
        return CandumpLogWriter(str(path))
    if suffix == '.log' + GZIP:
        return CandumpLogWriter(gzip.open(path, mode='wt'))
    if suffix == '.db':
        from can_explorer.core.logs.sqlite_log import SqliteLogWriter

        return SkippingCanXl(SqliteLogWriter(str(path)), path)
    return SkippingCanXl(can.Logger(str(path)), path)


def read_candump(path: Union[str, Path]) -> List[Frame]:
    """All frames of a candump log, CAN XL frames included, in file order."""
    with CandumpLogReader(str(path), include_canxl=True) as reader:
        return list(reader)


def write_candump(path: Union[str, Path], frames: Iterable[Frame]) -> int:
    """Write frames (CAN XL frames and can.Messages) as a candump log; returns the number written."""
    count = 0
    opener = gzip.open if str(path).lower().endswith(GZIP) else open
    with opener(path, 'wt') as file:
        for frame in frames:
            file.write(format_candump_line(frame) + '\n')
            count += 1
    return count


def parse_socketcan_record(record: bytes, timestamp: float = 0.0, channel: str = '') -> Frame:
    """A frame from a LINKTYPE_CAN_SOCKETCAN record: CAN XL when the XLF bit is set, else CAN CC or CAN FD."""
    if canxl.is_canxl(record):
        return canxl.parse_pcap(record, timestamp, channel)
    if len(record) < _CC_HEADER.size:
        raise CanXlError(f'A LINKTYPE_CAN_SOCKETCAN record has at least {_CC_HEADER.size} bytes')
    can_id, length, fd_flags, _, len8_dlc = _CC_HEADER.unpack_from(record)
    fd = len(record) == 72 or bool(fd_flags & CANFD_FDF)
    data = bytes(record[8 : 8 + length])
    error = bool(can_id & CAN_ERR_FLAG)
    remote = bool(can_id & CAN_RTR_FLAG) and not fd
    dlc = len8_dlc if not fd and length == 8 and 8 < len8_dlc <= 15 else length
    return can.Message(
        timestamp=timestamp,
        arbitration_id=can_id & (0x1FFFFFFF if can_id & CAN_EFF_FLAG else 0x7FF),
        is_extended_id=bool(can_id & CAN_EFF_FLAG),
        is_remote_frame=remote,
        is_error_frame=error,
        is_fd=fd,
        bitrate_switch=fd and bool(fd_flags & CANFD_BRS),
        error_state_indicator=fd and bool(fd_flags & CANFD_ESI),
        dlc=dlc,
        data=b'' if remote else data,
        channel=channel or None,
        check=False,
    )


def build_socketcan_record(frame: Frame) -> bytes:
    """The LINKTYPE_CAN_SOCKETCAN record of a CAN XL frame or a can.Message."""
    if isinstance(frame, CanXlFrame):
        return canxl.build_pcap(frame)
    msg = frame
    can_id = msg.arbitration_id | (CAN_EFF_FLAG if msg.is_extended_id else 0)
    can_id |= (CAN_RTR_FLAG if msg.is_remote_frame else 0) | (CAN_ERR_FLAG if msg.is_error_frame else 0)
    data = b'' if msg.is_remote_frame else bytes(msg.data)
    fd_flags = 0
    if msg.is_fd:
        fd_flags = (
            CANFD_FDF | (CANFD_BRS if msg.bitrate_switch else 0) | (CANFD_ESI if msg.error_state_indicator else 0)
        )
    len8_dlc = msg.dlc if not msg.is_fd and len(data) == 8 and msg.dlc > 8 else 0
    return _CC_HEADER.pack(can_id, len(data), fd_flags, 0, len8_dlc) + data


def read_pcap(path: Union[str, Path]) -> List[Frame]:
    """The frames of a pcap or pcapng capture with the LINKTYPE_CAN_SOCKETCAN link type (e.g. `tcpdump -i can0`,
    Wireshark): CAN XL frames as CanXlFrame, CAN CC/FD frames as can.Message. Records that are not valid frames are
    skipped."""
    from can_explorer.core.ethernet.ethernet import read_pcap as read_packets

    frames: List[Frame] = []
    for packet in read_packets(path, LINKTYPE_CAN_SOCKETCAN):
        try:
            frames.append(parse_socketcan_record(packet.data, packet.timestamp))
        except CanXlError:
            continue
    return frames


def write_pcap(path: Union[str, Path], frames: Iterable[Frame]) -> int:
    """Write frames as a pcap file with the LINKTYPE_CAN_SOCKETCAN link type; returns the number written."""
    from can_explorer.core.ethernet.ethernet import RawPacket
    from can_explorer.core.ethernet.ethernet import write_pcap as write_packets

    packets = [RawPacket(frame.timestamp or 0.0, build_socketcan_record(frame)) for frame in frames]
    write_packets(path, packets, LINKTYPE_CAN_SOCKETCAN)
    return len(packets)


def read_log(path: Union[str, Path]) -> List[Frame]:
    """The frames of a candump log or a CAN pcap/pcapng capture, CAN XL frames included."""
    name = Path(path).name.lower()
    if name.endswith(('.pcap', '.pcapng', '.cap')):
        return read_pcap(path)
    if log_suffix(path) in ('.log', '.log' + GZIP):
        return read_candump(path)
    raise CanXlError(f'CAN XL frames are read from candump logs (.log) and pcap captures, not {Path(path).name}')
