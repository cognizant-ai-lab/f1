"""WebSocket bridge that streams live F1 25 and 2026 Season Pack telemetry from UDP to the
race_engineer_hub web app.

Usage:
    python -m telemetry_server

Listens on UDP 20777 for F1 25 and 2026 Season Pack packets (decoded via
``common.f1_decoder.PacketDecoder``) and exposes a WebSocket server on
port 8765.  The web app connects to ws://localhost:8765 and receives
JSON frames with the latest telemetry state.
"""

import argparse
import asyncio
import logging
import os
from typing import TYPE_CHECKING

from common.f1_structs.f1_constants import MAX_CARS_2025
from common.f1_structs.f1_constants import MAX_CARS_BY_FORMAT
from dotenv import load_dotenv

from telemetry_server.agent_season_selector import AgentSeasonSelector
from telemetry_server.agent_telemetry_history import AgentTelemetryHistory
from telemetry_server.alerts.aero_alert_processor import AeroAlertProcessor
from telemetry_server.alerts.pit_alert_processor import PitAlertProcessor
from telemetry_server.alerts.pu_alert_processor import PuAlertProcessor
from telemetry_server.alerts.tyre_alert_processor import TyreAlertProcessor
from telemetry_server.dispatch.agent_dispatch_manager import AgentDispatchManager
from telemetry_server.race_tools import RaceTools
from telemetry_server.server.message_builder import MessageBuilder
from telemetry_server.server.telemetry_input import TelemetryInput
from telemetry_server.server.websocket_server import WebSocketServer
from telemetry_server.telemetry_state_adapter import TelemetryStateAdapter
from telemetry_server.timing_processor import TimingProcessor
from telemetry_server.track_location_provider import TrackLocationProvider

if TYPE_CHECKING:
    from telemetry_server.voice_io import VoiceIO

WS_HOST = "0.0.0.0"
WS_PORT = 8765
LOGGER = logging.getLogger(__name__)


