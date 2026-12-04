import can
import pytest

from can_explorer.core.analysis.busstats import BusStatistics, frame_duration


def test_classic_frame_duration():
    standard = can.Message(arbitration_id=1, is_extended_id=False, data=bytes(8))
    extended = can.Message(arbitration_id=1, is_extended_id=True, data=bytes(8))
    assert frame_duration(standard, 500_000) == pytest.approx(111 / 500_000)
    assert frame_duration(extended, 500_000) == pytest.approx(131 / 500_000)
    remote = can.Message(arbitration_id=1, is_extended_id=False, is_remote_frame=True, dlc=8)
    assert frame_duration(remote, 500_000) == pytest.approx(47 / 500_000)


def test_fd_frame_uses_data_bitrate_with_bitrate_switch():
    msg = can.Message(arbitration_id=1, is_extended_id=False, is_fd=True, bitrate_switch=True, data=bytes(64))
    fast = frame_duration(msg, 500_000, 2_000_000)
    assert fast == pytest.approx(30 / 500_000 + (30 + 512) / 2_000_000)
    msg.bitrate_switch = False
    assert frame_duration(msg, 500_000, 2_000_000) == pytest.approx((30 + 30 + 512) / 500_000)


def test_rates_load_and_error_frames():
    statistics = BusStatistics((500_000, None))
    statistics.sample(0.0)
    for _ in range(100):
        statistics.update(can.Message(arbitration_id=1, is_extended_id=False, data=bytes(8), is_rx=True))
    for _ in range(50):
        statistics.update(can.Message(arbitration_id=2, is_extended_id=False, data=bytes(8), is_rx=False))
    statistics.update(can.Message(is_error_frame=True))
    snapshot = statistics.sample(0.5)
    assert snapshot.rx_rate == 200 and snapshot.tx_rate == 100
    assert snapshot.load == pytest.approx(150 * 111 / 500_000 / 0.5)
    assert snapshot.error_frames == 1 and snapshot.rx_total == 100 and snapshot.tx_total == 50
    assert statistics.sample(1.5).rx_rate == 0


def test_unknown_bitrate_has_no_load():
    statistics = BusStatistics(None)
    statistics.sample(0.0)
    statistics.update(can.Message(arbitration_id=1))
    assert statistics.sample(1.0).load is None


def test_samples_without_elapsed_time_keep_totals_current():
    """Two samples within one tick of a coarse clock (e.g. 15.6 ms on Windows) must not lose or repeat frames."""
    stats = BusStatistics(bitrates=(500_000, None))
    stats.sample(10.0)
    stats.update(can.Message(arbitration_id=1, data=bytes(8)))
    snapshot = stats.sample(10.0)  # No time has passed
    assert (snapshot.rx_total, snapshot.rx_rate) == (1, 0.0)
    stats.update(can.Message(arbitration_id=1, data=bytes(8)))
    snapshot = stats.sample(11.0)
    assert (snapshot.rx_total, snapshot.rx_rate) == (2, 2.0)  # Both frames in the rate, counted once
    assert stats.sample(12.0).rx_total == 2


def test_session_totals_brs_share_and_data_phase_load():
    from can_explorer.core.bus.frame_batch import FrameBatch

    statistics = BusStatistics((500_000, 2_000_000))
    statistics.sample(0.0)
    fast = [
        can.Message(arbitration_id=1, is_extended_id=False, is_fd=True, bitrate_switch=True, data=bytes(64))
        for _ in range(30)
    ]
    slow = [can.Message(arbitration_id=2, is_extended_id=False, is_fd=True, data=bytes(16)) for _ in range(10)]
    classic = [can.Message(arbitration_id=3, data=bytes(8)) for _ in range(10)]
    statistics.update_batch(FrameBatch.from_messages(fast + slow + classic))  # Vectorised (over 32 frames)
    statistics.update(  # One by one
        can.Message(arbitration_id=4, is_extended_id=False, is_fd=True, bitrate_switch=True, data=bytes(64))
    )
    snapshot = statistics.sample(1.0)
    assert statistics.total_bytes == 31 * 64 + 10 * 16 + 10 * 8
    assert snapshot.fd_frames == 41 and snapshot.brs_frames == 31 and statistics.brs_share == pytest.approx(31 / 41)
    assert snapshot.data_load == pytest.approx(31 * (30 + 512) / 2_000_000)
    assert statistics.peak_rate == 51
    statistics.sample(2.0)
    assert statistics.peak_rate == 51 and statistics.last.data_load == 0


def test_no_data_phase_load_without_data_bitrate():
    statistics = BusStatistics((500_000, None))
    statistics.sample(0.0)
    statistics.update(can.Message(arbitration_id=1, is_fd=True, bitrate_switch=True, data=bytes(8)))
    assert statistics.sample(1.0).data_load is None and statistics.brs_share == 1.0
