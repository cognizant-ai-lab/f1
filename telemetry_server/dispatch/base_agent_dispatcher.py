"""Base class for agent dispatchers with debounced batching."""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any
from typing import Callable

from telemetry_server.agent_telemetry_history import TELEMETRY_READER_KEY
from telemetry_server.alerts.alert_utils import format_session_time
from telemetry_server.alerts.alert_utils import is_copy_ack


class BaseAgentDispatcher:
    """Debounced batch dispatcher for a specialist agent.

    Queued alert texts are accumulated for ``batch_delay`` seconds before
    being flushed to the underlying agent in a background thread.  An
    in-flight guard prevents concurrent agent calls; alerts that arrive
    while the agent is busy are re-flushed when the current call completes.
    """

    def __init__(self, agent: Any, batch_delay: float, name: str, session_time_fn: Any) -> None:
        """Initialise the dispatcher.

        Args:
            agent: The specialist agent instance (must have ``process_messages``).
            batch_delay: Seconds to wait before flushing accumulated alerts.
            name: Human-readable name for logging.
            session_time_fn: Callable returning the current session time in seconds.
        """
        self.agent: Any = agent
        self.batch_delay: float = batch_delay
        self.name: str = name
        self._session_time_fn = session_time_fn

        self.response: str | None = None
        self.response_time: str | None = None
        self.in_flight: bool = False
        self._reset_generation = 0
        self.pending: list[str] = []
        self._calls: deque[tuple[str, Callable[[], bool], Callable[[str | None], None]]] = deque()
        self.batch_handle: asyncio.TimerHandle | None = None
        self.telemetry_reader_fn: Callable[[], Callable[..., dict]] | None = None
        self.telemetry_reports_fn: Callable[[list[str]], None] | None = None

    def queue(self, alert_texts: list[str]) -> None:
        """Add alert texts to the pending list and (re)start the batch timer."""
        if self.telemetry_reports_fn:
            self.telemetry_reports_fn(alert_texts)
        self.pending.extend(alert_texts)

        self._schedule_flush(self.batch_delay)

    def queue_call(
        self, message: str, is_current: Callable[[], bool], complete: Callable[[str | None], None],
    ) -> None:
        """Queue a specialist call with its own reply destination."""
        self._calls.append((message, is_current, complete))
        self._schedule_flush(self.batch_delay)

    def _schedule_flush(self, delay: float) -> None:
        """Schedule a batch on the telemetry event loop."""
        if self.batch_handle is not None:
            self.batch_handle.cancel()
        self.batch_handle = asyncio.get_running_loop().call_later(delay, lambda: asyncio.ensure_future(self.flush()))

    def resume_pending(self) -> None:
        """Dispatch alerts that accumulated before the agent was ready."""
        if self.agent is not None and self._has_pending() and self.batch_handle is None:
            self._schedule_flush(0)

    def _has_pending(self) -> bool:
        """Check for queued alerts or specialist calls."""
        return bool(self.pending or self._calls)

    async def flush(self) -> None:
        """Drain the pending list and send the batch to the agent."""
        self.batch_handle = None

        if self.agent is None or self.in_flight:
            return

        while self._calls and not self._calls[0][1]():
            self._calls.popleft()
        call = self._calls.popleft() if self._calls else None
        if call is not None:
            batch = [call[0]]
        elif self.pending:
            batch, self.pending = self.pending, []
        else:
            return

        self.in_flight = True
        agent = self.agent
        generation = self._reset_generation
        response = None
        try:
            response = await self._run_agent(batch)
        except Exception as exc:
            print(f"{self.name} error: {exc}")
        finally:
            self.in_flight = False

        if self.agent is agent and generation == self._reset_generation:
            if call is not None and call[1]():
                if response and not is_copy_ack(response):
                    self._store_response(response)
                call[2](response)
            elif call is None and response and not is_copy_ack(response):
                self._on_response(response)

        if self._has_pending():
            await self.flush()

    async def _run_agent(self, messages: list[str]) -> str | None:
        """Provide a role-scoped telemetry reader for one agent call."""
        agent = self.agent
        state = getattr(agent, "conversation_state", None)
        context = self._tool_context() if isinstance(state, dict) else {}
        if context and isinstance(state, dict):
            state.update(sly_data={**(state.get("sly_data") or {}), **context})
        try:
            return await asyncio.to_thread(agent.process_messages, messages)
        finally:
            updated_state = getattr(agent, "conversation_state", None)
            data = updated_state.get("sly_data") if context and isinstance(updated_state, dict) else None
            if context and isinstance(data, dict):
                for key, value in context.items():
                    if data.get(key) is value:
                        data.pop(key)
                if not data and isinstance(updated_state, dict):
                    updated_state.update(sly_data=None)

    def _tool_context(self) -> dict:
        """Bind this agent's telemetry reader to the current session."""
        reader_factory = self.telemetry_reader_fn
        if not callable(reader_factory):
            return {}
        # The dispatch manager binds this factory after construction.
        return {TELEMETRY_READER_KEY: reader_factory()}  # pylint: disable=not-callable

    def _on_response(self, response: str) -> None:
        """Handle a non-copy-ack response from the agent.

        Stores the response and timestamp. Subclasses override to add
        forwarding behaviour (e.g. to the race engineer).
        """
        self._store_response(response)

    def _store_response(self, response: str) -> None:
        """Save a specialist reply and its timestamp."""
        self.response = response
        self.response_time = format_session_time(self._session_time_fn())

    def has_pending_work(self) -> bool:
        """Return whether the dispatcher is processing or waiting to process messages."""
        return self.in_flight or bool(self.pending)

    def reset(self) -> None:
        """Clear queued work and invalidate any response still in flight."""
        self._reset_generation += 1
        self.response = None
        self.response_time = None
        self.pending = []
        self._calls.clear()
        if self.batch_handle is not None:
            self.batch_handle.cancel()
            self.batch_handle = None

    def reinit(self, agent: Any) -> None:
        """Replace the agent instance (e.g. on session change)."""
        self.agent = agent
