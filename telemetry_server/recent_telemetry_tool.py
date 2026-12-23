"""Read the agent's scoped telemetry history."""

import json

from neuro_san.interfaces.coded_tool import CodedTool

from telemetry_server.agent_telemetry_history import DEFAULT_WINDOW_SECONDS
from telemetry_server.agent_telemetry_history import MAX_WINDOW_SECONDS
from telemetry_server.agent_telemetry_history import TELEMETRY_READER_KEY


class RecentTelemetryTool(CodedTool):
    """Read the telemetry window bound by the dispatcher."""

    async def async_invoke(self, args: dict, sly_data: dict) -> str:
        """Return a bounded history or an unavailable status."""
        reader = (sly_data or {}).get(TELEMETRY_READER_KEY)
        seconds = (args or {}).get("seconds")
        if type(seconds) is not int:
            seconds = DEFAULT_WINDOW_SECONDS
        seconds = min(MAX_WINDOW_SECONDS, max(1, seconds))
        result = reader(seconds) if callable(reader) else {"status": "unavailable", "windowSeconds": seconds}
        return json.dumps(result, separators=(",", ":"), ensure_ascii=False)
