"""F1 2026 power unit agent session."""

from telemetry_server.agents.power_unit_agent import PowerUnitAgent


class PowerUnitAgent2026(PowerUnitAgent):
    """Use the 2026 power unit registry with the existing session wrapper."""

    AGENT_NETWORK_NAME = "power_unit_engineer_2026"
