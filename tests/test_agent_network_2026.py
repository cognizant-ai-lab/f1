"""Check car-regulation selection and the native 2026 agent network."""

import asyncio
import struct
from pathlib import Path
from threading import Event
from types import SimpleNamespace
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
from telemetry_server.agents.race_engineer_agent_2026 import RaceEngineerAgent2026
from telemetry_server.server.telemetry_input import TelemetryInput
from telemetry_server.telemetry_server import TelemetryServer


class TestAgentNetwork2026:
    """Check the selected network and its native specialist agents."""

    def test_selects_car_rules_not_2026_packet_format(self):
        selector = AgentSeasonSelector()
        base = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0}
        selector.observe(1, base)
        assert selector.season is None
        selector.observe(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 0}]})
        assert selector.season == 2025
        selector.observe(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 1}]})
        assert selector.season == 2026
        selector.observe(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 255}]})
        assert selector.season is None
        selector.observe(1, {**base, "m_sessionUID": 2})
        assert selector.season is None
        selector.observe(16, {**base, "m_sessionUID": 2, "m_playerCarIndex": 1,
                              "m_carTelemetry2Data": [{"m_2026Regulations": 1}, {"m_2026Regulations": 0}]})
        assert selector.season == 2025
        selector.observe(1, {**base, "m_packetFormat": 2025, "m_sessionUID": 3})
        assert selector.season == 2025

    def test_switches_only_after_car_rules_are_known(self):
        server = TelemetryServer()
        manager = server.dispatch_manager
        manager.reinit_agents = Mock()
        base = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0}
        manager.race_engineer.agent = Mock()
        server.store_packet(1, base)
        asyncio.run(server.sync_agent_network())
        assert manager.race_engineer.agent is None
        manager.reinit_agents.assert_not_called()
        server.store_packet(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 0}]})
        asyncio.run(server.sync_agent_network())
        assert manager.season == 2025
        assert manager.reinit_agents.call_count == 1
        server.store_packet(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 1}]})
        asyncio.run(server.sync_agent_network())
        assert manager.season == 2026
        assert manager.reinit_agents.call_count == 2
        assert [name for name, _, _ in manager._agent_defs()] == [
            "DamageAgent2026", "TyresAgent2026", "PowerUnitAgent2026", "StrategyAgent2026", "RaceEngineerAgent2026",
        ]
        manager.race_engineer.agent = Mock()
        server.store_packet(16, {**base, "m_carTelemetry2Data": [{"m_2026Regulations": 255}]})
        asyncio.run(server.sync_agent_network())
        assert manager.race_engineer.agent is None
        assert manager.reinit_agents.call_count == 2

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
        assert server.dispatch_manager.season == 2025
        server.dispatch_manager.reinit_agents.assert_called_once()

    @pytest.mark.parametrize("regulations,expected", [(0, 2025), (1, 2026)])
    def test_decoded_2026_packet_selects_car_rules(self, regulations, expected):
        pytest.importorskip("common.f1_structs.season_pack")
        from common.f1_decoder.packet_decoder import PacketDecoder

        wire = bytearray(269)
        struct.pack_into("<HBBBBBQfIIBB", wire, 0, 2026, 26, 1, 0, 1, 16, 42, 1.0, 1, 1, 23, 255)
        struct.pack_into("<BBHBBHBB", wire, 29 + 23 * 10, 0, 0, 0, 0, 0, 0, regulations, 0)
        server = TelemetryServer()
        server.dispatch_manager.reinit_agents = Mock()
        server.store_packet(16, PacketDecoder().decode(wire))
        asyncio.run(server.sync_agent_network())
        assert server.dispatch_manager.season == expected

    def test_2026_strategy_receives_new_lap_and_track_limit_events(self):
        server = TelemetryServer()
        manager = server.dispatch_manager
        manager.set_season(2026)
        manager.strategy.agent = Mock()
        manager.strategy.queue = Mock()
        manager.strategy.queue_lap_check = Mock()
        header = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0, "m_sessionTime": 1.0}
        lap = {"m_currentLapNum": 1, "m_carPosition": 2, "m_currentLapInvalid": 0,
               "m_cornerCuttingWarnings": 0}
        state = {6: header, 2: {**header, "m_lapData": [lap]}}
        server.message_builder._update_strategy(state)
        server.message_builder._update_strategy(state)
        manager.strategy.queue.assert_not_called()
        assert manager.strategy.queue_lap_check.call_count == 1
        assert "Per-lap strategy check. Lap 1" in manager.strategy.queue_lap_check.call_args.args[0]
        lap.update(m_currentLapInvalid=1, m_cornerCuttingWarnings=1)
        server.message_builder._update_strategy(state)
        server.message_builder._update_strategy(state)
        assert manager.strategy.queue.call_count == 1
        assert any("invalid" in item for item in manager.strategy.queue.call_args.args[0])
        lap.update(m_currentLapNum=2)
        server.message_builder._update_strategy(state)
        server.message_builder._update_strategy(state)
        assert manager.strategy.queue.call_count == 2
        assert manager.strategy.queue_lap_check.call_count == 2
        assert "Per-lap strategy check. Lap 2" in manager.strategy.queue_lap_check.call_args.args[0]

    def test_routine_strategy_status_stays_in_context(self):
        server = TelemetryServer()
        manager = server.dispatch_manager
        manager.set_season(2026)
        manager.strategy._on_response("Status: Lap 2, P2.")
        result = server.agent_telemetry.reader_for("race_engineer")()
        assert result.get("reports")[0].get("text") == "From Strategy Engineer: Status: Lap 2, P2."
        assert not manager.race_engineer.pending

    def test_strategy_lap_check_waits_18_seconds_but_track_limits_are_urgent(self):
        async def drive():
            dispatcher = TelemetryServer().dispatch_manager.strategy
            loop = asyncio.get_running_loop()
            before = loop.time()
            dispatcher.queue_lap_check("From Telemetry: Per-lap strategy check. Lap 2.")
            routine = next(iter(dispatcher._lap_check_handles))
            assert before + 18 <= routine.when() <= loop.time() + 18
            before = loop.time()
            dispatcher.queue(["From Telemetry: Track limits warning count is 1."])
            assert not routine.cancelled()
            assert before + 0.5 <= dispatcher.batch_handle.when() <= loop.time() + 0.5
            dispatcher.reset()
            assert routine.cancelled()

        asyncio.run(drive())

    def test_urgent_track_limits_do_not_advance_lap_reminder(self):
        async def drive():
            dispatcher = TelemetryServer().dispatch_manager.strategy
            dispatcher.LAP_CHECK_DELAY = 0.1
            dispatcher.URGENT_DELAY = 0.001
            dispatcher.agent = Mock()
            urgent, reminder = asyncio.Event(), asyncio.Event()

            async def respond(messages):
                if any("Track limits" in message for message in messages):
                    urgent.set()
                if any("Per-lap" in message for message in messages):
                    reminder.set()
                return "Copy"

            dispatcher._run_agent = respond
            dispatcher.queue_lap_check("From Telemetry: Per-lap strategy check. Lap 2.")
            dispatcher.queue(["From Telemetry: Track limits warning count is 1."])
            await asyncio.wait_for(urgent.wait(), 1)
            assert not reminder.is_set()
            await asyncio.wait_for(reminder.wait(), 1)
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
            old = next(iter(manager.strategy._lap_check_handles))
            state[6] = {**header, "m_sessionTime": 3.0}
            state[2] = {**state[2], "m_sessionTime": 3.0, "m_lapData": [{"m_currentLapNum": 1}]}
            server.message_builder._update_strategy(state)
            assert old.cancelled()
            assert len(manager.strategy._lap_check_handles) == 1
            manager.strategy.reset()

        asyncio.run(drive())

    def test_lap_reminder_reaches_race_engineer_and_speech(self):
        async def drive():
            manager = TelemetryServer().dispatch_manager
            received = []
            manager.race_engineer.agent = SimpleNamespace(
                conversation_state=None,
                process_messages=lambda messages: (
                    received.extend(messages) or "To Fernando: Overtake is off."
                ),
            )
            speak = Mock()
            manager.race_engineer.set_speech_callback(speak, Mock())
            manager.strategy._on_response("Lap reminder: Overtake is off.")
            manager.race_engineer.batch_handle.cancel()
            await manager.race_engineer.flush()
            assert received == ["From Strategy Engineer: Lap reminder: Overtake is off."]
            speak.assert_called_once_with("Overtake is off.")
            assert manager.race_engineer.responses_log[-1].get("text").startswith("To Fernando:")

        asyncio.run(drive())

    def test_straight_mode_reminder_uses_live_approach_once_per_lap(self):
        """Use the real strategy and radio path with a simulated activation countdown."""
        async def drive():
            server = TelemetryServer()
            manager = server.dispatch_manager
            manager.set_season(2026)
            manager.strategy.agent = Mock()
            timed_speech = Mock()
            manager.race_engineer.set_speech_callback(Mock(), Mock(), timed_speech)
            header = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0, "m_sessionTime": 5.0}
            server.store_packet(1, {**header, "m_sessionType": 10, "m_safetyCarStatus": 0, "m_weather": 0})
            server.store_packet(7, {**header, "m_carStatusData": [{"m_vehicleFIAFlags": 0}]})
            aero = {"m_2026Regulations": 1, "m_activeAeroMode": 0, "m_activeAeroAvailable": 0}

            # Send the same packet types used by the telemetry input during a live lap.
            def approach(lap_number: int, distance: int, *, available: int = 0) -> None:
                lap = {"m_currentLapNum": lap_number, "m_resultStatus": 2, "m_driverStatus": 1, "m_pitStatus": 0}
                server.store_packet(2, {**header, "m_lapData": [lap]})
                server.store_packet(16, {**header, "m_carTelemetry2Data": [
                    {**aero, "m_activeAeroActivationDistance": distance, "m_activeAeroAvailable": available},
                ]})
                server.store_packet(6, {**header, "m_carTelemetryData": [{"m_speed": 216}]})
                server.message_builder._update_strategy(server.state)

            approach(1, 400)
            timed_speech.assert_not_called()
            approach(1, 60)
            timed_speech.assert_not_called()
            approach(1, 240)
            cue, still_current = timed_speech.call_args.args
            assert cue == "Straight Mode ahead."
            assert still_current()
            assert manager.race_engineer.responses_log[-1].get("text") == f"To Fernando: {cue}"
            approach(1, 0, available=1)
            assert not still_current()
            approach(1, 240)
            timed_speech.assert_called_once()
            server.store_packet(7, {**header, "m_carStatusData": [{"m_vehicleFIAFlags": 3}]})
            approach(2, 240)
            timed_speech.assert_called_once()
            server.store_packet(7, {**header, "m_carStatusData": [{"m_vehicleFIAFlags": 1}]})
            approach(2, 240)
            assert timed_speech.call_count == 2
            assert not still_current()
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
            assert release.wait(5)
            return "Wing damage."

        agent.process_messages.side_effect = respond
        dispatcher.agent = agent

        async def drive():
            dispatcher.pending = ["ALERT WARNING Damage"]
            task = asyncio.create_task(dispatcher.flush())
            assert await asyncio.to_thread(entered.wait, 5)
            manager.suspend_agents()
            release.set()
            await task
            assert dispatcher.response is None
            assert not manager.race_engineer.pending

        asyncio.run(drive())

    def test_native_lead_calls_native_tyre_specialist(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AGENT_MANIFEST_FILE", str(Path("registries/manifest.hocon").resolve()))
        monkeypatch.setenv("AGENT_TOOL_PATH", "telemetry_server")
        monkeypatch.setenv("LANGFUSE_ENABLED", "false")
        monkeypatch.setenv("LANGSMITH_TRACING", "false")
        monkeypatch.setattr(RaceEngineerAgent2026, "THINKING_DIR", str(tmp_path))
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
                    response = AIMessage(content="", tool_calls=[{"name": "tyres_telemetry", "args": {},
                                                                   "id": "tyres", "type": "tool_call"}])
                elif child:
                    tool_results.extend(str(message.content) for message in results)
                    response = AIMessage(content="The tyres are medium.")
                elif not results:
                    response = AIMessage(content="", tool_calls=[{"name": "ask_tyres_engineer",
                        "args": {"question": "Which tyre compound?"}, "id": "ask-tyres", "type": "tool_call"}])
                else:
                    response = AIMessage(content="To Fernando: Medium tyres.")
                return ChatResult(generations=[ChatGeneration(message=response)])

        monkeypatch.setattr(DefaultLlmFactory, "create_llm", lambda *_args, **_kwargs: LangChainLlmResources(
            ScriptedModel(responses=[]),
        ))
        server = TelemetryServer()
        server.dispatch_manager.set_season(2026)
        server.agent_telemetry.record_reports("tyres_engineer", ["ALERT WARNING Tyre wear is rising."])
        server.agent_telemetry.record_reports("damage_engineer", ["ALERT WARNING Wing damage."])
        lead = server.dispatch_manager.race_engineer
        lead.reinit(RaceEngineerAgent2026())
        try:
            answer = asyncio.run(lead._run_agent(["From Fernando: Which tyres am I on?"]))
            assert answer == "To Fernando: Medium tyres."
            assert {"ask_tyres_engineer", "tyres_telemetry"} <= seen
            assert any("Tyre wear is rising" in result for result in tool_results)
            assert all("Wing damage" not in result for result in tool_results)
        finally:
            lead.agent.session.close()

    def test_all_2026_sessions_load_from_manifest(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AGENT_MANIFEST_FILE", str(Path("registries/manifest.hocon").resolve()))
        monkeypatch.setenv("AGENT_TOOL_PATH", "telemetry_server")
        monkeypatch.setenv("LANGFUSE_ENABLED", "false")
        monkeypatch.setenv("LANGSMITH_TRACING", "false")
        model = FakeMessagesListChatModel(responses=[AIMessage(content="Copy")])
        monkeypatch.setattr(DefaultLlmFactory, "create_llm", lambda *_args, **_kwargs: LangChainLlmResources(model))
        manager = TelemetryServer().dispatch_manager
        manager.set_season(2026)
        for _, agent_class, _ in manager._agent_defs():
            monkeypatch.setattr(agent_class, "THINKING_DIR", str(tmp_path))
        manager.init_agents()
        try:
            assert all(dispatcher.agent is not None for _, _, dispatcher in manager._agent_defs())
        finally:
            for _, _, dispatcher in manager._agent_defs():
                if dispatcher.agent is not None:
                    dispatcher.agent.session.close()

    def test_native_strategy_reads_2026_aero(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AGENT_MANIFEST_FILE", str(Path("registries/manifest.hocon").resolve()))
        monkeypatch.setenv("AGENT_TOOL_PATH", "telemetry_server")
        monkeypatch.setenv("LANGFUSE_ENABLED", "false")
        monkeypatch.setenv("LANGSMITH_TRACING", "false")
        monkeypatch.setattr(RaceEngineerAgent2026, "THINKING_DIR", str(tmp_path))
        tool_results = []

        class ScriptedModel(FakeMessagesListChatModel):
            """Make the strategy agent check actual Straight Mode telemetry."""

            def bind_tools(self, tools, **kwargs):
                return self

            def _generate(self, messages, *args, **kwargs):
                child = any("You are the F1 2026 strategy specialist" in str(message.content) for message in messages)
                results = [message for message in messages if isinstance(message, ToolMessage)]
                if child and not results:
                    response = AIMessage(content="", tool_calls=[{"name": "deployment_info", "id": "aero",
                        "args": {"topic": "aero", "question": "Is Straight Mode available?"}, "type": "tool_call"}])
                elif child:
                    tool_results.extend(str(message.content) for message in results)
                    response = AIMessage(content="Straight Mode is available.")
                elif not results:
                    response = AIMessage(content="", tool_calls=[{"name": "ask_strategy_engineer", "id": "strategy",
                        "args": {"question": "Is Straight Mode available?"}, "type": "tool_call"}])
                else:
                    response = AIMessage(content="To Fernando: Straight Mode is available.")
                return ChatResult(generations=[ChatGeneration(message=response)])

        monkeypatch.setattr(DefaultLlmFactory, "create_llm", lambda *_args, **_kwargs: LangChainLlmResources(
            ScriptedModel(responses=[]),
        ))
        server = TelemetryServer()
        server.dispatch_manager.set_season(2026)
        header = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0}
        extra = {"m_2026Regulations": 1, "m_activeAeroMode": 0, "m_activeAeroAvailable": 1}
        server.store_packet(16, {**header, "m_carTelemetry2Data": [extra]})
        lead = server.dispatch_manager.race_engineer
        lead.reinit(RaceEngineerAgent2026())
        try:
            answer = asyncio.run(lead._run_agent(["From Fernando: Is Straight Mode available?"]))
            assert answer == "To Fernando: Straight Mode is available."
            assert any("Straight Mode is available." in result for result in tool_results)
        finally:
            lead.agent.session.close()
