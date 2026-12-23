"""
Orchestrates live telemetry capture: receives UDP packets, decodes them,
maintains latest state for live viewers, and writes to .f1bin at the configured Hz.

High-frequency packets (Motion, LapData, Telemetry, Status, MotionEx) are
gated by the capture Hz setting. All other packets (Session, Events, Participants,
Damage, etc.) are always captured since they carry infrequent state changes.

Usage:
    session = CaptureSession(hz=20, output_dir=Path("data"))
    await session.run()   # blocks until stopped
"""

import asyncio
import time
from pathlib import Path

from common.f1_capture.binary_writer import BinaryWriter
from common.f1_capture.udp_listener import UdpListener
from common.f1_decoder.packet_decoder import PacketDecoder
from common.f1_structs.f1_constants import SESSION_TYPE_NAMES
from common.f1_structs.f1_constants import TRACK_NAMES


# Packets sent every frame (up to 60Hz) — gate these by capture Hz
HIGH_FREQUENCY_PACKET_IDS = {0, 2, 6, 7, 13, 16}  # Motion, LapData, Telemetry, Status, MotionEx, Active Aero/Overtake

# All other packet IDs are always captured (Session, Event, Participants, Setups,
# FinalClassification, LobbyInfo, Damage, SessionHistory, TyreSets, TimeTrial, LapPositions)


class CaptureSession:
    """Manages a live capture session with frequency-gated binary writing."""

    def __init__(
        self,
        hz: int = 10,
        port: int = 20777,
        output_dir: Path = Path("data"),
        capture: bool = True,
        state: dict[int, dict] | None = None,
    ):
        """Initialize the capture session.

        Args:
            hz: Capture frequency for high-frequency packets (e.g., 10, 20, 60).
            port: UDP port to listen on.
            output_dir: Directory for .f1bin output files.
            capture: Whether to write .f1bin files. False for view-only mode.
            state: Optional shared state dict. If provided, the caller owns it
                   and CaptureSession will not clear it on session changes.
        """
        self.hz = hz
        self._capture = capture
        self._output_dir = output_dir
        self._port = port
        self._decoder = PacketDecoder()
        self._writer: BinaryWriter | None = None
        self._running = False

        # Frequency gate: minimum interval between high-frequency captures (per packet type)
        self._min_interval_ns = int(1e9 / hz) if hz > 0 else 0
        self._last_capture_ns: dict[int, int] = {}

        # Latest decoded state per packet type (always updated, regardless of Hz)
        self._owns_state = state is None
        self.state: dict[int, dict] = state if state is not None else {}

        # Session tracking
        self._current_session_uid: int | None = None
        self._current_packet_format: int | None = None
        self._capture_ts: str = ""  # timestamp string for the current capture file
        self._file_renamed: bool = False

        # Stats
        self.packets_received: int = 0
        self.packets_captured: int = 0

    async def run(self) -> None:
        """Start listening and processing packets. Blocks until stop() is called."""
        listener = UdpListener(port=self._port)
        await listener.start()
        self._running = True

        try:
            while self._running:
                try:
                    datagram = await asyncio.wait_for(
                        listener.queue.get(), timeout=0.5
                    )
                except asyncio.TimeoutError:
                    continue
                self.process(datagram)
        finally:
            listener.stop()
            self.close()

    def stop(self) -> None:
        """Signal the session to stop."""
        self._running = False

    def close(self) -> None:
        """Close the current capture file, if any."""
        if self._writer is not None:
            self._writer.close()
            print(f"[CaptureSession] closed capture file: {self._writer.path}")

    def process(self, datagram: bytes, decode: bool = True) -> None:
        """Process one raw UDP datagram.

        Args:
            datagram: Raw UDP payload bytes.
            decode: Whether to decode the packet and update state. Set to False
                    when the caller already handles decoding into the shared state.
        """
        if len(datagram) < 29:
            return  # Too short to contain a header

        self.packets_received += 1

        # Decode header to get packet_id and session_uid
        header = self._decoder.decode_header(datagram)
        packet_id = header["m_packetId"]
        session_uid = header["m_sessionUID"]
        packet_format = header["m_packetFormat"]

        # Detect session change — open a new capture file
        if (session_uid, packet_format) != (self._current_session_uid, self._current_packet_format):
            self._on_session_change(session_uid, packet_format)

        # Decode and update state (skip if caller already handles this)
        if decode:
            try:
                self.state[packet_id] = self._decoder.decode(datagram)
            except (KeyError, Exception):
                pass  # Unknown packet type or decode error — skip

        # Rename capture file once we know the track and session type
        if packet_id == 1 and not self._file_renamed and self._writer is not None:
            self._rename_capture_file(self.state.get(1, {}))

        # Decide whether to write this packet to the capture file
        if not self._capture or self._writer is None:
            return

        now_ns = time.time_ns()

        if packet_id in HIGH_FREQUENCY_PACKET_IDS:
            # Gate high-frequency packets by the capture Hz (per packet type)
            last_ns = self._last_capture_ns.get(packet_id, 0)
            elapsed = now_ns - last_ns
            if elapsed < self._min_interval_ns:
                return
            self._last_capture_ns[packet_id] = now_ns

        self._writer.write(datagram, timestamp_ns=now_ns)
        self.packets_captured += 1

    def _on_session_change(self, session_uid: int, packet_format: int) -> None:
        """Handle a new session UID — close old file, open new one."""
        if self._writer is not None:
            self._writer.close()
            print(f"[CaptureSession] closed: {self._writer.path}")

        self._current_session_uid = session_uid
        self._current_packet_format = packet_format
        self._last_capture_ns.clear()
        self._file_renamed = False
        if self._owns_state:
            self.state.clear()

        if self._capture:
            self._capture_ts = time.strftime("%Y%m%d_%H%M%S")
            path = self._available_path(f"{self._capture_prefix()}_capturing_{self._capture_ts}")
            self._writer = BinaryWriter(path)
            self._writer.open()
            print(f"[CaptureSession] capturing to: {path}")

    def _rename_capture_file(self, session_data: dict) -> None:
        """Rename the capture file to include track and session type."""
        track_id = session_data.get("m_trackId", -1)
        session_type = session_data.get("m_sessionType", 0)

        track = TRACK_NAMES.get(track_id, f"track{track_id}")
        sess = SESSION_TYPE_NAMES.get(session_type, f"session{session_type}")

        # Sanitize for filename: lowercase, replace spaces/parens with underscores
        track_slug = track.lower().split("(")[0].strip().replace(" ", "_")
        sess_slug = sess.replace(" ", "_")

        new_path = self._available_path(f"{self._capture_prefix()}_{track_slug}_{sess_slug}_{self._capture_ts}")
        new_name = new_path.name

        old_path = self._writer.path
        self._writer.close()
        old_path.rename(new_path)
        self._writer = BinaryWriter(new_path)
        self._writer._path = new_path
        self._writer._file = open(new_path, "ab")  # reopen in append mode
        self._file_renamed = True
        print(f"[CaptureSession] renamed: {old_path.name} -> {new_name}")

    def _capture_prefix(self) -> str:
        """Identify captures using the UDP packet format, not a hard-coded game."""
        if self._current_packet_format in (2025, 2026):
            return f"f1{self._current_packet_format % 100:02d}"
        return "f1_unknown"

    def _available_path(self, stem: str) -> Path:
        """Keep separate sessions started within the same second from overwriting."""
        path = self._output_dir / f"{stem}.f1bin"
        suffix = 1
        while path.exists():
            path = self._output_dir / f"{stem}_{suffix}.f1bin"
            suffix += 1
        return path
