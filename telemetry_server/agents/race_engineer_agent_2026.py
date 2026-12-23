"""F1 2026 race engineer agent session."""

from telemetry_server.agents.race_engineer_agent import RaceEngineerAgent


class RaceEngineerAgent2026(RaceEngineerAgent):
    """Use the 2026 Neuro SAN team network."""

    AGENT_NETWORK_NAME = "race_engineer_2026"
