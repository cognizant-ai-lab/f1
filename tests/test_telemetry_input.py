"""Tests for the live telemetry reader."""

import asyncio
from struct import error as StructError
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

from telemetry_server.server.telemetry_input import TelemetryInput
from telemetry_server.telemetry_server import TelemetryServer


class TestTelemetryInput(IsolatedAsyncioTestCase):
    """Check that decode errors do not stop live telemetry."""

    async def test_udp_reader_continues_after_decode_errors(self) -> None:
        """Skip failed decodes and store the next decoded packet."""
        server = Mock()
        server.adapter.session_uid = 0
        decoded = {"m_packetId": 0}
        with (
            patch("telemetry_server.server.telemetry_input.UdpListener") as listener_class,
            patch("telemetry_server.server.telemetry_input.PacketDecoder") as decoder_class,
        ):
            listener = listener_class.return_value
            listener.start = AsyncMock()
            listener.queue.get = AsyncMock(side_effect=(b"first", b"second", b"third", asyncio.CancelledError()))
            decoder_class.return_value.decode.side_effect = (
                StructError("invalid length"), KeyError("unsupported format"), decoded,
            )

            with (
                patch("common.f1_decoder.packet_decode_warning.monotonic", return_value=10.0),
                self.assertLogs("telemetry_server.server.telemetry_input", level="WARNING") as logs,
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await TelemetryInput(server).udp_reader(capture=False)

            self.assertEqual(len(logs.records), 1)
            self.assertIn("5 bytes, format", logs.records[0].getMessage())
            server.store_packet.assert_called_once_with(0, decoded)
            listener.stop.assert_called_once_with()

    def test_session_history_uses_the_packet_format_car_limit(self) -> None:
        """Store both extra 2026 slots and reject indices outside each format's limit."""
        server = TelemetryServer()
        for packet_format, index in ((2025, 21), (2025, 22), (2026, 22), (2026, 23), (2026, 24)):
            server.store_packet(11, {"m_packetFormat": packet_format, "m_carIdx": index})
            if (packet_format, index) == (2025, 22):
                self.assertNotIn(index, server.session_histories)
        self.assertEqual(list(server.session_histories), [21, 22, 23])
