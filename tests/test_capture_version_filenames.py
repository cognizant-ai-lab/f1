"""Versioned capture names and session boundaries."""

import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common.f1_capture.binary_reader import BinaryReader
from common.f1_capture.capture_session import CaptureSession


class TestCaptureVersionFilenames(unittest.TestCase):
    """Check how capture files are named and divided by session."""

    @staticmethod
    def _packet(year: int, uid: int, packet_id: int) -> bytes:
        """Build the header that the recorder uses to name a capture."""
        return struct.pack("<HBBBBBQfIIBB", year, year % 100, 1, 0, 1,
                           packet_id, uid, 0.0, 0, 0, 0, 255)

    def test_different_packet_formats_and_same_second_sessions(self) -> None:
        """Save separate captures for each session and UDP format."""
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            state = {1: {"m_trackId": 0, "m_sessionType": 1}}
            session = CaptureSession(output_dir=output, state=state)
            with patch("common.f1_capture.capture_session.time.strftime", return_value="20261223_120000"):
                for year, uid in ((2025, 1), (2026, 1), (2025, 2)):
                    session.process(self._packet(year, uid, 1), decode=False)
                session.close()
            files = sorted(output.glob("*.f1bin"))
            self.assertEqual(len(files), 3)
            self.assertEqual(sum(path.name.startswith("f1_25_") for path in files), 2)
            self.assertEqual(sum(path.name.startswith("f1_26_") for path in files), 1)
            for path in files:
                frames = list(BinaryReader(path))
                self.assertEqual(len(frames), 1)
                self.assertEqual(struct.unpack_from("<H", frames[0][1])[0],
                                 2025 if path.name.startswith("f1_25_") else 2026)


if __name__ == "__main__":
    unittest.main()
