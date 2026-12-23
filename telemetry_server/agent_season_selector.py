"""Select an agent network from the player's telemetry."""

class AgentSeasonSelector:
    """Track the active car and its reported regulations."""

    def __init__(self) -> None:
        self.identity: tuple[int, int, int] | None = None
        self._season: int | None = None

    @property
    def season(self) -> int | None:
        """Return the last valid selection for the current car."""
        return self._season

    def observe(self, packet_id: int, packet: dict) -> None:
        """Update the selection from an accepted packet."""
        packet_format = packet.get("m_packetFormat")
        uid = packet.get("m_sessionUID")
        player = packet.get("m_playerCarIndex")
        if packet_format not in (2025, 2026) or uid is None or not isinstance(player, int) or player == 255:
            return
        identity = (packet_format, uid, player)
        if identity != self.identity:
            self.identity = identity
            # The 2025 format does not report a car's 2026 regulations.
            # Keep the existing 2025 network for legacy-format compatibility.
            self._season = 2025 if packet_format == 2025 else None
        if packet_format != 2026 or packet_id != 16:
            return
        cars = packet.get("m_carTelemetry2Data", [])
        if not 0 <= player < len(cars):
            self._season = None
            return
        self._season = {0: 2025, 1: 2026}.get(cars[player].get("m_2026Regulations"))
