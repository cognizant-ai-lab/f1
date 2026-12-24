"""Read a race telemetry topic for an agent."""

import asyncio
import json

from neuro_san.interfaces.coded_tool import CodedTool

from telemetry_server.race_tools import RACE_LOOKUP_KEY


class RaceTelemetryTool(CodedTool):
    """Read a telemetry or wheel topic available to the calling agent."""

    async def async_invoke(self, args: dict, sly_data: dict) -> str:
        """Return the requested reading or an unavailable status."""
        read = (sly_data or {}).get(RACE_LOOKUP_KEY)
        if not callable(read):
            return json.dumps({"status": "unavailable"})
        args = args or {}
        topic, question = args.get("topic"), args.get("question")
        if not isinstance(topic, str):
            return json.dumps({"status": "topic_unavailable"})
        result = await asyncio.wrap_future(read(topic, question if isinstance(question, str) else ""))
        return json.dumps(result, ensure_ascii=False)
