"""Plan timed DRS, Straight Mode, and Overtake calls."""

from collections.abc import Iterator
from time import monotonic

from telemetry_server.deployment_cue import DeploymentCue


class DeploymentCoach:
    """Find upcoming deployment lines and track the current cue."""

    STRAIGHT_MODE_KINDS = {"straight", "straight_overtake"}
    OVERTAKE_KINDS = {"overtake", "straight_overtake"}
    MIN_LEAD = 5.0
    MAX_LEAD = 5.5
    RADIO_DELAY = 4.0

    def __init__(self) -> None:
        """Start without an active cue or any announced zones."""
        self._cue: DeploymentCue | None = None
        self._reply: str | None = None
        self._announced: list[float] = []
        self._lap: int | None = None
        self._last_call = float("-inf")

    def reset(self) -> None:
        """Clear timing and zone history at a session change or flashback."""
        self.cancel()
        self._announced.clear()
        self._lap = None
        self._last_call = float("-inf")

    def cancel(self) -> None:
        """Remove the active cue and invalidate its radio playback."""
        self._cue = None
        self._reply = None

    def has_active_cue(self) -> bool:
        """Check whether a cue can still receive telemetry updates."""
        return self._cue is not None and monotonic() < self._cue.expires

    def can_start(self, cue: DeploymentCue) -> bool:
        """Check whether this cue still has time to start playing."""
        return self._cue is cue and monotonic() < cue.expires - 0.35

    def driver_countdown(self, cue: DeploymentCue) -> int:
        """Estimate the seconds left when the driver hears the call."""
        return max(0, round(cue.expires - monotonic() - self.RADIO_DELAY))

    def set_reply(self, cue: DeploymentCue, text: str) -> bool:
        """Show the Strategy Engineer reply while its cue is current."""
        if not self.can_start(cue):
            return False
        self._reply = text
        return True

    def visible(self) -> dict[str, str | int | float] | None:
        """Return the Strategy Engineer reply and its time left for the dashboard."""
        cue = self._cue
        now = monotonic()
        if cue is not None and self._reply and now < cue.expires:
            return {"id": cue.expires, "text": self._reply, "remainingMs": round((cue.expires - now) * 1000)}
        return None

    def update(self, packets: dict[int, dict], *, announce: bool, playback_speed: float) -> DeploymentCue | None:
        """Refresh the current cue or find a new deployment line in range."""
        approaches = self._approaches(packets, playback_speed)
        if approaches is None:
            self.cancel()
            return None
        candidates, lap_number, length = approaches
        if lap_number != self._lap:
            self._lap = lap_number
            self._announced.clear()

        now = monotonic()
        cue = self._cue
        if cue and (now >= cue.expires or not any(
            kind == cue.kind and text == cue.text and self._near(target, cue.target, length)
            for _, kind, target, text in candidates
        )):
            self.cancel()
        if not announce or self._cue:
            return None

        for seconds, kind, target, text in sorted(candidates):
            if kind not in self.STRAIGHT_MODE_KINDS and now - self._last_call < self.MIN_LEAD:
                continue
            if seconds < self.MIN_LEAD or any(self._near(target, previous, length) for previous in self._announced):
                continue
            self._announced.append(target)
            self._last_call = now
            self._cue = DeploymentCue(kind, target, text, now + seconds)
            return self._cue
        return None

    def _approaches(
        self, packets: dict[int, dict], playback_speed: float,
    ) -> tuple[list[tuple[float, str, float, str]], int | None, float] | None:
        """Find eligible lines and measure their lead time in playback seconds."""
        session = packets.get(1, {})
        if (not session.get("m_sessionType") or session.get("m_gamePaused") or session.get("m_isSpectating")
                or session.get("m_safetyCarStatus") != 0 or session.get("m_weather") not in (0, 1, 2)):
            return None
        lap = self._player(packets.get(2, {}), "m_lapData")
        if (lap.get("m_resultStatus") != 2 or lap.get("m_pitStatus") != 0 or lap.get("m_driverStatus") not in (1, 4)
                or self._player(packets.get(7, {}), "m_carStatusData").get("m_vehicleFIAFlags") not in (0, 1)):
            return None
        telemetry = packets.get(6, {})
        extra = self._player(packets.get(16, {}), "m_carTelemetry2Data")
        if extra.get("m_drivingWrongWay"):
            return None
        if telemetry.get("m_packetFormat") == 2026 and extra.get("m_2026Regulations") not in (0, 1):
            return None
        distance, length = lap.get("m_lapDistance", -1), session.get("m_trackLength", 0)
        speed = self._player(telemetry, "m_carTelemetryData").get("m_speed", 0) / 3.6
        if not (0 <= distance < length and speed >= 25):
            return None

        candidates = []
        for kind, ahead, text in self._candidates(packets, session, distance, length):
            # Audio continues to run at normal speed during replay.
            seconds = ahead / (speed * playback_speed)
            if 0 < seconds <= self.MAX_LEAD and self._zones_clear(session, distance, ahead, length):
                candidates.append((seconds, kind, (distance + ahead) % length, text))
        return candidates, lap.get("m_currentLapNum"), length

    @staticmethod
    def _player(packet: dict, field: str) -> dict:
        """Read the player's data from a decoded car packet."""
        player = packet.get("m_playerCarIndex", 255)
        cars = packet.get(field, [])
        return cars[player] if 0 <= player < len(cars) else {}

    @staticmethod
    def _near(first: float, second: float, length: float) -> bool:
        """Match two reported positions for the same zone across the lap boundary."""
        difference = abs(first - second)
        return min(difference, length - difference) < 50

    @staticmethod
    def _zones_clear(session: dict, distance: float, ahead: float, length: float) -> bool:
        """Check the marshal zones between the car and the activation line."""
        position = distance / length
        zones = sorted(
            (zone.get("m_zoneStart", 0), zone.get("m_zoneFlag", -1))
            for zone in session.get("m_marshalZones", [])[:session.get("m_numMarshalZones", 0)]
        )
        if not zones:
            return True
        current = next((flag for start, flag in reversed(zones) if start <= position), zones[-1][1])
        return current in (0, 1) and all(
            flag in (0, 1) or (start - position) % 1 * length > ahead for start, flag in zones
        )

    @classmethod
    def _candidates(
        cls, packets: dict[int, dict], session: dict, distance: float, length: float,
    ) -> Iterator[tuple[str, float, str]]:
        """Find deployment lines from the telemetry for the current car."""
        extra = cls._player(packets.get(16, {}), "m_carTelemetry2Data")
        modern = extra.get("m_2026Regulations") == 1
        if modern:
            aero_distance = extra.get("m_activeAeroActivationDistance", 0)
            aero_mode = extra.get("m_activeAeroMode")
        else:
            aero_distance = cls._player(packets.get(7, {}), "m_carStatusData").get("m_drsActivationDistance", 0)
            aero_mode = cls._player(packets.get(6, {}), "m_carTelemetryData").get("m_drs")
        if aero_mode == 1 and (end_cue := cls._aero_end(session, modern, distance, length)):
            yield end_cue

        damage = cls._player(packets.get(10, {}), "m_carDamageData")
        manual_aero = session.get("m_DRSAssist") == 0 and damage.get("m_drsFault") == 0
        aero_ahead = aero_mode == 0 and manual_aero and 0 < aero_distance < 1000
        overtake = extra.get("m_overtakeActivationDistance", 0)
        if modern and extra.get("m_overtakeActive") == 0 and overtake > 0:
            if aero_ahead and abs(aero_distance - overtake) <= 35:
                yield "straight_overtake", aero_distance, "Straight Mode activation line and Overtake line ahead."
                return
            yield "overtake", overtake, "Overtake line ahead."
        if aero_ahead:
            if modern:
                yield "straight", aero_distance, "Straight Mode activation line ahead."
            else:
                yield "drs", aero_distance, "DRS activation line ahead."

    @classmethod
    def _aero_end(cls, session: dict, modern: bool, distance: float, length: float) -> tuple[str, float, str] | None:
        """Find the end of the aero zone that contains the player."""
        position = distance / length
        for start, end in cls._aero_zones(session, modern):
            if (position - start) % 1 < (end - start) % 1:
                text = "Straight Mode zone ends ahead." if modern else "DRS zone ends ahead."
                return ("aero_end" if modern else "drs_end"), (end - position) % 1 * length, text
        return None

    @staticmethod
    def _aero_zones(session: dict, modern: bool) -> list[tuple[float, float]]:
        """Read the valid aero zone boundaries for the current car."""
        suffix = "Partial" if session.get("m_activeAeroTrackStatus") == 1 else "Full"
        zones, count = ((f"m_activeAeroZones{suffix}", f"m_numActiveAeroZones{suffix}") if modern
                        else ("m_drsZones", "m_numDRSZones"))
        return [(start, end) for zone in session.get(zones, [])[:session.get(count, 0)]
                if 0 <= (start := zone.get("m_zoneStart", -1)) < 1
                and 0 <= (end := zone.get("m_zoneEnd", -1)) <= 1 and start != end]
