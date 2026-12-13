"""SQLite recordings (.db) that keep every frame.

python-can's `SqliteWriter` (4.6.1) writes from a thread that, after each batch, quits as soon as `stop()` has been
called, without taking the frames still queued: frames that arrive while it commits a batch and just before the
recording stops are lost. Slow commits (Windows) make this likely, e.g. a recording stopped right after its frames.
`SqliteLogWriter.stop` lets the thread finish, then writes what is left in the queue.
"""

import sqlite3

import can

from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)


def _row(msg: can.Message) -> tuple:
    # The columns of python-can's table, in its order (SqliteWriter._db_writer_thread)
    return (
        msg.timestamp,
        msg.arbitration_id,
        msg.is_extended_id,
        msg.is_remote_frame,
        msg.is_error_frame,
        msg.dlc,
        memoryview(msg.data),
    )


class SqliteLogWriter(can.SqliteWriter):
    """python-can's SQLite writer, with no frame lost when it stops."""

    def stop(self) -> None:
        super().stop()  # Ends and joins the writer thread
        rest = []
        while (msg := self.get_message(0)) is not None:
            rest.append(_row(msg))
        if not rest:
            return
        conn = sqlite3.connect(self._db_filename)
        try:
            with conn:
                conn.executemany(self._insert_template, rest)
        finally:
            conn.close()
        self.num_frames += len(rest)
        logger.debug(f'Wrote {len(rest)} frame(s) the SQLite writer thread left behind')
