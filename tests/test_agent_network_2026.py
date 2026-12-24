"""Check car-regulation selection and the native 2026 agent network."""

import asyncio
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_core.messages import ToolMessage
from langchain_core.outputs import ChatGeneration
from langchain_core.outputs import ChatResult
from neuro_san.internals.run_context.langchain.llms.default_llm_factory import DefaultLlmFactory
from neuro_san.internals.run_context.langchain.llms.langchain_llm_resources import LangChainLlmResources

from telemetry_server.agent_season_selector import AgentSeasonSelector
from telemetry_server.agents.engineer_agent import EngineerAgent
from telemetry_server.server.telemetry_input import TelemetryInput
from telemetry_server.telemetry_server import TelemetryServer


class TestAgentNetwork2026(TestCase):
    """Check the selected network and its native specialist agents."""

    def setUp(self):
        """Create isolated settings and scratch files for each test."""
        self.monkeypatch = pytest.MonkeyPatch()
        self.addCleanup(self.monkeypatch.undo)
        self.tmp_path = Path(self.enterContext(TemporaryDirectory()))

    def test_selects_car_rules_not_2026_packet_format(self):
        selector = AgentSeasonSelector()
        base = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0}
        selector.observe(1, base)
        self.assertIs(selector.season, None)
        selector.observe(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 0}]})
        self.assertEqual(selector.season, 2025)
        selector.observe(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 1}]})
        self.assertEqual(selector.season, 2026)
        selector.observe(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 255}]})
        self.assertIs(selector.season, None)
        selector.observe(1, {**base, "m_sessionUID": 2})
        self.assertIs(selector.season, None)
        selector.observe(
            16,
            {
                **base,
                "m_sessionUID": 2,
                "m_playerCarIndex": 1,
                "m_carTelemetry2Data": [{"m_2026Regulations": 1}, {"m_2026Regulations": 0}],
            },
        )
        self.assertEqual(selector.season, 2025)
        selector.observe(1, {**base, "m_packetFormat": 2025, "m_sessionUID": 3})
        self.assertEqual(selector.season, 2025)

    def test_switches_only_after_car_rules_are_known(self):
        server = TelemetryServer()
        manager = server.dispatch_manager
        manager.reinit_agents = Mock()
        base = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0}
        manager.race_engineer.agent = Mock()
        server.store_packet(1, base)
        asyncio.run(server.sync_agent_network())
        self.assertIs(manager.race_engineer.agent, None)
        manager.reinit_agents.assert_not_called()
        server.store_packet(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 0}]})
        asyncio.run(server.sync_agent_network())
        self.assertEqual(manager.season, 2025)
        self.assertEqual(manager.reinit_agents.call_count, 1)
        server.store_packet(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 1}]})
        asyncio.run(server.sync_agent_network())
        self.assertEqual(manager.season, 2026)
        self.assertEqual(manager.reinit_agents.call_count, 2)
        self.assertEqual(
            [name for name, _, _ in manager._agent_defs()],
            ["damage_engineer", "tyres_engineer", "power_unit_engineer", "strategy_engineer", "race_engineer"],
        )
        manager.race_engineer.agent = Mock()
        server.store_packet(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 255}]})
        asyncio.run(server.sync_agent_network())
        self.assertIs(manager.race_engineer.agent, None)
        self.assertEqual(manager.reinit_agents.call_count, 2)

    def test_live_2025_packet_keeps_original_network(self):
        wire = bytearray(753)
        struct.pack_into("<HBBBBBQfIIBB", wire, 0, 2025, 25, 1, 0, 1, 1, 42, 1.0, 1, 1, 0, 255)
        server = TelemetryServer()
        server.agents_enabled = True
        server.dispatch_manager.reinit_agents = Mock()

        async def drive():
            with patch("telemetry_server.server.telemetry_input.UdpListener") as listener_class:
                listener = listener_class.return_value
                listener.start = AsyncMock()
                listener.queue.get = AsyncMock(side_effect=[bytes(wire), asyncio.CancelledError()])
                with pytest.raises(asyncio.CancelledError):
                    await TelemetryInput(server).udp_reader(capture=False)

        asyncio.run(drive())
        self.assertEqual(server.dispatch_manager.season, 2025)
        server.dispatch_manager.reinit_agents.assert_called_once()

    def test_decoded_2026_packet_selects_car_rules(self):
        for regulations, expected in [(0, 2025), (1, 2026)]:
            with self.subTest(regulations=regulations, expected=expected):
                self._test_decoded_2026_packet_selects_car_rules(regulations, expected)

    def _test_decoded_2026_packet_selects_car_rules(self, regulations, expected):
        pytest.importorskip("common.f1_structs.season_pack")
        from common.f1_decoder.packet_decoder import PacketDecoder

        wire = bytearray(269)
        struct.pack_into("<HBBBBBQfIIBB", wire, 0, 2026, 26, 1, 0, 1, 16, 42, 1.0, 1, 1, 23, 255)
        struct.pack_into("<BBHBBHBB", wire, 29 + 23 * 10, 0, 0, 0, 0, 0, 0, regulations, 0)
        server = TelemetryServer()
        server.dispatch_manager.reinit_agents = Mock()
        server.store_packet(16, PacketDecoder().decode(wire))
        asyncio.run(server.sync_agent_network())
        server.dispatch_manager.reinit_agents.assert_not_called()
        server.store_packet(1, {"m_packetFormat": 2026, "m_sessionUID": 42, "m_playerCarIndex": 23})
        asyncio.run(server.sync_agent_network())
        self.assertEqual(server.dispatch_manager.season, expected)
        server.dispatch_manager.reinit_agents.assert_called_once()

    def test_startup_waits_for_current_session_and_delivers_queued_damage(self) -> None:
        """Keep the current alert even when its timer fires before the network starts."""
        asyncio.run(self._startup_delivers_queued_damage())

    async def _startup_delivers_queued_damage(self) -> None:
        for packet_format in (2025, 2026):
            with self.subTest(packet_format=packet_format):
                server = TelemetryServer()
                manager = server.dispatch_manager
                dispatcher = manager.damage
                agent = Mock()
                agent.conversation_state = None
                dispatched = asyncio.Event()
                dispatcher._run_agent = AsyncMock(side_effect=lambda messages: dispatched.set() or "Copy")
                manager.reinit_agents = Mock(side_effect=lambda context: dispatcher.reinit(agent))
                header = {"m_packetFormat": packet_format, "m_sessionUID": 2, "m_playerCarIndex": 0}
                server.store_packet(1, {**header, "m_sessionUID": 1, "m_trackId": 0, "m_totalLaps": 5})
                dispatcher.queue(["ALERT WARNING Old car damage"])
                if packet_format == 2026:
                    server.store_packet(16, {**header, "m_carTelemetry2Data": [{"m_2026Regulations": 1}]})
                else:
                    server.store_packet(6, header)
                await server.sync_agent_network()
                manager.reinit_agents.assert_not_called()
                self.assertFalse(dispatcher.pending)

                alert = "ALERT CRITICAL Front wing damage"
                dispatcher.queue([alert])
                dispatcher.batch_handle.cancel()
                await dispatcher.flush()
                self.assertEqual(dispatcher.pending, [alert])

                server.store_packet(1, {**header, "m_sessionType": 10, "m_trackId": 0, "m_totalLaps": 12})
                await server.sync_agent_network()
                manager.reinit_agents.assert_called_once()
                context = manager.reinit_agents.call_args.args[0]
                self.assertIn("- Total laps: 12", context)
                self.assertEqual(manager.season, packet_format)
                await asyncio.wait_for(dispatched.wait(), 1)
                dispatcher._run_agent.assert_awaited_once_with([alert])
                self.assertFalse(dispatcher.pending)

    def test_2026_strategy_receives_new_lap_and_track_limit_events(self):
        server = TelemetryServer()
        manager = server.dispatch_manager
        manager.set_season(2026)
        manager.strategy.agent = Mock()
        manager.strategy.queue = Mock()
        header = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0, "m_sessionTime": 1.0}
        lap = {"m_currentLapNum": 1, "m_carPosition": 2, "m_currentLapInvalid": 0, "m_cornerCuttingWarnings": 0}
        state = {6: header, 2: {**header, "m_lapData": [lap]}}
        server.message_builder._update_strategy(state)
        server.message_builder._update_strategy(state)
        self.assertEqual(manager.strategy.queue.call_count, 1)
        self.assertIs(manager.strategy.queue.call_args.kwargs.get("immediate"), True)
        self.assertTrue(
            any(("Per-lap strategy check. Lap 1" in item for item in manager.strategy.queue.call_args.args[0]))
        )
        lap.update(m_currentLapInvalid=1, m_cornerCuttingWarnings=1)
        server.message_builder._update_strategy(state)
        server.message_builder._update_strategy(state)
        self.assertEqual(manager.strategy.queue.call_count, 2)
        self.assertIs(manager.strategy.queue.call_args.kwargs.get("immediate"), False)
        self.assertTrue(any(("invalid" in item for item in manager.strategy.queue.call_args.args[0])))
        lap.update(m_currentLapNum=2)
        server.message_builder._update_strategy(state)
        server.message_builder._update_strategy(state)
        self.assertEqual(manager.strategy.queue.call_count, 3)
        self.assertIs(manager.strategy.queue.call_args.kwargs.get("immediate"), True)
        self.assertTrue(
            any(("Per-lap strategy check. Lap 2" in item for item in manager.strategy.queue.call_args.args[0]))
        )

    def test_routine_strategy_status_stays_in_context(self):
        server = TelemetryServer()
        manager = server.dispatch_manager
        manager.set_season(2026)
        manager.strategy._on_response("Status: Lap 2, P2.")
        result = server.agent_telemetry.reader_for("race_engineer")()
        self.assertEqual(result.get("reports")[0].get("text"), "From Strategy Engineer: Status: Lap 2, P2.")
        self.assertFalse(manager.race_engineer.pending)

    def test_lap_check_dispatches_immediately_with_pending_track_limits(self):
        """The new lap starts a strategy call even when a warning is waiting to dispatch."""

        async def drive():
            dispatcher = TelemetryServer().dispatch_manager.strategy
            dispatcher.batch_delay = 10
            dispatcher.agent = Mock()
            warned = asyncio.Event()
            dispatcher._run_agent = AsyncMock(side_effect=lambda messages: warned.set() or "Copy")
            warning = "From Telemetry: Track limits warning count is 1."
            lap_check = "From Telemetry: Per-lap strategy check. Lap 2."
            dispatcher.queue([warning])
            pending = dispatcher.batch_handle
            dispatcher.queue([lap_check], immediate=True)
            await asyncio.wait_for(warned.wait(), 1)
            self.assertTrue(pending.cancelled())
            dispatcher._run_agent.assert_awaited_once_with([warning, lap_check])
            dispatcher.reset()

        asyncio.run(drive())

    def test_flashback_cancels_the_old_lap_reminder(self):
        async def drive():
            server = TelemetryServer()
            manager = server.dispatch_manager
            manager.set_season(2026)
            manager.strategy.agent = Mock()
            header = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0, "m_sessionTime": 5.0}
            state = {6: header, 2: {**header, "m_lapData": [{"m_currentLapNum": 2}]}}
            server.message_builder._update_strategy(state)
            old = manager.strategy.batch_handle
            state[6] = {**header, "m_sessionTime": 3.0}
            state[2] = {**state[2], "m_sessionTime": 3.0, "m_lapData": [{"m_currentLapNum": 1}]}
            server.message_builder._update_strategy(state)
            self.assertTrue(old.cancelled())
            self.assertTrue(any(("Per-lap strategy check. Lap 1" in item for item in manager.strategy.pending)))
            self.assertTrue(all(("Per-lap strategy check. Lap 2" not in item for item in manager.strategy.pending)))
            manager.strategy.reset()

        asyncio.run(drive())

    def test_flashback_discards_an_inflight_strategy_reply(self) -> None:
        """Prevent a response from the abandoned lap reaching the race engineer."""
        asyncio.run(self._flashback_discards_inflight_reply())

    async def _flashback_discards_inflight_reply(self) -> None:
        server = TelemetryServer()
        manager = server.dispatch_manager
        manager.set_season(2026)
        manager.strategy.agent = Mock()
        started = asyncio.Event()
        release = asyncio.Event()

        # Hold the original agent call open until after the flashback.
        async def respond(messages: list[str]) -> str:
            if any("Lap 2" in message for message in messages):
                started.set()
                await release.wait()
                return "Lap reminder: Overtake is off."
            return "Copy"

        manager.strategy._run_agent = AsyncMock(side_effect=respond)
        header = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0, "m_sessionTime": 5.0}
        server.message_builder._update_strategy({6: header, 2: {**header, "m_lapData": [{"m_currentLapNum": 2}]}})
        manager.strategy.batch_handle.cancel()
        flight = asyncio.create_task(manager.strategy.flush())
        try:
            await asyncio.wait_for(started.wait(), 1)
            rewind = {**header, "m_sessionTime": 3.0}
            server.message_builder._update_strategy({6: rewind, 2: {**rewind, "m_lapData": [{"m_currentLapNum": 1}]}})
            manager.strategy.batch_handle.cancel()
        finally:
            release.set()
            await asyncio.wait_for(flight, 1)
        self.assertEqual(manager.strategy._run_agent.await_count, 2)
        self.assertFalse(manager.race_engineer.pending)
        self.assertIsNone(manager.strategy.response)

    def test_lap_reminder_reaches_race_engineer_and_speech(self):
        async def drive():
            manager = TelemetryServer().dispatch_manager
            received = []
            manager.race_engineer.agent = SimpleNamespace(
                conversation_state=None,
                process_messages=lambda messages: received.extend(messages) or "To Fernando: Overtake is off.",
            )
            speak = Mock()
            manager.race_engineer.set_speech_callback(speak, Mock())
            manager.strategy._on_response("Lap reminder: Overtake is off.")
            manager.race_engineer.batch_handle.cancel()
            await manager.race_engineer.flush()
            self.assertEqual(received, ["From Strategy Engineer: Lap reminder: Overtake is off."])
            speak.assert_called_once_with("Overtake is off.")
            self.assertTrue(manager.race_engineer.responses_log[-1].get("text").startswith("To Fernando:"))

        asyncio.run(drive())

    def test_straight_mode_reminder_uses_live_approach_once_per_zone(self):
        """Use the real strategy and radio path with a simulated activation countdown."""

        async def drive():
            server = TelemetryServer()
            manager = server.dispatch_manager
            manager.set_season(2026)
            manager.strategy.agent = Mock()
            timed_speech = Mock()
            manager.race_engineer.set_speech_callback(Mock(), Mock(), timed_speech)
            header = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0, "m_sessionTime": 5.0}
            server.store_packet(
                1,
                {
                    **header,
                    "m_sessionType": 10,
                    "m_safetyCarStatus": 0,
                    "m_weather": 0,
                    "m_trackLength": 5000,
                },
            )
            server.store_packet(7, {**header, "m_carStatusData": [{"m_vehicleFIAFlags": 0}]})
            aero = {"m_2026Regulations": 1, "m_activeAeroMode": 0, "m_activeAeroAvailable": 0}

            # Send the same packet types used by the telemetry input during a live lap.
            speed_kph = 216
            metres_per_second = int(speed_kph / 3.6)
            call_distance = 3 * metres_per_second
            early_distance = 4 * metres_per_second
            late_distance = metres_per_second

            def approach(lap_number: int, distance: int, *, position: float = 100.0, available: int = 0) -> None:
                lap = {
                    "m_currentLapNum": lap_number,
                    "m_resultStatus": 2,
                    "m_driverStatus": 1,
                    "m_pitStatus": 0,
                    "m_lapDistance": position,
                }
                server.store_packet(2, {**header, "m_lapData": [lap]})
                server.store_packet(
                    16,
                    {
                        **header,
                        "m_carTelemetry2Data": [
                            {**aero, "m_activeAeroActivationDistance": distance, "m_activeAeroAvailable": available},
                        ],
                    },
                )
                server.store_packet(6, {**header, "m_carTelemetryData": [{"m_speed": speed_kph}]})
                server.message_builder._update_strategy(server.state)

            with patch("telemetry_server.dispatch.strategy_dispatcher.monotonic", return_value=0.0) as clock:
                approach(1, early_distance)
                timed_speech.assert_not_called()
                approach(1, late_distance)
                timed_speech.assert_not_called()
                approach(1, call_distance)
                cue, still_current = timed_speech.call_args.args
                self.assertEqual(cue, "Switch on Straight Mode in 2 seconds.")
                self.assertTrue(still_current())
                self.assertEqual(manager.race_engineer.responses_log[-1].get("text"), f"To Driver: {cue}")
                approach(1, 0, available=1)
                self.assertFalse(still_current())
                clock.return_value = 4.0
                approach(1, call_distance)
                timed_speech.assert_called_once()
                server.store_packet(7, {**header, "m_carStatusData": [{"m_vehicleFIAFlags": 3}]})
                approach(1, call_distance, position=1100.0)
                timed_speech.assert_called_once()
                server.store_packet(7, {**header, "m_carStatusData": [{"m_vehicleFIAFlags": 1}]})
                approach(1, call_distance, position=1100.0)
                self.assertEqual(timed_speech.call_count, 2)
                clock.return_value = 8.0
                approach(1, call_distance, position=2200.0)
                self.assertEqual(timed_speech.call_count, 3)
                clock.return_value = 60.0
                approach(2, call_distance)
                self.assertEqual(timed_speech.call_count, 4)

                # The next activation is 150 metres into lap 3.
                clock.return_value = 115.0
                approach(2, call_distance, position=4970.0)
                _, across_line = timed_speech.call_args.args
                self.assertEqual(timed_speech.call_count, 5)
                clock.return_value = 115.8
                approach(3, 130, position=20.0)
                self.assertTrue(across_line())
                self.assertEqual(timed_speech.call_count, 5)

                approach(3, 0, position=20.0, available=1)
                self.assertFalse(across_line())
                approach(3, 130, position=20.0)
                self.assertEqual(timed_speech.call_count, 5)
            manager.strategy.reset()

        asyncio.run(drive())

    def test_suspended_network_discards_inflight_response(self):
        manager = TelemetryServer().dispatch_manager
        dispatcher = manager.damage
        entered, release = Event(), Event()
        agent = Mock()
        agent.conversation_state = None

        def respond(messages):
            entered.set()
            self.assertTrue(release.wait(5))
            return "Wing damage."

        agent.process_messages.side_effect = respond
        dispatcher.agent = agent

        async def drive():
            dispatcher.pending = ["ALERT WARNING Damage"]
            task = asyncio.create_task(dispatcher.flush())
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            manager.suspend_agents()
            release.set()
            await task
            self.assertIs(dispatcher.response, None)
            self.assertFalse(manager.race_engineer.pending)

        asyncio.run(drive())

    def test_native_lead_calls_native_tyre_specialist(self):
        monkeypatch = self.monkeypatch
        tmp_path = self.tmp_path
        monkeypatch.setenv("AGENT_MANIFEST_FILE", str(Path("registries/manifest.hocon").resolve()))
        monkeypatch.setenv("AGENT_TOOL_PATH", "telemetry_server")
        monkeypatch.setenv("LANGFUSE_ENABLED", "false")
        monkeypatch.setenv("LANGSMITH_TRACING", "false")
        monkeypatch.setattr(EngineerAgent, "THINKING_DIR", str(tmp_path))
        seen = set()
        tool_results = []

        class ScriptedModel(FakeMessagesListChatModel):
            """Make the lead call its native tyre specialist."""

            def bind_tools(self, tools, **kwargs):
                seen.update(tool.name for tool in tools)
                return self

            def _generate(self, messages, *args, **kwargs):
                child = any("You are the F1 2026 tyre specialist" in str(message.content) for message in messages)
                results = [message for message in messages if isinstance(message, ToolMessage)]
                if child and not results:
                    response = AIMessage(
                        content="",
                        tool_calls=[{"name": "tyres_telemetry", "args": {}, "id": "tyres", "type": "tool_call"}],
                    )
                elif child:
                    tool_results.extend(str(message.content) for message in results)
                    response = AIMessage(content="The tyres are medium.")
                elif not results:
                    response = AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "ask_tyres_engineer",
                                "args": {"question": "Which tyre compound?"},
                                "id": "ask-tyres",
                                "type": "tool_call",
                            }
                        ],
                    )
                else:
                    response = AIMessage(content="To Fernando: Medium tyres.")
                return ChatResult(generations=[ChatGeneration(message=response)])

        monkeypatch.setattr(
            DefaultLlmFactory,
            "create_llm",
            lambda *_args, **_kwargs: LangChainLlmResources(
                ScriptedModel(responses=[]),
            ),
        )
        server = TelemetryServer()
        server.dispatch_manager.set_season(2026)
        server.agent_telemetry.record_reports("tyres_engineer", ["ALERT WARNING Tyre wear is rising."])
        server.agent_telemetry.record_reports("damage_engineer", ["ALERT WARNING Wing damage."])
        lead = server.dispatch_manager.race_engineer
        lead.reinit(EngineerAgent("race_engineer_2026"))
        try:
            answer = asyncio.run(lead._run_agent(["From Fernando: Which tyres am I on?"]))
            self.assertEqual(answer, "To Fernando: Medium tyres.")
            self.assertTrue({"ask_tyres_engineer", "tyres_telemetry"} <= seen)
            self.assertTrue(any(("Tyre wear is rising" in result for result in tool_results)))
            self.assertTrue(all(("Wing damage" not in result for result in tool_results)))
        finally:
            lead.agent.session.close()

    def test_all_2026_sessions_load_from_manifest(self):
        monkeypatch = self.monkeypatch
        tmp_path = self.tmp_path
        monkeypatch.setenv("AGENT_MANIFEST_FILE", str(Path("registries/manifest.hocon").resolve()))
        monkeypatch.setenv("AGENT_TOOL_PATH", "telemetry_server")
        monkeypatch.setenv("LANGFUSE_ENABLED", "false")
        monkeypatch.setenv("LANGSMITH_TRACING", "false")
        model = FakeMessagesListChatModel(responses=[AIMessage(content="Copy")])
        monkeypatch.setattr(DefaultLlmFactory, "create_llm", lambda *_args, **_kwargs: LangChainLlmResources(model))
        manager = TelemetryServer().dispatch_manager
        manager.set_season(2026)
        monkeypatch.setattr(EngineerAgent, "THINKING_DIR", str(tmp_path))
        manager.init_agents()
        try:
            for role, _, dispatcher in manager._agent_defs():
                self.assertIsNot(dispatcher.agent, None)
                self.assertIn(f"{role}_2026", dispatcher.agent.session.agent_network.agent_spec_map)
        finally:
            for _, _, dispatcher in manager._agent_defs():
                if dispatcher.agent is not None:
                    dispatcher.agent.session.close()

    def test_native_strategy_reads_2026_aero(self):
        monkeypatch = self.monkeypatch
        tmp_path = self.tmp_path
        monkeypatch.setenv("AGENT_MANIFEST_FILE", str(Path("registries/manifest.hocon").resolve()))
        monkeypatch.setenv("AGENT_TOOL_PATH", "telemetry_server")
        monkeypatch.setenv("LANGFUSE_ENABLED", "false")
        monkeypatch.setenv("LANGSMITH_TRACING", "false")
        monkeypatch.setattr(EngineerAgent, "THINKING_DIR", str(tmp_path))
        tool_results = []

        class ScriptedModel(FakeMessagesListChatModel):
            """Make the strategy agent check actual Straight Mode telemetry."""

            def bind_tools(self, tools, **kwargs):
                return self

            def _generate(self, messages, *args, **kwargs):
                child = any("You are the F1 2026 strategy specialist" in str(message.content) for message in messages)
                results = [message for message in messages if isinstance(message, ToolMessage)]
                if child and not results:
                    response = AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "deployment_info",
                                "id": "aero",
                                "args": {"topic": "aero", "question": "Is Straight Mode available?"},
                                "type": "tool_call",
                            }
                        ],
                    )
                elif child:
                    tool_results.extend(str(message.content) for message in results)
                    response = AIMessage(content="Straight Mode is available.")
                elif not results:
                    response = AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "ask_strategy_engineer",
                                "id": "strategy",
                                "args": {"question": "Is Straight Mode available?"},
                                "type": "tool_call",
                            }
                        ],
                    )
                else:
                    response = AIMessage(content="To Fernando: Straight Mode is available.")
                return ChatResult(generations=[ChatGeneration(message=response)])

        monkeypatch.setattr(
            DefaultLlmFactory,
            "create_llm",
            lambda *_args, **_kwargs: LangChainLlmResources(
                ScriptedModel(responses=[]),
            ),
        )
        server = TelemetryServer()
        server.dispatch_manager.set_season(2026)
        header = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0}
        extra = {"m_2026Regulations": 1, "m_activeAeroMode": 0, "m_activeAeroAvailable": 1}
        server.store_packet(16, {**header, "m_carTelemetry2Data": [extra]})
        lead = server.dispatch_manager.race_engineer
        lead.reinit(EngineerAgent("race_engineer_2026"))
        try:
            answer = asyncio.run(lead._run_agent(["From Fernando: Is Straight Mode available?"]))
            self.assertEqual(answer, "To Fernando: Straight Mode is available.")
            self.assertTrue(any(("Straight Mode is available." in result for result in tool_results)))
        finally:
            lead.agent.session.close()
