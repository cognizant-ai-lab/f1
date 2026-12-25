"""Test push-to-talk input, routing, and speech without hardware or network access."""

import asyncio
import base64
import ctypes
import json
import sys
from collections.abc import Callable
from contextlib import nullcontext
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
from telemetry_server.duplex_turn import MAX_RECORDING_SECONDS
from telemetry_server.duplex_turn import DuplexTurn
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
                    patch.object(server.dispatch_manager, "init_agents") as init_agents,
                    patch.object(server.websocket_server, "serve", return_value=MagicMock()),
                    patch.object(server.telemetry_input, "udp_reader", new_callable=AsyncMock),
                    patch("telemetry_server.voice_io.VoiceIO") as factory,
                ):
                    asyncio.run(server.run(args))
                init_agents.assert_not_called()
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
            "Hold wheel button 3 to speak, then release it to send.",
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

    def test_rewind_prompt_takes_priority_over_ordinary_speech(self) -> None:
        """Cancel the current line and replace the queued call with the rewind prompt."""
        with asyncio.Runner() as runner:
            voice = VoiceIO(Mock(), runner.get_loop())
            previous = Mock()
            voice._duplex_sessions.add(previous)
            voice.speak_directive("Routine radio call.")
            old_epoch = voice._speech_epoch
            is_current = Mock(return_value=True)

            voice.speak_urgent_directive("Front wing destroyed.", is_current)

            previous.cancel.assert_called_once()
            self.assertGreater(voice._speech_epoch, old_epoch)
            voice._speech_queue.put(None)
            with patch.object(voice, "_synthesize_and_play") as play:
                voice._speech_loop()
            play.assert_called_once_with("Front wing destroyed.", voice._speech_epoch, is_current)

    def test_start_monitors_the_wheel_without_opening_a_microphone_or_session(self):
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
                keyboard.hook_key.assert_not_called()
                sounddevice.RawInputStream.assert_not_called()
                turn.assert_not_called()
                voice.stop()
                keyboard.unhook.assert_not_called()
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
                voice._on_ptt_down()
                sounddevice.RawInputStream.assert_not_called()
                speak = engineer.set_speech_callback.call_args.args[0]
                speak("Radio check.")
                voice._speech_queue.put(None)
                voice._speech_loop()
                duplex.return_value.play_directive.assert_called_once()
                voice.stop()
        finally:
            loop.close()

    def test_voice_status_uses_the_wheel_only(self) -> None:
        """Report missing wheel input instead of falling back to a keyboard key."""
        with asyncio.Runner() as runner:
            voice = VoiceIO(Mock(), runner.get_loop())
            voice._available = True
            self.assertFalse(voice.status()["available"])
            self.assertEqual(voice.status()["message"], "Wheel not detected")
            voice._wheel_detected.set()
            self.assertTrue(voice.status()["available"])
            self.assertEqual(voice.status()["input"], "wheel")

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
                voice._on_ptt_down()
                voice._capture_audio(b"\x01\x00" * 100, 100, None, None)
                voice._on_ptt_up()
                await asyncio.sleep(0)
            turn.cancel.assert_called_once()
            engineer.finish_driver_turn.assert_called_once_with(1, "")

        asyncio.run(drive())

    def test_long_hold_keeps_its_transcript_until_release(self) -> None:
        """A transcript received before the deadline still sends on release."""
        asyncio.run(self._long_hold_keeps_transcript())

    async def _long_hold_keeps_transcript(self) -> None:
        turn = DuplexTurn()
        deliver = Mock()
        waiting = Event()
        release = turn.released.wait
        events = [
            {"type": "session.started"},
            {"type": "session.input_transcript.delta", "start_ms": 0, "end_ms": 200, "delta": "Who is behind?"},
        ]
        with (
            patch.object(turn, "_open_session", return_value=nullcontext(Mock())),
            patch.object(turn, "_receive", side_effect=events),
            patch.object(turn, "_wait_for_reply", return_value=None),
            patch.object(turn.released, "wait", side_effect=lambda: waiting.set() or release(5)),
            patch("telemetry_server.duplex_turn.monotonic", side_effect=[0.0] * 6 + [MAX_RECORDING_SECONDS + 5]),
        ):
            task = asyncio.create_task(asyncio.to_thread(turn.run, "test-key", "test-model", "marin",
                                                         deliver, Mock(), Mock(), delivery=""))
            try:
                self.assertTrue(await asyncio.to_thread(waiting.wait, 5))
                deliver.assert_not_called()
            finally:
                turn.release()
                await asyncio.wait_for(task, 5)
        deliver.assert_called_once_with("Who is behind?")

    def test_push_to_talk_lets_current_line_finish(self) -> None:
        """Keep active audio and queued calls at the start of a driver request."""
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
                    voice._on_ptt_down()

                self.assertEqual(voice._speech_epoch, playback_epoch)
                self.assertEqual(previous.cancel.call_count, int(not owns_radio))
                self.assertFalse(voice._speech_queue.empty())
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
                voice._on_ptt_down()
                voice._on_ptt_up()
                await asyncio.sleep(0)
            self.assertEqual(voice.status().get("message"), "Microphone sent no audio. Check the system input device.")
            duplex.return_value.cancel.assert_called_once()
            duplex.return_value.release.assert_not_called()
            engineer.finish_driver_turn.assert_called_once_with(1, "")

        asyncio.run(drive())

    def test_fanatec_button_hold_survives_a_slot_change(self) -> None:
        """Accept generic Fanatec slots and submit audio after a disconnect."""
        self.monkeypatch.setenv("RACE_WHEEL_DEVICE_ID", "0")
        with asyncio.Runner() as runner:
            voice = VoiceIO(Mock(), runner.get_loop())
            voice._on_ptt_down = Mock()
            voice._on_ptt_up = Mock()
            hardware = Mock()
            hardware.joyGetNumDevs.return_value = 3
            frames = iter((
                (0.00, {0: 0, 1: 0}),
                (0.03, {0: 4, 1: 0}),
                (0.07, {1: 0}),
                (0.12, {1: 4}),
                (0.16, {1: 0}),
                (0.20, {1: 4}),
                (0.24, {}),
                (0.48, {}),
                (0.70, {1: 4}),
                (0.74, {1: 0}),
                (1.00, {1: 0}),
            ))
            sample = (0.0, {})

            # Drive the polling loop with deterministic time and joystick reports.
            def wait(_interval):
                nonlocal sample
                sample = next(frames, None)
                return sample is None

            def capabilities(index, out, _size):
                caps = out._obj
                caps.name = "Xbox Controller" if index == 2 else "Microsoft PC-joystick driver"
                caps.vendor_id = 0 if index == 2 else VoiceIO.FANATEC_VENDOR_ID
                caps.button_count = 32
                return 0

            def read(index, out):
                if index not in sample[1]:
                    return 167
                out._obj[8] = sample[1][index]
                return 0

            hardware.joyGetDevCapsW.side_effect = capabilities
            hardware.joyGetPosEx.side_effect = read
            self.monkeypatch.setattr(ctypes, "windll", SimpleNamespace(winmm=hardware), raising=False)
            with (
                patch.object(voice._wheel_stop, "wait", side_effect=wait),
                patch("telemetry_server.voice_io.monotonic", side_effect=lambda: sample[0]),
            ):
                voice._poll_wheel_button()

            self.assertEqual(voice._on_ptt_down.call_count, 2)
            self.assertEqual(voice._on_ptt_up.call_count, 2)
            self.assertTrue(all(call.kwargs.get("submit", True) for call in voice._on_ptt_up.call_args_list))
            self.assertNotIn(2, [call.args[0] for call in hardware.joyGetPosEx.call_args_list])
            self.assertTrue(voice._wheel_detected.is_set())

    def test_queued_speech_can_start_during_wheel_capture(self) -> None:
        """Continue radio output while the driver holds the wheel button."""
        with asyncio.Runner() as runner:
            voice = VoiceIO(Mock(), runner.get_loop())
            voice._api_key = "test-key"
            voice._driver_speaking.set()
            voice.speak_directive("Radio check.")
            self.assertEqual(voice._speech_queue.get_nowait()[1], "Radio check.")
            with patch.object(DuplexTurn, "play_directive") as play:
                voice._synthesize_and_play("Radio check.", voice._speech_epoch)
            play.assert_called_once()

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
            voice._on_ptt_down()
            voice._on_ptt_down()
            try:
                self.assertEqual(voice._sd.RawInputStream.call_count, 1)
                voice._capture_audio(b"\x02\x01" * 6400, 6400, None, None)
                await asyncio.sleep(0.05)
                voice._on_ptt_up()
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

    def test_specialist_calls_continue_only_their_original_driver_turn(self) -> None:
        """Drop a delayed specialist reply and combine the current turn's results."""
        asyncio.run(self._specialist_calls_continue_original_turn())

    async def _specialist_calls_continue_original_turn(self) -> None:
        manager = TelemetryServer().dispatch_manager
        engineer = manager.race_engineer
        voice_reply, ordinary_radio = Mock(), Mock()
        engineer.set_speech_callback(ordinary_radio, voice_reply)
        engineer.reinit(Mock())
        started = asyncio.Event()
        release = asyncio.Event()

        # Delay the first damage call until the new driver turn is awaiting two specialist calls.
        async def damage_answer(messages: list[str]) -> str:
            if not messages[0].startswith("ALERT"):
                started.set()
                await release.wait()
                return "The old wing is damaged."
            return "Copy"

        engineer._run_agent = AsyncMock(side_effect=[
            "To Damage Engineer: Check the wing.",
            "To Tyres Engineer: Check the tyres.\nTo Power Unit Engineer: Check the battery.",
            "To Driver: Tyres are fine.\nTo Fernando: Battery is good.",
        ])
        manager.damage.reinit(Mock())
        manager.damage._run_agent = AsyncMock(side_effect=damage_answer)
        manager.tyres.reinit(Mock())
        manager.tyres._run_agent = AsyncMock(return_value="Tyres are fine.")
        manager.pu.reinit(Mock())
        manager.pu._run_agent = AsyncMock(return_value="Battery is good.")

        engineer.begin_driver_turn(1)
        engineer.finish_driver_turn(1, "Check the wing.")
        await self._flush_pending(engineer)
        manager.damage.batch_handle.cancel()
        damage = asyncio.create_task(manager.damage.flush())
        try:
            await asyncio.wait_for(started.wait(), 1)
            engineer.begin_driver_turn(2)
            engineer.finish_driver_turn(2, "Check the tyres and battery.")
            await self._flush_pending(engineer)
            manager.damage.queue(["ALERT WARNING Brake temperature"])
        finally:
            release.set()
            await asyncio.wait_for(damage, 1)
        manager.damage._run_agent.assert_awaited_with(["ALERT WARNING Brake temperature"])
        voice_reply.assert_not_called()
        ordinary_radio.assert_not_called()

        await self._flush_pending(manager.pu)
        self.assertFalse(engineer._has_pending())
        await self._flush_pending(manager.tyres)
        await self._flush_pending(engineer)
        engineer._run_agent.assert_awaited_with([
            "From Tyres Engineer: Tyres are fine.",
            "From Power Unit Engineer: Battery is good.",
        ])
        voice_reply.assert_called_once_with("Tyres are fine. Battery is good.", 2)
        ordinary_radio.assert_not_called()

    def test_driver_lines_after_a_specialist_block_are_spoken_together(self) -> None:
        """Keep driver instructions out of specialist requests."""
        asyncio.run(self._driver_lines_after_specialist())

    async def _driver_lines_after_specialist(self) -> None:
        manager = TelemetryServer().dispatch_manager
        engineer = manager.race_engineer
        engineer.reinit(Mock())
        reply = Mock()
        engineer.set_speech_callback(Mock(), reply)
        engineer._run_agent = AsyncMock(return_value=(
            "To Damage Engineer: Check the wing.\nTo Driver: Box this lap.\nTo Fernando: Stay right."
        ))
        manager.damage.reinit(Mock())
        manager.damage._run_agent = AsyncMock(return_value="Copy")
        engineer.begin_driver_turn(1)
        engineer.finish_driver_turn(1, "What's the plan?")
        await self._flush_pending(engineer)
        self.assertEqual(
            [entry.get("text") for entry in engineer.responses_log],
            ["To Damage Engineer: Check the wing.", "To Driver: Box this lap.", "To Fernando: Stay right."],
        )
        reply.assert_called_once_with("Box this lap. Stay right.", 1)
        await self._flush_pending(manager.damage)
        manager.damage._run_agent.assert_awaited_once_with(["From Race Engineer: Check the wing."])

    @staticmethod
    async def _flush_pending(dispatcher) -> None:
        """Run the scheduled batch immediately."""
        if dispatcher.batch_handle is not None:
            dispatcher.batch_handle.cancel()
        await dispatcher.flush()

    def test_websocket_keeps_typed_radio_available(self) -> None:
        """Keep typed driver messages available with wheel-only voice capture."""
        builder = Mock()
        builder.build.return_value = ("{}", [], [], [])
        dispatch = Mock()
        server = WebSocketServer("localhost", 0, builder, dispatch)

        class Client:
            """Send a typed question through the radio socket."""

            async def send(self, message):
                return None

            def __aiter__(self):
                # Older clients can still send a focus update before the typed question.
                async def messages():
                    yield json.dumps({"radioTyping": True})
                    yield json.dumps({"driverMessage": "What is the gap?"})

                return messages()

        asyncio.run(server.handler(Client()))
        dispatch.race_engineer.queue.assert_called_once_with(["From Fernando: What is the gap?"])
