"""Tests for practice and qualifying standings."""

from unittest import TestCase

from telemetry_server.timing_processor import TimingProcessor


class TimingProcessorTest(TestCase):
    """Check the gaps displayed in practice and qualifying standings."""

    def test_gap_to_front_uses_the_previous_driver(self) -> None:
        """Calculate both gaps when three drivers have completed a lap."""
        state: dict[int, dict] = {2: {"m_lapData": [{"m_resultStatus": 2} for _ in range(3)]}}
        histories: dict[int, dict] = {
            index: {
                "m_numLaps": 1,
                "m_bestLapTimeLapNum": 1,
                "m_lapHistoryData": [{"m_lapTimeInMS": lap_time}],
            }
            for index, lap_time in enumerate((93_000, 90_000, 91_000))
        }

        standings = TimingProcessor().get_standings(0, state, session_type=5, session_histories=histories)

        self.assertEqual([entry.get("gapToLeaderMs") for entry in standings], [0, 1_000, 3_000])
        self.assertEqual([entry.get("gapToFrontMs") for entry in standings], [0, 1_000, 2_000])