class TelemetryServer:
    """Composition root that wires all telemetry components together.

    Owns the shared packet state, adapter, alert processors, dispatch
    manager, message builder, WebSocket server, and telemetry input.
    """

    def __init__(self) -> None:
        """Wire all components via dependency injection."""
        self.state: dict[int, dict] = {}
        self.session_histories: dict[int, dict] = {}
        self.adapter: TelemetryStateAdapter = self._create_adapter(self.state)
        self.session_time: float = 0.0
        self.voice_io: VoiceIO | None = None
        self._voice_message = "Voice disabled"

        # Timing processor
        self.timing_processor = TimingProcessor()
        self.race_tools = RaceTools(timing=self.timing_processor)
        self.agent_telemetry = AgentTelemetryHistory()
        self.agent_season = AgentSeasonSelector()
        self._agent_identity: tuple[int, int, int] | None = None
        self._recovery_identity: tuple[int, int, int] | None = None
        self._active_agent_season: int | None = None

        # Track location provider (for enriching alerts with corner/sector info)
        self.track_location = TrackLocationProvider()

        # Alert processors
        self.aero_processor = AeroAlertProcessor()
        self.tyre_processor = TyreAlertProcessor()
        self.pu_processor = PuAlertProcessor()
        self.pit_processor = PitAlertProcessor()

        # Agent dispatch manager
        self.dispatch_manager = AgentDispatchManager(
            session_time_fn=lambda: self.session_time,
            alert_logs={
                "aero": self.aero_processor.alerts_log,
                "tyre": self.tyre_processor.alerts_log,
                "pu": self.pu_processor.alerts_log,
            },
            telemetry_history=self.agent_telemetry,
            race_tools=self.race_tools,
        )

        # Message builder
        self.message_builder = MessageBuilder(
            adapter_fn=lambda: self.adapter,
            aero_processor=self.aero_processor,
            tyre_processor=self.tyre_processor,
            pu_processor=self.pu_processor,
            pit_processor=self.pit_processor,
            dispatch_manager=self.dispatch_manager,
            session_time_fn=lambda: self.session_time,
            state_ready_fn=self._state_ready,
            track_location=self.track_location,
            timing_processor=self.timing_processor,
            state_fn=lambda: self.state,
            session_histories_fn=lambda: self.session_histories,
            telemetry_history=self.agent_telemetry,
            voice_status_fn=lambda: self.voice_io.status() if self.voice_io else {
                "available": False, "message": self._voice_message,
            },
        )

        # WebSocket server
        self.websocket_server = WebSocketServer(
            host=WS_HOST,
            port=WS_PORT,
            message_builder=self.message_builder,
            dispatch_manager=self.dispatch_manager,
        )

        # Telemetry input (UDP / replay)
        self.telemetry_input = TelemetryInput(server=self)

    def store_packet(self, packet_id: int, decoded: dict) -> None:
        """Store a decoded packet, accumulating per-car session histories for packet 11.

        Args:
            packet_id: The F1 packet ID.
            decoded: The decoded packet dict.
        """
        if not self.observe_packet(packet_id, decoded):
            return
        if packet_id == 12:
            car_idx = decoded.get("m_carIdx", -1)
            player_idx = decoded.get("m_playerCarIndex", 0)
            if car_idx != player_idx:
                return
        self.state[packet_id] = decoded
        if packet_id == 11:
            car_idx = decoded.get("m_carIdx", -1)
            max_cars = MAX_CARS_BY_FORMAT.get(decoded.get("m_packetFormat", 2025), MAX_CARS_2025)
            if 0 <= car_idx < max_cars:
                self.session_histories[car_idx] = decoded

    def observe_packet(self, packet_id: int, decoded: dict, *, replay_speed: float | None = None) -> bool:
        """Update the live lookup and history session identity."""
        if not self.race_tools.ingest(packet_id, decoded):
            return False
        self.agent_season.observe(packet_id, decoded)
        if packet_id in (1, 6):
            self.agent_telemetry.observe(decoded)
        if packet_id in (1, 2, 3, 10):
            self._update_radio_recovery(packet_id, decoded, allow_rewind_prompt=replay_speed is None)
        if (self._agent_identity == self.agent_season.identity and self._active_agent_season is not None
                and self._active_agent_season == self.agent_season.season):
            playback_speed = 1.0 if replay_speed is None else replay_speed
            self.dispatch_manager.strategy.observe_deployment(packet_id, decoded, playback_speed)
        else:
            self.dispatch_manager.strategy.stop_deployment()
        return True

    def _update_radio_recovery(self, packet_id: int, packet: dict, *, allow_rewind_prompt: bool) -> None:
        """Use accepted live or replay telemetry to update radio recovery state."""
        identity = self.agent_season.identity
        if identity is None:
            return
        engineer = self.dispatch_manager.race_engineer
        if identity != self._recovery_identity:
            self._recovery_identity = identity
            engineer.reset_radio_recovery()

        player = packet.get("m_playerCarIndex", 255)
        if packet_id == 3:
            code = packet.get("m_eventStringCode")
            if code == "FLBK":
                engineer.reset_radio_recovery()
            elif (code == "RTMT" and player != 255 and packet.get("vehicleIdx") == player
                  and packet.get("reason") in (1, 3, 8)):
                engineer.enter_retirement_standby()
            return
        if packet_id == 2:
            laps = packet.get("m_lapData", [])
            if 0 <= player < len(laps) and laps[player].get("m_resultStatus") in (4, 7):
                engineer.enter_retirement_standby()
        if allow_rewind_prompt:
            engineer.update_front_wing_rewind(self.race_tools.front_wing_rewind())

    async def sync_agent_network(self) -> None:
        """Start agents once the current car's rules and session context are available."""
        identity = self.agent_season.identity
        season = self.agent_season.season
        if identity is None:
            return
        if identity != self._agent_identity:
            self.dispatch_manager.suspend_agents()
            self.agent_telemetry.reset()
            self._agent_identity = identity
            self._active_agent_season = None
            if season is None:
                LOGGER.info("Waiting for the player's car regulations before starting agents")
        if season == self._active_agent_season:
            return
        if self._active_agent_season is not None:
            self.dispatch_manager.suspend_agents(keep_pending=True)
            self._active_agent_season = None
        session = self.state.get(1, {})
        session_identity = (session.get("m_packetFormat"), session.get("m_sessionUID"),
                            session.get("m_playerCarIndex"))
        if season is None or session_identity != identity:
            return

        self.dispatch_manager.set_season(season)
        await asyncio.to_thread(self.dispatch_manager.reinit_agents, self.adapter.get_session_context())
        if self.agent_season.identity != identity or self.agent_season.season != season:
            self.dispatch_manager.suspend_agents(keep_pending=self.agent_season.identity == identity)
            return
        self._active_agent_season = season
        self.dispatch_manager.resume_pending()
        LOGGER.info("Selected the F1 %s agent network", season)

    @staticmethod
    def _create_adapter(state: dict[int, dict]) -> TelemetryStateAdapter:
        """Create a new TelemetryStateAdapter for the given state dict."""
        return TelemetryStateAdapter(state)

    def _state_ready(self) -> bool:
        """Return True once essential packets (6, 7, 10) have been received."""
        return 6 in self.state and 7 in self.state and 10 in self.state

    async def run(self, args: argparse.Namespace) -> None:
        """Start the WebSocket server and the telemetry input source."""
        self.agents_enabled = not args.no_agents
        os.environ.setdefault("AGENT_MANIFEST_FILE", "registries/manifest.hocon")
        if not self.agents_enabled:
            print("Agents disabled — running in telemetry-only mode")

        try:
            print(f"Starting WebSocket server on ws://{WS_HOST}:{WS_PORT}")
            async with self.websocket_server.serve():
                if self.agents_enabled and os.getenv("RACE_VOICE_ENABLED", "").strip().lower() in ("1", "true", "on"):
                    try:
                        from telemetry_server.voice_io import VoiceIO
                    except ImportError:
                        self._voice_message = "Install the voice requirements"
                        LOGGER.warning("Voice unavailable. Install requirements-voice.txt.", exc_info=True)
                    else:
                        self.voice_io = VoiceIO(self.dispatch_manager.race_engineer, asyncio.get_running_loop())
                        self.voice_io.start()
                if args.replay:
                    speed_str = args.speed.rstrip("x")
                    try:
                        speed = float(speed_str)
                    except ValueError as exc:
                        raise SystemExit(f"invalid --speed value: {args.speed} (expected Nx, e.g. 2x, 10x)") from exc
                    max_gap = None if args.keep_pauses else 0.5
                    await self.telemetry_input.f1bin_replay(args.replay, speed, max_gap=max_gap)
                else:
                    await self.telemetry_input.udp_reader(args.capture)
        finally:
            if self.voice_io is not None:
                self.voice_io.stop()
                self.voice_io = None


