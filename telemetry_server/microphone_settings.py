"""Choose a usable microphone format for push-to-talk."""

import os
from typing import Any


class MicrophoneSettings:
    """Select a microphone and a supported PCM input format."""

    @staticmethod
    def select(sounddevice: Any) -> tuple[int | str, int, int]:
        """Return device, sample rate, and channel count."""
        configured = os.getenv("RACE_MIC_DEVICE", "").strip()
        device: int | str
        if configured:
            device = int(configured) if configured.isdecimal() else configured
        else:
            default_input = sounddevice.default.device[0]
            if default_input >= 0:
                device = default_input
            else:
                devices = sounddevice.query_devices()
                microphones = [index for index, info in enumerate(devices)
                               if info.get("max_input_channels", 0) > 0
                               and "microphone" in info.get("name", "").lower()]
                if not microphones:
                    raise ValueError("No default microphone is available. Set RACE_MIC_DEVICE.")
                device = microphones[0]
        info = sounddevice.query_devices(device, "input")
        max_channels = info.get("max_input_channels", 0)
        rates = (16000, int(info.get("default_samplerate", 0)))
        for rate in dict.fromkeys(rates):
            if rate <= 0:
                continue
            for channels in (1, 2):
                if channels > max_channels:
                    continue
                try:
                    sounddevice.check_input_settings(device=device, channels=channels, samplerate=rate, dtype="int16")
                except (sounddevice.PortAudioError, ValueError):
                    continue
                return device, rate, channels
        raise ValueError(f"No supported microphone format for {device}.")
