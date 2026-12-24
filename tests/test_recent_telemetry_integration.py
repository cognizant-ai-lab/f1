"""Check scoped agent telemetry against the live message builder."""

import asyncio
import json
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
from unittest.mock import patch

import pytest
from common.f1_capture.binary_writer import BinaryWriter
from common.f1_capture.replay_session import ReplaySession
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_core.messages import ToolMessage
from neuro_san.internals.run_context.langchain.llms.default_llm_factory import DefaultLlmFactory
from neuro_san.internals.run_context.langchain.llms.langchain_llm_resources import LangChainLlmResources
from pyhocon import ConfigFactory

from telemetry_server.agent_telemetry_history import TELEMETRY_READER_KEY
from telemetry_server.agent_telemetry_history import AgentTelemetryHistory
from telemetry_server.agents.damage_agent import DamageAgent
from telemetry_server.agents.race_engineer_agent import RaceEngineerAgent
from telemetry_server.dispatch.base_agent_dispatcher import BaseAgentDispatcher
from telemetry_server.live_leaderboard_tool import LiveLeaderboardTool
from telemetry_server.race_telemetry_tool import RaceTelemetryTool
from telemetry_server.race_tools import LIVE_LEADERBOARD_KEY
from telemetry_server.race_tools import RACE_LOOKUP_KEY
from telemetry_server.race_tools import RaceTools
from telemetry_server.telemetry_server import TelemetryServer


