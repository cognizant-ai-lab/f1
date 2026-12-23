"""Read the strategy specialist's telemetry."""

from telemetry_server.role_telemetry import RoleTelemetryTool


class StrategyTelemetryTool(RoleTelemetryTool):
    """Read strategy history."""

    role = "strategy_engineer"
