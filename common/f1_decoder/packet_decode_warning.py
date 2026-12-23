"""Rate-limit reports of undecodable F1 UDP packets."""

import logging
from time import monotonic


class PacketDecodeWarning:
    """Log the first decode failure in each five-second window."""

    def __init__(self, logger: logging.Logger) -> None:
        """Set the logger for a single telemetry input."""
        self._logger = logger
        self._next_report = 0.0

    def report(self, datagram: bytes, error: Exception) -> None:
        """Report the length, advertised format, and decode error."""
        now = monotonic()
        if now < self._next_report:
            return
        self._next_report = now + 5.0
        packet_format = int.from_bytes(datagram[:2], "little") if len(datagram) >= 2 else "unknown"
        self._logger.warning(
            "Skipping undecodable F1 UDP packet (%d bytes, format %s)",
            len(datagram),
            packet_format,
            exc_info=error,
        )
