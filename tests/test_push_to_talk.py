"""Test push-to-talk input, routing, and speech without hardware or network access."""

import asyncio
import base64
import ctypes
import json
import sys
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from queue import Empty
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import Mock
from unittest.mock import patch

import pytest

from telemetry_server.dispatch.race_engineer_dispatcher import RaceEngineerDispatcher
from telemetry_server.joystick_capabilities import JoystickCapabilities
from telemetry_server.microphone_settings import MicrophoneSettings
from telemetry_server.server.websocket_server import WebSocketServer
from telemetry_server.telemetry_server import TelemetryServer
from telemetry_server.wheel_controls import WheelControls

np = pytest.importorskip("numpy")
PcmResampler = import_module("telemetry_server.pcm_resampler").PcmResampler
VoiceIO = import_module("telemetry_server.voice_io").VoiceIO


class TestPushToTalk(TestCase):
    """Check input selection and the driver radio turn."""

    def setUp(self):
        """Create isolated settings and scratch files for each test."""
        self.monkeypatch = pytest.MonkeyPatch()
        self.addCleanup(self.monkeypatch.undo)
        self.tmp_path = Path(self.enterContext(TemporaryDirectory()))

    def test_server_starts_voice_only_with_explicit_opt_in(self):
        self.monkeypatch.setenv("AGENT_MANIFEST_FILE", "registries/manifest.hocon")
        for setting, enabled in ((None, False), ("false", False), ("true", True)):
            with self.subTest(setting=setting):
                if setting is None:
                    self.monkeypatch.delenv("RACE_VOICE_ENABLED", raising=False)
                else:
                    self.monkeypatch.setenv("RACE_VOICE_ENABLED", setting)
                server = TelemetryServer()
                args = SimpleNamespace(no_agents=False, replay=None, capture=False)
                with (
                    patch.object(server.dispatch_manager, "init_agents"),
                    patch.object(server.websocket_server, "serve", return_value=MagicMock()),
                    patch.object(server.telemetry_input, "udp_reader", new_callable=AsyncMock),
                    patch("telemetry_server.voice_io.VoiceIO") as factory,
                ):
                    asyncio.run(server.run(args))
                self.assertEqual(factory.call_count, int(enabled))
                self.assertEqual(factory.return_value.start.call_count, int(enabled))

    def test_wheel_tool_reports_the_active_voice_controls(self):
        monkeypatch = self.monkeypatch
        tmp_path = self.tmp_path
        profile = tmp_path / "wheel.md"
        profile.write_text("| 7 | left | Push to Talk |\n", encoding="utf-8")
        monkeypatch.setenv("F1_WHEEL_BINDINGS_FILE", str(profile))
        self.assertEqual(
            WheelControls.answer("How do I push-to-talk?"),
            "When voice is enabled, hold T on the keyboard or button 3 on a detected wheel. Release to send.",
        )

    def test_timed_cue_drops_if_it_expires_while_waiting_for_radio(self):
        loop = asyncio.new_event_loop()
        try:
            voice = VoiceIO(Mock(), loop)
            voice._api_key = "test-key"
            still_current = Mock(return_value=True)
            voice.speak_directive("Straight Mode ahead.", still_current)
            still_current.return_value = False
            voice._speech_queue.put(None)
            with patch("telemetry_server.voice_io.DuplexTurn") as duplex:
                voice._speech_loop()
                duplex.assert_not_called()
        finally:
            loop.close()

    def test_start_registers_t_without_opening_a_microphone_or_session(self):
        monkeypatch = self.monkeypatch
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        keyboard = Mock()
        keyboard.hook_key.return_value = "t-hook"
        sounddevice = Mock()
        loop = asyncio.new_event_loop()
        try:
            voice = VoiceIO(Mock(), loop)
            with (
                patch.dict(sys.modules, {"keyboard": keyboard, "sounddevice": sounddevice}),
                patch("telemetry_server.voice_io.MicrophoneSettings.select", return_value=(0, 16000, 1)),
                patch("telemetry_server.voice_io.threading.Thread"),
                patch("telemetry_server.voice_io.DuplexTurn") as turn,
            ):
                self.assertTrue(voice.start())
                keyboard.hook_key.assert_called_once_with("t", voice._on_keyboard_ptt, suppress=False)
                sounddevice.RawInputStream.assert_not_called()
                turn.assert_not_called()
                voice.stop()
                keyboard.unhook.assert_called_once_with("t-hook")
        finally:
            loop.close()

    def test_missing_microphone_keeps_spoken_replies_enabled(self) -> None:
        """Allow typed driver messages to receive spoken replies without a microphone."""
        self.monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        keyboard = Mock()
        sounddevice = Mock(PortAudioError=OSError)
        engineer = Mock()
        loop = asyncio.new_event_loop()
        try:
            voice = VoiceIO(engineer, loop)
            with (
                patch.dict(sys.modules, {"keyboard": keyboard, "sounddevice": sounddevice}),
                patch.object(MicrophoneSettings, "select", side_effect=ValueError("No input device")),
                patch("telemetry_server.voice_io.threading.Thread"),
                patch("telemetry_server.voice_io.DuplexTurn") as duplex,
            ):
                self.assertTrue(voice.start())
                self.assertFalse(voice.status().get("available"))
                self.assertEqual(voice.status().get("message"), "Microphone unavailable")
                voice._on_ptt_down(None, source="keyboard")
                sounddevice.RawInputStream.assert_not_called()
                speak = engineer.set_speech_callback.call_args.args[0]
                speak("Radio check.")
                voice._speech_queue.put(None)
                voice._speech_loop()
                duplex.return_value.play_directive.assert_called_once()
                voice.stop()
        finally:
            loop.close()

    def test_keyboard_ptt_remains_available_with_a_wheel(self) -> None:
        """Allow keyboard push-to-talk with a wheel and block it while typing."""
        loop = asyncio.new_event_loop()
        try:
            voice = VoiceIO(Mock(), loop)
            voice._on_ptt_down = Mock()
            voice._on_ptt_up = Mock()
            down = SimpleNamespace(event_type="down")
            up = SimpleNamespace(event_type="up")
            voice._on_keyboard_ptt(down)
            voice._on_keyboard_ptt(up)
            voice._on_ptt_down.assert_called_once_with(down, source="keyboard")
            voice._on_ptt_up.assert_called_once_with(up, source="keyboard")
            voice._on_ptt_down.reset_mock()
            voice._wheel_detected.set()
            voice._on_keyboard_ptt(down)
            voice._on_ptt_down.assert_called_once_with(down, source="keyboard")
            voice._on_ptt_down.reset_mock()
            voice.set_keyboard_blocked(True)
            voice._on_keyboard_ptt(down)
            voice._on_ptt_down.assert_not_called()
        finally:
            loop.close()

    def test_microphone_format_falls_back_to_supported_stereo(self):
        monkeypatch = self.monkeypatch
        monkeypatch.delenv("RACE_MIC_DEVICE", raising=False)

        class FakeAudio:
            """Provide a stereo microphone without a default input."""

            default = SimpleNamespace(device=(-1, 0))
            PortAudioError = ValueError

            def query_devices(self, device=None, kind=None):
                devices = [
                    {"name": "Speakers", "max_input_channels": 0},
                    {"name": "Microphone", "max_input_channels": 2, "default_samplerate": 44100},
                ]
                return devices if device is None else devices[device]

            def check_input_settings(self, *, device, channels, samplerate, dtype):
                if (device, channels, samplerate) != (1, 2, 44100):
                    raise ValueError("Unsupported format")

        self.assertEqual(MicrophoneSettings.select(FakeAudio()), (1, 44100, 2))

    def test_resampler_downmixes_continuous_stereo_chunks(self):
        frames = np.tile(np.array([1000, 3000], dtype="<i2"), 441)
        resampler = PcmResampler(44100, 2)
        first = resampler.convert(frames[:202].tobytes())
        second = resampler.convert(frames[202:].tobytes())
        result = np.frombuffer(first + second, dtype="<i2")
        self.assertEqual(len(result), 160)
        self.assertTrue(np.all(result == 2000))

    def test_short_hold_does_not_submit_audio(self):
        async def drive():
            engineer = Mock()
            voice = VoiceIO(engineer, asyncio.get_running_loop())
            voice._api_key = "test-key"
            voice._sd = Mock()
            voice._mic_device = 0
            turn = Mock()
            turn.cancelled.is_set.return_value = False
            turn.owns_radio = False
            with (
                patch("telemetry_server.voice_io.DuplexTurn", return_value=turn),
                patch("telemetry_server.voice_io.threading.Thread"),
            ):
                voice._on_ptt_down(None, source="keyboard")
                voice._capture_audio(b"\x01\x00" * 100, 100, None, None)
                voice._on_ptt_up(None, source="keyboard")
                await asyncio.sleep(0)
            turn.cancel.assert_called_once()
            engineer.finish_driver_turn.assert_called_once_with(1, "")

        asyncio.run(drive())

    def test_push_to_talk_lets_current_line_finish(self) -> None:
        """Keep active audio and clear queued calls at the start of a driver request."""
        for owns_radio in (True, False):
            with self.subTest(owns_radio=owns_radio), asyncio.Runner() as runner:
                voice = VoiceIO(Mock(), runner.get_loop())
                voice._api_key = "test-key"
                voice._sd = Mock()
                voice._mic_device = 0
                voice.speak_directive("Queued call.")
                self.assertFalse(voice._speech_queue.empty())

                previous = Mock(owns_radio=owns_radio)
                voice._duplex_turn = previous
                voice._duplex_sessions.add(previous)
                playback_epoch = voice._speech_epoch

                with patch("telemetry_server.voice_io.threading.Thread"):
                    voice._on_ptt_down(None, source="keyboard")

                self.assertEqual(voice._speech_epoch, playback_epoch)
                self.assertEqual(previous.cancel.call_count, int(not owns_radio))
                self.assertTrue(voice._speech_queue.empty())
                voice.stop()

    def test_previous_reply_cannot_start_after_a_new_turn(self) -> None:
        """Skip an old reply that reaches playback after the driver starts a new turn."""
        with asyncio.Runner() as runner:
            voice = VoiceIO(Mock(), runner.get_loop())
            voice._api_key = "test-key"
            voice._driver_turn = 2
            previous = Mock()
            previous.cancelled.is_set.return_value = False

            def send_reply(
                _key: str, _model: str, _voice: str, _deliver: Callable[[str], None],
                playback: Callable[[Mock], None], _unavailable: Callable[[str | None], None], **_options: str,
            ) -> None:
                """Offer audio from the previous turn."""
                playback(Mock())

            previous.run.side_effect = send_reply
            with patch.object(voice, "_stream_pcm") as play:
                voice._run_duplex(previous, 1, voice._speech_epoch)
            previous.run.assert_called_once()
            play.assert_not_called()

    def test_recording_without_input_buffers_reports_microphone_failure(self) -> None:
        """Report a stalled input stream after a push-to-talk hold."""
        async def drive() -> None:
            # Run the driver turn callbacks on the same loop as the dispatcher.
            engineer = Mock()
            voice = VoiceIO(engineer, asyncio.get_running_loop())
            voice._api_key = "test-key"
            voice._sd = Mock()
            voice._mic_device = 0
            with (
                patch("telemetry_server.voice_io.DuplexTurn") as duplex,
                patch("telemetry_server.voice_io.threading.Thread"),
                patch("telemetry_server.voice_io.monotonic", side_effect=(1.0, 2.0)),
            ):
                voice._on_ptt_down(None, source="keyboard")
                voice._on_ptt_up(None, source="keyboard")
                await asyncio.sleep(0)
            self.assertEqual(voice.status().get("message"), "Microphone sent no audio. Check the system input device.")
            duplex.return_value.cancel.assert_called_once()
            duplex.return_value.release.assert_not_called()
            engineer.finish_driver_turn.assert_called_once_with(1, "")

        asyncio.run(drive())

    def test_button_three_on_second_fanatec_interface_starts_recording(self) -> None:
        """Read the second Fanatec interface without using a gamepad for radio."""
        monkeypatch = self.monkeypatch
        monkeypatch.delenv("RACE_WHEEL_DEVICE_ID", raising=False)
        loop = asyncio.new_event_loop()
        try:
            voice = VoiceIO(Mock(), loop)
            voice._on_ptt_down = Mock()
            voice._on_ptt_up = Mock()
            states = iter((0, 1, 4, 4, 0))

            class FakeJoystick:
                """Expose one gamepad and two generic Fanatec interfaces."""

                def joyGetNumDevs(self):
                    return 3

                def joyGetDevCapsW(self, device_id, pointer, size):
                    caps = ctypes.cast(pointer, ctypes.POINTER(JoystickCapabilities)).contents
                    caps.name = "Xbox Controller" if device_id == 0 else "Microsoft PC-joystick driver"
                    if device_id != 0:
                        caps.vendor_id = 0x0EB7
                        caps.product_id = 0x0004
                    caps.button_count = 12
                    return 0

                def joyGetPosEx(self, device_id, pointer):
                    assert device_id in (1, 2)
                    state = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32))
                    state[8] = next(states) if device_id == 2 else 0
                    return 0

            def on_up(_event, *, source, submit=True):
                if source == "wheel":
                    voice._wheel_stop.set()

            voice._on_ptt_up.side_effect = on_up
            monkeypatch.setattr(ctypes, "windll", SimpleNamespace(winmm=FakeJoystick()), raising=False)
            voice._poll_wheel_button()
            voice._on_ptt_down.assert_called_once_with(None, source="wheel")
            self.assertTrue(any((call.kwargs.get("source") == "wheel" for call in voice._on_ptt_up.call_args_list)))
            self.assertFalse(voice._is_wheel("Xbox Controller"))
            self.assertTrue(voice._is_wheel("Logitech G29 Driving Force"))
            self.assertTrue(voice._is_wheel("Thrustmaster T300RS"))
            self.assertFalse(voice._is_wheel("Thrustmaster Gamepad"))
        finally:
            loop.close()

    def test_wheel_disconnect_cancels_a_held_turn(self):
        monkeypatch = self.monkeypatch
        monkeypatch.setenv("RACE_WHEEL_DEVICE_ID", "0")
        loop = asyncio.new_event_loop()
        try:
            voice = VoiceIO(Mock(), loop)
            voice._on_ptt_down = Mock()
            voice._on_ptt_up = Mock()
            states = iter((0, 4, None))

            class FakeJoystick:
                """Disconnect after button 3 goes down."""

                def joyGetPosEx(self, device_id, pointer):
                    state = next(states)
                    if state is None:
                        return 1
                    ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32))[8] = state
                    return 0

            def on_up(_event, *, source, submit=True):
                if source == "wheel":
                    voice._wheel_stop.set()

            voice._on_ptt_up.side_effect = on_up
            monkeypatch.setattr(ctypes, "windll", SimpleNamespace(winmm=FakeJoystick()), raising=False)
            voice._poll_wheel_button()
            voice._on_ptt_down.assert_called_once_with(None, source="wheel")
            voice._on_ptt_up.assert_any_call(None, source="wheel", submit=False)
            self.assertFalse(voice._wheel_detected.is_set())
        finally:
            loop.close()

    def test_voice_turn_reaches_agent_and_speaks_reply(self):
        self.monkeypatch.delenv("RACE_LIVE_VOICE", raising=False)

        class FakeLiveSocket:
            """Return transcript and speech events for a single Live session."""

            def __init__(self):
                self.events = Queue()
                self.messages = []
                self.transcribed = False

            def send(self, raw):
                message = json.loads(raw)
                self.messages.append(message)
                if message.get("type") == "session.start":
                    self.events.put({"type": "session.started"})
                elif message.get("type") == "session.input_audio.append":
                    pcm = base64.b64decode(message.get("audio"))
                    if any(pcm) and not self.transcribed:
                        self.transcribed = True
                        self.events.put(
                            {
                                "type": "session.input_transcript.delta",
                                "start_ms": 0,
                                "end_ms": 200,
                                "delta": "Who is behind?",
                            }
                        )
                elif message.get("type") == "session.commentary.append":
                    self.events.put(
                        {"type": "session.output_audio.delta", "delta": base64.b64encode(b"\x00\x02" * 240).decode()}
                    )

            def recv(self, timeout):
                try:
                    return json.dumps(self.events.get(timeout=timeout))
                except Empty as error:
                    raise TimeoutError from error

        async def drive():
            received = []
            agent = SimpleNamespace(
                conversation_state=None,
                process_messages=lambda messages: received.extend(messages) or "To Fernando: Norris is behind.",
            )
            engineer = RaceEngineerDispatcher(agent, lambda: 20)
            engineer.batch_delay = 0.01
            voice = VoiceIO(engineer, asyncio.get_running_loop())
            voice._api_key = "test-key"
            voice._sd = Mock()
            voice._mic_device = 0
            engineer.set_speech_callback(voice.speak_directive, voice.speak_driver_reply)
            played = []

            def output_stream(**settings):
                stream = Mock()

                def start(_stream):
                    output = bytearray(settings.get("blocksize") * 2)
                    settings.get("callback")(output, settings.get("blocksize"), None, None)
                    played.append(bytes(output[:2]))
                    settings.get("finished_callback")()
                    return stream

                stream.__enter__ = Mock(side_effect=start)
                stream.__exit__ = Mock()
                return stream

            voice._sd.RawOutputStream.side_effect = output_stream
            voice._on_ptt_down(None, source="keyboard")
            voice._on_ptt_down(None, source="keyboard")
            try:
                self.assertEqual(voice._sd.RawInputStream.call_count, 1)
                voice._capture_audio(b"\x02\x01" * 6400, 6400, None, None)
                await asyncio.sleep(0.05)
                voice._on_ptt_up(None, source="keyboard")
                async with asyncio.timeout(6):
                    while not played:
                        await asyncio.sleep(0.01)
                self.assertEqual(played, [b"\x00\x02"])
                self.assertEqual(received, ["From Fernando: Who is behind?"])
                self.assertEqual(engineer.alerts_log[-1].get("source"), "voice")
                self.assertEqual(engineer.responses_log[-1].get("text"), "To Fernando: Norris is behind.")
            finally:
                voice.stop()

        socket = FakeLiveSocket()
        with patch("telemetry_server.duplex_turn.connect") as connect:
            connect.return_value.__enter__.return_value = socket
            asyncio.run(drive())
        spoken = [item.get("content") for item in socket.messages if item.get("type") == "session.commentary.append"]
        self.assertEqual(spoken, ["Norris is behind."])
        start = next(message for message in socket.messages if message.get("type") == "session.start")
        session = start.get("session")
        self.assertEqual(session.get("model"), "gpt-live-1.1")
        self.assertEqual(session.get("audio").get("output").get("voice"), "marin")
        self.assertIn("Sound like an experienced engineer under pressure.", session.get("instructions", ""))

    def test_new_turn_does_not_speak_an_older_reply(self):
        entered, release = Event(), Event()

        def process(messages):
            if "old" in messages[0]:
                entered.set()
                self.assertTrue(release.wait(5))
                return "To Fernando: Old answer."
            return "To Fernando: New answer."

        async def drive():
            engineer = RaceEngineerDispatcher(
                SimpleNamespace(conversation_state=None, process_messages=process), lambda: 0
            )
            speak, reply = Mock(), Mock()
            engineer.set_speech_callback(speak, reply)
            engineer.begin_driver_turn(1)
            engineer.finish_driver_turn(1, "old")
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            engineer.begin_driver_turn(2)
            engineer.finish_driver_turn(2, "new")
            release.set()
            async with asyncio.timeout(5):
                while not reply.called:
                    await asyncio.sleep(0.01)
            reply.assert_called_once_with("New answer.", 2)
            speak.assert_not_called()

        asyncio.run(drive())

    def test_websocket_typing_blocks_space_and_releases_on_disconnect(self):
        voice = Mock()
        builder = Mock()
        builder.build.return_value = ("{}", [], [], [])
        server = WebSocketServer("localhost", 0, builder, Mock(), voice_io_fn=lambda: voice)

        class Client:
            """Send one focused-input message and disconnect."""

            async def send(self, message):
                return None

            def __aiter__(self):
                async def messages():
                    yield json.dumps({"radioTyping": True})

                return messages()

        asyncio.run(server.handler(Client()))
        self.assertEqual([call.args[0] for call in voice.set_keyboard_blocked.call_args_list], [True, False])
