"""Read the current game leaderboard for an agent."""

import asyncio
import json

from neuro_san.interfaces.coded_tool import CodedTool

from telemetry_server.race_tools import LIVE_LEADERBOARD_KEY


class LiveLeaderboardTool(CodedTool):
    """Read current race standings from the simulator."""

    async def async_invoke(self, args: dict, sly_data: dict) -> str:
        """Return all standings or one requested position."""
        read = (sly_data or {}).get(LIVE_LEADERBOARD_KEY)
        if not callable(read):
            return json.dumps({"status": "unavailable"})
        result = await asyncio.wrap_future(read())
        position = (args or {}).get("position")
        if result.get("status") == "ok" and position:
            entries = [car for car in result.get("standings", []) if car.get("position") == position]
            if not entries:
                return json.dumps({"status": "position_unavailable", "position": position})
            result["standings"] = entries
        return json.dumps(result, ensure_ascii=False)
