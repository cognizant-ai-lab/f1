"""In-process consultations from the lead race engineer to live specialists."""

import asyncio
import json

from neuro_san.interfaces.coded_tool import CodedTool

SPECIALIST_CALLER_KEY = "f1_consult_specialist"


class ConsultSpecialistTool(CodedTool):
    """Ask one specialist a focused question and return its report."""

    role: str

    async def async_invoke(self, args: dict, sly_data: dict) -> str:
        question = (args or {}).get("question")
        submit = (sly_data or {}).get(SPECIALIST_CALLER_KEY)
        if not isinstance(question, str) or not question.strip():
            result = {"status": "invalid_question"}
        elif not callable(submit):
            result = {"status": "unavailable"}
        else:
            # The dispatcher owns the specialist session on the simulator's loop.
            # Let it finish even if the lead's tool task is cancelled.
            result = await asyncio.shield(asyncio.wrap_future(submit(self.role, question.strip())))
        return json.dumps(result, ensure_ascii=False)


class AskDamageEngineer(ConsultSpecialistTool):
    role = "damage_engineer"


class AskTyresEngineer(ConsultSpecialistTool):
    role = "tyres_engineer"


class AskPowerUnitEngineer(ConsultSpecialistTool):
    role = "power_unit_engineer"


class AskStrategyEngineer(ConsultSpecialistTool):
    role = "strategy_engineer"