class TestRecentTelemetryIntegration(TestCase):
    """Check battery freshness and tool context isolation."""

    def setUp(self):
        """Create isolated settings and scratch files for each test."""
        self.monkeypatch = pytest.MonkeyPatch()
        self.addCleanup(self.monkeypatch.undo)
        self.tmp_path = Path(self.enterContext(TemporaryDirectory()))

    def test_coded_tools_handle_null_questions_and_invalid_positions(self):
        """Validate model input before making the lookup on the telemetry loop."""

        async def lookup():
            loop = asyncio.get_running_loop()
            race = RaceTools()
            flags = loop.create_future()
            flags.set_result(race.telemetry_report("flags", ""))
            read_flags = Mock(return_value=flags)
            result = await RaceTelemetryTool().async_invoke(
                {"topic": "flags", "question": None},
                {RACE_LOOKUP_KEY: read_flags},
            )
            read_flags.assert_called_once_with("flags", "")
            self.assertEqual(json.loads(result).get("status"), "ok")
            read_board = Mock()
            for position in ("1", True, 0, 25):
                result = await LiveLeaderboardTool().async_invoke(
                    {"position": position},
                    {LIVE_LEADERBOARD_KEY: read_board},
                )
                self.assertEqual(json.loads(result).get("status"), "position_unavailable")
            read_board.assert_not_called()

        asyncio.run(lookup())

    def test_battery_and_freshness(self):
        for stored, expected in [(2400000, 60), (None, None)]:
            with self.subTest(stored=stored, expected=expected):
                self._test_battery_and_freshness(stored, expected)

    def _test_battery_and_freshness(self, stored, expected):
        now = [0.0]
        history = AgentTelemetryHistory(clock=lambda: now[0])
        with patch("telemetry_server.telemetry_server.AgentTelemetryHistory", return_value=history):
            server = TelemetryServer()
        header = {
            "m_packetFormat": 2025,
            "m_sessionUID": 1,
            "m_playerCarIndex": 0,
            "m_sessionTime": 1.0,
            "m_overallFrameIdentifier": 1,
        }
        status = {"m_ersStoreEnergy": stored} if stored is not None else {"m_drsAllowed": 1}
        server.store_packet(1, {**header, "m_sessionType": 10})
        server.store_packet(7, {**header, "m_carStatusData": [status]})
        server.store_packet(10, {**header, "m_carDamageData": [{}]})
        server.store_packet(6, {**header, "m_carTelemetryData": [{"m_engineTemperature": 100}]})
        asyncio.run(self._build(server))
        reading = server.agent_telemetry.reader_for("power_unit_engineer")()
        sample = dict(zip(reading.get("columns"), reading.get("samples")[-1]))
        self.assertEqual(sample.get("batteryPct"), expected)

        now[0] = 4.0
        server.store_packet(
            6,
            {
                **header,
                "m_sessionTime": 5.0,
                "m_overallFrameIdentifier": 2,
                "m_carTelemetryData": [{"m_engineTemperature": 100}],
            },
        )
        asyncio.run(self._build(server))
        reading = server.agent_telemetry.reader_for("power_unit_engineer")()
        sample = dict(zip(reading.get("columns"), reading.get("samples")[-1]))
        self.assertIs(sample.get("batteryPct"), None)

    async def _build(self, server):
        """Build a frame inside the event loop used by the dispatchers."""
        server.message_builder.build()

    async def _dispatch(self, dispatcher, message):
        """Run a driver or specialist message through the batch dispatcher."""
        dispatcher.queue([message])
        dispatcher.batch_handle.cancel()
        await dispatcher.flush()

    def test_history_survives_a_stale_session_packet_in_the_builder(self) -> None:
        """Keep the live reader when car telemetry reaches the server first."""
        for session_uid, player_index in ((2, 0), (1, 1)):
            with self.subTest(session_uid=session_uid, player_index=player_index):
                server = TelemetryServer()
                header = {
                    "m_packetFormat": 2025, "m_sessionUID": 1, "m_playerCarIndex": 0,
                    "m_sessionTime": 10.0, "m_overallFrameIdentifier": 1,
                }
                server.store_packet(1, {**header, "m_sessionType": 10})
                old_reader = server.agent_telemetry.reader_for("power_unit_engineer")

                server.store_packet(6, {
                    **header, "m_sessionUID": session_uid, "m_playerCarIndex": player_index,
                    "m_sessionTime": 11.0, "m_overallFrameIdentifier": 2,
                    "m_carTelemetryData": [{"m_engineTemperature": 100}] * 2,
                })
                reader = server.agent_telemetry.reader_for("power_unit_engineer")
                asyncio.run(self._build(server))
                self.assertEqual(old_reader().get("status"), "session_changed")
                self.assertEqual(reader().get("status"), "available")

    def test_history_keeps_pit_alerts_for_their_recipients(self) -> None:
        """Store pit alerts for each recipient and exclude driver chat."""
        history = AgentTelemetryHistory()
        alert = "PIT ALERT Entering the pit lane"
        for role in ("race_engineer", "damage_engineer", "tyres_engineer", "power_unit_engineer"):
            with self.subTest(role=role):
                history.record_reports(role, [alert, "From Driver: Can you hear me?"])
                reports = history.reader_for(role)().get("reports", [])
                self.assertEqual([report.get("text") for report in reports], [alert])

    def test_reader_lifetime(self):
        agent = Mock()
        agent.conversation_state = {"sly_data": None}

        def process(messages):
            self.assertTrue(callable(agent.conversation_state["sly_data"].get(TELEMETRY_READER_KEY)))
            return "Copy"

        agent.process_messages.side_effect = process
        dispatcher = BaseAgentDispatcher(agent, 1, "test", lambda: 0)
        dispatcher.telemetry_reader_fn = lambda: lambda: {"status": "unavailable"}
        asyncio.run(self._dispatch(dispatcher, "test"))
        agent.process_messages.assert_called_once_with(["test"])
        self.assertIs(agent.conversation_state["sly_data"], None)

    def test_existing_2025_team_and_routing_are_preserved(self):
        manager = TelemetryServer().dispatch_manager
        module = "telemetry_server.dispatch.agent_dispatch_manager."
        with (
            patch(module + "DamageAgent", Mock(__name__="DamageAgent", AGENT_NETWORK_NAME="damage_engineer")),
            patch(module + "TyresAgent", Mock(__name__="TyresAgent", AGENT_NETWORK_NAME="tyres_engineer")),
            patch(
                module + "PowerUnitAgent", Mock(__name__="PowerUnitAgent", AGENT_NETWORK_NAME="power_unit_engineer")
            ),
            patch(
                module + "RaceEngineerAgent", Mock(__name__="RaceEngineerAgent", AGENT_NETWORK_NAME="race_engineer")
            ),
        ):
            manager.init_agents()
        self.assertTrue(
            all((item.agent for item in (manager.damage, manager.tyres, manager.pu, manager.race_engineer)))
        )
        manager.race_engineer.agent.process_messages.return_value = (
            "To Fernando: Box this lap.\nTo Damage Engineer: Check the wing."
        )
        asyncio.run(self._dispatch(manager.race_engineer, "What is the plan?"))
        self.assertEqual(
            [message.get("text") for message in manager.race_engineer.responses_log],
            ["To Fernando: Box this lap.", "To Damage Engineer: Check the wing."],
        )
        self.assertEqual(manager.damage.pending, ["From Race Engineer: Check the wing."])

    def test_aero_requires_known_rules(self):
        for rules, expected in [
            (None, "Live aero data is unavailable."),
            (255, "Live aero data is unavailable."),
            (0, "DRS is open."),
            (1, "Active aero is in straight mode."),
        ]:
            with self.subTest(rules=rules, expected=expected):
                self._test_aero_requires_known_rules(rules, expected)

    def _test_aero_requires_known_rules(self, rules, expected):
        tools = RaceTools()
        header = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0}
        tools.ingest(6, {**header, "m_carTelemetryData": [{"m_drs": 1}]})
        extra = {"m_activeAeroMode": 1}
        if rules is not None:
            extra["m_2026Regulations"] = rules
        tools.ingest(16, {**header, "m_carTelemetry2Data": [extra]})
        self.assertEqual(tools.lookup("aero", "Is aero active?"), expected)

    def test_controls_default_to_keyboard_and_accept_a_wheel_profile(self) -> None:
        monkeypatch = self.monkeypatch
        monkeypatch.delenv("F1_WHEEL_BINDINGS_FILE", raising=False)
        tools = RaceTools()
        self.assertIn("F on the keyboard", tools.lookup("aero_control", "Which key?"))
        self.assertIn("M on the keyboard", tools.lookup("overtake_control", "Which key?"))
        self.assertIn("T on the keyboard", tools.lookup("wheel", "What is the radio key?"))
        self.assertIn("Num 0 on the keyboard", tools.lookup("wheel", "How do I open the MFD?"))
        self.assertIsNone(tools.lookup("wheel", "Where is button 8?"))
        monkeypatch.setenv("F1_WHEEL_BINDINGS_FILE", str(Path("registries/wheel_bindings.example.md").resolve()))
        self.assertIn("button 8", tools.lookup("aero_control", "Which button?"))

    def test_controls_read_a_compact_drs_only_profile(self) -> None:
        """Accept compact Markdown and use the legacy DRS binding."""
        profile = self.tmp_path / "wheel.md"
        profile.write_text("  |8|Upper left button|DRS|  \n", encoding="utf-8")
        self.monkeypatch.setenv("F1_WHEEL_BINDINGS_FILE", str(profile))
        tools = RaceTools()
        header = {"m_packetFormat": 2026, "m_sessionUID": 1, "m_playerCarIndex": 0}
        tools.ingest(16, {**header, "m_carTelemetry2Data": [{"m_2026Regulations": 0}]})
        self.assertEqual(tools.lookup("aero_control", "Which button?"), "DRS is button 8, the upper left button.")

        profile.write_text("|8|Upper left button|DRS|\n|9|Upper right button|Straight Mode|\n", encoding="utf-8")
        tools.ingest(16, {**header, "m_carTelemetry2Data": [{"m_2026Regulations": 1}]})
        self.assertEqual(
            tools.lookup("aero_control", "Which button?"), "Straight Mode is button 9, the upper right button.",
        )

    def test_timed_sessions_rank_by_best_lap_and_keep_time_gaps(self) -> None:
        """Rank cars with best laps even when the game reports no race position."""
        for session_type in (1, 5):
            with self.subTest(session_type=session_type):
                tools = RaceTools()
                header = {"m_packetFormat": 2025, "m_sessionUID": 1, "m_playerCarIndex": 0}
                tools.ingest(1, {**header, "m_sessionType": session_type})
                car = {"m_carPosition": 0, "m_resultStatus": 2, "m_deltaToCarInFrontMSPart": 42}
                tools.ingest(2, {**header, "m_lapData": [car] * 3})
                for index, time_ms in enumerate((88_000, 85_000, 86_000)):
                    tools.ingest(11, {
                        **header, "m_carIdx": index, "m_numLaps": 1, "m_bestLapTimeLapNum": 1,
                        "m_lapHistoryData": [{"m_lapTimeInMS": time_ms, "m_lapValidBitFlags": 1}],
                    })
                rows = tools.live_leaderboard_report().get("standings", [])
                self.assertEqual([row.get("driver") for row in rows], ["car slot 2", "car slot 3", "car slot 1"])
                self.assertEqual([row.get("gapAheadMs") for row in rows], [0, 1_000, 2_000])
                self.assertEqual([row.get("gapToLeaderMs") for row in rows], [0, 1_000, 3_000])

    def test_fastest_lap_uses_the_reported_best_and_fastest_event(self) -> None:
        """Skip the current partial lap and keep separate fastest-lap events."""
        tools = RaceTools()
        header = {"m_packetFormat": 2025, "m_sessionUID": 1, "m_playerCarIndex": 0}
        tools.ingest(2, {**header, "m_lapData": [{"m_carPosition": 1}]})
        tools.ingest(11, {
            **header,
            "m_carIdx": 0,
            "m_numLaps": 2,
            "m_bestLapTimeLapNum": 1,
            "m_lapHistoryData": [
                {"m_lapTimeInMS": 90_000, "m_lapValidBitFlags": 1},
                {"m_lapTimeInMS": 45_000, "m_lapValidBitFlags": 1},
            ],
        })
        report = tools.live_leaderboard_report()
        self.assertEqual(report.get("fastestLap"), {"driver": "car slot 1", "lapTimeMs": 90_000})

        tools.ingest(3, {**header, "m_eventStringCode": "FTLP", "vehicleIdx": 1, "lapTime": 89.0})
        report = tools.live_leaderboard_report()
        self.assertEqual(report.get("fastestLap"), {"driver": "car slot 2", "lapTimeMs": 89_000})

    def test_replay_updates_live_race_tools(self):
        tmp_path = self.tmp_path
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
        self.assertTrue(tools.live_leaderboard_report().get("standings")[0].get("isPlayer"))

    def test_default_model_sends_tools_to_openai_responses(self) -> None:
        """Check the HTTP request from the default Neuro SAN model."""
        self.monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        source = Path("registries/race_engineer.hocon").read_text(encoding="utf-8")
        config = ConfigFactory.parse_string(source, basedir=".").get("llm_config").as_plain_ordered_dict()
        factory = DefaultLlmFactory()
        factory.load()
        model = factory.create_llm(config).get_model()
        tool = {"name": "recent_telemetry_tool", "parameters": {"type": "object", "properties": {}}}

        with patch("openai.OpenAI.request", side_effect=RuntimeError("Offline request")) as send:
            with self.assertRaisesRegex(RuntimeError, "Offline request"):
                model.bind_tools([tool]).invoke("Read telemetry")

        request = send.call_args.args[1]
        self.assertEqual(request.url, "/responses")
        payload = request.json_data
        self.assertEqual(payload.get("model"), "gpt-6.1-terra")
        self.assertEqual(payload.get("tools")[0].get("name"), "recent_telemetry_tool")
        self.assertEqual(payload.get("text", {}).get("verbosity"), "low")
        self.assertNotIn("reasoning", payload)
        self.assertNotIn("n", payload)

    def test_native_agent_calls_recent_telemetry(self):
        monkeypatch = self.monkeypatch
        tmp_path = self.tmp_path
        monkeypatch.setenv("AGENT_MANIFEST_FILE", str(Path("registries/manifest.hocon").resolve()))
        monkeypatch.setenv("AGENT_TOOL_PATH", "telemetry_server")
        monkeypatch.setenv("LANGFUSE_ENABLED", "false")
        monkeypatch.setenv("LANGSMITH_TRACING", "false")
        monkeypatch.setattr(DamageAgent, "THINKING_DIR", str(tmp_path))
        model_inputs = []

        class ScriptedModel(FakeMessagesListChatModel):
            """Request one real coded-tool call."""

            def bind_tools(self, tools, **kwargs):
                assert any(tool.name == "recent_telemetry_tool" for tool in tools)
                return self

            def _generate(self, messages, *args, **kwargs):
                model_inputs.append(list(messages))
                return super()._generate(messages, *args, **kwargs)

        model = ScriptedModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"name": "recent_telemetry_tool", "args": {}, "id": "read-1", "type": "tool_call"}],
                ),
                AIMessage(content="Brake temperature peaked."),
            ]
        )
        monkeypatch.setattr(DefaultLlmFactory, "create_llm", lambda *_args, **_kwargs: LangChainLlmResources(model))
        server = TelemetryServer()
        dispatcher = server.dispatch_manager.damage
        dispatcher.reinit(DamageAgent())
        server.agent_telemetry.record_reports("damage_engineer", ["ALERT WARNING Brake temperature peaked."])
        try:
            asyncio.run(self._dispatch(dispatcher, "Check brake temperature."))
            self.assertEqual(dispatcher.response, "Brake temperature peaked.")
            self.assertTrue(any((isinstance(message, ToolMessage) for message in model_inputs[-1])))
            self.assertIs(dispatcher.agent.conversation_state.get("sly_data"), None)
        finally:
            dispatcher.agent.session.close()

    def test_native_2025_lead_uses_deployment_tool(self):
        monkeypatch = self.monkeypatch
        tmp_path = self.tmp_path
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

        model = ScriptedModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "deployment_info",
                            "args": {"topic": "aero", "question": "Is DRS available?"},
                            "id": "aero",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="To Fernando: DRS is available."),
            ]
        )
        monkeypatch.setattr(DefaultLlmFactory, "create_llm", lambda *_args, **_kwargs: LangChainLlmResources(model))
        server = TelemetryServer()
        header = {
            "m_packetFormat": 2025,
            "m_sessionUID": 1,
            "m_playerCarIndex": 0,
            "m_sessionTime": 1.0,
            "m_overallFrameIdentifier": 1,
        }
        server.store_packet(7, {**header, "m_carStatusData": [{"m_drsAllowed": 1}]})
        manager = server.dispatch_manager
        manager.race_engineer.reinit(RaceEngineerAgent())
        try:
            asyncio.run(self._dispatch(manager.race_engineer, "From Fernando: Is DRS available?"))
            self.assertEqual(manager.race_engineer.responses_log[-1].get("text"), "To Fernando: DRS is available.")
            self.assertTrue({"recent_telemetry_tool", "live_leaderboard", "race_info", "deployment_info"} <= seen)
        finally:
            manager.race_engineer.agent.session.close()
