import can
import pytest

from can_explorer.core.logs.canxl_logs import open_log_writer
from can_explorer.core.logs.sqlite_log import SqliteLogWriter


def _frames():
    return [
        can.Message(arbitration_id=0x123, data=[1, 2, 3], is_extended_id=False),
        can.Message(arbitration_id=0x18FEF100, data=bytes(range(8))),
        can.Message(arbitration_id=0x7FF, data=b'', is_extended_id=False),
    ]


def _keys(messages):
    return [(m.arbitration_id, m.is_extended_id, bytes(m.data)) for m in messages]


def _read(path):
    reader = can.SqliteReader(str(path))
    try:
        return list(reader)
    finally:
        reader.stop()


@pytest.mark.parametrize('writer_class', [SqliteLogWriter, pytest.param(can.SqliteWriter, marks=pytest.mark.xfail)])
def test_frames_queued_when_the_writer_thread_quits_are_written(tmp_path, writer_class):
    # python-can's writer thread quits after a batch once stop() was called, without taking the frames queued
    # meanwhile (seen on Windows: 1 of 3 frames recorded). The state it leaves: thread gone, frames still queued.
    path = tmp_path / 'recording.db'
    writer = writer_class(str(path))
    writer._stop_running_event.set()
    writer._writer_thread.join()
    for msg in _frames():
        writer.buffer.put(msg)
    writer.stop()
    assert _keys(_read(path)) == _keys(_frames())


def test_recordings_to_db_use_it(tmp_path):
    path = tmp_path / 'recording.db'
    writer = open_log_writer(path)
    for msg in _frames():
        writer.on_message_received(msg)
    writer.stop()
    assert isinstance(writer._writer, SqliteLogWriter)
    assert _keys(_read(path)) == _keys(_frames())
