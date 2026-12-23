"""Check scoped agent telemetry against the live message builder."""

import asyncio
import struct
from pathlib import Path
from unittest.mock import Mock

import pytest
from common.f1_capture.binary_writer import BinaryWriter
from common.f1_capture.replay_session import ReplaySession
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_core.messages import ToolMessage
from neuro_san.internals.run_context.langchain.llms.default_llm_factory import DefaultLlmFactory
from neuro_san.internals.run_context.langchain.llms.langchain_llm_resources import LangChainLlmResources

from telemetry_server.agent_telemetry import TELEMETRY_READER_KEY
from telemetry_server.agents.damage_agent import DamageAgent
from telemetry_server.agents.race_engineer_agent import RaceEngineerAgent
from telemetry_server.dispatch.base_agent_dispatcher import BaseAgentDispatcher
from telemetry_server.race_tools import RaceTools
from telemetry_server.telemetry_server import TelemetryServer


class TestRecentTelemetryIntegration:
    """Check battery freshness and tool context isolation."""

    @pytest.mark.parametrize("stored,expected", [(2_400_000, 60), (None, None)])
    def test_battery_and_freshness(self, stored, expected):
        server = TelemetryServer()
        now = [0.0]
        server.agent_telemetry._clock = lambda: now[0]
        header = {"m_packetFormat": 2025, "m_sessionUID": 1, "m_playerCarIndex": 0,
                  "m_sessionTime": 1.0, "m_overallFrameIdentifier": 1}
        status = {"m_ersStoreEnergy": stored} if stored is not None else {"m_drsAllowed": 1}
        server.store_packet(1, {**header, "m_sessionType": 10})
        server.store_packet(7, {**header, "m_carStatusData": [status]})
        server.store_packet(10, {**header, "m_carDamageData": [{}]})
        server.store_packet(6, {**header, "m_carTelemetryData": [{"m_engineTemperature": 100}]})
        asyncio.run(self._build(server))
        reading = server.agent_telemetry.reader_for("power_unit_engineer")()
        sample = dict(zip(reading.get("columns"), reading.get("samples")[-1]))
        assert sample.get("batteryPct") == expected

        now[0] = 4.0
        server.store_packet(6, {**header, "m_sessionTime": 5.0, "m_overallFrameIdentifier": 2,
                                "m_carTelemetryData": [{"m_engineTemperature": 100}]})
        asyncio.run(self._build(server))
        reading = server.agent_telemetry.reader_for("power_unit_engineer")()
        sample = dict(zip(reading.get("columns"), reading.get("samples")[-1]))
        assert sample.get("batteryPct") is None

    async def _build(self, server):
        """Build a frame inside the event loop used by the dispatchers."""
        server.message_builder.build()

    def test_reader_lifetime(self):
        agent = Mock()
        agent.conversation_state = {"sly_data": None}

        def process(messages):
            assert callable(agent.conversation_state["sly_data"].get(TELEMETRY_READER_KEY))
            return "Copy"

        agent.process_messages.side_effect = process
        dispatcher = BaseAgentDispatcher(agent, 1, "test", lambda: 0)
        dispatcher.telemetry_reader_fn = lambda: lambda: {"status": "unavailable"}
        assert asyncio.run(dispatcher._run_agent(["test"])) == "Copy"
        assert agent.conversation_state["sly_data"] is None

    def test_existing_2025_team_and_routing_are_preserved(self):
        manager = TelemetryServer().dispatch_manager
        names = [name for name, _, _ in manager._agent_defs()]
        assert names == ["DamageAgent", "TyresAgent", "PowerUnitAgent", "RaceEngineerAgent"]
        assert manager.race_engineer._split_response(
            "To Fernando: Box this lap.\nTo Damage Engineer: Check the wing."
        ) == ["To Fernando: Box this lap.", "To Damage Engineer: Check the wing."]

    @pytest.mark.parametrize("rules,expected", [
        (None, "Live aero data is unavailable."),
        (255, "Live aero data is unavailable."),
        (0, "DRS is open."),
        (1, "Active aero is in straight mode."),
    ])
    def test_aero_requires_known_rules(self, rules, expected):
        tools = RaceTools()
        header = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0}
        tools.ingest(6, {**header, "m_carTelemetryData": [{"m_drs": 1}]})
        extra = {"m_activeAeroMode": 1}
        if rules is not None:
            extra["m_2026Regulations"] = rules
        tools.ingest(16, {**header, "m_carTelemetry2Data": [extra]})
        assert tools.lookup("aero", "Is aero active?") == expected

    def test_wheel_buttons_require_an_explicit_profile(self, monkeypatch):
        monkeypatch.delenv("F1_WHEEL_BINDINGS_FILE", raising=False)
        tools = RaceTools()
        assert tools.lookup("aero_control", "Which button?") == "The aero button mapping is unavailable."
        monkeypatch.setenv("F1_WHEEL_BINDINGS_FILE", str(Path("registries/wheel_bindings.example.md").resolve()))
        assert "button 8" in tools.lookup("aero_control", "Which button?")

    def test_replay_updates_live_race_tools(self, tmp_path):
        wire = bytearray(1285)
        struct.pack_into("<HBBBBBQfIIBB", wire, 0, 2025, 25, 1, 0, 1, 2, 9, 1.0, 1, 1, 0, 255)
        struct.pack_into("<BB", wire, 29 + 32, 1, 2)
        struct.pack_into("<BBB", wire, 29 + 43, 8, 4, 2)
        writer = BinaryWriter(tmp_path / "race.f1bin")
        writer.open()
        try:
            writer.write(wire, timestamp_ns=1)
        finally:
            writer.close()
        tools = RaceTools()
        replay = ReplaySession(writer.path, on_packet=tools.ingest)
        asyncio.run(replay.run())
        assert tools.live_leaderboard_report().get("standings")[0].get("isPlayer")

    def test_native_agent_calls_recent_telemetry(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AGENT_MANIFEST_FILE", str(Path("registries/manifest.hocon").resolve()))
        monkeypatch.setenv("AGENT_TOOL_PATH", "telemetry_server")
        monkeypatch.setenv("LANGFUSE_ENABLED", "false")
        monkeypatch.setenv("LANGSMITH_TRACING", "false")
        monkeypatch.setattr(DamageAgent, "THINKING_DIR", str(tmp_path))
        model_inputs = []

        class ScriptedModel(FakeMessagesListChatModel):
            """Request one real coded-tool call."""

            def bind_tools(self, tools, **kwargs):
                assert any(tool.name == "recent_telemetry" for tool in tools)
                return self

            def _generate(self, messages, *args, **kwargs):
                model_inputs.append(list(messages))
                return super()._generate(messages, *args, **kwargs)

        model = ScriptedModel(responses=[
            AIMessage(content="", tool_calls=[{"name": "recent_telemetry", "args": {},
                                                "id": "read-1", "type": "tool_call"}]),
            AIMessage(content="Brake temperature peaked."),
        ])
        monkeypatch.setattr(DefaultLlmFactory, "create_llm", lambda *_args, **_kwargs: LangChainLlmResources(model))
        server = TelemetryServer()
        dispatcher = server.dispatch_manager.damage
        dispatcher.reinit(DamageAgent())
        server.agent_telemetry.record_reports("damage_engineer", ["ALERT WARNING Brake temperature peaked."])
        try:
            answer = asyncio.run(dispatcher._run_agent(["Check brake temperature."]))
            assert answer == "Brake temperature peaked."
            assert any(isinstance(message, ToolMessage) for message in model_inputs[-1])
            assert dispatcher.agent.conversation_state.get("sly_data") is None
        finally:
            dispatcher.agent.session.close()

    def test_native_2025_lead_uses_deployment_tool(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AGENT_MANIFEST_FILE", str(Path("registries/manifest.hocon").resolve()))
        monkeypatch.setenv("AGENT_TOOL_PATH", "telemetry_server")
        monkeypatch.setenv("LANGFUSE_ENABLED", "false")
        monkeypatch.setenv("LANGSMITH_TRACING", "false")
        monkeypatch.setattr(RaceEngineerAgent, "THINKING_DIR", str(tmp_path))
        seen = set()

        class ScriptedModel(FakeMessagesListChatModel):
            """Exercise the 2025 lead's deployment tool."""

            def bind_tools(self, tools, **kwargs):
                seen.update(tool.name for tool in tools)
                return self

        model = ScriptedModel(responses=[
            AIMessage(content="", tool_calls=[{"name": "deployment_info",
                                                "args": {"topic": "aero", "question": "Is DRS available?"},
                                                "id": "aero", "type": "tool_call"}]),
            AIMessage(content="To Fernando: DRS is available."),
        ])
        monkeypatch.setattr(DefaultLlmFactory, "create_llm", lambda *_args, **_kwargs: LangChainLlmResources(model))
        server = TelemetryServer()
        header = {"m_packetFormat": 2025, "m_sessionUID": 1, "m_playerCarIndex": 0,
                  "m_sessionTime": 1.0, "m_overallFrameIdentifier": 1}
        server.store_packet(7, {**header, "m_carStatusData": [{"m_drsAllowed": 1}]})
        manager = server.dispatch_manager
        manager.race_engineer.reinit(RaceEngineerAgent())
        try:
            answer = asyncio.run(manager.race_engineer._run_agent(["From Fernando: Is DRS available?"]))
            assert answer == "To Fernando: DRS is available."
            assert {"recent_telemetry", "live_leaderboard", "race_info", "deployment_info"} <= seen
        finally:
            manager.race_engineer.agent.session.close()