async def main() -> None:
    """Parse CLI arguments and start the telemetry server."""
    load_dotenv()

    parser = argparse.ArgumentParser(description="F1 telemetry WebSocket bridge")
    parser.add_argument(
        "--capture",
        action="store_true",
        help="Save telemetry to .f1bin files in the data/ folder (one file per session)",
    )
    parser.add_argument(
        "--replay",
        metavar="FILE",
        help="Replay a captured .f1bin file instead of listening for live UDP",
    )
    parser.add_argument(
        "--speed",
        metavar="Nx",
        default="1x",
        help="Replay speed multiplier, e.g. 2x, 10x (default: 1x)",
    )
    parser.add_argument(
        "--keep-pauses",
        action="store_true",
        help="Preserve original game pauses during replay (by default pauses are skipped)",
    )
    parser.add_argument(
        "--no-agents",
        action="store_true",
        help="Disable AI agent initialization — stream telemetry only",
    )
    args = parser.parse_args()

    if args.capture and args.replay:
        parser.error("--capture and --replay cannot be used together")

    if args.speed != "1x" and not args.replay:
        parser.error("--speed can only be used with --replay")

    logging.basicConfig(level=logging.INFO)
    server = TelemetryServer()
    await server.run(args)


if __name__ == "__main__":
    asyncio.run(main())
