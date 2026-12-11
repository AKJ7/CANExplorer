"""CAN XL frames in candump logs and LINKTYPE_CAN_SOCKETCAN captures (core/logs/canxl_logs.py)."""

import struct

import can
import pytest

from can_explorer.core.bus.canxl import CanXlError, CanXlFrame
from can_explorer.core.logs import canxl_logs
from can_explorer.core.logs.playback import scan_log

MIXED_LOG = """\
(1700000000.000000) can0 123#1122 R
(1700000000.001000) can0 45123#81:00:12345678#11223344.556677 R
(1700000000.002000) can0 18DAF110##3AABBCCDDEEFF00112233 T
(1700000000.003000) can0 00042#80:04:00000000#DEADBEEF T
(1700000000.004000) can0 7FF#R
"""


@pytest.fixture
def mixed_log(tmp_path):
    path = tmp_path / 'mixed.log'
    path.write_text(MIXED_LOG)
    return path


def test_python_can_alone_fails_on_canxl_lines(mixed_log):
    with pytest.raises(ValueError), can.LogReader(str(mixed_log)) as reader:
        list(reader)


def test_log_consumers_skip_and_count_canxl_frames(mixed_log):
    with canxl_logs.open_log_reader(mixed_log) as reader:
        messages = list(reader)
        assert reader.canxl_frames == 2
    assert [m.arbitration_id for m in messages] == [0x123, 0x18DAF110, 0x7FF]
    assert messages[1].is_fd and messages[1].bitrate_switch and messages[1].error_state_indicator
    assert messages[2].is_remote_frame
    assert scan_log(mixed_log) == (5, pytest.approx(0.004, abs=1e-6))  # Replay counts the CAN XL frames too


def test_reading_a_mixed_log_keeps_the_file_order(mixed_log):
    frames = canxl_logs.read_log(mixed_log)
    assert [type(f).__name__ for f in frames] == ['Message', 'CanXlFrame', 'Message', 'CanXlFrame', 'Message']
    xl = frames[1]
    assert (xl.vcid, xl.priority, xl.sec, xl.acceptance_field, xl.channel, xl.is_rx) == (
        0x45,
        0x123,
        True,
        0x12345678,
        'can0',
        True,
    )
    assert xl.timestamp == pytest.approx(1700000000.001)
    assert frames[3].sdt == 0x04 and not frames[3].is_rx


def test_written_logs_read_back(mixed_log, tmp_path):
    frames = canxl_logs.read_log(mixed_log)
    for name in ('copy.log', 'copy.log.gz'):
        path = tmp_path / name
        assert canxl_logs.write_candump(path, frames) == 5
        again = canxl_logs.read_log(path)
        assert [canxl_logs.format_candump_line(f) for f in again] == [canxl_logs.format_candump_line(f) for f in frames]
    assert (tmp_path / 'copy.log').read_text().splitlines()[1] == (
        '(1700000000.001000) can0 45123#81:00:12345678#11223344556677 R'
    )


def test_pcap_captures_hold_all_three_frame_types(mixed_log, tmp_path):
    frames = canxl_logs.read_log(mixed_log)
    path = tmp_path / 'capture.pcap'
    assert canxl_logs.write_pcap(path, frames) == 5
    again = canxl_logs.read_log(path)
    assert [type(f).__name__ for f in again] == [type(f).__name__ for f in frames]
    assert (
        again[1].data == frames[1].data
        and again[1].vcid == 0x45
        and again[1].timestamp == pytest.approx(1700000000.001)
    )
    assert again[2].is_fd and again[2].arbitration_id == 0x18DAF110 and bytes(again[2].data) == bytes(frames[2].data)
    assert again[4].is_remote_frame


def test_can_cc_records_are_big_endian():
    record = struct.pack('>IBBBB', 0x80000000 | 0x18DAF110, 8, 0, 0, 13) + bytes(8)
    msg = canxl_logs.parse_socketcan_record(record, 2.0)
    assert msg.arbitration_id == 0x18DAF110 and msg.is_extended_id and msg.dlc == 13 and not msg.is_fd
    assert canxl_logs.build_socketcan_record(msg) == record


def test_other_files_are_refused(tmp_path):
    with pytest.raises(CanXlError, match='candump logs'):
        canxl_logs.read_log(tmp_path / 'trace.asc')
    assert isinstance(canxl_logs.parse_candump_line('(1.0) can0 00001#80:01:00000000#01'), CanXlFrame)
    assert canxl_logs.parse_candump_line('(1.0) can0 001#01') is None


def test_replay_reads_canxl_frames_as_messages(mixed_log):
    from can_explorer.core.bus.canxl import XlMessage

    with canxl_logs.open_log_reader(mixed_log, canxl=True) as reader:
        messages = list(reader)
    assert [type(m).__name__ for m in messages] == ['Message', 'XlMessage', 'Message', 'XlMessage', 'Message']
    first = messages[1]
    assert isinstance(first, XlMessage) and (first.priority, first.vcid, first.sec) == (0x123, 0x45, True)
    assert first.channel == 'can0' and first.timestamp == pytest.approx(1700000000.001)


@pytest.mark.parametrize('name, kept', [('rec.log', 5), ('rec.log.gz', 5), ('rec.asc', 3), ('rec.blf', 3)])
def test_recordings_keep_canxl_frames_in_candump_logs_only(mixed_log, tmp_path, name, kept):
    from can_explorer.core.bus.frames import Frame
    from can_explorer.core.bus.session import BusSession
    from can_explorer.core.logs.recording import Recorder

    with canxl_logs.open_log_reader(mixed_log, canxl=True) as reader:
        messages = list(reader)
    recorder = Recorder(tmp_path / name)
    for msg in messages:
        recorder.on_message_received(msg)
    recorder.stop()
    with canxl_logs.open_log_reader(tmp_path / name, canxl=True) as reader:
        again = list(reader)
    assert len(again) == kept
    if kept == 5:
        assert [bytes(m.data) for m in again] == [bytes(m.data) for m in messages]
        assert again[3].sdt == 0x04 and not again[3].is_rx
    export = tmp_path / f'export-{name}'
    assert BusSession.export([Frame(m) for m in messages], export) == 5
    with canxl_logs.open_log_reader(export, canxl=True) as reader:
        assert len(list(reader)) == kept


async def test_replayed_canxl_frames_reach_the_trace(mixed_log):
    from can_explorer.core.bus.canxl import XlMessage
    from can_explorer.core.bus.session import BusSession, SessionState
    from can_explorer.core.bus.sources import FileSource
    from tests.unit.waiting import wait_until

    session = BusSession(FileSource(mixed_log, realtime=False))
    session.start()
    assert await wait_until(lambda: session.state == SessionState.FINISHED)
    frames = list(session.trace)
    assert [type(f.message).__name__ for f in frames] == ['Message', 'XlMessage', 'Message', 'XlMessage', 'Message']
    assert isinstance(frames[1].message, XlMessage) and frames[1].info.startswith('SDT 00')
    assert len(session.statistics.entries) == 5
