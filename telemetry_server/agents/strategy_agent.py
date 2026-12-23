import argparse
import os
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from neuro_san.client.agent_session_factory import AgentSessionFactory
from neuro_san.client.streaming_input_processor import StreamingInputProcessor

load_dotenv()

TEST_INPUT = "From Telemetry: Pit window opens in 2 laps. Car behind (Norris) has boxed for Hards. Current gap +1.8s."


class StrategyAgent:

    SESSION_TYPE: str = "direct"
    AGENT_NETWORK_NAME: str = "strategy_engineer"
    THINKING_DIR: str = "logs/agents"
    THINKING_FILE: str = "strategy_engineer"
    DEFAULT_INPUT: str = "DEFAULT"

    def __init__(self, session_context=None) -> None:
        """Initialise the StrategyAgent, optionally injecting session context into the prompt."""
        factory: AgentSessionFactory = AgentSessionFactory()
        os.makedirs(self.THINKING_DIR, exist_ok=True)
        self._roll_log()
        self.session: Any = factory.create_session(
            session_type=self.SESSION_TYPE,
            agent_name=self.AGENT_NETWORK_NAME,
        )
        if session_context:
            original_instructions = self.session.agent_network.agent_spec_map[self.AGENT_NETWORK_NAME]["instructions"]
            self.session.agent_network.agent_spec_map[self.AGENT_NETWORK_NAME]["instructions"] = (
                original_instructions + "\n" + session_context
            )
        self.conversation_state: dict[str, Any] = {
            "last_chat_response": None,
            "prompt": "Analyze the strategy and pit window data\n",
            "timeout": 5000.0,
            "num_input": 0,
            "user_input": None,
            "sly_data": None,
            "chat_filter": {"chat_filter_type": "MAXIMAL"},
        }

    def set_driver_context(self, driver_name: str) -> None:
        """Update active driver name in system prompt and clear previous chat history."""
        self.conversation_state["chat_context"] = {}
        self.conversation_state["num_input"] = 0
        self.conversation_state["last_chat_response"] = None
        self.conversation_state["user_input"] = None
        if hasattr(self.session, "agent_network") and hasattr(self.session.agent_network, "agent_spec_map"):
            if self.AGENT_NETWORK_NAME in self.session.agent_network.agent_spec_map:
                inst = self.session.agent_network.agent_spec_map[self.AGENT_NETWORK_NAME].get("instructions", "")
                clean_lines = [line for line in inst.splitlines() if not line.startswith("[ACTIVE DRIVER CONTEXT:")]
                clean_name = (driver_name or "Driver").strip()
                if clean_name and clean_name != "Driver":
                    clean_lines.append(f"[ACTIVE DRIVER CONTEXT: The active driver on simulator is '{clean_name}'.]")
                self.session.agent_network.agent_spec_map[self.AGENT_NETWORK_NAME]["instructions"] = "\n".join(
                    clean_lines,
                )

    def reset_conversation(self) -> None:
        """Clear conversation turns and chat context."""
        self.conversation_state["chat_context"] = {}
        self.conversation_state["num_input"] = 0
        self.conversation_state["last_chat_response"] = None
        self.conversation_state["user_input"] = None

    def _roll_log(self) -> None:
        """Rename the existing log file with a timestamp suffix."""
        log_path: Path = Path(self.THINKING_DIR) / self.THINKING_FILE
        if log_path.exists() and log_path.stat().st_size > 0:
            ts: str = time.strftime("%Y%m%d-%H%M%S")
            stem: str = log_path.stem
            rolled: Path = log_path.with_name(f"{stem}_{ts}{log_path.suffix}")
            log_path.rename(rolled)
            print(f"Rolled log to {rolled}")

    def process_messages(self, messages: list[str]) -> str | None:
        combined: str = "\n".join(messages)
        self.conversation_state["chat_context"] = {}
        self.conversation_state["num_input"] = 0

        input_processor: StreamingInputProcessor = StreamingInputProcessor(
            self.DEFAULT_INPUT,
            self.THINKING_FILE,
            self.session,
            self.THINKING_DIR,
        )
        self.conversation_state["user_input"] = combined
        self.conversation_state = input_processor.process_once(self.conversation_state)
        self.conversation_state["chat_context"] = {}
        last_chat_response: str | None = self.conversation_state.get("last_chat_response")
        return last_chat_response


if __name__ == "__main__":
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description="Strategy engineer agent")
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Prompt for input interactively (uses timedinput); otherwise uses TEST_INPUT",
    )
    args: argparse.Namespace = parser.parse_args()

    os.environ["AGENT_MANIFEST_FILE"] = "registries/manifest.hocon"
    agent: StrategyAgent = StrategyAgent()

    user_input: str
    if args.interactive:
        from timedinput import timedinput
        user_input = timedinput(
            "Input message:\n",
            timeout=60.0,
            default="<===TIMEOUT===>",
        )
    else:
        user_input = TEST_INPUT

    response: str | None = agent.process_messages([user_input])
    print(f"Response:\n {response}")
