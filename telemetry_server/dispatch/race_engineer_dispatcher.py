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
    DRIVER_PREFIX = "From Fernando:"
    SPECIALIST_PREFIXES = ("From Damage Engineer:", "From Tyres Engineer:", "From Power Unit Engineer:")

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
        self._urgent_speech_callback: Callable[[str, Callable[[], bool]], None] | None = None
        self._voice_reply_callback: Callable[[str, int], None] | None = None
        self._active_voice_turn: int | None = None
        self._voice_pending: list[str] = []
        self._voice_followup_turn: int | None = None
        self._routine_generation = 0
        self._driver_input_pending = False
        self._answering_driver = False
        self._player_retired = False
        self._rewind_prompt: object | None = None

    def set_speech_callback(
        self, speak: Callable[[str], None] | None, speak_driver_reply: Callable[[str, int], None] | None,
        speak_timed: Callable[[str, Callable[[], bool]], None] | None = None,
        speak_urgent: Callable[[str, Callable[[], bool]], None] | None = None,
    ) -> None:
        """Bind nonblocking audio output callbacks."""
        self._speech_callback = speak
        self._voice_reply_callback = speak_driver_reply
        self._timed_speech_callback = speak_timed
        self._urgent_speech_callback = speak_urgent

    def _waiting_for_specialist(self) -> bool:
        """Keep the radio free while a specialist prepares a solicited reply."""
        return self._voice_followup_turn is not None and any(
            dispatcher.has_pending_work() for dispatcher, _ in self._specialist_dispatchers.values()
        )

    def _routine_radio_blocked(self) -> bool:
        """Check whether a recovery state or a driver request has radio priority."""
        return (
            self._player_retired or self._rewind_prompt is not None or self._driver_input_pending
            or self._answering_driver or self._waiting_for_specialist()
            or any(message.startswith(self.DRIVER_PREFIX) for message in self.pending)
        )

    def _discard_routine_calls(self) -> None:
        """Discard queued routine reports and silence the answer from any earlier routine call."""
        self._routine_generation += 1
        self.pending = [message for message in self.pending if message.startswith(self.DRIVER_PREFIX)]

    def reset_radio_recovery(self) -> None:
        """Clear the rewind prompt and retirement state after a session change or flashback."""
        self._player_retired = False
        self._rewind_prompt = None
        self._discard_routine_calls()

    def enter_retirement_standby(self) -> None:
        """Quiet routine calls when the player retires."""
        if not self._player_retired:
            self._player_retired = True
            self._rewind_prompt = None
            self._discard_routine_calls()

    def update_front_wing_rewind(self, destroyed: bool | None) -> None:
        """Give the rewind prompt radio priority until recovery or a flashback."""
        if destroyed is False:
            self._rewind_prompt = None
        if destroyed is not True or self._player_retired or self._rewind_prompt is not None:
            return

        token = object()
        self._rewind_prompt = token
        self._discard_routine_calls()
        text = "Front wing destroyed. Use Flashback if available."
        self.responses_log.append({
            "text": f"To Driver: {text}", "time": format_session_time(self._session_time_fn()),
        })
        if self._urgent_speech_callback:
            # A flashback or session change can clear the prompt during playback.
            self._urgent_speech_callback(text, lambda: self._rewind_prompt is token)

    def announce_strategy_cue(self, text: str, still_current: Callable[[], bool]) -> None:
        """Show a strategy cue immediately and pass its time limit to the radio."""
        if self._routine_radio_blocked():
            return
        self.responses_log.append({
            "text": f"To Driver: {text}", "time": format_session_time(self._session_time_fn()),
        })
        if self._timed_speech_callback:
            self._timed_speech_callback(text, still_current)

    def can_speak_routine(self) -> bool:
        """Check if a routine Strategy call can use the radio."""
        return not self._routine_radio_blocked()

    def begin_driver_turn(self, turn: int) -> None:
        """Invalidate any prior voice turn when the driver starts speaking."""
        self._active_voice_turn = turn
        self._voice_followup_turn = None
        self._driver_input_pending = True
        self._voice_pending.clear()
        self._discard_routine_calls()

    def finish_driver_turn(self, turn: int, transcript: str) -> None:
        """Route a completed voice transcript through the existing agent network."""
        if turn != self._active_voice_turn:
            return
        self._driver_input_pending = False
        if transcript.strip():
            self.queue([f"{self.DRIVER_PREFIX} {transcript.strip()}"], source="voice", voice_turn=turn)
        if self._has_pending():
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
        ts = format_session_time(self._session_time_fn())
        for msg in messages:
            alert = {"level": "info", "message": msg, "time": ts}
            if source == "voice":
                alert["source"] = "voice"
            self.alerts_log.append(alert)

        if voice_turn is not None:
            self._voice_pending.extend(messages)
        else:
            if any(message.startswith(self.DRIVER_PREFIX) for message in messages):
                self._discard_routine_calls()
            elif self._routine_radio_blocked():
                return
            self.pending.extend(messages)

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
        if self.agent is None or self.in_flight or self._driver_input_pending or not self._has_pending():
            return

        voice_turn = self._active_voice_turn if self._voice_pending else None
        if voice_turn is None:
            batch, self.pending = self.pending, []
        else:
            batch, self._voice_pending = self._voice_pending, []

        driver_question = any(message.startswith(self.DRIVER_PREFIX) for message in batch)
        driver_reply = voice_turn is not None or driver_question
        self._answering_driver = driver_reply
        self.in_flight = True
        agent = self.agent
        generation = self._reset_generation
        routine_generation = self._routine_generation
        try:
            response = await self._run_agent(batch)
            response_is_current = self.agent is agent and generation == self._reset_generation
            routine_is_current = routine_generation == self._routine_generation and not self._routine_radio_blocked()
            if (response_is_current and (driver_reply or routine_is_current)
                    and (voice_turn is None or self._is_current_turn(voice_turn))):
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
            self._answering_driver = False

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
                if voice_turn is None and target != "To Tyres Engineer":
                    dispatcher.queue([prefixed])
                else:
                    calls.append((dispatcher, prefixed, target.removeprefix("To ")))

        if not calls:
            return
        if voice_turn is not None:
            self._voice_followup_turn = voice_turn
        generation = self._reset_generation

        def is_current() -> bool:
            """Check that the specialist reply still belongs to the current request."""
            return generation == self._reset_generation and (
                voice_turn is None or self._is_current_turn(voice_turn)
            )

        replies: dict[int, str | None] = {}

        # Continue the same driver turn once all its specialist calls finish.
        def complete(index: int, name: str, response: str | None) -> None:
            if not is_current():
                return
            replies[index] = f"From {name}: {response}" if response and not is_copy_ack(response) else None
            if len(replies) == len(calls):
                if voice_turn is not None:
                    self._voice_followup_turn = None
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
        self._voice_followup_turn = None
        self._active_voice_turn = None
        self._driver_input_pending = False
        self._answering_driver = False
        self._routine_generation += 1
