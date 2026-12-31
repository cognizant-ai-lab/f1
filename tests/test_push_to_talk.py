"""Test push-to-talk input, routing, and speech without hardware or network access."""

import asyncio
import base64
import ctypes
import json
import sys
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
                patch.object(sys, "platform", "linux"),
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

    def test_mac_key_transitions(self) -> None:
        """Ignore repeated polls while the driver holds T."""
        from telemetry_server.mac_push_to_talk import MacPushToTalk

        callback = Mock()
        with patch("ctypes.CDLL") as library, patch("threading.Thread") as thread, patch("threading.Event") as event:
            event.return_value.wait.side_effect = [False, False, False, True]
            library.return_value.CGEventSourceKeyState.side_effect = [True, True, False]
            listener = MacPushToTalk(callback)
            library.return_value.CGPreflightListenEventAccess.return_value = False
            with self.assertRaisesRegex(PermissionError, "Input Monitoring"):
                listener.start()
            thread.return_value.start.assert_not_called()
            library.return_value.CGPreflightListenEventAccess.return_value = True
            listener.start()
            thread.call_args.kwargs.get("target")()
            listener.stop()
            self.assertEqual([entry.args[0].event_type for entry in callback.call_args_list], ["down", "up"])

    def test_keyboard_ptt_is_used_without_a_wheel_and_blocked_while_typing(self):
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
            voice._wheel_detected.clear()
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

    def test_focus_change_closes_an_input_that_is_still_starting(self) -> None:
        """Cancel input safely during either stream creation or start."""
        for during_open in (True, False):
            with self.subTest(during_open=during_open):
                with asyncio.Runner() as runner:
                    voice = VoiceIO(Mock(), runner.get_loop())
                    voice._api_key = "test-key"
                    voice._sd = Mock()
                    stream = Mock()
                    voice._sd.RawInputStream.return_value = stream
                    if during_open:
                        voice._sd.RawInputStream.side_effect = (
                            lambda **kwargs: voice.set_keyboard_blocked(True) or stream
                        )
                    else:
                        stream.start.side_effect = lambda: voice.set_keyboard_blocked(True)
                    with patch("telemetry_server.voice_io.threading.Thread") as worker:
                        voice._on_ptt_down(None, source="keyboard")
                    self.assertEqual(stream.start.call_count, int(not during_open))
                    stream.close.assert_called_once_with()
                    worker.assert_not_called()
                    self.assertFalse(voice.status().get("recording"))
                    self.assertIsNone(voice._stream)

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

    def test_only_wheel_button_three_starts_recording(self):
        monkeypatch = self.monkeypatch
        monkeypatch.delenv("RACE_WHEEL_DEVICE_ID", raising=False)
        loop = asyncio.new_event_loop()
        try:
            voice = VoiceIO(Mock(), loop)
            voice._on_ptt_down = Mock()
            voice._on_ptt_up = Mock()
            states = iter((0, 1, 4, 4, 0))

            class FakeJoystick:
                """Expose one gamepad and one wheel to the Windows scanner."""

                def joyGetNumDevs(self):
                    return 2

                def joyGetDevCapsW(self, device_id, pointer, size):
                    caps = ctypes.cast(pointer, ctypes.POINTER(JoystickCapabilities)).contents
                    caps.name = "Xbox Controller" if device_id == 0 else "Fanatec Racing Wheel"
                    caps.button_count = 12
                    return 0

                def joyGetPosEx(self, device_id, pointer):
                    assert device_id == 1
                    state = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32))
                    state[8] = next(states)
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
        self.assertEqual(session.get("model"), "gpt-live-1.2")
        self.assertEqual(session.get("audio").get("output").get("voice"), "marin")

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
