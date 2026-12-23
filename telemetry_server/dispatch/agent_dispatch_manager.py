"""Facade that owns all agent dispatchers and coordinates their lifecycle."""

from __future__ import annotations

from functools import partial
from typing import Any
from typing import Callable

from telemetry_server.agents.damage_agent import DamageAgent
from telemetry_server.agents.damage_agent_2026 import DamageAgent2026
from telemetry_server.agents.power_unit_agent import PowerUnitAgent
from telemetry_server.agents.power_unit_agent_2026 import PowerUnitAgent2026
from telemetry_server.agents.race_engineer_agent import RaceEngineerAgent
from telemetry_server.agents.race_engineer_agent_2026 import RaceEngineerAgent2026
from telemetry_server.agents.strategy_agent_2026 import StrategyAgent2026
from telemetry_server.agents.tyres_agent import TyresAgent
from telemetry_server.agents.tyres_agent_2026 import TyresAgent2026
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
        self._telemetry_history = telemetry_history
        self._season = 2025

        # Create race engineer first (no deps on specialists)
        self.race_engineer = RaceEngineerDispatcher(agent=None, session_time_fn=session_time_fn)
        self.race_engineer.race_tools = race_tools

        # Create specialist dispatchers, each referencing the race engineer
        self.damage = DamageDispatcher(agent=None, session_time_fn=session_time_fn, race_engineer=self.race_engineer)
        self.tyres = TyresDispatcher(agent=None, session_time_fn=session_time_fn, race_engineer=self.race_engineer)
        self.pu = PuDispatcher(agent=None, session_time_fn=session_time_fn, race_engineer=self.race_engineer)
        self.strategy = StrategyDispatcher(agent=None, session_time_fn=session_time_fn,
                                           race_engineer=self.race_engineer, race_tools=race_tools)
        self.set_season(2025)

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

    def set_season(self, season: int) -> None:
        """Choose the network and bind readers for its agent roles."""
        if season not in (2025, 2026):
            raise ValueError(f"Unsupported agent season: {season}")
        self._season = season
        self.race_engineer.specialist_readers_fn = self._specialist_readers if season == 2026 else None
        history = self._telemetry_history
        if history is not None:
            for _, agent_class, dispatcher in self._agent_defs():
                role = getattr(agent_class, "AGENT_NETWORK_NAME").removesuffix("_2026")
                dispatcher.telemetry_reader_fn = partial(history.reader_for, role)
                dispatcher.telemetry_reports_fn = partial(history.record_reports, role)

    @property
    def season(self) -> int:
        """Return the selected agent network season."""
        return self._season

    def _specialist_readers(self) -> dict:
        """Bind each native specialist to its own recent telemetry."""
        if self._telemetry_history is None:
            return {}
        return {role: self._telemetry_history.reader_for(role) for role in (
            "damage_engineer", "tyres_engineer", "power_unit_engineer", "strategy_engineer",
        )}

    def suspend_agents(self) -> None:
        """Discard queued work while the current car's rules are unknown."""
        for dispatcher in (self.damage, self.tyres, self.pu, self.strategy, self.race_engineer):
            dispatcher.reset()
            dispatcher.reinit(None)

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
        if self._season == 2026:
            return [
                ("DamageAgent2026", DamageAgent2026, self.damage),
                ("TyresAgent2026", TyresAgent2026, self.tyres),
                ("PowerUnitAgent2026", PowerUnitAgent2026, self.pu),
                ("StrategyAgent2026", StrategyAgent2026, self.strategy),
                ("RaceEngineerAgent2026", RaceEngineerAgent2026, self.race_engineer),
            ]
        return [
            ("DamageAgent", DamageAgent, self.damage),
            ("TyresAgent", TyresAgent, self.tyres),
            ("PowerUnitAgent", PowerUnitAgent, self.pu),
            ("RaceEngineerAgent", RaceEngineerAgent, self.race_engineer),
        ]
