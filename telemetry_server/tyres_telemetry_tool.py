"""Read the tyre specialist's telemetry."""

from telemetry_server.role_telemetry import RoleTelemetryTool


class TyresTelemetryTool(RoleTelemetryTool):
    """Read tyre history."""

    role = "tyres_engineer"
