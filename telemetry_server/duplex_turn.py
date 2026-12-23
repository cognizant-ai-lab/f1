"""Native push-to-talk transport for Neuro SAN Robotics' GPT-Live Duplex flow.

Protocol reference: neuro-san-robotics commit 0009a3747fb5f65d9c1932e4926efbac2eddb29a,
apps/conscious_assistant/live_voice_bridge.py. The Windows audio devices and
explicit driver turns belong to the simulator, while Live carries transcripts
and renders backend commentary on the same session.
"""

import base64
import json
import logging
from contextlib import contextmanager
from queue import Empty
from queue import SimpleQueue
from threading import Event
from threading import Lock
from time import monotonic
from uuid import uuid4

from websockets.sync.client import connect

LOGGER = logging.getLogger(__name__)
LIVE_URL = "wss://api.openai.com/v1/live/sessions"
SAMPLE_RATE = 24_000
INPUT_RATE = 16_000
CHUNK_SECONDS = 0.1
CHUNK_BYTES = int(SAMPLE_RATE * 2 * CHUNK_SECONDS)
INPUT_CHUNK_BYTES = int(INPUT_RATE * 2 * CHUNK_SECONDS)
SILENCE = bytes(CHUNK_BYTES)
MAX_RECORDING_SECONDS = 15
MAX_AUDIO_DELTA = 64_000


