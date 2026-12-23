"""Facade that owns all agent dispatchers and coordinates their lifecycle."""

from __future__ import annotations

from functools import partial
from typing import Any
from typing import Callable

from telemetry_server.agents.damage_agent import DamageAgent
from telemetry_server.agents.power_unit_agent import PowerUnitAgent
from telemetry_server.agents.race_engineer_agent import RaceEngineerAgent
from telemetry_server.agents.strategy_agent import StrategyAgent
from telemetry_server.agents.tyres_agent import TyresAgent
from telemetry_server.dispatch.damage_dispatcher import DamageDispatcher
from telemetry_server.dispatch.pu_dispatcher import PuDispatcher
from telemetry_server.dispatch.race_engineer_dispatcher import RaceEngineerDispatcher
from telemetry_server.dispatch.strategy_dispatcher import StrategyDispatcher
from telemetry_server.dispatch.tyres_dispatcher import TyresDispatcher


class AgentDispatchManager:
    """Owns all four agent dispatchers and provides coordination methods.

    Handles agent initialisation, re-initialisation on session changes,
    alert dispatch to the appropriate specialist, and bulk reset.
    """

    def __init__(self, session_time_fn: Callable[[], float], alert_logs: dict[str, list[dict]],
                 telemetry_history=None, race_tools=None) -> None:
        """Initialise the dispatch manager.

        Args:
            session_time_fn: Callable returning the current session time.
            alert_logs: Dict with keys ``"aero"``, ``"tyre"``, ``"pu"`` mapping
                to the alert log lists owned by the respective processors.
        """
        self._session_time_fn = session_time_fn

        # Create race engineer first (no deps on specialists)
        self.race_engineer = RaceEngineerDispatcher(agent=None, session_time_fn=session_time_fn)
        self.race_engineer.race_tools = race_tools

        # Create specialist dispatchers, each referencing the race engineer
        self.damage = DamageDispatcher(agent=None, session_time_fn=session_time_fn, race_engineer=self.race_engineer)
        self.tyres = TyresDispatcher(agent=None, session_time_fn=session_time_fn, race_engineer=self.race_engineer)
        self.pu = PuDispatcher(agent=None, session_time_fn=session_time_fn, race_engineer=self.race_engineer)
        self.strategy = StrategyDispatcher(agent=None, session_time_fn=session_time_fn,
                                           race_engineer=self.race_engineer, race_tools=race_tools)
        self.race_engineer.consultants = {
            "damage_engineer": self.damage, "tyres_engineer": self.tyres,
            "power_unit_engineer": self.pu, "strategy_engineer": self.strategy,
        }

        if telemetry_history is not None:
            for _, agent_class, dispatcher in self._agent_defs():
                role = getattr(agent_class, "AGENT_NETWORK_NAME")
                dispatcher.telemetry_reader_fn = partial(telemetry_history.reader_for, role)
                dispatcher.telemetry_reports_fn = partial(
                    telemetry_history.record_reports, role,
                )

        # Wire race engineer back to specialists for follow-up routing
        self.race_engineer.set_specialist_dispatchers(
            damage=self.damage, damage_alerts_log=alert_logs["aero"],
            tyres=self.tyres, tyre_alerts_log=alert_logs["tyre"],
            pu=self.pu, pu_alerts_log=alert_logs["pu"],
        )

    def init_agents(self) -> None:
        """Create initial agent instances (best-effort, logs failures)."""
        for name, cls, dispatcher in self._agent_defs():
            try:
                dispatcher.reinit(cls())
                print(f"{name} initialized")
            except Exception as exc:
                print(f"{name} unavailable: {exc}")

    def reinit_agents(self, context: str) -> None:
        """Re-create all agents with the given session context."""
        for name, cls, dispatcher in self._agent_defs():
            try:
                dispatcher.reinit(cls(session_context=context))
                print(f"{name} re-initialized with session context")
            except Exception as exc:
                print(f"{name} re-init failed: {exc}")

    def reset_all(self) -> None:
        """Reset all dispatchers (e.g. on session change)."""
        self.damage.reset()
        self.tyres.reset()
        self.pu.reset()
        self.strategy.reset()
        self.race_engineer.reset()

    def dispatch_alerts(
        self,
        new_aero_alerts: list[dict],
        new_tyre_alerts: list[dict],
        new_pu_alerts: list[dict],
    ) -> None:
        """Format new alerts as text and queue them to the appropriate dispatchers."""
        if new_aero_alerts:
            self.damage.queue([
                f"ALERT {a['level'].upper()} {a['message']} {a['time']}"
                for a in new_aero_alerts
            ])

        if new_tyre_alerts:
            self.tyres.queue([
                f"ALERT {a['level'].upper()} {a['message']} {a['time']}"
                for a in new_tyre_alerts
            ])

        if new_pu_alerts:
            self.pu.queue([
                f"ALERT {a['level'].upper()} {a['message']} {a['time']}"
                for a in new_pu_alerts
            ])

    def _agent_defs(self) -> list[tuple[str, type, Any]]:
        """Return (name, class, dispatcher) triples for all agents."""
        return [
            ("DamageAgent", DamageAgent, self.damage),
            ("TyresAgent", TyresAgent, self.tyres),
            ("PowerUnitAgent", PowerUnitAgent, self.pu),
            ("StrategyAgent", StrategyAgent, self.strategy),
            ("RaceEngineerAgent", RaceEngineerAgent, self.race_engineer),
        ]
