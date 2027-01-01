"""Send actionable tyre reports to the driver radio."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

from telemetry_server.alerts.alert_utils import is_copy_ack
from telemetry_server.dispatch.base_agent_dispatcher import BaseAgentDispatcher

if TYPE_CHECKING:
    from telemetry_server.dispatch.race_engineer_dispatcher import RaceEngineerDispatcher


class TyresDispatcher(BaseAgentDispatcher):
    """Store tyre reports and send actionable advice to the driver radio."""

    def __init__(self, agent: Any, session_time_fn: Any, race_engineer: RaceEngineerDispatcher) -> None:
        """Initialise the tyres dispatcher.

        Args:
            agent: The TyresAgent instance.
            session_time_fn: Callable returning current session time.
            race_engineer: The dispatcher that manages access to the driver radio.
        """
        super().__init__(agent=agent, batch_delay=2.0, name="TyresAgent", session_time_fn=session_time_fn)
        self._race_engineer = race_engineer

    def _on_response(self, response: str) -> None:
        """Store the tyre report and play any driver instruction."""
        response = response.strip()
        label, _, text = response.partition(":")
        action = text.strip() if label.strip().casefold() == "action" else ""
        super()._on_response(action or response)
        if action and not is_copy_ack(action):
            self._race_engineer.announce_strategy_cue(action, lambda: True)
