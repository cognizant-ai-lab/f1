"""Verify when routine radio must stay quiet."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock
from unittest.mock import patch

from telemetry_server.dispatch.race_engineer_dispatcher import RaceEngineerDispatcher
from telemetry_server.telemetry_server import TelemetryServer


class TestRadioQuietPeriods(IsolatedAsyncioTestCase):
    """Check the dispatcher with a driver request and live game state."""

    async def test_quiet_while_driver_request_is_pending(self) -> None:
        """Skip routine cues while the microphone and engineer handle a direct request."""
        engineer = RaceEngineerDispatcher(Mock(), lambda: 12.0)
        ordinary = Mock()
        timed = Mock()
        entered = asyncio.Event()
        release = asyncio.Event()
        replied = asyncio.Event()
        reply = Mock(side_effect=lambda *_: replied.set())
        engineer.set_speech_callback(ordinary, reply, timed)

        # Hold the agent response until the test sends a competing routine reminder.
        async def answer(_messages: list[str]) -> str:
            """Return a direct reply after the test releases the answer."""
            entered.set()
            await release.wait()
            return "To Fernando: Norris is behind."

        with patch.object(engineer, "_run_agent", side_effect=answer) as agent:
            engineer.begin_driver_turn(1)
            engineer.announce_strategy_cue("Routine cue during capture.", lambda: True)
            engineer.finish_driver_turn(1, "Who is behind?")
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                engineer.queue(["From Strategy Engineer: Routine reminder."])
                engineer.announce_strategy_cue("Routine cue while the engineer answers.", lambda: True)
                timed.assert_not_called()
                ordinary.assert_not_called()
            finally:
                release.set()

            await asyncio.wait_for(replied.wait(), timeout=2)
            reply.assert_called_once_with("Norris is behind.", 1)
            agent.assert_awaited_once_with(["From Fernando: Who is behind?"])
            engineer.announce_strategy_cue("New cue after the answer.", lambda: True)
            timed.assert_called_once()

    async def test_recovery_discards_an_in_flight_routine_reply(self) -> None:
        """Discard a routine reply that predates a crash, even after a flashback."""
        engineer = RaceEngineerDispatcher(Mock(), lambda: 12.0)
        ordinary = Mock()
        urgent = Mock()
        engineer.set_speech_callback(ordinary, Mock(), speak_urgent=urgent)
        engineer.batch_delay = 0
        entered = asyncio.Event()
        release = asyncio.Event()

        # Keep the routine call in flight across the rewind and flashback.
        async def answer(_messages: list[str]) -> str:
            """Return an obsolete routine reply after recovery."""
            entered.set()
            await release.wait()
            return "To Fernando: Check the lap delta."

        with patch.object(engineer, "_run_agent", side_effect=answer):
            engineer.queue(["From Strategy Engineer: Routine update."])
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                engineer.update_front_wing_rewind(True)
                urgent.assert_called_once()
                engineer.reset_radio_recovery()
            finally:
                release.set()
            await asyncio.sleep(0)
            ordinary.assert_not_called()

    async def test_telemetry_enforces_and_clears_quiet_periods(self) -> None:
        """Start one rewind prompt, quiet retirement, and resume after a flashback or new session."""
        server = TelemetryServer()
        engineer = server.dispatch_manager.race_engineer
        timed = Mock()
        urgent = Mock()
        engineer.set_speech_callback(Mock(), Mock(), timed, urgent)
        header = {"m_packetFormat": 2026, "m_sessionUID": 100, "m_playerCarIndex": 0}
        session = {**header, "m_sessionType": 10, "m_recoveryMode": 1}
        running = {**header, "m_lapData": [{"m_resultStatus": 2}]}
        damage = {**header, "m_carDamageData": [{"m_frontLeftWingDamage": 100, "m_frontRightWingDamage": 0}]}

        server.store_packet(1, session)
        server.store_packet(2, running)
        server.store_packet(10, damage)
        server.store_packet(10, damage)
        urgent.assert_called_once()
        prompt, is_current = urgent.call_args.args
        self.assertIn("Flashback", prompt)
        self.assertTrue(is_current())

        engineer.announce_strategy_cue("Blocked during rewind prompt.", lambda: True)
        timed.assert_not_called()
        server.store_packet(3, {**header, "m_eventStringCode": "RTMT", "vehicleIdx": 1, "reason": 3})
        self.assertTrue(is_current())

        server.store_packet(3, {**header, "m_eventStringCode": "RTMT", "vehicleIdx": 0, "reason": 3})
        self.assertFalse(is_current())
        engineer.announce_strategy_cue("Blocked after retirement.", lambda: True)
        timed.assert_not_called()

        server.observe_packet(3, {**header, "m_eventStringCode": "FLBK", "m_overallFrameIdentifier": 100})
        engineer.announce_strategy_cue("Allowed after flashback.", lambda: True)
        timed.assert_called_once()

        server.observe_packet(2, {**header, "m_lapData": [{"m_resultStatus": 7}], "m_overallFrameIdentifier": 101})
        engineer.announce_strategy_cue("Blocked after lap data reports retirement.", lambda: True)
        timed.assert_called_once()
        server.store_packet(1, {**session, "m_sessionUID": 101})
        engineer.announce_strategy_cue("Allowed in a new session.", lambda: True)
        self.assertEqual(timed.call_count, 2)
