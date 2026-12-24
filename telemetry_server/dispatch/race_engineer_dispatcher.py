"""Dispatcher for the RaceEngineerAgent — routes responses back to specialists."""

from __future__ import annotations

import asyncio
from typing import Any
from typing import Callable

from telemetry_server.alerts.alert_utils import format_session_time
from telemetry_server.alerts.alert_utils import is_copy_ack
from telemetry_server.dispatch.base_agent_dispatcher import BaseAgentDispatcher
from telemetry_server.race_tools import LIVE_LEADERBOARD_KEY
from telemetry_server.race_tools import RACE_LOOKUP_KEY
from telemetry_server.race_tools import RaceTools
from telemetry_server.role_telemetry_tool import ROLE_READERS_KEY


class RaceEngineerDispatcher(BaseAgentDispatcher):
    """Batched dispatcher for the RaceEngineerAgent.

    In addition to the standard queue/flush behaviour, this dispatcher
    maintains its own alerts and responses logs and routes follow-up
    questions from the race engineer back to specialist dispatchers.
    """

    BATCH_DELAY: float = 4.0  # longer window to batch multiple engineer reports

    def __init__(self, agent: Any, session_time_fn: Any) -> None:
        """Initialise the race engineer dispatcher.

        Args:
            agent: The RaceEngineerAgent instance.
            session_time_fn: Callable returning current session time.
        """
        super().__init__(agent=agent, batch_delay=self.BATCH_DELAY, name="RaceEngineerAgent",
                         session_time_fn=session_time_fn)
        self.alerts_log: list[dict] = []
        self.responses_log: list[dict] = []
        # Set after construction via set_specialist_dispatchers()
        self._specialist_dispatchers: dict[str, tuple[BaseAgentDispatcher, list[dict]]] = {}
        self.race_tools: RaceTools | None = None
        self.specialist_readers_fn: Callable[[], dict] | None = None
        self._speech_callback: Callable[[str], None] | None = None
        self._timed_speech_callback: Callable[[str, Callable[[], bool]], None] | None = None
        self._voice_reply_callback: Callable[[str, int], None] | None = None
        self._active_voice_turn: int | None = None
        self._voice_followup_turn: int | None = None
        self._voice_messages: dict[str, int] = {}

    def set_speech_callback(
        self, speak: Callable[[str], None] | None, speak_driver_reply: Callable[[str, int], None] | None,
        speak_timed: Callable[[str, Callable[[], bool]], None] | None = None,
    ) -> None:
        """Bind nonblocking audio output callbacks."""
        self._speech_callback = speak
        self._voice_reply_callback = speak_driver_reply
        self._timed_speech_callback = speak_timed

    def announce_strategy_cue(self, text: str, still_current: Callable[[], bool]) -> None:
        """Show a strategy cue immediately and pass its time limit to the radio."""
        self.responses_log.append({
            "text": f"To Driver: {text}", "time": format_session_time(self._session_time_fn()),
        })
        if self._timed_speech_callback:
            self._timed_speech_callback(text, still_current)

    def begin_driver_turn(self, turn: int) -> None:
        """Invalidate any prior voice turn when the driver starts speaking."""
        self._active_voice_turn = turn
        self._voice_followup_turn = None

    def finish_driver_turn(self, turn: int, transcript: str) -> None:
        """Route a completed voice transcript through the existing agent network."""
        if turn != self._active_voice_turn or not transcript.strip():
            return
        message = f"From Fernando: {transcript.strip()}"
        self._voice_messages[message] = turn
        self.queue([message], source="voice")
        if self.batch_handle is not None:
            self.batch_handle.cancel()
        self.batch_handle = asyncio.get_running_loop().call_later(0, lambda: asyncio.ensure_future(self.flush()))

    def _tool_context(self) -> dict:
        """Connect the race engineer to live lookups."""
        context = super()._tool_context()
        if self.specialist_readers_fn is not None:
            context[ROLE_READERS_KEY] = self.specialist_readers_fn()
        loop = asyncio.get_running_loop()

        if (race_tools := self.race_tools) is not None:
            # Run synchronous lookups on the telemetry loop while the agent runs in its worker thread.
            async def read(fn: Callable[..., dict], *args: Any) -> dict:
                return fn(*args)

            context[LIVE_LEADERBOARD_KEY] = lambda: asyncio.run_coroutine_threadsafe(
                read(race_tools.live_leaderboard_report), loop,
            )
            context[RACE_LOOKUP_KEY] = lambda topic, question: asyncio.run_coroutine_threadsafe(
                read(race_tools.telemetry_report, topic, question,
                     RaceTools.RACE_INFO_TOPICS | RaceTools.STRATEGY_TOPICS), loop,
            )
        return context

    def set_specialist_dispatchers(
        self,
        damage: BaseAgentDispatcher,
        damage_alerts_log: list[dict],
        tyres: BaseAgentDispatcher,
        tyre_alerts_log: list[dict],
        pu: BaseAgentDispatcher,
        pu_alerts_log: list[dict],
    ) -> None:
        """Wire up specialist dispatchers for routing follow-up responses.

        Args:
            damage: The damage dispatcher.
            damage_alerts_log: Reference to the aero alerts log.
            tyres: The tyres dispatcher.
            tyre_alerts_log: Reference to the tyre alerts log.
            pu: The PU dispatcher.
            pu_alerts_log: Reference to the PU alerts log.
        """
        self._specialist_dispatchers = {
            "To Damage Engineer:": (damage, damage_alerts_log),
            "To Tyres Engineer:": (tyres, tyre_alerts_log),
            "To Power Unit Engineer:": (pu, pu_alerts_log),
        }

    def queue(self, messages: list[str], *, source: str | None = None) -> None:
        """Add messages to the pending list, log them, and (re)start the batch timer."""
        if self.telemetry_reports_fn:
            self.telemetry_reports_fn(messages)
        self.pending.extend(messages)

        ts = format_session_time(self._session_time_fn())
        for msg in messages:
            alert = {"level": "info", "message": msg, "time": ts}
            if source == "voice":
                alert["source"] = "voice"
            self.alerts_log.append(alert)

        if self.batch_handle is not None:
            self.batch_handle.cancel()

        loop = asyncio.get_running_loop()
        self.batch_handle = loop.call_later(
            self.batch_delay,
            lambda: asyncio.ensure_future(self.flush()),
        )

    def record_context(self, messages: list[str]) -> None:
        """Save routine specialist reports without scheduling radio output."""
        if self.telemetry_reports_fn:
            self.telemetry_reports_fn(messages)

    async def flush(self) -> None:
        """Drain the pending list and send the batch to the RaceEngineerAgent."""
        self.batch_handle = None

        if self.agent is None or not self.pending:
            return

        if self.in_flight:
            return

        batch = self.pending
        self.pending = []
        voice_turns = [self._voice_messages.pop(message) for message in batch if message in self._voice_messages]
        specialist_reply = any(message.startswith(("From Damage Engineer:", "From Tyres Engineer:",
                                                   "From Power Unit Engineer:")) for message in batch)
        voice_turn = max(voice_turns) if voice_turns else (self._voice_followup_turn if specialist_reply else None)
        stale_voice = bool(voice_turns) and voice_turn != self._active_voice_turn
        if voice_turn != self._active_voice_turn:
            voice_turn = None

        self.in_flight = True
        agent = self.agent
        response = None
        try:
            response = await self._run_agent(batch)
            if self.agent is not agent:
                response = None
            if voice_turn is not None and voice_turn != self._active_voice_turn:
                stale_voice = True
                voice_turn = None
            if response and is_copy_ack(response) and voice_turn is not None:
                response = "To Fernando: Copy."
            if response and not is_copy_ack(response):
                ts = format_session_time(self._session_time_fn())
                messages = self._split_response(response)
                has_driver_reply = False
                for msg in messages:
                    self.responses_log.append({"text": msg, "time": ts})
                    for prefix in ("To Fernando:", "To Driver:"):
                        if msg.startswith(prefix):
                            has_driver_reply = True
                            speech = msg[len(prefix):].strip().removeprefix("Action:").strip()
                            if voice_turn is not None and self._voice_reply_callback:
                                self._voice_reply_callback(speech, voice_turn)
                                self._voice_followup_turn = None
                            elif self._speech_callback and not stale_voice:
                                self._speech_callback(speech)
                            break
                if voice_turn is not None and not has_driver_reply and any(
                    msg.startswith(tuple(self._specialist_dispatchers)) for msg in messages
                ):
                    self._voice_followup_turn = voice_turn
        except Exception as exc:
            print(f"RaceEngineerAgent error: {exc}")
        finally:
            self.in_flight = False

        # Route follow-up questions back to specialist agents
        if response:
            self._route_response(response)

        if self.pending:
            await self.flush()

    def _route_response(self, response: str) -> None:
        """Parse the race engineer's response and route follow-up questions to specialists.

        Handles multi-line messages per target: lines without a known prefix are
        appended to the most recently matched target.
        """
        ts = format_session_time(self._session_time_fn())

        current_target: str | None = None
        accumulated_lines: list[str] = []
        blocks: list[tuple[str, str]] = []

        def _flush_block() -> None:
            if current_target and accumulated_lines:
                blocks.append((current_target, " ".join(accumulated_lines)))

        for line in response.strip().splitlines():
            line = line.strip()
            if not line:
                continue
            matched = False
            for prefix in self._specialist_dispatchers:
                if line.startswith(prefix):
                    _flush_block()
                    current_target = prefix
                    accumulated_lines = []
                    remainder = line[len(prefix):].strip()
                    if remainder:
                        accumulated_lines.append(remainder)
                    matched = True
                    break
            if not matched and current_target:
                accumulated_lines.append(line)

        _flush_block()

        for target_key, msg in blocks:
            dispatcher, alerts_log = self._specialist_dispatchers[target_key]
            prefixed = f"From Race Engineer: {msg}"
            dispatcher.queue([prefixed])
            alerts_log.append({"level": "info", "message": prefixed, "time": ts})

    @staticmethod
    def _split_response(response: str) -> list[str]:
        """Split a race engineer response into individual messages per target.

        Each block starts with a known prefix (e.g. "To Fernando:", "To Damage Engineer:").
        Continuation lines (no prefix) are appended to the current block.
        Text without any prefix is kept as a standalone block.
        """
        prefixes = ("To Fernando:", "To Damage Engineer:", "To Tyres Engineer:", "To Power Unit Engineer:")
        blocks: list[str] = []
        current_lines: list[str] = []

        for line in response.strip().splitlines():
            line = line.strip()
            if not line:
                continue
            if any(line.startswith(p) for p in prefixes):
                if current_lines:
                    blocks.append(" ".join(current_lines))
                current_lines = [line]
            else:
                current_lines.append(line)

        if current_lines:
            blocks.append(" ".join(current_lines))

        return blocks

    def reset(self) -> None:
        """Clear all dispatcher state including logs."""
        super().reset()
        self.alerts_log.clear()
        self.responses_log.clear()
        self._voice_messages.clear()
        self._voice_followup_turn = None
        self._active_voice_turn = None
