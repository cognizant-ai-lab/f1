"""Expose role-scoped telemetry to native Neuro SAN specialists."""

from telemetry_server.agent_telemetry import TELEMETRY_READER_KEY
from telemetry_server.recent_telemetry_tool import RecentTelemetryTool

ROLE_READERS_KEY = "f1_role_telemetry_readers"


class RoleTelemetryTool(RecentTelemetryTool):
    """Read the current history for the specialist that owns this tool."""

    role = ""

    async def async_invoke(self, args: dict, sly_data: dict) -> str:
        """Forward the role-specific reader to the shared telemetry tool."""
        readers = (sly_data or {}).get(ROLE_READERS_KEY) or {}
        return await super().async_invoke(args, {TELEMETRY_READER_KEY: readers.get(self.role)})
