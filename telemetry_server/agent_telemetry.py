"""Bounded, role-specific history for the simulator's in-process agent tools."""

import json
from collections import deque
from functools import partial
from math import isfinite
from threading import Lock
from time import monotonic

from neuro_san.interfaces.coded_tool import CodedTool

from telemetry_server.alerts.alert_constants import BRAKE_TEMPS
from telemetry_server.alerts.alert_constants import DAMAGE_PARTS
from telemetry_server.alerts.alert_constants import TYRE_WHEELS

DEFAULT_WINDOW_SECONDS = 10
MAX_WINDOW_SECONDS = 20
SAMPLE_SECONDS = 1
SOURCE_MAX_AGE_SECONDS = 3
TELEMETRY_READER_KEY = "f1_recent_telemetry_reader"

_DAMAGE_FIELDS = tuple(part["key"] for part in DAMAGE_PARTS) + ("drsFault",)
_BRAKE_FIELDS = tuple(brake["key"] for brake in BRAKE_TEMPS)
_ENGINE_DAMAGE_FIELDS = ("engineDamage", "gearboxDamage", "engineICEWear", "engineMGUKWear", "engineTCWear")
_PLAYER_ARRAYS = {2: "m_lapData", 6: "m_carTelemetryData", 7: "m_carStatusData", 10: "m_carDamageData"}
_ENGINEER_PREFIXES = (
    "from damage agent:", "from tyre agent:", "from power unit agent:", "from strategy engineer:",
    "from pit telemetry:",
    "from damage engineer:", "from tyres engineer:", "from power unit engineer:",
)


def _fields(values: dict, keys: tuple[str, ...]) -> dict:
    return {key: value for key in keys if (value := values.get(key)) is not None
            and (not isinstance(value, float) or isfinite(value))}


