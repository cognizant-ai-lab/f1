"""Tests for the F1 25 and 2026 Season Pack packet decoder."""

import struct
import unittest
from pathlib import Path

from common.f1_capture.binary_reader import BinaryReader
from common.f1_decoder.packet_decoder import PacketDecoder

from telemetry_server.telemetry_state_adapter import TelemetryStateAdapter


class TestPacketDecoder2026(unittest.TestCase):
    """Check the F1 25 and 2026 Season Pack wire formats."""

    @staticmethod
    def _datagram(fmt: int, packet_id: int, size: int, player_index: int) -> bytearray:
        """Build a datagram with the given header fields."""
        data = bytearray(size)
        struct.pack_into("<H", data, 0, fmt)
        data[6] = packet_id
        data[27] = player_index
        return data

    def setUp(self) -> None:
        """Create a decoder for each test."""
        self.decoder = PacketDecoder()

    def test_official_2026_packet_sizes(self) -> None:
        """Check that each F1 26 packet has the expected size."""
        sizes = (
            1325, 926, 1399, 45, 1470, 1233, 1448, 1445, 1134,
            1062, 1133, 1460, 231, 273, 104, 1231, 269,
        )
        for packet_id, size in enumerate(sizes):
            with self.subTest(packet_id=packet_id):
                data = self._datagram(2026, packet_id, size, 23)
                self.assertEqual(self.decoder.decode(bytes(data))["m_packetId"], packet_id)
                with self.assertRaises(struct.error):
                    self.decoder.decode(bytes(data[:-1]))

    def test_last_car_uses_2026_offsets_and_fields(self) -> None:
        """Decode the last car slot and its 2026 telemetry fields."""
        telemetry = self._datagram(2026, 6, 1448, 23)
        telemetry[29 + 23 * 59 + 38] = 105  # m_engineTemperature
        status = self._datagram(2026, 7, 1445, 23)
        status[29 + 23 * 59 + 41] = 3  # m_ersDeployMode
        # m_ersHarvestLimitPerLap is a float after the harvested energy fields.
        struct.pack_into("<f", status, 29 + 23 * 59 + 50, 8_000_000)
        extra = self._datagram(2026, 16, 269, 23)
        # Car Telemetry 2 contains one 10-byte record per car.
        struct.pack_into("<BBHBBHBB", extra, 29 + 23 * 10, 1, 1, 70, 1, 1, 0, 1, 0)
        participants = self._datagram(2026, 4, 1470, 23)
        # m_teamId is a uint16 after the driver and network IDs.
        struct.pack_into("<H", participants, 30 + 23 * 60 + 5, 486)

        state = {
            packet[6]: self.decoder.decode(bytes(packet))
            for packet in (telemetry, status, extra, participants)
        }
        adapter = TelemetryStateAdapter(state)
        self.assertEqual(state[4]["m_participants"][23]["m_teamId"], 486)
        self.assertEqual(adapter.get_power_unit()["engineTemp"], 105)
        self.assertEqual(state[7]["m_carStatusData"][23]["m_ersDeployMode"], 3)
        self.assertEqual(state[7]["m_carStatusData"][23]["m_ersHarvestLimitPerLap"], 8_000_000)
        self.assertEqual(adapter.get_aero()["activeAeroActivationDistance"], 70)
        self.assertTrue(adapter.get_aero()["overtakeActive"])

    def test_aero_ignores_incompatible_packet_16(self) -> None:
        """Keep Active Aero and Overtake out of mismatched sessions or regulations."""
        for packet_format, session_uid, regulations in ((2026, 43, 1), (2026, 42, 0), (2025, 42, 1)):
            with self.subTest(packet_format=packet_format, session_uid=session_uid, regulations=regulations):
                state: dict[int, dict] = {
                    6: {"m_packetFormat": packet_format, "m_sessionUID": 42, "m_playerCarIndex": 0},
                    16: {"m_sessionUID": session_uid, "m_carTelemetry2Data": [{"m_2026Regulations": regulations}]},
                }
                aero = TelemetryStateAdapter(state).get_aero()
                self.assertNotIn("activeAeroMode", aero)
                self.assertNotIn("overtakeActive", aero)

    def test_remaining_event_details_are_decoded(self) -> None:
        """Read each supported event's data from its union member."""
        cases = (
            (b"DRSD", "reason"),
            (b"DTSV", "vehicleIdx"),
            (b"RCWN", "vehicleIdx"),
            (b"SGSV", "vehicleIdx"),
            (b"SPTP", "vehicleIdx"),
            (b"STLG", "numLights"),
            (b"TMPT", "vehicleIdx"),
        )
        for code, field in cases:
            with self.subTest(event=code):
                event = self._datagram(2026, 3, 45, 0)
                struct.pack_into("<4sB", event, 29, code, 2)
                self.assertEqual(self.decoder.decode(bytes(event)).get(field), 2)

    def test_2025_uses_its_original_layout(self) -> None:
        """Check that F1 25 keeps its original car count and fields."""
        telemetry = self._datagram(2025, 6, 1352, 21)
        struct.pack_into("<H", telemetry, 29 + 21 * 60 + 38, 105)  # m_engineTemperature
        status = self._datagram(2025, 7, 1239, 21)
        status[29 + 21 * 55 + 41] = 3  # m_ersDeployMode
        state = {6: self.decoder.decode(bytes(telemetry)), 7: self.decoder.decode(bytes(status))}
        power_unit = TelemetryStateAdapter(state).get_power_unit()
        self.assertEqual(len(state[6]["m_carTelemetryData"]), 22)
        self.assertEqual(power_unit["engineTemp"], 105)
        self.assertEqual(state[7]["m_carStatusData"][21]["m_ersDeployMode"], 3)

    def test_recorded_2025_packets_decode(self) -> None:
        """Decode real F1 25 race packets from cognizant-ai-lab/f1 PR #82."""
        capture = Path(__file__).with_name("fixtures") / "real_2025_packets.f1bin"
        packets = [self.decoder.decode(datagram) for _, datagram in BinaryReader(capture)]
        expected_ids = (0, 1, 2, 3, 4, 5, 6, 7, 10, 11, 12, 13, 15)

        self.assertCountEqual((packet.get("m_packetId") for packet in packets), expected_ids)
        self.assertEqual({packet.get("m_packetFormat") for packet in packets}, {2025})
        state = {packet.get("m_packetId", -1): packet for packet in packets}
        self.assertEqual(TelemetryStateAdapter(state).get_power_unit().get("engineTemp"), 110)

    def test_2025_packet_sizes(self) -> None:
        """Check that each F1 25 packet has the expected size."""
        sizes = (1349, 753, 1285, 45, 1284, 1133, 1352, 1239,
                 1042, 954, 1041, 1460, 231, 273, 101, 1131)
        for packet_id, size in enumerate(sizes):
            with self.subTest(packet_id=packet_id):
                data = self._datagram(2025, packet_id, size, 21)
                result = self.decoder.decode(bytes(data))
                self.assertEqual(result["m_packetId"], packet_id)
                with self.assertRaises(struct.error):
                    self.decoder.decode(bytes(data[:-1]))

    def test_event_unions_and_edition_specific_collision_severity(self) -> None:
        """Decode event fields and check collision severity by edition."""
        for year, player in ((2025, 21), (2026, 23)):
            with self.subTest(year=year):
                event = self._datagram(year, 3, 45, player)
                struct.pack_into("<4sBBB", event, 29, b"COLL", 2, player, 2)
                collision = self.decoder.decode(bytes(event))
                self.assertEqual(collision["vehicle1Idx"], 2)
                self.assertEqual(collision["vehicle2Idx"], player)
                self.assertEqual(collision.get("severity"), 2 if year == 2026 else None)
                struct.pack_into("<4sBBBBBBB", event, 29, b"PENA", 4, 2, player, 2, 5, 3, 0)
                penalty = self.decoder.decode(bytes(event))
                self.assertEqual((penalty["vehicleIdx"], penalty["time"], penalty["lapNum"]), (player, 5, 3))
                struct.pack_into("<4sI", event, 29, b"BUTN", 0b100)
                self.assertEqual(self.decoder.decode(bytes(event))["buttonStatus"], 4)
                struct.pack_into("<4sIf", event, 29, b"FLBK", 100, 13.5)
                flashback = self.decoder.decode(bytes(event))
                self.assertEqual(flashback["flashbackFrameIdentifier"], 100)
                self.assertAlmostEqual(flashback["flashbackSessionTime"], 13.5)

    def test_unknown_edition_is_rejected(self) -> None:
        """Reject packets with an unsupported UDP format."""
        with self.assertRaises(KeyError):
            self.decoder.decode(bytes(self._datagram(2024, 2, 1285, 0)))
