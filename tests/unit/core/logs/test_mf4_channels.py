import time

import can
import pytest

from can_explorer.core.logs.log_formats import mf4_available
from can_explorer.core.logs.mf4_channels import ValueCollector
from can_explorer.core.logs.recording import Recorder

pytestmark = pytest.mark.skipif(not mf4_available(), reason='needs asammdf (mf4 extra)')


def frame(timestamp, identifier=0x100):
    return can.Message(timestamp=timestamp, arbitration_id=identifier, is_extended_id=False, data=b'\x01\x02')


def test_values_are_recorded_next_to_the_frames_on_the_same_time_axis(tmp_path):
    from asammdf import MDF

    path = tmp_path / 'bench.mf4'
    recorder = Recorder(path)
    assert recorder.records_values
    start = time.time()
    recorder.on_message_received(frame(start + 0.1))
    recorder.record_value('var:Bench::KL30', start + 0.2, 12.5, 'V', 'Battery')
    recorder.record_value('var:Bench::KL30', start + 0.3, 13.0, 'V')
    recorder.record_value('io:sim/di0', start + 0.25, True)
    recorder.record_value('var:Label', start + 0.25, 'text')  # Not a number: skipped
    recorder.record_value('var:early', start - 3600, 1.0)  # Before the file started: dropped
    recorder.on_message_received(frame(start + 0.4))
    recorder.stop()
    assert recorder.value_errors == []
    with MDF(str(path)) as mdf:
        kl30 = mdf.get('var:Bench::KL30')
        assert list(kl30.samples) == [12.5, 13.0] and kl30.unit == 'V'
        frames = mdf.get('CAN_DataFrame.ID')
        # Frames and values share the time axis: the first value lies 0.1 s after the first frame
        assert kl30.timestamps[0] - frames.timestamps[0] == pytest.approx(0.1, abs=1e-3)
        assert list(mdf.get('io:sim/di0').samples) == [1.0]
        names = {channel.name for group in mdf.groups for channel in group.channels}
        assert 'var:Label' not in names and 'var:early' not in names


def test_values_go_to_each_split_file(tmp_path):
    from asammdf import MDF

    recorder = Recorder(tmp_path / 'split.mf4', split_seconds=1.0)
    start = time.time()
    recorder.on_message_received(frame(start))
    recorder.record_value('var:x', start + 0.1, 1.0)
    recorder.on_message_received(frame(start + 1.5))  # Starts the second file
    recorder.record_value('var:x', time.time() + 0.1, 2.0)
    recorder.on_message_received(frame(start + 1.6))
    recorder.stop()
    first, second = recorder.files
    with MDF(str(first)) as mdf:
        assert list(mdf.get('var:x').samples) == [1.0]
    with MDF(str(second)) as mdf:
        assert list(mdf.get('var:x').samples) == [2.0]


def test_other_formats_ignore_values(tmp_path):
    recorder = Recorder(tmp_path / 'trace.asc')
    assert not recorder.records_values
    recorder.record_value('var:x', time.time(), 1.0)
    recorder.on_message_received(frame(time.time()))
    recorder.stop()
    assert recorder._values is None


def test_collector():
    collector = ValueCollector()
    collector.add('a', 1.0, True)
    collector.add('a', 2.0, 3)
    collector.add('b', 1.0, [1, 2])
    series = collector.take()
    assert series['a'].values == [1.0, 3.0] and 'b' not in series and collector.skipped == 1
    assert collector.take() == {}
