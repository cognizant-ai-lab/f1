"""Facade that owns all agent dispatchers and coordinates their lifecycle."""

from __future__ import annotations

from functools import partial
from typing import Any
from typing import Callable

from telemetry_server.agents.damage_agent import DamageAgent
from telemetry_server.agents.engineer_agent import EngineerAgent
from telemetry_server.agents.power_unit_agent import PowerUnitAgent
from telemetry_server.agents.race_engineer_agent import RaceEngineerAgent
from telemetry_server.agents.tyres_agent import TyresAgent
from telemetry_server.dispatch.base_agent_dispatcher import BaseAgentDispatcher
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
        for role, create_agent, dispatcher in self._agent_defs():
            try:
                dispatcher.reinit(create_agent())
                print(f"{role} initialized")
            except Exception as exc:
                print(f"{role} unavailable: {exc}")

    def reinit_agents(self, context: str) -> None:
        """Re-create all agents with the given session context."""
        for role, create_agent, dispatcher in self._agent_defs():
            try:
                dispatcher.reinit(create_agent(session_context=context))
                print(f"{role} re-initialized with session context")
            except Exception as exc:
                print(f"{role} re-init failed: {exc}")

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
            for name, create_agent, dispatcher in self._agent_defs():
                role = getattr(create_agent, "AGENT_NETWORK_NAME", name)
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

    def suspend_agents(self, *, keep_pending: bool = False) -> None:
        """Stop dispatch while the server selects a network for the current car."""
        for dispatcher in (self.damage, self.tyres, self.pu, self.strategy, self.race_engineer):
            if not keep_pending:
                dispatcher.reset()
            dispatcher.reinit(None)

    def resume_pending(self) -> None:
        """Dispatch alerts for the initialized agent network."""
        for _, _, dispatcher in self._agent_defs():
            dispatcher.resume_pending()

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

    def _agent_defs(self) -> list[tuple[str, Callable[..., Any], BaseAgentDispatcher]]:
        """Return each engineer's name, session factory, and dispatcher."""
        specialists = [
            (DamageAgent.AGENT_NETWORK_NAME, DamageAgent, self.damage),
            (TyresAgent.AGENT_NETWORK_NAME, TyresAgent, self.tyres),
            (PowerUnitAgent.AGENT_NETWORK_NAME, PowerUnitAgent, self.pu),
        ]
        lead = (RaceEngineerAgent.AGENT_NETWORK_NAME, RaceEngineerAgent, self.race_engineer)
        if self._season == 2025:
            legacy = [(cls.__name__, cls, dispatcher) for _, cls, dispatcher in (*specialists, lead)]
            # The standalone Strategy session also reads legacy DRS telemetry.
            strategy = partial(EngineerAgent, "strategy_engineer_2026", keep_history=False)
            return [*legacy, ("strategy_engineer", strategy, self.strategy)]

        roles: list[tuple[str, BaseAgentDispatcher]] = [(role, dispatcher) for role, _, dispatcher in specialists]
        roles.append(("strategy_engineer", self.strategy))
        roles.append((RaceEngineerAgent.AGENT_NETWORK_NAME, self.race_engineer))
        return [
            (role, partial(EngineerAgent, f"{role}_2026", keep_history=role != "strategy_engineer"), dispatcher)
            for role, dispatcher in roles
        ]
