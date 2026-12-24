"""Expose role-scoped telemetry to native Neuro SAN specialists."""

from telemetry_server.agent_telemetry_history import TELEMETRY_READER_KEY
from telemetry_server.recent_telemetry_tool import RecentTelemetryTool

ROLE_READERS_KEY = "f1_role_telemetry_readers"


class RoleTelemetryTool(RecentTelemetryTool):
    """Read the current history for the specialist that owns this tool."""

    async def async_invoke(self, args: dict, sly_data: dict) -> str:
        """Forward the role-specific reader to the shared telemetry tool."""
        readers = (sly_data or {}).get(ROLE_READERS_KEY) or {}
        # The registry fixes the role through Neuro SAN's configured tool arguments.
        role = (args or {}).get("role")
        reader = readers.get(role) if isinstance(role, str) else None
        return await super().async_invoke(args, {TELEMETRY_READER_KEY: reader})
