"""F1 2026 tyre agent session."""

from telemetry_server.agents.tyres_agent import TyresAgent


class TyresAgent2026(TyresAgent):
    """Use the 2026 tyre registry with the existing session wrapper."""

    AGENT_NETWORK_NAME = "tyres_engineer_2026"
