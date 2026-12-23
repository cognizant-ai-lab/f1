"""F1 2026 damage agent session."""

from telemetry_server.agents.damage_agent import DamageAgent


class DamageAgent2026(DamageAgent):
    """Use the 2026 damage registry with the existing session wrapper."""

    AGENT_NETWORK_NAME = "damage_engineer_2026"
