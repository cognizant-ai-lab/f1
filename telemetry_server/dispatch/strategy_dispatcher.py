"""Dispatch strategy questions and read live deployment data."""

import asyncio
import logging
from functools import partial
from typing import Any
from typing import Callable

from openai import OpenAIError

from telemetry_server.alerts.alert_utils import is_copy_ack
from telemetry_server.deployment_coach import DeploymentCoach
from telemetry_server.deployment_cue import DeploymentCue
from telemetry_server.dispatch.base_agent_dispatcher import BaseAgentDispatcher
from telemetry_server.dispatch.race_engineer_dispatcher import RaceEngineerDispatcher
from telemetry_server.race_tools import RACE_LOOKUP_KEY
from telemetry_server.race_tools import RaceTools

LOGGER = logging.getLogger(__name__)


class StrategyDispatcher(BaseAgentDispatcher):
    """Route strategy reports and give timed deployment calls to the driver."""

    TRACK_LIMIT_DELAY = 0.5

    def __init__(
        self, agent: Any, session_time_fn: Callable[[], float], race_engineer: RaceEngineerDispatcher,
        race_tools: RaceTools,
    ) -> None:
        """Bind the strategy session to the race engineer and live lookups."""
        super().__init__(agent, self.TRACK_LIMIT_DELAY, "StrategyAgent", session_time_fn)
        self._race_engineer = race_engineer
        self._race_tools = race_tools
        self._deployment = DeploymentCoach()
        self._deployment_task: asyncio.Task[None] | None = None
        self._deployment_session_ended = False

    def observe_deployment(self, packet_id: int, packet: dict, playback_speed: float) -> None:
        """Update timed reminders from live or recorded telemetry."""
        event = packet.get("m_eventStringCode") if packet_id == 3 else None
        retired = event == "RTMT" and packet.get("vehicleIdx") == packet.get("m_playerCarIndex")
        if packet_id == 8 or event in ("SEND", "CHQF", "RDFL") or retired:
            self._deployment_session_ended = True
            self.stop_deployment()
            return
        if event in ("FLBK", "SSTA"):
            self._deployment_session_ended = False
            self._deployment.reset()
        if self._deployment_session_ended or self.agent is None:
            return
        if packet_id != 6 and (packet_id not in (1, 2, 7, 10, 16) or not self._deployment.has_active_cue()):
            return
        cue = self._deployment.update(
            self._race_tools.coaching_packets(), announce=packet_id == 6, playback_speed=playback_speed,
        )
        if cue and (self._deployment_task is None or self._deployment_task.done()):
            self._deployment_task = asyncio.create_task(self._deliver_deployment(cue))

    async def _deliver_deployment(self, cue: DeploymentCue) -> None:
        """Ask Strategy for one short call and deliver it while the cue is current."""
        agent = self.agent
        if (agent is None or self.in_flight or not self._deployment.can_start(cue)
                or not self._race_engineer.can_speak_routine()):
            return
        countdown = self._deployment.driver_countdown(cue)
        if countdown <= 0:
            return
        topics = {"flags": "What is the current flag status?"}
        if cue.kind != "overtake":
            topics["aero"] = "Which aero mode is available or active?"
        if cue.kind in DeploymentCoach.OVERTAKE_KINDS:
            topics["overtake"] = "Is Overtake available or active?"
        readings = [f"Live {topic}: {self._race_tools.lookup(topic, question)}" for topic, question in topics.items()]
        unit = "second" if countdown == 1 else "seconds"
        prompt = (
            f"From Telemetry: Timed deployment cue. {cue.text} {' '.join(readings)} "
            f"Estimated countdown when the driver hears the call: {countdown} {unit}. "
            "Use the supplied readings and countdown. Give one short call if actionable, or reply Copy."
        )
        self.in_flight = True
        try:
            response = await self._run_agent([prompt])
        except (OpenAIError, OSError, RuntimeError):
            LOGGER.warning("Timed deployment consultation failed", exc_info=True)
            return
        finally:
            self.in_flight = False
            if self.pending and self.batch_handle is None:
                loop = asyncio.get_running_loop()
                self.batch_handle = loop.call_later(0, lambda: asyncio.create_task(self.flush()))

        if self.agent is not agent or not response or not self._race_engineer.can_speak_routine():
            return
        text = response.strip().removeprefix("To Driver:").strip()
        if not text or is_copy_ack(text) or text.casefold().startswith("status:"):
            return
        if self._deployment.set_reply(cue, text):
            self._race_engineer.announce_strategy_cue(text, partial(self._deployment.can_start, cue))

    def deployment_cue(self) -> dict[str, str | int | float] | None:
        """Return the current deployment message for the dashboard."""
        return self._deployment.visible()

    def stop_deployment(self) -> None:
        """Invalidate the current deployment call when its input ends."""
        self._deployment.cancel()

    def reset(self) -> None:
        """Discard strategy updates and deployment cues at a session reset."""
        self._deployment.reset()
        self._deployment_session_ended = False
        super().reset()

    def _tool_context(self) -> dict:
        """Expose live deployment lookups to the strategy session."""
        context = super()._tool_context()
        loop = asyncio.get_running_loop()

        # Run the lookup on the telemetry event loop.
        async def read(topic: str, question: str) -> dict:
            return self._race_tools.telemetry_report(topic, question, RaceTools.STRATEGY_TOPICS)

        context[RACE_LOOKUP_KEY] = lambda topic, question: asyncio.run_coroutine_threadsafe(
            read(topic, question), loop,
        )
        return context

    def _on_response(self, response: str) -> None:
        super()._on_response(response)
        message = f"From Strategy Engineer: {response}"
        if response.lstrip().lower().startswith("status:"):
            self._race_engineer.record_context([message])
        else:
            self._race_engineer.queue([message])

    def queue(self, alert_texts: list[str], *, immediate: bool = False) -> None:
        """Dispatch new-lap checks immediately and batch close track-limit updates."""
        if not alert_texts:
            return
        if self.telemetry_reports_fn:
            self.telemetry_reports_fn(alert_texts)
        self.pending.extend(message for message in alert_texts if message not in self.pending)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (0.0 if immediate else self.batch_delay)
        if self.batch_handle is not None:
            if self.batch_handle.when() <= deadline:
                return
            self.batch_handle.cancel()
        self.batch_handle = loop.call_at(deadline, lambda: asyncio.create_task(self.flush()))
