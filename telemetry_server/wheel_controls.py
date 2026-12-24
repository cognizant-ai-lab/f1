"""Answer control questions from the keyboard preset or a configured wheel profile."""

import logging
import os
import re
from pathlib import Path

logger = logging.getLogger(__name__)


class WheelControls:
    """Look up controls in the active Markdown table."""

    KEYBOARD_PTT_KEY = "T"
    _DEFAULT_PROFILE = Path(__file__).resolve().parents[1] / "registries" / "keyboard_bindings.md"

    PTT_BUTTON = 3

    _BUTTON_NUMBER = re.compile(r"\bbutton\s*(?:number\s*)?#?\s*(\d+)\b")
    _ALIASES = {
        "Activate / Deactivate DRS / S Mode": ("drs", "d r s", "active aero", "s mode", "straight mode"),
        "Push to Talk": ("ptt", "push to talk", "talk to the engineer"),
        "MFD (Multi-Functional Display)": ("mfd", "m f d", "multifunction display"),
        "Radio / Voice Commands": ("radio", "voice commands", "ptt", "push to talk", "talk to the engineer"),
        "Brake/Reverse": ("brake", "reverse"),
        "Pit Limiter": ("pit speed limiter",),
        "Gear Up": ("shift up", "upshift"),
        "Gear Down": ("shift down", "downshift"),
        "Replay / Rewind": ("replay", "rewind", "flashback"),
    }

    @staticmethod
    def _words(text: str) -> str:
        """Normalize a binding name for matching."""
        return " ".join(re.findall(r"[a-z0-9]+", text.lower()))

    @classmethod
    def answer(cls, transcript: str) -> str | None:
        """Look up the physical input or action requested through the wheel tool."""
        question = transcript.lower().replace("’", "'")
        words = f" {cls._words(question)} "
        if any(phrase in words for phrase in (" push to talk ", " ptt ", " talk to the engineer ")):
            return (f"When voice is enabled, hold {cls.KEYBOARD_PTT_KEY} on the keyboard "
                    f"or button {cls.PTT_BUTTON} on a detected wheel. Release to send.")
        profile = os.environ.get("F1_WHEEL_BINDINGS_FILE", "").strip()
        path = Path(profile) if profile else cls._DEFAULT_PROFILE
        try:
            reference = path.read_text(encoding="utf-8")
        except OSError as error:
            logger.warning("Cannot read control bindings from %s: %s", path, error)
            return None

        button = cls._BUTTON_NUMBER.search(question)
        best_match = ""
        response = None
        for line in reference.splitlines():
            line = line.strip()
            if not line.startswith("|") or not line.endswith("|") or line.count("|") != 4:
                continue
            control, position, bindings = (cell.strip() for cell in line.strip("|").split("|"))
            bindings = bindings.replace("Overtake / Boost", "Overtake")
            if control in {"Input", "---"}:
                continue
            if button and button.group(1) == control:
                if bindings == "No action shown":
                    return f"Button {control} is in the {position.lower()}. The profile shows no binding for it."
                return f"Button {control} is the {position.lower()}. The profile assigns it to {bindings}."

            for action in bindings.split(", "):
                name = action.partition(" (")[0]
                for alias in (cls._words(name), *cls._ALIASES.get(action, ())):
                    if len(alias) > len(best_match) and f" {alias} " in words:
                        best_match = alias
                        if control == "Unassigned":
                            response = f"{name} is unassigned in the wheel profile."
                        elif control.isdecimal():
                            response = f"{name} is button {control}, the {position.lower()}."
                            if action == "Push to Talk":
                                response += " Hold to speak and release to send."
                        elif position == "Keyboard":
                            response = f"{name} uses {control} on the keyboard."
                        else:
                            response = f"{name} uses the {control.lower()}."
        return response
