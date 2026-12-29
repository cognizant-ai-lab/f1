"""Read the physical T key on macOS without a global keyboard hook."""

import ctypes
import threading
from collections.abc import Callable
from types import SimpleNamespace


class MacPushToTalk:
    """Poll only the T key because the keyboard package requires root on macOS."""

    ANSI_T = 0x11
    COMBINED_SESSION = 0

    def __init__(self, callback: Callable[[SimpleNamespace], None]) -> None:
        """Load Core Graphics and prepare a worker for this voice session."""
        self._graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        self._graphics.CGPreflightListenEventAccess.restype = ctypes.c_bool
        self._graphics.CGEventSourceKeyState.argtypes = [ctypes.c_int32, ctypes.c_uint16]
        self._graphics.CGEventSourceKeyState.restype = ctypes.c_bool
        self._callback = callback
        self._stop = threading.Event()
        self._worker = threading.Thread(target=self._poll, daemon=True)

    def start(self) -> None:
        """Check Input Monitoring access before reporting voice availability."""
        if not self._graphics.CGPreflightListenEventAccess():
            raise PermissionError("Enable Input Monitoring for the app that starts replay. Restart the app.")
        self._worker.start()

    def stop(self) -> None:
        """Stop key events before voice capture shuts down."""
        self._stop.set()
        self._worker.join(timeout=2)

    def _poll(self) -> None:
        """Send one event for each change in key state."""
        pressed = False
        while not self._stop.wait(0.02):
            current = self._graphics.CGEventSourceKeyState(self.COMBINED_SESSION, self.ANSI_T)
            if current != pressed:
                pressed = current
                self._callback(SimpleNamespace(event_type="down" if pressed else "up"))
