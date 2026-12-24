"""Open and run an F1 26 engineer session from its Neuro SAN registry."""

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from neuro_san.client.agent_session_factory import AgentSessionFactory
from neuro_san.client.streaming_input_processor import StreamingInputProcessor

LOGGER = logging.getLogger(__name__)


class EngineerAgent:
    """Run a named engineer registry with its own conversation state and log."""

    THINKING_DIR = "logs/agents"
    DEFAULT_INPUT = "DEFAULT"

    def __init__(self, network_name: str, session_context: str | None = None, *, keep_history: bool = True) -> None:
        """Open a registry session and add the current race context."""
        self._keep_history = keep_history
        log_dir = Path(self.THINKING_DIR)
        log_dir.mkdir(parents=True, exist_ok=True)
        log_name = network_name.removesuffix("_2026")
        log = log_dir / log_name
        try:
            if log.stat().st_size > 0:
                timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                log.rename(log.with_name(f"{log_name}_{timestamp}"))
        except FileNotFoundError:
            pass  # The first session has no existing log.
        except OSError:
            LOGGER.warning("Could not rotate the engineer log at %s", log, exc_info=True)

        self.session = AgentSessionFactory().create_session(session_type="direct", agent_name=network_name)
        if session_context and (spec := self.session.agent_network.agent_spec_map.get(network_name)) is not None:
            spec.update(instructions=f"{spec.get('instructions', '')}\n{session_context}")
        self._processor = StreamingInputProcessor(self.DEFAULT_INPUT, log_name, self.session, self.THINKING_DIR)
        self.conversation_state: dict[str, Any] = {
            "last_chat_response": None,
            "num_input": 0,
            "user_input": None,
            "sly_data": None,
            "chat_filter": {"chat_filter_type": "MAXIMAL"},
        }

    def process_messages(self, messages: list[str]) -> str | None:
        """Send the latest messages and return the engineer response."""
        if not self._keep_history:
            self.conversation_state.update(chat_context={}, num_input=0)
        self.conversation_state.update(user_input="\n".join(messages))
        self.conversation_state = self._processor.process_once(self.conversation_state)
        if not self._keep_history:
            self.conversation_state.pop("chat_context", None)
        return self.conversation_state.get("last_chat_response")
