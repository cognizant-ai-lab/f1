"""Dispatcher for the RaceEngineerAgent — routes responses back to specialists."""

from __future__ import annotations

import asyncio
from functools import partial
from typing import Any
from typing import Callable

from telemetry_server.alerts.alert_utils import format_session_time
from telemetry_server.alerts.alert_utils import is_copy_ack
from telemetry_server.dispatch.base_agent_dispatcher import BaseAgentDispatcher
from telemetry_server.race_tools import LIVE_LEADERBOARD_KEY
from telemetry_server.race_tools import RACE_LOOKUP_KEY
from telemetry_server.race_tools import RaceTools
from telemetry_server.role_telemetry_tool import ROLE_READERS_KEY

_DRIVER_PREFIXES = ("To Fernando:", "To Driver:")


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
        self._voice_pending: list[str] = []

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
        self._voice_pending.clear()

    def finish_driver_turn(self, turn: int, transcript: str) -> None:
        """Route a completed voice transcript through the existing agent network."""
        if turn != self._active_voice_turn or not transcript.strip():
            return
        message = f"From Fernando: {transcript.strip()}"
        self.queue([message], source="voice", voice_turn=turn)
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

    def queue(self, messages: list[str], *, source: str | None = None, voice_turn: int | None = None) -> None:
        """Log and queue messages for either the current driver turn or ordinary radio."""
        if voice_turn is not None and not self._is_current_turn(voice_turn):
            return
        if self.telemetry_reports_fn:
            self.telemetry_reports_fn(messages)
        pending = self.pending if voice_turn is None else self._voice_pending
        pending.extend(messages)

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
        """Dispatch driver turns apart from ordinary telemetry batches."""
        self.batch_handle = None
        if self.agent is None or self.in_flight or not self._has_pending():
            return

        voice_turn = self._active_voice_turn if self._voice_pending else None
        if voice_turn is None:
            batch, self.pending = self.pending, []
        else:
            batch, self._voice_pending = self._voice_pending, []

        self.in_flight = True
        agent = self.agent
        generation = self._reset_generation
        try:
            response = await self._run_agent(batch)
            response_is_current = self.agent is agent and generation == self._reset_generation
            if response_is_current and (voice_turn is None or self._is_current_turn(voice_turn)):
                if response and is_copy_ack(response) and voice_turn is not None:
                    response = "To Fernando: Copy."
                if response and not is_copy_ack(response):
                    blocks = self._split_response(response)
                    self._publish_response(blocks, voice_turn)
                    self._route_response(blocks, voice_turn)
        except Exception as exc:
            print(f"RaceEngineerAgent error: {exc}")
        finally:
            self.in_flight = False

        if self._has_pending():
            await self.flush()

    def _has_pending(self) -> bool:
        """Check for a driver turn or an ordinary radio batch."""
        return bool(self._voice_pending or self.pending)

    def _is_current_turn(self, turn: int) -> bool:
        """Check that a result belongs to the active push-to-talk turn."""
        return turn == self._active_voice_turn

    def _publish_response(self, blocks: list[str], voice_turn: int | None) -> None:
        """Log each block and speak the driver lines together."""
        timestamp = format_session_time(self._session_time_fn())
        speech = []
        for block in blocks:
            self.responses_log.append({"text": block, "time": timestamp})
            if block.startswith(_DRIVER_PREFIXES):
                instruction = block.partition(":")[2].strip().removeprefix("Action:").strip()
                if instruction:
                    speech.append(instruction)
        if speech:
            reply = " ".join(speech)
            if voice_turn is not None and self._voice_reply_callback:
                self._voice_reply_callback(reply, voice_turn)
            elif self._speech_callback:
                self._speech_callback(reply)

    def _route_response(self, blocks: list[str], voice_turn: int | None) -> None:
        """Route specialist questions and collect their replies for the originating turn."""
        timestamp = format_session_time(self._session_time_fn())
        calls = []
        for block in blocks:
            target, separator, message = block.partition(":")
            specialist = self._specialist_dispatchers.get(target + separator)
            if specialist is not None and message.strip():
                dispatcher, alerts_log = specialist
                prefixed = f"From Race Engineer: {message.strip()}"
                alerts_log.append({"level": "info", "message": prefixed, "time": timestamp})
                if voice_turn is None:
                    dispatcher.queue([prefixed])
                else:
                    calls.append((dispatcher, prefixed, target.removeprefix("To ")))

        if voice_turn is None or not calls:
            return
        is_current = partial(self._is_current_turn, voice_turn)
        replies: dict[int, str | None] = {}

        # Continue the same driver turn once all its specialist calls finish.
        def complete(index: int, name: str, response: str | None) -> None:
            if not is_current():
                return
            replies[index] = f"From {name}: {response}" if response and not is_copy_ack(response) else None
            if len(replies) == len(calls):
                messages = [reply for index in range(len(calls)) if (reply := replies.get(index))]
                if messages:
                    self.queue(messages, voice_turn=voice_turn)

        for index, (dispatcher, message, name) in enumerate(calls):
            dispatcher.queue_call(message, is_current, partial(complete, index, name))

    @staticmethod
    def _split_response(response: str) -> list[str]:
        """Split a race engineer response into individual messages per target.

        Each block starts with a known prefix (e.g. "To Fernando:", "To Damage Engineer:").
        Continuation lines (no prefix) are appended to the current block.
        Text without any prefix is kept as a standalone block.
        """
        prefixes = (*_DRIVER_PREFIXES, "To Damage Engineer:", "To Tyres Engineer:", "To Power Unit Engineer:")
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
        self._voice_pending.clear()
        self._active_voice_turn = None
