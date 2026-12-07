"""Fake Cage runtime shared with the stdio subprocess test."""

from io import BytesIO
import os
from pathlib import Path
import tempfile
from unittest.mock import Mock

from cage_use.session import CageDesktop, Session
from PIL import Image


def png_bytes():
    output = BytesIO()
    Image.new("RGB", (800, 600), "white").save(output, "PNG")
    return output.getvalue()


class FakePointer:
    """Records RFB pointer events into the desktop's shared call log."""

    def __init__(self, calls):
        self.calls = calls
        self.closed = False

    def pointer(self, x, y, mask):
        if self.closed:
            raise RuntimeError("The session's pointer connection closed; inspect state or relaunch the app.")
        self.calls.append((["pointer", x, y, mask], None, None))

    def close(self):
        self.closed = True


class FakeDesktop(CageDesktop):
    """Fake runtime: commands and pointer events land in self.calls, pauses
    are recorded as ["pause", seconds] instead of sleeping."""

    def __init__(self):
        super().__init__()
        self.calls = []
        self.pointers = []

    def connect_pointer(self, port):
        pointer = FakePointer(self.calls)
        self.pointers.append(pointer)
        return pointer

    def sleep(self, seconds):
        self.calls.append((["pause", seconds], None, None))

    def launch(self, executable, args):
        session = Session("owned", executable, 5905, "wayland-test",
                          Mock(poll=Mock(return_value=None)), tempfile.TemporaryDirectory(),
                          pointer=self.connect_pointer(5905))
        self.sessions[session.id] = session
        return session.summary()

    def run(self, argv, *, env=None, data=None):
        self.calls.append((argv, env, data))
        return png_bytes() if argv[0] == "grim" else b""

    def stop_process(self, app, process):
        pass

    def close_all(self):
        super().close_all()
        if marker := os.environ.get("CAGE_TEST_CLOSED"):
            Path(marker).write_text("closed")