class DuplexTurn:
    """Carry one wheel turn from microphone to transcript to correlated radio."""

    @staticmethod
    def _radio_response_timeout(text: str) -> float:
        """Allow longer messages time to finish while bounding a stalled stream."""
        return min(60.0, max(20.0, 8.0 + 0.5 * len(text.split())))

    def __init__(self):
        # VoiceIO limits the total capture size before feeding this queue.
        self.microphone = SimpleQueue()
        self.released = Event()
        self.cancelled = Event()
        self._reply_lock = Lock()
        self._reply = None
        self._accepting_reply = False
        self._owns_radio = Event()
        self._last_output_end = -1

    @property
    def owns_radio(self):
        return self._owns_radio.is_set() and not self.cancelled.is_set()

    def feed(self, pcm):
        self.microphone.put(pcm)

    def release(self):
        self.released.set()

    def cancel(self):
        self.cancelled.set()
        self.released.set()

    def offer_reply(self, text):
        """Give this session one engineer reply while its route is still open."""
        with self._reply_lock:
            if not self._accepting_reply or self.cancelled.is_set():
                return False
            self._accepting_reply = False
            self._reply = text
            return True

    @contextmanager
    def _open_session(self, api_key, model, voice, instructions):
        with connect(LIVE_URL, additional_headers={"Authorization": f"Bearer {api_key}"},
                     open_timeout=4, close_timeout=0.5) as socket:
            self._send(socket, "session.start", session={
                "model": model,
                "instructions": instructions,
                "audio": {"format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
                          "output": {"voice": voice}},
            })
            yield socket

    def play_directive(self, api_key, model, voice, text, playback, *, delivery, still_current):
        """Speak an alert or typed reply in a Live session with no microphone input."""
        instructions = (
            "Speak the race engineer's commentary exactly and in full. "
            "Wait for the commentary update before speaking. " + delivery
        )
        with self._open_session(api_key, model, voice, instructions) as socket:
            deadline = monotonic() + 4
            while still_current() and monotonic() < deadline:
                if self._receive(socket).get("type") == "session.started":
                    playback(lambda output: self._speak(socket, text, output, still_current=still_current))
                    return

    def run(self, api_key, model, voice, deliver, playback, on_unavailable, *, delivery: str):
        """Run one driver turn on the GPT-Live voice worker."""
        transcript = None
        spoken = False
        text = None
        instructions = (
            "Listen quietly for one racing driver radio request and transcribe it. "
            "Do not answer the driver or speak until a backend commentary update arrives. "
            "Then read the entire update verbatim, from the first word to the last. "
            "Transcribe only the driver's voice. Ignore game audio and radio playback from the speakers. "
            + delivery
        )
        try:
            with self._open_session(api_key, model, voice, instructions) as socket:
                transcript = self._listen(socket)
                if not transcript or self.cancelled.is_set():
                    return
                with self._reply_lock:
                    self._accepting_reply = True
                    self._owns_radio.set()
                deliver(transcript)
                text = self._wait_for_reply(socket)
                if text and not self.cancelled.is_set():
                    def render(enqueue):
                        def output(pcm):
                            nonlocal spoken
                            enqueue(pcm)
                            spoken = True

                        return self._speak(socket, text, output)

                    playback(render)
        except Exception as exc:
            LOGGER.warning("Duplex session ended: %s", exc)
        finally:
            # Atomically take an accepted reply even when the connection died
            # between offer_reply and the next read.
            with self._reply_lock:
                self._accepting_reply = False
                text = text or self._reply
                self._owns_radio.clear()
            if not self.cancelled.is_set():
                if not transcript:
                    on_unavailable(None)
                elif text and not spoken:
                    on_unavailable(text)

    def _listen(self, socket):
        import numpy as np

        fragments = {}
        pending = bytearray()
        ready = False
        next_send = 0.0
        tail_chunks = 0
        last_words = 0.0
        deadline = monotonic() + MAX_RECORDING_SECONDS + 5
        while not self.cancelled.is_set() and monotonic() < deadline:
            now = monotonic()
            if ready and now >= next_send:
                while len(pending) < INPUT_CHUNK_BYTES:
                    try:
                        pending.extend(self.microphone.get_nowait())
                    except Empty:
                        break
                chunk = bytes(pending[:INPUT_CHUNK_BYTES])
                if chunk and (len(chunk) == INPUT_CHUNK_BYTES or self.released.is_set()):
                    del pending[:len(chunk)]
                    samples = np.frombuffer(chunk, dtype="<i2")
                    positions = np.arange(len(samples) * 3 // 2) * (INPUT_RATE / SAMPLE_RATE)
                    pcm = np.interp(positions, np.arange(len(samples)), samples).astype("<i2").tobytes()
                    self._append_audio(socket, pcm)
                elif self.released.is_set() and tail_chunks < 15:
                    self._append_audio(socket, SILENCE)
                    tail_chunks += 1
                next_send = now + CHUNK_SECONDS
            event = self._receive(socket)
            if event.get("type") == "session.started":
                ready = True
            elif event.get("type") == "session.input_transcript.delta":
                start, end, delta = (event.get(key) for key in ("start_ms", "end_ms", "delta"))
                if isinstance(start, int) and isinstance(end, int) and 0 <= start < end and isinstance(delta, str):
                    key = (start, end)
                    if fragments.get(key) != delta:
                        fragments[key] = delta
                        last_words = monotonic()
            if tail_chunks >= 6 and fragments and now - last_words >= 0.35:
                break
            if tail_chunks >= 15:
                break
        return "".join(fragments[key] for key in sorted(fragments)).strip() if self.released.is_set() else ""

    def _wait_for_reply(self, socket):
        deadline = monotonic() + 12
        next_silence = monotonic()
        while not self.cancelled.is_set() and monotonic() < deadline:
            with self._reply_lock:
                if self._reply:
                    return self._reply
            next_silence = self._keep_timing(socket, next_silence)
            self._receive(socket)
        return None

    def _speak(self, socket, text, enqueue, *, still_current=None):
        import numpy as np

        self._send(socket, "session.commentary.append", event_id=uuid4().hex,
                   delegation_id=None, content=text)
        next_silence = monotonic()
        first_voice_deadline = next_silence + 6
        deadline = next_silence + self._radio_response_timeout(text)
        last_voice = None
        bytes_played = 0
        last_end = self._last_output_end
        while not self.cancelled.is_set() and monotonic() < deadline:
            if still_current is not None and not still_current():
                break
            now = monotonic()
            if last_voice is None and now >= first_voice_deadline:
                break
            if last_voice is not None and now - last_voice >= 1.25:
                break
            next_silence = self._keep_timing(socket, next_silence)
            event = self._receive(socket)
            if event.get("type") != "session.output_audio.delta":
                continue
            start, end, delta = (event.get(key) for key in ("start_ms", "end_ms", "delta"))
            if not isinstance(delta, str) or not 0 < len(delta) <= MAX_AUDIO_DELTA:
                continue
            pcm = base64.b64decode(delta, validate=True)
            if len(pcm) % 2:
                continue
            # The primary WebSocket sends audio in order without timestamps.
            if start is not None or end is not None:
                if not (isinstance(start, int) and isinstance(end, int) and 0 <= start < end and end > last_end):
                    continue
                overlap_bytes = max(0, last_end - start) * (SAMPLE_RATE * 2 // 1000)
                last_end = end
                pcm = pcm[overlap_bytes:]
            samples = np.frombuffer(pcm, dtype="<i2")
            if np.any((samples > 64) | (samples < -64)):
                last_voice = monotonic()
            if pcm and last_voice is not None:
                enqueue(pcm)
                bytes_played += len(pcm)
        return bytes_played

    def _keep_timing(self, socket, next_silence):
        now = monotonic()
        if now >= next_silence:
            self._append_audio(socket, SILENCE)
            return now + CHUNK_SECONDS
        return next_silence

    @classmethod
    def _append_audio(cls, socket, pcm):
        cls._send(socket, "session.input_audio.append", audio=base64.b64encode(pcm).decode("ascii"))

    @staticmethod
    def _send(socket, event_type, **fields):
        socket.send(json.dumps({"type": event_type, **fields}))

    def _receive(self, socket):
        try:
            event = json.loads(socket.recv(timeout=0.04))
        except TimeoutError:
            return {}
        if event.get("type") == "error":
            raise RuntimeError(event.get("error", {}).get("message", "Live reported an error"))
        if event.get("type") == "session.closed":
            raise ConnectionError("Live closed the session")
        if event.get("type") == "session.output_audio.delta" and isinstance(event.get("end_ms"), int):
            self._last_output_end = max(self._last_output_end, event["end_ms"])
        return event
