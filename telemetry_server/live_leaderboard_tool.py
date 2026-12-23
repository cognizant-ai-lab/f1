"""Read the current game leaderboard for an agent."""

import asyncio
import json

from common.f1_structs.f1_constants import MAX_CARS_2026
from neuro_san.interfaces.coded_tool import CodedTool

from telemetry_server.race_tools import LIVE_LEADERBOARD_KEY


class LiveLeaderboardTool(CodedTool):
    """Read current race standings from the simulator."""

    async def async_invoke(self, args: dict, sly_data: dict) -> str:
        """Return all standings or one requested position."""
        position = (args or {}).get("position")
        if position is not None and (type(position) is not int or not 1 <= position <= MAX_CARS_2026):
            return json.dumps({"status": "position_unavailable"})
        read = (sly_data or {}).get(LIVE_LEADERBOARD_KEY)
        if not callable(read):
            return json.dumps({"status": "unavailable"})
        result = await asyncio.wrap_future(read())
        if result.get("status") == "ok" and position is not None:
            entries = [car for car in result.get("standings", []) if car.get("position") == position]
            if not entries:
                return json.dumps({"status": "position_unavailable", "position": position})
            result = {**result, "standings": entries}
        return json.dumps(result, ensure_ascii=False)
