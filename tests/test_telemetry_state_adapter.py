"""Tests for telemetry values exposed by the state adapter."""

from unittest import TestCase

from telemetry_server.telemetry_state_adapter import TelemetryStateAdapter


class TelemetryStateAdapterTest(TestCase):
    """Check the values published by the telemetry adapter."""

    def test_power_unit_reports_kilowatts(self) -> None:
        """Convert the game's power values from watts to kilowatts."""
        state: dict[int, dict] = {
            6: {"m_playerCarIndex": 0},
            7: {"m_carStatusData": [{"m_enginePowerICE": 602_620, "m_enginePowerMGUK": 122_460}]},
        }

        power_unit = TelemetryStateAdapter(state).get_power_unit()

        self.assertEqual(power_unit.get("icePowerKW"), 602.6)
        self.assertEqual(power_unit.get("mgukPowerKW"), 122.5)
