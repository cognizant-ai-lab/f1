"""Global push-to-talk voice input and spoken Race Engineer replies."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import queue
import threading
from contextlib import ExitStack
from functools import partial
from time import monotonic
from typing import Any
from typing import Callable

from websockets.exceptions import WebSocketException

from telemetry_server.duplex_turn import INPUT_RATE
from telemetry_server.duplex_turn import MAX_RECORDING_SECONDS
from telemetry_server.duplex_turn import SAMPLE_RATE as LIVE_OUTPUT_RATE
from telemetry_server.duplex_turn import DuplexTurn
from telemetry_server.joystick_capabilities import JoystickCapabilities
from telemetry_server.microphone_settings import MicrophoneSettings
from telemetry_server.pcm_resampler import PcmResampler
from telemetry_server.wheel_controls import WheelControls

LOGGER = logging.getLogger(__name__)

RADIO_DELIVERY = (
    "Deliver every message as an urgent race radio call. Start immediately and speak rapidly "
    "with a strained, urgent tone and short pauses. Sound like an experienced engineer under pressure. "
    "Keep your voice steady and supportive. Hit the first action or key fact sharply. "
    "Give any dry line in the supplied text a light, understated delivery. "
    "Keep names, numbers, locations, and left or right unmistakable."
)


class VoiceIO:
    """Capture push-to-talk audio, transcribe it, and speak driver directives."""

    SAMPLE_RATE = INPUT_RATE
    OUTPUT_RATE = LIVE_OUTPUT_RATE
    LIVE_MODEL = "gpt-live-1.1"
    MIN_RECORDING_SECONDS = 0.25
    WHEEL_PTT_BUTTON = WheelControls.PTT_BUTTON
    FANATEC_VENDOR_ID = 0x0EB7
    WHEEL_SCAN_INTERVAL = 0.15
    WHEEL_RELEASE_GRACE = 0.25

    def __init__(self, race_engineer: Any, loop: asyncio.AbstractEventLoop) -> None:
        """Set up voice state and worker controls."""
        self._race_engineer = race_engineer
        self._loop = loop
        self._api_key: str | None = None
        self._voice = "marin"
        self._sd: Any = None
        self._audio_error: type[Exception] = OSError
        self._stream: Any = None
        self._mic_device: int | str | None = None
        self._mic_rate = self.SAMPLE_RATE
        self._mic_channels = 1
        self._resampler: PcmResampler | None = None
        self._microphone_failed = False
        self._status_message = ""
        self._audio_bytes = 0
        self._duplex_turn: DuplexTurn | None = None
        self._duplex_sessions: set[DuplexTurn] = set()
        self._lock = threading.Lock()
        self._recording = False
        self._recording_started = 0.0
        self._driver_speaking = threading.Event()
        self._driver_turn = 0
        self._wheel_stop = threading.Event()
        self._wheel_worker: threading.Thread | None = None
        self._wheel_detected = threading.Event()
        self._available = False
        self._speech_queue: queue.Queue[tuple[int, str, Callable[[], bool] | None] | None] = queue.Queue()
        self._speech_worker: threading.Thread | None = None
        self._speech_state_lock = threading.Lock()
        self._playback_lock = threading.Lock()
        self._speech_epoch = 0

    def start(self) -> bool:
        """Start voice input and spoken Race Engineer replies."""
        self._api_key = os.getenv("OPENAI_API_KEY")
        if not self._api_key:
            self._status_message = "Set OPENAI_API_KEY for voice"
            LOGGER.warning("GPT-Live radio unavailable: OPENAI_API_KEY is missing.")
            return False
        try:
            import sounddevice
        except ImportError as exc:
            self._status_message = "Install the voice requirements"
            LOGGER.warning("Voice dependency unavailable (%s). Install requirements-voice.txt.", exc)
            return False
        self._sd = sounddevice
        self._audio_error = getattr(sounddevice, "PortAudioError", OSError)

        try:
            self._mic_device, self._mic_rate, self._mic_channels = MicrophoneSettings.select(sounddevice)
        except (sounddevice.PortAudioError, OSError, ValueError, TypeError) as exc:
            self._microphone_failed = True
            self._status_message = "Microphone unavailable"
            LOGGER.warning("Push-to-talk microphone unavailable: %s", exc)

        self._voice = os.getenv("RACE_LIVE_VOICE", "marin")

        self._race_engineer.set_speech_callback(
            self.speak_directive, self.speak_driver_reply, self.speak_directive,
            speak_urgent=self.speak_urgent_directive,
        )
        self._speech_worker = threading.Thread(target=self._speech_loop, daemon=True)
        self._speech_worker.start()
        self._available = True
        if os.name == "nt":
            self._wheel_stop.clear()
            self._wheel_worker = threading.Thread(target=self._poll_wheel_button, daemon=True)
            self._wheel_worker.start()
        if self._mic_device is not None:
            LOGGER.info("Hold wheel button %s to talk.", self.WHEEL_PTT_BUTTON)
        return True

    def stop(self) -> None:
        """Remove hooks and stop any active capture."""
        self._wheel_stop.set()
        self._available = False
        with self._lock:
            self._api_key = None
        self._race_engineer.set_speech_callback(None, None)
        if self._wheel_worker is not None:
            self._wheel_worker.join(timeout=2)
            self._wheel_worker = None
        self._wheel_detected.clear()
        self._on_ptt_up(submit=False)
        with self._speech_state_lock:
            self._cancel_duplex_sessions()
            self._driver_turn += 1
            self._driver_speaking.clear()
            self._speech_epoch += 1
            if self._sd is not None:
                try:
                    self._sd.stop()
                except (OSError, RuntimeError, ValueError, KeyError) as exc:
                    LOGGER.warning("Stop voice playback failed: %s", exc)
            self._clear_pending_speech()
        if self._speech_worker is not None:
            self._speech_queue.put(None)
            self._speech_worker = None

    def status(self) -> dict:
        """Report whether the wheel microphone is ready."""
        wheel = self._wheel_detected.is_set()
        return {"available": self._available and not self._microphone_failed and wheel,
                "input": "wheel", "wheelButton": self.WHEEL_PTT_BUTTON, "recording": self._recording,
                "message": self._status_message or ("" if wheel else "Wheel not detected")}

    @staticmethod
    def _is_wheel(name: str) -> bool:
        """Identify known wheel names without treating gamepads as wheels."""
        name = name.casefold()
        if "wheel" in name:
            return True
        if any(word in name for word in ("gamepad", "controller", "xbox", "dualshock", "dualsense")):
            return False
        return any(word in name for word in (
            "fanatec", "simucube", "simagic", "moza", "accuforce", "asetek", "g29", "g920", "g923",
            "t150", "t248", "t300", "t500", "ts-xw", "ts-pc", "tmx", "t-gt",
        ))

    def _wheel_slots(self, joystick: Any, preferred_id: int | None) -> list[int]:
        """Find supported wheels and the manually selected joystick slot."""
        caps = JoystickCapabilities()
        slots = []
        for device_id in range(joystick.joyGetNumDevs()):
            if joystick.joyGetDevCapsW(device_id, ctypes.byref(caps), ctypes.sizeof(caps)) != 0:
                continue
            if caps.button_count >= self.WHEEL_PTT_BUTTON and (
                device_id == preferred_id or caps.vendor_id == self.FANATEC_VENDOR_ID or self._is_wheel(caps.name)
            ):
                slots.append(device_id)
        return slots

    def _poll_wheel_button(self) -> None:
        """Track the radio button across all connected Windows joystick slots."""
        joystick = ctypes.windll.winmm
        state = (ctypes.c_uint32 * 13)()
        state_size = ctypes.sizeof(state)
        button_mask = 1 << (self.WHEEL_PTT_BUTTON - 1)
        configured = os.getenv("RACE_WHEEL_DEVICE_ID", "").strip()
        if configured and not configured.isdecimal():
            LOGGER.warning("RACE_WHEEL_DEVICE_ID must be a zero-based Windows joystick ID. Scanning all wheels.")
        preferred_id = int(configured) if configured.isdecimal() else None
        slots: list[int] = []
        next_scan = 0.0
        last_connected = float("-inf")
        last_pressed = float("-inf")
        held = False

        while not self._wheel_stop.wait(0.015):
            now = monotonic()
            if now >= next_scan:
                slots = self._wheel_slots(joystick, preferred_id)
                next_scan = now + self.WHEEL_SCAN_INTERVAL
            connected = False
            pressed = False
            for device_id in slots:
                state[0], state[1] = state_size, 0x80
                if joystick.joyGetPosEx(device_id, ctypes.byref(state)) == 0:
                    connected = True
                    pressed |= bool(state[8] & button_mask)

            if connected:
                last_connected = now
                self._wheel_detected.set()
            elif now - last_connected >= self.WHEEL_RELEASE_GRACE:
                self._wheel_detected.clear()

            if pressed:
                last_pressed = now
                if not held:
                    held = True
                    self._on_ptt_down()
            elif held and now - last_pressed >= self.WHEEL_RELEASE_GRACE:
                held = False
                # Submit captured audio after release or sustained loss of the wheel input.
                self._on_ptt_up()

    def _on_ptt_down(self) -> None:
        """Start microphone capture for the active input source."""
        if not self._api_key or self._mic_device is None:
            return
        with self._lock:
            if not self._api_key or self._recording:
                return
            self._recording = True
            self._recording_started = monotonic()
            self._audio_bytes = 0
            self._resampler = PcmResampler(self._mic_rate, self._mic_channels, self.SAMPLE_RATE)

            with self._speech_state_lock:
                # Let the line on the speaker finish while the microphone records the next request.
                if self._duplex_turn is not None and not self._duplex_turn.owns_radio:
                    self._duplex_turn.cancel()
                duplex = self._duplex_turn = DuplexTurn()
                self._duplex_sessions.add(duplex)
                self._driver_turn += 1
                turn = self._driver_turn
                self._driver_speaking.set()
                epoch = self._speech_epoch
        self._loop.call_soon_threadsafe(self._begin_driver_turn, turn)

        try:
            ready = self._open_input(duplex)
            if not ready and (not duplex.released.is_set() or duplex.cancelled.is_set()):
                with self._speech_state_lock:
                    self._duplex_sessions.discard(duplex)
                return
            threading.Thread(target=self._run_duplex, args=(duplex, turn, epoch),
                             name="race-duplex", daemon=True).start()
            LOGGER.info("Recording...")
        except (self._audio_error, OSError, RuntimeError, ValueError):
            duplex.cancel()
            with self._speech_state_lock:
                self._duplex_sessions.discard(duplex)
            stream = None
            with self._lock:
                if self._duplex_turn is duplex and self._recording:
                    self._microphone_failed = True
                    self._status_message = "Microphone unavailable"
                    self._recording = False
                    stream, self._stream = self._stream, None
            if stream is not None:
                self._close_input(stream)
            self._loop.call_soon_threadsafe(self._finish_driver_turn, turn, "")
            LOGGER.exception("Microphone capture failed")

    def _open_input(self, duplex: DuplexTurn) -> bool:
        """Transfer the stream to the hold only if startup still belongs to it."""
        stream = self._sd.RawInputStream(
            device=self._mic_device,
            samplerate=self._mic_rate,
            channels=self._mic_channels,
            dtype="int16",
            callback=partial(self._capture_audio, owner=duplex),
        )
        try:
            with self._lock:
                if not self._recording or self._duplex_turn is not duplex:
                    return False
            # PortAudio can invoke the capture callback while starting.
            stream.start()
            with self._lock:
                if not self._recording or self._duplex_turn is not duplex:
                    return False
                self._stream, stream = stream, None
                self._microphone_failed = False
                self._status_message = ""
                return True
        finally:
            if stream is not None:
                self._close_input(stream)

    def _close_input(self, stream: Any) -> None:
        """Close the input stream even if stopping it failed."""
        try:
            stream.close()
        except (self._audio_error, OSError, RuntimeError, ValueError, KeyError) as exc:
            LOGGER.warning("Close the microphone stream failed: %s", exc)

    def _begin_driver_turn(self, turn: int) -> None:
        """Pause the engineer's commentary on its event loop."""
        if turn == self._driver_turn:
            self._race_engineer.begin_driver_turn(turn)

    def _finish_driver_turn(self, turn: int, transcript: str) -> None:
        """Accept only the transcript that belongs to the latest recording."""
        with self._speech_state_lock:
            if turn != self._driver_turn:
                return
            self._driver_speaking.clear()
        self._race_engineer.finish_driver_turn(turn, transcript)

    def _capture_audio(
        self, in_data: bytes, _frames: int, _time_info: Any, status: Any, *, owner: DuplexTurn | None = None,
    ) -> None:
        """Queue only microphone samples belonging to the current hold."""
        if status:
            LOGGER.warning("Audio input status: %s", status)
        with self._lock:
            duplex = self._duplex_turn
            if (not self._recording or duplex is None or duplex.cancelled.is_set()
                    or (owner is not None and owner is not duplex)):
                return
            remaining = MAX_RECORDING_SECONDS * self.SAMPLE_RATE * 2 - self._audio_bytes
            if not remaining or self._resampler is None:
                return
            pcm = self._resampler.convert(bytes(in_data))[:remaining]
            if pcm:
                self._audio_bytes += len(pcm)
                duplex.feed(pcm)
                if len(pcm) == remaining:
                    duplex.finish_capture()

    def _on_ptt_up(self, *, submit: bool = True) -> None:
        """Stop capture and complete the current Live input turn."""
        with self._lock:
            if not self._recording:
                return
            self._recording = False
            turn = self._driver_turn
            audio_bytes = self._audio_bytes
            duration = monotonic() - self._recording_started
            duplex = self._duplex_turn
            stream, self._stream = self._stream, None
            microphone_stalled = submit and audio_bytes == 0 and duration >= self.MIN_RECORDING_SECONDS
            if microphone_stalled:
                self._microphone_failed = True
                self._status_message = "Microphone sent no audio. Check the system input device."
            submitted = submit and audio_bytes >= self.SAMPLE_RATE * 2 // 4
            if duplex is not None:
                if submitted:
                    duplex.release()
                else:
                    duplex.cancel()

        if stream is not None:
            try:
                stream.stop()
            except (self._audio_error, OSError, RuntimeError, ValueError, KeyError) as exc:
                LOGGER.warning("Stop the microphone stream failed: %s", exc)
            self._close_input(stream)

        if duplex is not None and not submitted:
            if microphone_stalled:
                LOGGER.warning("Microphone device %s sent no audio in %.1f seconds.", self._mic_device, duration)
            elif submit:
                LOGGER.info("Recording too short; ignored.")
            self._loop.call_soon_threadsafe(self._finish_driver_turn, turn, "")

    def _run_duplex(self, duplex: DuplexTurn, turn: int, epoch: int) -> None:
        """Run the Live network session and native playback off the simulator loop."""
        api_key = self._api_key
        if api_key is None:
            return

        # These callbacks bind the transcript, playback, and fallback to this driver turn.
        def deliver(transcript: str) -> None:
            if turn == self._driver_turn:
                self._loop.call_soon_threadsafe(self._finish_driver_turn, turn, transcript)

        def playback(render) -> None:
            with self._playback_lock:
                # A reply can become stale while it waits for the speaker.
                if turn == self._driver_turn and not duplex.cancelled.is_set() and epoch == self._speech_epoch:
                    self._stream_pcm(epoch, render)

        def on_unavailable(text: str | None) -> None:
            if text is None:
                duplex.released.wait()
                if not duplex.cancelled.is_set():
                    deliver("")
            elif turn == self._driver_turn and epoch == self._speech_epoch:
                self.speak_directive(text)

        try:
            duplex.run(api_key, self.LIVE_MODEL, self._voice, deliver, playback,
                       on_unavailable, delivery=RADIO_DELIVERY)
        finally:
            with self._speech_state_lock:
                self._duplex_sessions.discard(duplex)

    def speak_directive(self, text: str, is_valid: Callable[[], bool] | None = None) -> None:
        """Queue ordinary radio without blocking telemetry processing."""
        if not text or (is_valid is not None and not is_valid()):
            return
        with self._speech_state_lock:
            if not self._speech_queue.empty():
                return
            self._speech_queue.put((self._speech_epoch, text, is_valid))

    def speak_driver_reply(self, text: str, turn: int) -> None:
        """Return a driver response over its Duplex session when available."""
        if turn != self._driver_turn:
            return
        duplex = self._duplex_turn
        if not duplex or not (duplex.offer_reply(text) or duplex.owns_radio):
            self.speak_directive(text)

    def speak_urgent_directive(self, text: str, is_valid: Callable[[], bool]) -> None:
        """Interrupt ordinary speech for a rewind prompt without interrupting microphone capture."""
        with self._speech_state_lock:
            if not text or not is_valid() or self._driver_speaking.is_set():
                return
            self._cancel_duplex_sessions()
            self._speech_epoch += 1
            self._clear_pending_speech()
            self._speech_queue.put((self._speech_epoch, text, is_valid))

    def _cancel_duplex_sessions(self) -> None:
        for session in self._duplex_sessions:
            session.cancel()

    def _clear_pending_speech(self) -> None:
        """Clear the queued speech."""
        while True:
            try:
                self._speech_queue.get_nowait()
            except queue.Empty:
                return

    def _speech_loop(self) -> None:
        """Play queued speech in the worker thread."""
        while True:
            item = self._speech_queue.get()
            if item is None:
                return
            epoch, text, is_valid = item
            self._synthesize_and_play(text, epoch, is_valid)

    def _synthesize_and_play(self, text: str, epoch: int, is_valid: Callable[[], bool] | None = None) -> None:
        """Generate and play speech for the current radio request."""
        # Recheck the radio turn before taking the speaker lock.
        def still_current() -> bool:
            return epoch == self._speech_epoch and (is_valid is None or is_valid())

        def playback(render) -> None:
            with self._playback_lock:
                if still_current():
                    self._stream_pcm(epoch, render, is_valid)

        try:
            if self._api_key and still_current():
                DuplexTurn().play_directive(
                    self._api_key, self.LIVE_MODEL, self._voice, text, playback,
                    delivery=RADIO_DELIVERY, still_current=still_current,
                )
        except (self._audio_error, WebSocketException, OSError, RuntimeError, ValueError):
            LOGGER.exception("GPT-Live radio output failed")

    def _stream_pcm(self, epoch: int, render, is_valid: Callable[[], bool] | None = None) -> None:
        """Open a native output stream only when the current reply produces PCM."""
        pending: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        finished = threading.Event()
        block_frames = self.OUTPUT_RATE // 50
        silence = bytes(block_frames * 2)
        chunk = b""
        position = 0

        # PortAudio pulls short blocks from the same queue that the renderer fills.
        def fill_output(outdata: Any, _frames: int, _time: Any, _status: Any) -> None:
            nonlocal chunk, position
            outdata[:] = silence
            if epoch != self._speech_epoch or (is_valid is not None and not is_valid()):
                raise self._sd.CallbackAbort
            offset = 0
            while offset < len(outdata):
                if position == len(chunk):
                    try:
                        data = pending.get_nowait()
                    except queue.Empty:
                        return
                    if data is None:
                        raise self._sd.CallbackStop
                    chunk, position = data, 0
                count = min(len(chunk) - position, len(outdata) - offset)
                outdata[offset:offset + count] = chunk[position:position + count]
                position += count
                offset += count

        with ExitStack() as playback:
            stream = None

            # Open the output stream only when the first audio arrives.
            def enqueue(chunk_bytes: bytes) -> None:
                nonlocal stream
                if epoch != self._speech_epoch or (is_valid is not None and not is_valid()):
                    return
                pending.put(chunk_bytes)
                if stream is None:
                    stream = playback.enter_context(self._sd.RawOutputStream(
                        samplerate=self.OUTPUT_RATE,
                        blocksize=block_frames,
                        channels=1,
                        dtype="int16",
                        latency="low",
                        callback=fill_output,
                        finished_callback=finished.set,
                    ))

            byte_count = render(enqueue)
            if stream is not None:
                pending.put(None)
                if epoch == self._speech_epoch and not finished.wait(1 + byte_count / (self.OUTPUT_RATE * 2)):
                    raise TimeoutError("GPT-Live audio playback did not finish")
