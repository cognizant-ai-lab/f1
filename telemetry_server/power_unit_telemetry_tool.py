"""Read the power unit specialist's telemetry."""

from telemetry_server.role_telemetry import RoleTelemetryTool


class PowerUnitTelemetryTool(RoleTelemetryTool):
    """Read power unit history."""

    role = "power_unit_engineer"
