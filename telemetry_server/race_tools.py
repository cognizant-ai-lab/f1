"""Read-only race strategist lookups for the current UDP session."""

from collections import deque
from time import monotonic

from common.f1_structs.f1_constants import DRIVER_NAMES
from common.f1_structs.f1_constants import PENALTY_TYPE_NAMES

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

    def __init__(self, clock=monotonic, timing=None):
        self._clock = clock
        self._timing = timing if timing is not None else TimingProcessor()
        self._session = None
        self._packets = {}
        self._lap_histories = {}
        self._fastest_event = None
        self._events = deque(maxlen=64)
        self._last_flashback = None
        self._aero_drop = None
        self._throttle_lift = None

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
            if not 0 <= car < (24 if session[0] == 2026 else 22):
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
                if 0 <= car < (24 if session[0] == 2026 else 22) and 0 < seconds < float("inf"):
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

    def _observe_aero_transition(self, kind, previous, packet, received):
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

    def _packet(self, packet_id, max_age=LIVE_SECONDS):
        entry = self._packets.get(packet_id)
        if entry and (max_age is None or self._clock() - entry[0] <= max_age):
            player = entry[1].get("m_playerCarIndex", 255)
            lap = self._packets.get(2)
            if packet_id in (1, 2, 4) or lap is None or player == lap[1].get("m_playerCarIndex", 255):
                return entry[1]
        return {}

    def _car(self, packet_id, key):
        packet = self._packet(packet_id)
        cars = packet.get(key, [])
        index = packet.get("m_playerCarIndex", 255)
        return cars[index] if 0 <= index < len(cars) else {}

    def coaching_packets(self):
        """Return data fresh enough for a near-term cue."""
        return {kind: self._packet(kind, max_age=age) for kind, age in (
            (1, 2.0), (2, 0.45), (6, 0.35), (7, 0.75), (10, 2.5), (16, 0.75),
        )}

    def straight_mode_approach(self) -> tuple[float, float, float] | None:
        """Return time to the Straight Mode zone, its lap position, and the track length."""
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
        if self._answer_flags("") not in ("No flag reported for your car.", "Green flag."):
            return None
        speed = car_data[player].get("m_speed", 0) / 3.6
        distance = aero.get("m_activeAeroActivationDistance", 0)
        length = session.get("m_trackLength", 0)
        lap_distance = driving.get("m_lapDistance", -1)
        if speed < 25 or not 0 < distance < 1000 or not 0 <= lap_distance < length:
            return None
        age = car.get("m_sessionTime", 0) - extra.get("m_sessionTime", float("-inf"))
        if not -0.25 <= age <= 0.35:
            return None
        return distance / speed - max(0.0, age), (lap_distance + distance) % length, length

    def front_wing_rewind(self) -> bool | None:
        """Check for a destroyed wing in an active session with Flashbacks enabled."""
        session = self._packet(1)
        lap = self._car(2, "m_lapData")
        if (
            session.get("m_recoveryMode") != 1
            or not session.get("m_sessionType")
            or session.get("m_networkGame")
            or session.get("m_isSpectating")
            or lap.get("m_resultStatus") != 2
        ):
            return None

        damage = self._car(10, "m_carDamageData")
        left = damage.get("m_frontLeftWingDamage")
        right = damage.get("m_frontRightWingDamage")
        if left == 100 or right == 100:
            return True
        if left is not None and right is not None:
            return False
        return None

    def _name(self, index):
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
        return f"car slot {index + 1}" if 0 <= index < 24 else "an unidentified car"

    @staticmethod
    def _gap(car, prefix):
        minutes = car.get(f"m_{prefix}MinutesPart")
        millis = car.get(f"m_{prefix}MSPart")
        if minutes is not None and millis is not None and minutes < 255 and millis < 60_000:
            return minutes * 60_000 + millis
        return None

    def leaderboard(self):
        """Return race order by reported position, including car slots above 21."""
        packet = self._packet(2)
        cars = packet.get("m_lapData", [])
        standings = self._timing.get_standings(packet.get("m_playerCarIndex", 255), {2: packet})
        positions = {car.get("m_carPosition"): index for index, car in enumerate(cars)}
        for entry in standings:
            index = entry.get("carIndex")
            if index is None:
                index = positions.get(entry.get("position"))
            if index is None or not 0 <= index < len(cars):
                continue
            entry.update(driver=self._name(index), gapAheadMs=self._gap(cars[index], "deltaToCarInFront"),
                         gapToLeaderMs=self._gap(cars[index], "deltaToRaceLeader"))
        return [entry for entry in standings if "driver" in entry]

    def fastest_lap(self) -> dict | None:
        """Return the quickest valid lap reported in the current session."""
        if not (self._packet(2) or self._packet(1)):
            return None
        candidates = []
        if self._fastest_event is not None:
            candidates.append(self._fastest_event)
        for car, history in self._lap_histories.items():
            for lap in history.get("m_lapHistoryData", [])[:history.get("m_numLaps", 0)]:
                milliseconds = lap.get("m_lapTimeInMS", 0)
                if milliseconds > 0 and lap.get("m_lapValidBitFlags", 0) & 1:
                    candidates.append((milliseconds, car))
        if not candidates:
            return None
        milliseconds, car = min(candidates)
        return {"driver": self._name(car), "lapTimeMs": milliseconds}

    def live_leaderboard_report(self) -> dict:
        standings = self.leaderboard()
        fields = ("position", "driver", "isPlayer", "currentLap", "gapAheadMs", "gapToLeaderMs")
        rows = [{field: car[field] for field in fields} for car in standings]
        fastest = self.fastest_lap()
        if not rows and not fastest:
            return {"status": "unavailable"}
        result: dict[str, object] = {"status": "ok", "standings": rows}
        if fastest:
            result["fastestLap"] = fastest
        return result

    def nearby(self):
        """Use adjacent race positions and each trailing car's own UDP gap."""
        board = self.leaderboard()
        player = next((car for car in board if car["isPlayer"]), None)
        if player is None:
            return {}
        positions = {car["position"]: car for car in board}
        return {"player": player, "ahead": positions.get(player["position"] - 1),
                "behind": positions.get(player["position"] + 1)}

    def lookup(self, topic: str, question: str) -> str | None:
        """Read a specific telemetry or wheel topic."""
        if topic == "wheel":
            return WheelControls.answer(question)
        if topic in self.TELEMETRY_TOPICS:
            return getattr(self, f"_answer_{topic}")(question.lower().replace("’", "'"))
        return None

    def telemetry_report(self, topic: str, question: str, allowed_topics: frozenset[str] | None = None) -> dict:
        """Return the live reading for a topic available to the caller."""
        if allowed_topics is not None and topic not in allowed_topics:
            return {"status": "topic_unavailable"}
        if answer := self.lookup(topic, question):
            return {"status": "ok", "answer": answer}
        return {"status": "unavailable"}

    @staticmethod
    def _spoken_lap_time(milliseconds: int) -> str:
        minutes, remainder = divmod(milliseconds, 60_000)
        prefix = f"{minutes} minute{'s' if minutes != 1 else ''} " if minutes else ""
        return f"{prefix}{remainder / 1000:.3f} seconds"

    def _answer_nearby(self, question):
        nearby = self.nearby()
        if not nearby:
            return "Nearby driver data is unavailable."
        player = nearby["player"]
        if "leader" in question:
            if player["position"] == 1:
                return "You're leading."
            gap = player["gapToLeaderMs"]
            return f"You're {gap / 1000:.1f} seconds off the lead." if gap else "Gap to the leader is unavailable."
        directions = ("ahead", "behind")
        if "ahead" in question and "behind" not in question:
            directions = ("ahead",)
        elif "behind" in question and "ahead" not in question:
            directions = ("behind",)
        parts = []
        for direction in directions:
            driver = nearby[direction]
            if driver:
                gap = player["gapAheadMs"] if direction == "ahead" else driver["gapAheadMs"]
                timing = f"{gap / 1000:.1f} seconds" if gap else "gap unavailable"
                parts.append(f"{driver['driver']} {direction}, {timing}.")
            elif direction == "ahead" and player["position"] == 1:
                parts.append("You're leading.")
            else:
                parts.append(f"No car reported directly {direction}.")
        return " ".join(parts)

    def _answer_incident(self, _question):
        for timestamp, event in reversed(self._events):
            if self._clock() - timestamp > self.INCIDENT_SECONDS:
                break
            code = event["m_eventStringCode"]
            if code == "COLL":
                first, second = (self._name(event.get(key, 255)) for key in ("vehicle1Idx", "vehicle2Idx"))
                return f"Contact reported between {first} and {second}."
            if code == "RTMT" and event.get("reason") in (1, 3, 8):
                return f"{self._name(event.get('vehicleIdx', 255))} retired."
        if not self._packet(1) and not self._packet(2):
            return "Live incident data is unavailable."
        return "No recent collision or retirement reported."

    def _answer_flags(self, _question):
        session = self._packet(1)
        for timestamp, event in reversed(self._events):
            code = event["m_eventStringCode"]
            if code == "LGOT":
                break
            if code in {"RDFL", "CHQF"} and (session or self._clock() - timestamp <= self.LIVE_SECONDS):
                return "Red flag." if code == "RDFL" else "Chequered flag."
            if self._clock() - timestamp > self.LIVE_SECONDS:
                continue
            if event["m_eventStringCode"] == "SCAR" and event.get("eventType") in (0, 1):
                if event.get("safetyCarType") in (1, 2):
                    return "Safety car." if event["safetyCarType"] == 1 else "Virtual safety car."
            if event["m_eventStringCode"] == "SCAR" and event.get("eventType") in (2, 3):
                break
        safety = {1: "Safety car.", 2: "Virtual safety car.", 3: "Formation lap."}
        if session.get("m_safetyCarStatus") in safety:
            return safety[session["m_safetyCarStatus"]]
        flag = self._car(7, "m_carStatusData").get("m_vehicleFIAFlags")
        return {0: "No flag reported for your car.", 1: "Green flag.", 2: "Blue flag.",
                3: "Yellow flag."}.get(flag, "Live flag data is unavailable.")

    def _answer_aero(self, _question):
        extra = self._car(16, "m_carTelemetry2Data")
        if extra.get("m_2026Regulations") == 1:
            if extra.get("m_activeAeroMode") == 1:
                return "Active aero is in straight mode."
            return {0: "Straight Mode is unavailable.", 1: "Straight Mode is available."}.get(
                extra.get("m_activeAeroAvailable"), "Live Straight Mode availability is unavailable.",
            )
        if self._session and self._session[0] == 2026 and extra.get("m_2026Regulations") != 0:
            return "Live aero data is unavailable."
        if self._car(6, "m_carTelemetryData").get("m_drs") == 1:
            return "DRS is open."
        allowed = self._car(7, "m_carStatusData").get("m_drsAllowed")
        return {0: "DRS is unavailable.", 1: "DRS is available."}.get(
            allowed, "Live DRS data is unavailable.",
        )

    def _answer_aero_control(self, _question):
        return WheelControls.answer("straight mode") or "The aero button mapping is unavailable."

    def _answer_aero_change(self, _question):
        if self._car(16, "m_carTelemetry2Data").get("m_2026Regulations") != 1 or not self._aero_drop:
            return "I don’t have a recent Straight Mode change to explain."
        player, when, received = self._aero_drop
        if self._clock() - received > 10 or self._packet(16).get("m_playerCarIndex") != player:
            return "I don’t have a recent Straight Mode change to explain."
        lift = self._throttle_lift
        if lift and lift[0] == player and 0 <= when - lift[1] <= 0.6:
            return "Straight Mode dropped just after you lifted."
        return "Straight Mode dropped. The telemetry doesn’t confirm why."

    def _answer_overtake_control(self, _question):
        return WheelControls.answer("overtake") or "The Overtake button mapping is unavailable."

    def _answer_overtake(self, _question):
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

    def _answer_pit_status(self, _question):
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
        }.get(location, "Live pit status is unavailable.")

    def _answer_lap(self, question):
        lap = self._car(2, "m_lapData")
        key = "m_lastLapTimeInMS"
        label = "Last lap"
        if "best" in question or "fastest" in question:
            history = self._packet(11, max_age=None)
            best = history.get("m_bestLapTimeLapNum", 0)
            laps = history.get("m_lapHistoryData", [])
            lap = laps[best - 1] if 1 <= best <= min(history.get("m_numLaps", 0), len(laps)) else {}
            if not lap.get("m_lapValidBitFlags", 0) & 1:
                lap = {}
            key, label = "m_lapTimeInMS", "Your best valid lap"
        elif "current" in question or "what lap" in question:
            if "time" not in question and lap.get("m_currentLapNum"):
                return f"You're on lap {lap['m_currentLapNum']}."
            key, label = "m_currentLapTimeInMS", "Current lap time"
        if milliseconds := lap.get(key):
            return f"{label}, {self._spoken_lap_time(milliseconds)}."
        return "That lap time is unavailable."

    def _answer_penalties(self, question):
        lap = self._car(2, "m_lapData")
        if "last" in question or "what was" in question:
            player = self._packet(2).get("m_playerCarIndex", 255)
            for timestamp, event in reversed(self._events):
                if self._clock() - timestamp > self.INCIDENT_SECONDS:
                    break
                if player != 255 and event["m_eventStringCode"] == "PENA" and event.get("vehicleIdx") == player:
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
