"""Read-only race strategist lookups for the current UDP session."""

from collections import deque
from time import monotonic
from typing import Callable

from common.f1_structs.f1_constants import DRIVER_NAMES
from common.f1_structs.f1_constants import MAX_CARS_2025
from common.f1_structs.f1_constants import MAX_CARS_BY_FORMAT
from common.f1_structs.f1_constants import PENALTY_TYPE_NAMES

from telemetry_server.timing_processor import RACE_SESSION_TYPES
from telemetry_server.timing_processor import TimingProcessor
from telemetry_server.wheel_controls import WheelControls

LIVE_LEADERBOARD_KEY = "f1_live_leaderboard"
RACE_LOOKUP_KEY = "f1_race_lookup"


class RaceTools:
    """Keep the packets needed for radio answers, with receipt-time freshness."""

    LIVE_SECONDS = 5
    INCIDENT_SECONDS = 90
    PACKETS = {1, 2, 3, 4, 6, 7, 10, 11, 16}
    INCIDENTS = {"COLL", "RTMT", "PENA", "RDFL", "SCAR", "CHQF", "LGOT"}
    RACE_INFO_TOPICS = frozenset({"nearby", "flags", "incident", "penalties", "lap", "pit_status", "wheel"})
    STRATEGY_TOPICS = frozenset({"aero", "aero_control", "aero_change", "overtake", "overtake_control", "flags"})
    TELEMETRY_TOPICS = (RACE_INFO_TOPICS | STRATEGY_TOPICS) - {"wheel"}

    def __init__(self, clock: Callable[[], float] = monotonic, timing: TimingProcessor | None = None) -> None:
        """Initialize session lookups with a receipt clock and timing processor."""
        self._clock = clock
        self._timing = timing if timing is not None else TimingProcessor()
        self._session: tuple[int | None, int | None] | None = None
        self._packets: dict[int, tuple[float, dict]] = {}
        self._lap_histories: dict[int, dict] = {}
        self._fastest_event: tuple[int, int] | None = None
        self._events: deque[tuple[float, dict]] = deque(maxlen=64)
        self._last_flashback: int | None = None
        self._aero_drop: tuple[int, float, float] | None = None
        self._throttle_lift: tuple[int, float] | None = None

    def ingest(self, packet_id: int, packet: dict) -> bool:
        """Update the strategist after each decoded live or replay packet."""
        if packet_id not in self.PACKETS:
            return True
        session = (packet.get("m_packetFormat"), packet.get("m_sessionUID"))
        if session != self._session:
            self._session = session
            self._packets.clear()
            self._lap_histories.clear()
            self._fastest_event = None
            self._events.clear()
            self._last_flashback = None
            self._aero_drop = self._throttle_lift = None

        frame = packet.get("m_overallFrameIdentifier")
        if frame is not None and self._last_flashback is not None and frame < self._last_flashback:
            return False
        player = packet.get("m_playerCarIndex", 255)
        if packet_id == 11:
            car = packet.get("m_carIdx", 255)
            if not 0 <= car < self._max_cars():
                return True
            previous_history = self._lap_histories.get(car)
            if (previous_history and frame is not None
                    and frame < previous_history.get("m_overallFrameIdentifier", frame)):
                return False
            self._lap_histories[car] = packet
            if car != player:
                return True

        now = self._clock()
        if packet_id == 3:
            code = packet.get("m_eventStringCode")
            if code == "FLBK":
                if frame is not None and frame == self._last_flashback:
                    return False
                self._last_flashback = frame
                self._aero_drop = self._throttle_lift = None
                target = packet.get("flashbackSessionTime", 0)
                self._events = deque(
                    ((ts, event) for ts, event in self._events if event.get("m_sessionTime", 0) <= target),
                    maxlen=64,
                )
                self._packets = {key: value for key, value in self._packets.items() if key == 4}
                self._lap_histories.clear()
                self._fastest_event = None
            elif code == "FTLP":
                car = packet.get("vehicleIdx", 255)
                seconds = packet.get("lapTime", 0)
                if 0 <= car < self._max_cars() and 0 < seconds < float("inf"):
                    candidate = (round(seconds * 1000), car)
                    if self._fastest_event is None or candidate < self._fastest_event:
                        self._fastest_event = candidate
            elif code in self.INCIDENTS:
                if frame is not None and any(packet == event for _, event in self._events):
                    return False
                self._events.append((now, packet))
            return True

        previous = self._packets.get(packet_id)
        if previous and frame is not None and frame < previous[1].get("m_overallFrameIdentifier", frame):
            return False
        if packet_id in (6, 16) and previous:
            self._observe_aero_transition(packet_id, previous[1], packet, now)
        self._packets[packet_id] = (now, packet)
        return True

    def _observe_aero_transition(self, kind: int, previous: dict, packet: dict, received: float) -> None:
        """Match a throttle lift and a Straight Mode dropout for the same driver."""
        player = packet.get("m_playerCarIndex", 255)
        when = packet.get("m_sessionTime")
        before = previous.get("m_sessionTime")
        if (player != previous.get("m_playerCarIndex") or when is None or before is None
                or not 0 <= when - before <= 0.5):
            return
        key = "m_carTelemetryData" if kind == 6 else "m_carTelemetry2Data"
        old, new = previous.get(key, []), packet.get(key, [])
        if not 0 <= player < min(len(old), len(new)):
            return
        if kind == 6 and old[player].get("m_throttle", 0) > 0.9 >= new[player].get("m_throttle", 1):
            self._throttle_lift = (player, when)
        elif kind == 16 and old[player].get("m_activeAeroMode") == 1 and new[player].get("m_activeAeroMode") == 0:
            self._aero_drop = (player, when, received)

    def _packet(self, packet_id: int, max_age: float | None = LIVE_SECONDS) -> dict:
        """Find a recent packet for the current player."""
        entry = self._packets.get(packet_id)
        if entry and (max_age is None or self._clock() - entry[0] <= max_age):
            player = entry[1].get("m_playerCarIndex", 255)
            lap = self._packets.get(2)
            if packet_id in (1, 2, 4) or lap is None or player == lap[1].get("m_playerCarIndex", 255):
                return entry[1]
        return {}

    def _car(self, packet_id: int, key: str) -> dict:
        """Return the current player car from a packet array."""
        packet = self._packet(packet_id)
        cars = packet.get(key, [])
        index = packet.get("m_playerCarIndex", 255)
        return cars[index] if 0 <= index < len(cars) else {}

    def coaching_packets(self) -> dict[int, dict]:
        """Return data fresh enough for a near-term cue."""
        return {kind: self._packet(kind, max_age=age) for kind, age in (
            (1, 2.0), (2, 0.45), (6, 0.35), (7, 0.75), (10, 2.5), (16, 0.75),
        )}

    def straight_mode_approach(self) -> tuple[float, float, float] | None:
        """Return time to the zone, its distance from race start, and the track length."""
        packets = self.coaching_packets()
        session, lap, car, status, extra = (packets.get(kind, {}) for kind in (1, 2, 6, 7, 16))
        player = car.get("m_playerCarIndex", 255)
        if player == 255 or any(packet.get("m_playerCarIndex") != player for packet in (lap, status, extra)):
            return None
        lap_data = lap.get("m_lapData", [])
        car_data = car.get("m_carTelemetryData", [])
        extra_data = extra.get("m_carTelemetry2Data", [])
        if not 0 <= player < min(len(lap_data), len(car_data), len(extra_data)):
            return None
        driving, aero = lap_data[player], extra_data[player]
        if (not session.get("m_sessionType") or session.get("m_gamePaused") or session.get("m_isSpectating")
                or session.get("m_safetyCarStatus") != 0 or session.get("m_weather") not in (0, 1, 2)
                or driving.get("m_pitStatus") != 0 or driving.get("m_resultStatus") != 2
                or driving.get("m_driverStatus") not in (1, 4) or aero.get("m_2026Regulations") != 1
                or aero.get("m_drivingWrongWay") or aero.get("m_activeAeroMode") != 0
                or aero.get("m_activeAeroAvailable") != 0):
            return None
        if self._session_flag() is not None or self._car(7, "m_carStatusData").get("m_vehicleFIAFlags") not in (0, 1):
            return None
        speed = car_data[player].get("m_speed", 0) / 3.6
        distance = aero.get("m_activeAeroActivationDistance", 0)
        length = session.get("m_trackLength", 0)
        lap_distance = driving.get("m_lapDistance", -1)
        lap_number = driving.get("m_currentLapNum", 0)
        if not lap_number or speed < 25 or not 0 < distance < 1000 or not 0 <= lap_distance < length:
            return None
        age = car.get("m_sessionTime", 0) - extra.get("m_sessionTime", float("-inf"))
        if not -0.25 <= age <= 0.35:
            return None
        target = (lap_number - 1) * length + lap_distance + distance
        return distance / speed - max(0.0, age), target, length

    def _max_cars(self) -> int:
        """Use the decoder limit for the current packet format."""
        packet_format = self._session[0] if self._session else 2025
        return MAX_CARS_BY_FORMAT.get(packet_format or 2025, MAX_CARS_2025)

    def _name(self, index: int) -> str:
        """Return the driver name or a car-slot label."""
        people = self._packet(4, max_age=None).get("m_participants", [])
        if 0 <= index < len(people):
            participant = people[index]
            driver = DRIVER_NAMES.get(participant.get("m_driverId"))
            if driver and participant.get("m_aiControlled") == 1:
                return driver
            if name := participant.get("m_name", "").strip():
                return name
            if number := participant.get("m_raceNumber"):
                return f"car {number}"
        return f"car slot {index + 1}" if 0 <= index < self._max_cars() else "an unidentified car"

    @staticmethod
    def _gap(car: dict, prefix: str) -> int | None:
        """Combine the reported gap fields in milliseconds."""
        minutes = car.get(f"m_{prefix}MinutesPart")
        millis = car.get(f"m_{prefix}MSPart")
        if minutes is not None and millis is not None and minutes < 255 and millis < 60_000:
            return minutes * 60_000 + millis
        return None

    def leaderboard(self) -> list[dict]:
        """Use race positions or best laps according to the current session type."""
        packet = self._packet(2)
        cars = packet.get("m_lapData", [])
        session_type = self._packet(1, max_age=None).get("m_sessionType", 0)
        histories = self._lap_histories if session_type and session_type not in RACE_SESSION_TYPES else None
        standings = self._timing.get_standings(
            packet.get("m_playerCarIndex", 255), {2: packet},
            session_type=session_type, session_histories=histories,
        )
        positions = {car.get("m_carPosition"): index for index, car in enumerate(cars)}
        for entry in standings:
            index = entry.get("carIndex")
            if index is None:
                index = positions.get(entry.get("position"))
            if index is None or not 0 <= index < len(cars):
                continue
            entry.update(driver=self._name(index))
            if histories:
                entry.update(gapAheadMs=entry.get("gapToFrontMs"))
            else:
                entry.update(gapAheadMs=self._gap(cars[index], "deltaToCarInFront"),
                             gapToLeaderMs=self._gap(cars[index], "deltaToRaceLeader"))
        return [entry for entry in standings if "driver" in entry]

    @staticmethod
    def _reported_best_lap(history: dict) -> dict:
        """Select the valid best lap identified by the session history packet."""
        best = history.get("m_bestLapTimeLapNum", 0)
        laps = history.get("m_lapHistoryData", [])
        if not 1 <= best <= min(history.get("m_numLaps", 0), len(laps)):
            return {}
        lap = laps[best - 1]
        return lap if lap.get("m_lapValidBitFlags", 0) & 1 else {}

    def fastest_lap(self) -> dict | None:
        """Return the quickest valid lap reported in the current session."""
        if not (self._packet(2) or self._packet(1)):
            return None
        candidates = []
        if self._fastest_event is not None:
            candidates.append(self._fastest_event)
        for car, history in self._lap_histories.items():
            lap = self._reported_best_lap(history)
            milliseconds = lap.get("m_lapTimeInMS", 0)
            if milliseconds > 0:
                candidates.append((milliseconds, car))
        if not candidates:
            return None
        milliseconds, car = min(candidates)
        return {"driver": self._name(car), "lapTimeMs": milliseconds}

    def live_leaderboard_report(self) -> dict:
        """Return standings and the fastest valid lap for the agent tool."""
        standings = self.leaderboard()
        fields = ("position", "driver", "isPlayer", "currentLap", "gapAheadMs", "gapToLeaderMs")
        rows = [{field: car.get(field) for field in fields} for car in standings]
        fastest = self.fastest_lap()
        if not rows and not fastest:
            return {"status": "unavailable"}
        result: dict[str, object] = {"status": "ok", "standings": rows}
        if fastest:
            result.update(fastestLap=fastest)
        return result

    def nearby(self) -> dict:
        """Use adjacent race positions and each trailing car's own UDP gap."""
        board = self.leaderboard()
        player = next((car for car in board if car.get("isPlayer")), None)
        if player is None:
            return {}
        positions = {car.get("position"): car for car in board}
        return {"player": player, "ahead": positions.get(player.get("position", 0) - 1),
                "behind": positions.get(player.get("position", 0) + 1)}

    def lookup(self, topic: str, question: str) -> str | None:
        """Read a specific telemetry or wheel topic."""
        if not isinstance(topic, str):
            return None
        question = question if isinstance(question, str) else ""
        if topic == "wheel":
            return WheelControls.answer(question)
        if topic in self.TELEMETRY_TOPICS:
            return getattr(self, f"_answer_{topic}")(question.lower().replace("’", "'"))
        return None

    def telemetry_report(self, topic: str, question: str, allowed_topics: frozenset[str] | None = None) -> dict:
        """Return the live reading for a topic available to the caller."""
        if not isinstance(topic, str) or (allowed_topics is not None and topic not in allowed_topics):
            return {"status": "topic_unavailable"}
        if answer := self.lookup(topic, question):
            return {"status": "ok", "answer": answer}
        return {"status": "unavailable"}

    @staticmethod
    def _spoken_lap_time(milliseconds: int) -> str:
        minutes, remainder = divmod(milliseconds, 60_000)
        prefix = f"{minutes} minute{'s' if minutes != 1 else ''} " if minutes else ""
        return f"{prefix}{remainder / 1000:.3f} seconds"

    def _answer_nearby(self, question: str) -> str:
        """Report adjacent cars and their gaps."""
        nearby = self.nearby()
        if not nearby:
            return "Nearby driver data is unavailable."
        player = nearby.get("player", {})
        if "leader" in question:
            if player.get("position", 0) == 1:
                return "You're leading."
            gap = player.get("gapToLeaderMs")
            return f"You're {gap / 1000:.1f} seconds off the lead." if gap else "Gap to the leader is unavailable."
        directions: tuple[str, ...] = ("ahead", "behind")
        if "ahead" in question and "behind" not in question:
            directions = ("ahead",)
        elif "behind" in question and "ahead" not in question:
            directions = ("behind",)
        parts = []
        for direction in directions:
            driver = nearby.get(direction)
            if driver:
                gap = player.get("gapAheadMs") if direction == "ahead" else driver.get("gapAheadMs")
                timing = f"{gap / 1000:.1f} seconds" if gap else "gap unavailable"
                parts.append(f"{driver.get('driver', 'Unknown driver')} {direction}, {timing}.")
            elif direction == "ahead" and player.get("position", 0) == 1:
                parts.append("You're leading.")
            else:
                parts.append(f"No car reported directly {direction}.")
        return " ".join(parts)

    def _answer_incident(self, _question: str) -> str:
        """Report recent collisions or retirements."""
        for timestamp, event in reversed(self._events):
            if self._clock() - timestamp > self.INCIDENT_SECONDS:
                break
            code = event.get("m_eventStringCode")
            if code == "COLL":
                first, second = (self._name(event.get(key, 255)) for key in ("vehicle1Idx", "vehicle2Idx"))
                return f"Contact reported between {first} and {second}."
            if code == "RTMT" and event.get("reason") in (1, 3, 8):
                return f"{self._name(event.get('vehicleIdx', 255))} retired."
        if not self._packet(1) and not self._packet(2):
            return "Live incident data is unavailable."
        return "No recent collision or retirement reported."

    def _session_flag(self) -> str | None:
        """Return a session-wide flag that overrides the player's flag."""
        session = self._packet(1)
        for timestamp, event in reversed(self._events):
            code = event.get("m_eventStringCode")
            if code == "LGOT":
                break
            if code in {"RDFL", "CHQF"} and (session or self._clock() - timestamp <= self.LIVE_SECONDS):
                return "Red flag." if code == "RDFL" else "Chequered flag."
            if self._clock() - timestamp > self.LIVE_SECONDS:
                continue
            if event.get("m_eventStringCode") == "SCAR" and event.get("eventType") in (0, 1):
                if event.get("safetyCarType") in (1, 2):
                    return "Safety car." if event.get("safetyCarType") == 1 else "Virtual safety car."
            if event.get("m_eventStringCode") == "SCAR" and event.get("eventType") in (2, 3):
                break
        safety = {1: "Safety car.", 2: "Virtual safety car.", 3: "Formation lap."}
        return safety.get(session.get("m_safetyCarStatus", 0))

    def _answer_flags(self, _question: str) -> str:
        """Report race flags and safety car status."""
        if session_flag := self._session_flag():
            return session_flag
        flag = self._car(7, "m_carStatusData").get("m_vehicleFIAFlags", -1)
        return {0: "No flag reported for your car.", 1: "Green flag.", 2: "Blue flag.",
                3: "Yellow flag."}.get(flag, "Live flag data is unavailable.")

    def _answer_aero(self, _question: str) -> str:
        """Report aero status for the current car rules."""
        extra = self._car(16, "m_carTelemetry2Data")
        if extra.get("m_2026Regulations") == 1:
            if extra.get("m_activeAeroMode") == 1:
                return "Active aero is in straight mode."
            return {0: "Straight Mode is unavailable.", 1: "Straight Mode is available."}.get(
                extra.get("m_activeAeroAvailable", -1), "Live Straight Mode availability is unavailable.",
            )
        if self._session and self._session[0] == 2026 and extra.get("m_2026Regulations") != 0:
            return "Live aero data is unavailable."
        if self._car(6, "m_carTelemetryData").get("m_drs") == 1:
            return "DRS is open."
        allowed = self._car(7, "m_carStatusData").get("m_drsAllowed", -1)
        return {0: "DRS is unavailable.", 1: "DRS is available."}.get(
            allowed, "Live DRS data is unavailable.",
        )

    def _answer_aero_control(self, _question: str) -> str:
        """Read the DRS or Straight Mode binding for the player's car."""
        if self._car(16, "m_carTelemetry2Data").get("m_2026Regulations") != 1:
            if binding := WheelControls.answer("drs"):
                return binding
        return WheelControls.answer("straight mode") or "The aero button mapping is unavailable."

    def _answer_aero_change(self, _question: str) -> str:
        """Explain a recent Straight Mode dropout."""
        if self._car(16, "m_carTelemetry2Data").get("m_2026Regulations") != 1 or not self._aero_drop:
            return "I don’t have a recent Straight Mode change to explain."
        player, when, received = self._aero_drop
        if self._clock() - received > 10 or self._packet(16).get("m_playerCarIndex") != player:
            return "I don’t have a recent Straight Mode change to explain."
        lift = self._throttle_lift
        if lift and lift[0] == player and 0 <= when - lift[1] <= 0.6:
            return "Straight Mode dropped just after you lifted."
        return "Straight Mode dropped. The telemetry doesn’t confirm why."

    def _answer_overtake_control(self, _question: str) -> str:
        """Read the configured Overtake button."""
        return WheelControls.answer("overtake") or "The Overtake button mapping is unavailable."

    def _answer_overtake(self, _question: str) -> str:
        """Report game-reported Overtake status."""
        extra = self._car(16, "m_carTelemetry2Data")
        if extra.get("m_2026Regulations") == 1:
            if extra.get("m_overtakeActive") == 1:
                return "Overtake Mode is active."
            if extra.get("m_overtakeAvailable") == 1:
                return ("Overtake is available. It’s off." if extra.get("m_overtakeActive") == 0
                        else "Overtake is available. Activation status is unavailable.")
            if extra.get("m_overtakeAvailable") == 0:
                return "Overtake Mode is unavailable."
        if extra.get("m_2026Regulations") == 0 or (self._session and self._session[0] == 2025):
            mode = self._car(7, "m_carStatusData").get("m_ersDeployMode")
            if mode == 3:
                return "Overtake is active."
            if mode in (0, 1, 2):
                return "Overtake is off. Check the game display for availability."
        return "Live Overtake Mode status is unavailable."

    def _answer_pit_status(self, _question: str) -> str:
        """Report the player pit status."""
        lap = self._car(2, "m_lapData")
        status = lap.get("m_pitStatus")
        location = None
        if status in (0, 1, 2):
            if lap.get("m_driverStatus") == 0:
                location = "garage"
            elif status == 1 and lap.get("m_pitLaneTimerActive"):
                location = "pit lane"
            else:
                location = {0: "on track", 1: "pitting", 2: "pit area"}.get(status)
        return {
            "garage": "You're in the garage.",
            "pitting": "You're pitting.",
            "pit lane": "You're in the pit lane.",
            "pit area": "You're in the pit area.",
            "on track": "You're clear of the pits.",
        }.get(location or "", "Live pit status is unavailable.")

    def _answer_lap(self, question: str) -> str:
        """Report the requested lap time."""
        lap = self._car(2, "m_lapData")
        key = "m_lastLapTimeInMS"
        label = "Last lap"
        if "best" in question or "fastest" in question:
            lap = self._reported_best_lap(self._packet(11, max_age=None))
            key, label = "m_lapTimeInMS", "Your best valid lap"
        elif "current" in question or "what lap" in question:
            if "time" not in question and lap.get("m_currentLapNum"):
                return f"You're on lap {lap.get('m_currentLapNum')}."
            key, label = "m_currentLapTimeInMS", "Current lap time"
        if milliseconds := lap.get(key):
            return f"{label}, {self._spoken_lap_time(milliseconds)}."
        return "That lap time is unavailable."

    def _answer_penalties(self, question: str) -> str:
        """Report current or recent penalties."""
        lap = self._car(2, "m_lapData")
        if "last" in question or "what was" in question:
            player = self._packet(2).get("m_playerCarIndex", 255)
            for timestamp, event in reversed(self._events):
                if self._clock() - timestamp > self.INCIDENT_SECONDS:
                    break
                if player != 255 and event.get("m_eventStringCode") == "PENA" and event.get("vehicleIdx") == player:
                    penalty = PENALTY_TYPE_NAMES.get(event.get("penaltyType"), "Penalty")
                    return f"{penalty}, on lap {event.get('lapNum', '?')}."
            return "No recent penalty event available."
        if "m_penalties" not in lap:
            return "Live penalty data is unavailable."
        parts = []
        for key, label in (("m_penalties", "seconds added"), ("m_numUnservedDriveThroughPens", "drive-throughs due"),
                           ("m_numUnservedStopGoPens", "stop-go penalties due"), ("m_totalWarnings", "warnings")):
            if count := lap.get(key):
                parts.append(f"{count} {label}")
        return ", ".join(parts) + "." if parts else "No penalties or warnings reported."
