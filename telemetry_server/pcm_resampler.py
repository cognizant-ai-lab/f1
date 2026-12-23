"""Convert microphone PCM to the Live input format."""

import numpy as np


class PcmResampler:
    """Downmix and resample consecutive PCM chunks without losing timing."""

    def __init__(self, input_rate: int, channels: int, output_rate: int = 16000) -> None:
        self._step = input_rate / output_rate
        self._channels = channels
        self._input_frames = 0
        self._next_position = 0.0
        self._previous = None

    def convert(self, pcm: bytes) -> bytes:
        """Convert one interleaved signed 16-bit PCM chunk to mono PCM."""
        samples = np.frombuffer(pcm, dtype="<i2")
        if not len(samples) or len(samples) % self._channels:
            return b""
        frames = samples.reshape(-1, self._channels).astype(np.float64).mean(axis=1)
        start = self._input_frames
        self._input_frames += len(frames)
        if self._previous is not None:
            frames = np.concatenate(([self._previous], frames))
            start -= 1
        self._previous = frames[-1]
        end = start + len(frames) - 1
        if self._next_position >= end:
            return b""
        positions = np.arange(self._next_position, end, self._step)
        self._next_position = float(positions[-1] + self._step)
        result = np.interp(positions, start + np.arange(len(frames)), frames)
        return result.clip(-32768, 32767).astype("<i2").tobytes()
