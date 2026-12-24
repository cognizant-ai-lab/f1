"""Global push-to-talk voice input and spoken Race Engineer replies."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import queue
import threading
from contextlib import ExitStack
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
    FANATEC_WHEEL_ID = (0x0EB7, 0x0004)

    def __init__(self, race_engineer: Any, loop: asyncio.AbstractEventLoop) -> None:
        """Set up voice state and worker controls."""
        self._race_engineer = race_engineer
        self._loop = loop
        self._api_key: str | None = None
        self._voice = "marin"
        self._sd: Any = None
        self._audio_error: type[Exception] = OSError
        self._keyboard: Any = None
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
        self._ptt_source: str | None = None
        self._ptt_key_hook: Any = None
        self._wheel_detected = threading.Event()
        self._keyboard_blocked = threading.Event()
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
            import keyboard
            import sounddevice
        except ImportError as exc:
            self._status_message = "Install the voice requirements"
            LOGGER.warning("Voice dependency unavailable (%s). Install requirements-voice.txt.", exc)
            return False
        self._keyboard = keyboard
        self._sd = sounddevice
        self._audio_error = getattr(sounddevice, "PortAudioError", OSError)

        try:
            self._mic_device, self._mic_rate, self._mic_channels = MicrophoneSettings.select(sounddevice)
        except (sounddevice.PortAudioError, OSError, ValueError, TypeError) as exc:
            self._microphone_failed = True
            self._status_message = "Microphone unavailable"
            LOGGER.warning("Push-to-talk microphone unavailable: %s", exc)

        try:
            self._ptt_key_hook = keyboard.hook_key(
                WheelControls.KEYBOARD_PTT_KEY.lower(), self._on_keyboard_ptt, suppress=False,
            )
        except (OSError, RuntimeError, ValueError, ImportError) as exc:
            LOGGER.warning("Could not register %s for push-to-talk: %s", WheelControls.KEYBOARD_PTT_KEY, exc)
            if os.name != "nt":
                return False
        self._voice = os.getenv("RACE_LIVE_VOICE", "marin")

        self._race_engineer.set_speech_callback(
            self.speak_directive, self.speak_driver_reply, self.speak_directive,
        )
        self._speech_worker = threading.Thread(target=self._speech_loop, daemon=True)
        self._speech_worker.start()
        self._available = True
        if os.name == "nt":
            self._wheel_stop.clear()
            self._wheel_worker = threading.Thread(target=self._poll_wheel_button, daemon=True)
            self._wheel_worker.start()
        if self._mic_device is not None:
            LOGGER.info("Hold %s, or wheel button %s when a wheel is detected, to talk.",
                        WheelControls.KEYBOARD_PTT_KEY, self.WHEEL_PTT_BUTTON)
        return True

    def stop(self) -> None:
        """Remove hooks and stop any active capture."""
        self._wheel_stop.set()
        self._available = False
        self._race_engineer.set_speech_callback(None, None)
        if self._wheel_worker is not None:
            self._wheel_worker.join(timeout=2)
            self._wheel_worker = None
        if self._keyboard is not None and self._ptt_key_hook is not None:
            try:
                self._keyboard.unhook(self._ptt_key_hook)
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                LOGGER.warning("Unhook push-to-talk key failed: %s", exc)
            self._ptt_key_hook = None
        self._on_ptt_up(None, source=self._ptt_source, submit=False)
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
        """Report the available input and recording state for the dashboard."""
        return {"available": self._available and not self._microphone_failed
                and (self._ptt_key_hook is not None or self._wheel_detected.is_set()),
                "input": "wheel" if self._wheel_detected.is_set() else "keyboard",
                "wheelButton": self.WHEEL_PTT_BUTTON,
                "recording": self._recording, "message": self._status_message}

    def set_keyboard_blocked(self, blocked: bool) -> None:
        """Avoid recording when the dashboard text field has focus."""
        if blocked:
            self._keyboard_blocked.set()
            self._on_ptt_up(None, source="keyboard", submit=False)
        else:
            self._keyboard_blocked.clear()

    def _on_keyboard_ptt(self, event: Any) -> None:
        """Handle keyboard push-to-talk when the driver is outside the radio text field."""
        if self._keyboard_blocked.is_set():
            return
        if event.event_type == "down":
            self._on_ptt_down(event, source="keyboard")
        elif event.event_type == "up":
            self._on_ptt_up(event, source="keyboard")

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

    def _find_wheel_ids(self, joystick: Any, state: ctypes.Array[ctypes.c_uint32],
                        preferred_id: int | None) -> list[int]:
        """Find the configured wheel or all matching Windows joystick IDs."""
        if preferred_id is not None:
            return [preferred_id] if joystick.joyGetPosEx(preferred_id, ctypes.byref(state)) == 0 else []

        wheel_ids: list[int] = []
        caps = JoystickCapabilities()
        for device_id in range(joystick.joyGetNumDevs()):
            if joystick.joyGetDevCapsW(device_id, ctypes.byref(caps), ctypes.sizeof(caps)) != 0:
                continue
            if caps.button_count < self.WHEEL_PTT_BUTTON:
                continue
            matches_fanatec = (caps.vendor_id, caps.product_id) == self.FANATEC_WHEEL_ID
            if (matches_fanatec or self._is_wheel(caps.name)) and (
                joystick.joyGetPosEx(device_id, ctypes.byref(state)) == 0
            ):
                wheel_ids.append(device_id)
        return wheel_ids

    def _poll_wheel_button(self) -> None:
        """Read one-based Windows joystick button numbers without consuming game input."""
        joystick = ctypes.windll.winmm
        # JOYINFOEX is thirteen DWORDs. The first two select which fields to read.
        state = (ctypes.c_uint32 * 13)(ctypes.sizeof(ctypes.c_uint32) * 13, 0x80)
        button_mask = 1 << (self.WHEEL_PTT_BUTTON - 1)
        configured = os.getenv("RACE_WHEEL_DEVICE_ID", "").strip()
        if configured and not configured.isdecimal():
            LOGGER.warning("RACE_WHEEL_DEVICE_ID must be a zero-based Windows joystick ID; scanning devices.")
        preferred_id = int(configured) if configured.isdecimal() else None
        connected_ids: list[int] = []
        pressed_id: int | None = None
        while not self._wheel_stop.wait(0.015):
            if not connected_ids:
                connected_ids = self._find_wheel_ids(joystick, state, preferred_id)
                if not connected_ids:
                    self._wheel_stop.wait(1)
                    continue
                self._wheel_detected.set()
                LOGGER.info("Windows wheel joystick IDs %s: hold button %s to talk.",
                            connected_ids, self.WHEEL_PTT_BUTTON)

            # Fanatec can expose the same wheel through multiple joystick IDs.
            pressed_ids: list[int] = []
            for device_id in connected_ids.copy():
                if joystick.joyGetPosEx(device_id, ctypes.byref(state)) != 0:
                    connected_ids.remove(device_id)
                elif state[8] & button_mask:
                    pressed_ids.append(device_id)

            if pressed_id is not None and (pressed_id not in connected_ids or not pressed_ids):
                self._on_ptt_up(None, source="wheel", submit=pressed_id in connected_ids)
                pressed_id = None
            elif pressed_id is None and pressed_ids:
                pressed_id = pressed_ids[0]
                self._on_ptt_down(None, source="wheel")

            if not connected_ids:
                self._wheel_detected.clear()

    def _on_ptt_down(self, _event: Any, *, source: str = "wheel") -> None:
        """Start microphone capture for the active input source."""
        if not self._api_key or self._mic_device is None:
            return
        with self._lock:
            if self._recording:
                return
            self._recording = True
            self._recording_started = monotonic()
            self._ptt_source = source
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
            self._clear_pending_speech()
        self._loop.call_soon_threadsafe(self._begin_driver_turn, turn)

        try:
            self._stream = self._sd.RawInputStream(
                device=self._mic_device,
                samplerate=self._mic_rate,
                channels=self._mic_channels,
                dtype="int16",
                callback=self._capture_audio,
            )
            self._stream.start()
            self._microphone_failed = False
            self._status_message = ""
            threading.Thread(target=self._run_duplex, args=(duplex, turn, epoch),
                             name="race-duplex", daemon=True).start()
            LOGGER.info("Recording...")
        except (self._audio_error, OSError, RuntimeError, ValueError):
            self._microphone_failed = True
            self._status_message = "Microphone unavailable"
            duplex.cancel()
            with self._speech_state_lock:
                self._duplex_sessions.discard(duplex)
            if self._stream is not None:
                try:
                    self._stream.close()
                except (OSError, RuntimeError, ValueError) as close_error:
                    LOGGER.warning("Close the microphone stream failed: %s", close_error)
                self._stream = None
            with self._lock:
                self._recording = False
                self._ptt_source = None
            self._loop.call_soon_threadsafe(self._finish_driver_turn, turn, "")
            LOGGER.exception("Microphone capture failed")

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

    def _capture_audio(self, in_data: bytes, _frames: int, _time_info: Any, status: Any) -> None:
        # Queue only microphone samples captured during the current hold.
        if status:
            LOGGER.warning("Audio input status: %s", status)
        with self._lock:
            duplex = self._duplex_turn
            if not self._recording or duplex is None or duplex.cancelled.is_set():
                return
            remaining = MAX_RECORDING_SECONDS * self.SAMPLE_RATE * 2 - self._audio_bytes
            pcm = self._resampler.convert(bytes(in_data))[:remaining] if self._resampler else b""
            if pcm:
                self._audio_bytes += len(pcm)
                duplex.feed(pcm)

    def _on_ptt_up(self, _event: Any, *, source: str | None = "wheel", submit: bool = True) -> None:
        """Stop capture and complete the current Live input turn."""
        with self._lock:
            if not self._recording or self._ptt_source != source:
                return
            self._recording = False
            self._ptt_source = None
            turn = self._driver_turn
            audio_bytes = self._audio_bytes
            duration = monotonic() - self._recording_started
            duplex = self._duplex_turn
            stream, self._stream = self._stream, None
            microphone_stalled = submit and audio_bytes == 0 and duration >= self.MIN_RECORDING_SECONDS
            if microphone_stalled:
                self._microphone_failed = True
                self._status_message = "Microphone sent no audio. Check the system input device."

        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                LOGGER.warning("Close the microphone stream failed: %s", exc)

        if duplex is None:
            return
        if not submit:
            duplex.cancel()
            self._loop.call_soon_threadsafe(self._finish_driver_turn, turn, "")
        elif audio_bytes < self.SAMPLE_RATE * 2 * self.MIN_RECORDING_SECONDS:
            duplex.cancel()
            if microphone_stalled:
                LOGGER.warning("Microphone device %s sent no audio in %.1f seconds.", self._mic_device, duration)
            else:
                LOGGER.info("Ignored a short recording.")
            self._loop.call_soon_threadsafe(self._finish_driver_turn, turn, "")
        else:
            duplex.release()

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
            duplex = self._duplex_turn
            if self._driver_speaking.is_set() or (duplex and duplex.owns_radio) or not self._speech_queue.empty():
                return
            self._speech_queue.put((self._speech_epoch, text, is_valid))

    def speak_driver_reply(self, text: str, turn: int) -> None:
        """Return a driver response over its Duplex session when available."""
        if turn != self._driver_turn:
            return
        duplex = self._duplex_turn
        if not duplex or not (duplex.offer_reply(text) or duplex.owns_radio):
            self.speak_directive(text)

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
            if self._api_key and still_current() and not self._driver_speaking.is_set():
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