class AgentTelemetryHistory:
    """Keep one sample per second, plus the alerts routed to each agent."""

    def __init__(self, clock=monotonic):
        self._clock = clock
        self._lock = Lock()
        self._generation = 0
        self._identity = None
        self._minimum_frame = None
        self._last_session_time = None
        self._frames = deque(maxlen=MAX_WINDOW_SECONDS + 1)
        self._reports: dict[str, deque] = {}

    @staticmethod
    def _context(packet: dict) -> tuple:
        return (packet.get("m_packetFormat"), packet.get("m_sessionUID"), packet.get("m_playerCarIndex"))

    def _reset(self, after: dict | None = None) -> None:
        self._generation += 1
        self._identity = self._context(after) if after else None
        self._minimum_frame = after.get("m_overallFrameIdentifier") if after else None
        self._last_session_time = None
        self._frames.clear()
        self._reports.clear()

    def reset(self, after: dict | None = None) -> None:
        """Remove prior driver or timeline data and disallow pre-reset frames."""
        with self._lock:
            self._reset(after)

    def observe(self, packet: dict) -> None:
        """Invalidate the previous session as soon as a new one arrives."""
        with self._lock:
            self._observe(packet)

    def _observe(self, packet: dict) -> None:
        identity = self._context(packet)
        if identity != self._identity:
            self._reset()
            self._identity = identity

    def reader_for(self, role: str):
        """Bind a tool call to one role and to the current session generation."""
        with self._lock:
            return partial(self.read, role, generation=self._generation)

    def _fresh_packet(self, state: dict[int, dict], packet_id: int, reference: dict) -> dict:
        packet = state.get(packet_id)
        if not packet or self._context(packet) != self._context(reference):
            return {}
        if self._minimum_frame is not None and packet.get("m_overallFrameIdentifier", -1) <= self._minimum_frame:
            return {}
        age = reference["m_sessionTime"] - packet.get("m_sessionTime", float("-inf"))
        if not -0.25 <= age <= SOURCE_MAX_AGE_SECONDS:
            return {}
        array = _PLAYER_ARRAYS.get(packet_id)
        if array is None:
            return packet
        index = reference.get("m_playerCarIndex", 255)
        cars = packet.get(array, [])
        return cars[index] if 0 <= index < len(cars) else {}

    def sample(self, state: dict[int, dict], *, aero: dict, tyres: dict, compounds: tuple[str, str],
               power_unit: dict, lap: dict, location: str) -> None:
        """Project the same snapshots used by alerts onto each agent's fields."""
        reference = state.get(6, {})
        session_time = reference.get("m_sessionTime")
        if session_time is None or not isfinite(session_time):
            return
        with self._lock:
            # The UDP/replay observer may already know a new session started while
            # the message builder still holds the previous car telemetry packet.
            identity = self._context(reference)
            if self._identity is not None and identity != self._identity:
                return
            self._identity = identity
            car = self._fresh_packet(state, 6, reference)
            if not car:
                return
            session = self._fresh_packet(state, 1, reference)
            if session.get("m_gamePaused") or session_time == self._last_session_time:
                return
            if self._last_session_time is not None and session_time < self._last_session_time:
                self._reset()
                self._identity = identity
            self._last_session_time = session_time

            now = self._clock()
            if self._frames and now - self._frames[-1][0] < SAMPLE_SECONDS:
                return

            car_status = self._fresh_packet(state, 7, reference)
            car_damage = self._fresh_packet(state, 10, reference)
            lap_packet = self._fresh_packet(state, 2, reference)
            damage = _fields(aero, _BRAKE_FIELDS)
            tyre_values = {
                f"{wheel}.{field}": value
                for wheel in TYRE_WHEELS
                for field, value in _fields(tyres.get(wheel, {}), ("surfaceTemp", "pressure")).items()
            }
            power = _fields(power_unit, ("engineTemp",))
            strategy = {}
            race = {}
            if lap_packet:
                race = _fields(lap, ("currentLap", "carPosition", "lastLapTimeMs", "currentLapTimeMs"))
                race.update({
                    "cornerCuttingWarnings": lap_packet.get("m_cornerCuttingWarnings"),
                    "penaltySeconds": lap_packet.get("m_penalties"),
                    "currentLapInvalid": (bool(lap_packet.get("m_currentLapInvalid"))
                                          if "m_currentLapInvalid" in lap_packet else None),
                })
                strategy = _fields(race, ("currentLap", "carPosition", "cornerCuttingWarnings",
                                          "penaltySeconds", "currentLapInvalid"))
            if session and "m_totalLaps" in session:
                strategy["totalLaps"] = session["m_totalLaps"]
                race["totalLaps"] = session["m_totalLaps"]
            if car_status:
                if "m_ersStoreEnergy" in car_status:
                    power.update(_fields(power_unit, ("batteryPct",)))
                tyre_values.update(compound=compounds[0], compoundVisual=compounds[1],
                                   tyresAgeLaps=car_status.get("m_tyresAgeLaps"))
                strategy["compoundVisual"] = compounds[1]
            if car_damage:
                damage.update(_fields(aero, _DAMAGE_FIELDS))
                power.update(_fields(power_unit, _ENGINE_DAMAGE_FIELDS))
                for wheel in TYRE_WHEELS:
                    for field, value in _fields(tyres.get(wheel, {}), ("wear", "damage", "blisters")).items():
                        tyre_values[f"{wheel}.{field}"] = value

            snapshots = {
                "damage_engineer": damage,
                "tyres_engineer": tyre_values,
                "power_unit_engineer": power,
                "strategy_engineer": strategy,
                "race_engineer": race,
            }
            self._frames.append((now, session_time, location if lap_packet and session else "", snapshots))

    def record_reports(self, role: str, messages: list[str]) -> None:
        """Keep the scoped telemetry messages, excluding driver conversation."""
        prefixes = _ENGINEER_PREFIXES if role == "race_engineer" else ("alert ", "from telemetry:")
        reports = [message[:500] for message in messages if message.casefold().startswith(prefixes)]
        if reports:
            with self._lock:
                now = self._clock()
                self._reports.setdefault(role, deque(maxlen=24)).extend((now, report) for report in reports)

    def read(self, role: str, seconds: int = DEFAULT_WINDOW_SECONDS, *, generation: int) -> dict:
        """Return compact columns and samples limited to the tool caller's window."""
        seconds = min(MAX_WINDOW_SECONDS, max(1, seconds))
        result: dict[str, object] = {"windowSeconds": seconds, "sampleIntervalSeconds": SAMPLE_SECONDS}
        with self._lock:
            if generation != self._generation:
                return {**result, "status": "session_changed"}
            now = self._clock()
            rows = [(now - timestamp, session_time, location, values[role])
                    for timestamp, session_time, location, values in self._frames
                    if now - timestamp <= seconds and values.get(role)]
            reports = [{"ageSeconds": round(now - timestamp, 2), "text": text}
                       for timestamp, text in self._reports.get(role, ()) if now - timestamp <= seconds]

        if not rows and not reports:
            return {**result, "status": "unavailable", "samples": [], "reports": []}

        columns = list(dict.fromkeys(key for _, _, _, row in rows for key in row))
        samples = [[round(age, 2), round(session_time, 2), location or None,
                    *(row.get(key) for key in columns)] for age, session_time, location, row in rows]
        if rows:
            result["latestSampleAgeSeconds"] = round(rows[-1][0], 2)
        result.update(status="available", columns=["ageSeconds", "sessionTimeSeconds", "location", *columns],
                      samples=samples, reports=reports)
        return result


class RecentTelemetryTool(CodedTool):
    """Neuro SAN tool whose reader is supplied by the local agent dispatcher."""

    async def async_invoke(self, args: dict, sly_data: dict) -> str:
        reader = (sly_data or {}).get(TELEMETRY_READER_KEY)
        seconds = (args or {}).get("seconds")
        if type(seconds) is not int:
            seconds = DEFAULT_WINDOW_SECONDS
        seconds = min(MAX_WINDOW_SECONDS, max(1, seconds))
        result = reader(seconds) if callable(reader) else {"status": "unavailable", "windowSeconds": seconds}
        return json.dumps(result, separators=(",", ":"), ensure_ascii=False)
