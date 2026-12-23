"""Tests for season-aware telemetry standings."""

from unittest import TestCase

from telemetry_server.timing_processor import TimingProcessor


class TestTelemetryStandings(TestCase):
    """Check live and practice standings for the 24-car format."""

    def test_race_standings_use_current_session_and_active_cars(self) -> None:
        """Include car 24 and ignore inactive cars and stale participant data."""
        state: dict[int, dict] = {
            2: {
                "m_sessionUID": 42,
                "m_lapData": [{}, {"m_resultStatus": 1, "m_carPosition": 23}] + [{}] * 21
                + [{"m_resultStatus": 2, "m_carPosition": 24}],
            },
            4: {"m_sessionUID": 41, "m_participants": [{}] * 23 + [{"m_teamId": 486}]},
            7: {"m_sessionUID": 42, "m_carStatusData": [{}] * 23 + [{"m_visualTyreCompound": 16}]},
        }
        result = TimingProcessor().get_standings(23, state, session_type=10)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].get("carIndex"), 23)
        self.assertEqual(result[0].get("position"), 24)
        self.assertEqual(result[0].get("teamAbbreviation"), "")
        self.assertTrue(result[0].get("visualCompound"))

    def test_practice_standings_keep_car_index_and_filter_stale_status(self) -> None:
        """Use current participant data and ignore tyres from the previous session."""
        state: dict[int, dict] = {
            2: {"m_sessionUID": 42, "m_lapData": [{}] * 23 + [{"m_resultStatus": 2}]},
            4: {"m_sessionUID": 42, "m_participants": [{}] * 23 + [{"m_teamId": 486}]},
            7: {"m_sessionUID": 41, "m_carStatusData": [{}] * 23 + [{"m_visualTyreCompound": 16}]},
        }
        history: dict[int, dict] = {
            23: {"m_numLaps": 1, "m_bestLapTimeLapNum": 1, "m_lapHistoryData": [{"m_lapTimeInMS": 90_000}]},
        }
        result = TimingProcessor().get_standings(23, state, session_type=1, session_histories=history)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].get("carIndex"), 23)
        self.assertEqual(result[0].get("teamAbbreviation"), "CAD")
        self.assertEqual(result[0].get("visualCompound"), "")
