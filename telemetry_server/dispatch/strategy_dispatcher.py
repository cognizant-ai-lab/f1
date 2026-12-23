"""Dispatch strategy questions and read live deployment data."""

import asyncio

from telemetry_server.dispatch.base_agent_dispatcher import BaseAgentDispatcher
from telemetry_server.race_tools import RACE_LOOKUP_KEY
from telemetry_server.race_tools import RaceTools


class StrategyDispatcher(BaseAgentDispatcher):
    """Forward strategy reports to the race engineer."""

    def __init__(self, agent, session_time_fn, race_engineer, race_tools):
        super().__init__(agent, 15.0, "StrategyAgent", session_time_fn)
        self._race_engineer = race_engineer
        self._race_tools = race_tools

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

    def queue(self, messages: list[str]) -> None:
        """Give track-limit alerts an earlier dispatch deadline."""
        if not messages:
            return
        if self.telemetry_reports_fn:
            self.telemetry_reports_fn(messages)
        self.pending.extend(message for message in messages if message not in self.pending)
        urgent = any("invalid" in message.lower() or "track limit" in message.lower() for message in messages)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (0.5 if urgent else self.batch_delay)
        if self.batch_handle is not None:
            if self.batch_handle.when() <= deadline:
                return
            self.batch_handle.cancel()
        self.batch_handle = loop.call_at(deadline, lambda: asyncio.create_task(self.flush()))
