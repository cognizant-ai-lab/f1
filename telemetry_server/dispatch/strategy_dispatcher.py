"""Dispatch strategy questions and read live deployment data."""

import asyncio
from time import monotonic

from telemetry_server.dispatch.base_agent_dispatcher import BaseAgentDispatcher
from telemetry_server.race_tools import RACE_LOOKUP_KEY
from telemetry_server.race_tools import RaceTools


class StrategyDispatcher(BaseAgentDispatcher):
    """Forward strategy reports to the race engineer."""

    TRACK_LIMIT_DELAY = 0.5
    STRAIGHT_MODE_LEAD = 3.0
    MIN_STRAIGHT_MODE_LEAD = 2.0
    RADIO_LEAD_ADJUSTMENT = 1.0

    def __init__(self, agent, session_time_fn, race_engineer, race_tools):
        super().__init__(agent, self.TRACK_LIMIT_DELAY, "StrategyAgent", session_time_fn)
        self._race_engineer = race_engineer
        self._race_tools = race_tools
        self._straight_mode_lap: int | None = None
        self._straight_mode_window: tuple[object, float, float] | None = None

    def update_straight_mode(self, lap: int) -> None:
        """Give one pre-zone reminder per lap when the telemetry gives enough notice."""
        seconds = self._race_tools.straight_mode_eta()
        now = monotonic()
        if seconds is None or not 0 < seconds <= self.STRAIGHT_MODE_LEAD:
            self._straight_mode_window = None
            return
        if lap != self._straight_mode_lap:
            self._straight_mode_window = None
        window = self._straight_mode_window
        if window is not None:
            token, crossing, _ = window
            self._straight_mode_window = (token, min(crossing, now + seconds), now + 0.5)
            return
        if lap == self._straight_mode_lap or seconds < self.MIN_STRAIGHT_MODE_LEAD:
            return
        token = object()
        self._straight_mode_lap = lap
        self._straight_mode_window = (token, now + seconds, now + 0.5)

        # Voice checks the same window before starting synthesis and during playback.
        def still_ahead() -> bool:
            current = self._straight_mode_window
            if current is None:
                return False
            cue_token, crossing, fresh_until = current
            return cue_token is token and monotonic() < min(crossing, fresh_until)

        spoken_seconds = max(1, round(seconds - self.RADIO_LEAD_ADJUSTMENT))
        unit = "second" if spoken_seconds == 1 else "seconds"
        self._race_engineer.announce_strategy_cue(
            f"Switch on Straight Mode in {spoken_seconds} {unit}.", still_ahead,
        )

    def reset(self) -> None:
        """Discard strategy updates and Straight Mode cues at a session reset."""
        self._straight_mode_lap = None
        self._straight_mode_window = None
        super().reset()

    def _tool_context(self) -> dict:
        context = super()._tool_context()
        loop = asyncio.get_running_loop()

        async def read(topic, question):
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

    def queue(self, messages: list[str], *, immediate: bool = False) -> None:
        """Dispatch new-lap checks immediately and batch close track-limit updates."""
        if not messages:
            return
        if self.telemetry_reports_fn:
            self.telemetry_reports_fn(messages)
        self.pending.extend(message for message in messages if message not in self.pending)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (0.0 if immediate else self.batch_delay)
        if self.batch_handle is not None:
            if self.batch_handle.when() <= deadline:
                return
            self.batch_handle.cancel()
        self.batch_handle = loop.call_at(deadline, lambda: asyncio.create_task(self.flush()))
