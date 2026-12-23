"""Read the damage specialist's telemetry."""

from telemetry_server.role_telemetry import RoleTelemetryTool


class DamageTelemetryTool(RoleTelemetryTool):
    """Read damage history."""

    role = "damage_engineer"
