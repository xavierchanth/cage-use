"""Cage session lifecycle, capture, and input behavior."""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from typing import Literal
import uuid

from PIL import Image

from .recording import Recording
from .rfb import PointerConnection


MAX_IMAGE_BYTES = 20 * 1024 * 1024
Button = Literal["left", "right", "middle", "l", "r", "m"]
Direction = Literal["up", "down", "left", "right", "u", "d", "l", "r"]

# Pointer timing, in seconds. One persistent connection is what makes input
# reliable (see rfb.py); these pauses are a margin for apps that hit-test
# a press before handling the motion that preceded it.
MOVE_PAUSE = 0.03
CLICK_HOLD = 0.05
CLICK_INTERVAL = 0.08
DRAG_STEP_PAUSE = 0.02
# RFB button-mask bits: 1 left, 2 middle, 4 right, 8/16/32/64 wheel.
BUTTON_MASKS = {"left": 1, "l": 1, "middle": 2, "m": 2, "right": 4, "r": 4}
WHEEL_MASKS = {"up": 8, "u": 8, "down": 16, "d": 16, "left": 32, "l": 32, "right": 64, "r": 64}

# An action's screenshot waits for the display to stop changing: an initial
# delay for the app to react, then captures until two consecutive ones match.
SETTLE_DELAY = 0.1
SETTLE_INTERVAL = 0.05
SETTLE_TIMEOUT = 1.0
SETTLE_MAX_CAPTURES = 20


@dataclass
class Session:
    id: str
    executable: str
    port: int
    display: str
    process: subprocess.Popen
    directory: tempfile.TemporaryDirectory
    frame_size: tuple[int, int] | None = None
    recording: Recording | None = None
    pointer: PointerConnection | None = None

    @property
    def unit(self) -> str:
        return f"cage-session-{self.id}.scope"

    def summary(self) -> dict:
        return {"id": self.id, "displayName": Path(self.executable).name,
                "isRunning": self.process.poll() is None,
                "recording": self.recording.summary() if self.recording else None}


class CageDesktop:
    """Own only sessions launched by this instance; never attach by port."""

    def __init__(self):
        self.sessions: dict[str, Session] = {}
        self.lock = threading.RLock()

    @staticmethod
    def run(argv: list[str], *, env=None, data: bytes | None = None) -> bytes:
        try:
            result = subprocess.run(argv, input=data, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, env=env, timeout=15)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"{Path(argv[0]).name} timed out; inspect state before retrying") from error
        if result.returncode:
            detail = result.stderr.decode(errors="replace")[-1000:]
            raise RuntimeError(f"{Path(argv[0]).name} failed: {detail}")
        return result.stdout

    def get(self, app: str) -> Session:
        session = self.sessions.get(app)
        if session is None:
            raise ValueError("Unknown app ID. Use launch_app or list_apps on this connection.")
        if session.process.poll() is not None:
            raise RuntimeError("The app session has exited; close it or launch a new session.")
        return session

    def launch(self, executable: str, args: list[str]) -> dict:
        with self.lock:
            if len(self.sessions) >= 4:
                raise ValueError("Close an existing app before opening more than four sessions.")
            command = shutil.which(executable)
            if command is None:
                raise ValueError("Executable not found on this host.")
            if not os.environ.get("XDG_RUNTIME_DIR"):
                raise RuntimeError("Launch this server in a Linux login session with XDG_RUNTIME_DIR.")
            if any("\0" in arg for arg in args):
                raise ValueError("Arguments cannot contain NUL bytes.")
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            app = uuid.uuid4().hex
            directory = tempfile.TemporaryDirectory(prefix="cage-use-")
            log_path = Path(directory.name) / "session.log"
            process = None
            try:
                with log_path.open("wb") as log:
                    process = subprocess.Popen(
                        ["cage-session", "--port", str(port), "--name", app, "--", command, *args],
                        stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeError("Cage failed to start: " + log_path.read_text(errors="replace")[-2000:])
                    with log_path.open("rb") as log:
                        startup = log.read(65536).decode(errors="replace")
                    match = re.search(r"^Cage display: ([A-Za-z0-9_.-]+)$", startup, re.MULTILINE)
                    if match:
                        # WayVNC is listening once the display is reported.
                        # Connect now so the app starts with a pointer that
                        # stays for the whole session.
                        pointer = self.connect_pointer(port)
                        session = Session(app, command, port, match[1], process, directory,
                                          pointer=pointer)
                        self.sessions[app] = session
                        return session.summary()
                    time.sleep(0.05)
                raise RuntimeError("Cage startup timed out.")
            except BaseException:
                if process is not None:
                    self.stop_process(app, process)
                directory.cleanup()
                raise

    @staticmethod
    def stop_process(app: str, process: subprocess.Popen):
        try:
            subprocess.run(["systemctl", "--user", "stop", f"cage-session-{app}.scope"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=3)
            except ProcessLookupError:
                pass

    def close(self, app: str) -> dict:
        with self.lock:
            session = self.sessions.get(app)
            if session is None:
                raise ValueError("Unknown app ID.")
            recording = None
            try:
                if session.recording:
                    recording = session.recording.stop()
            finally:
                if session.pointer:
                    session.pointer.close()
                self.stop_process(app, session.process)
                session.directory.cleanup()
                del self.sessions[app]
            return {"app": app, "closed": True, "recording": recording}

    def close_all(self):
        with self.lock:
            errors = []
            for app in list(self.sessions):
                try:
                    self.close(app)
                except RuntimeError as error:
                    errors.append(error)
            if errors:
                raise RuntimeError("Session cleanup failed: " + "; ".join(map(str, errors)))

    def start_recording(self, app: str) -> dict:
        with self.lock:
            session = self.get(app)
            if session.recording and session.recording.process.poll() is None:
                raise ValueError("This app is already recording. Stop its recording first.")
            session.recording = Recording.start(app, self.environment(session), session.directory.name)
            return dict(session.recording.summary(), app=app)

    def stop_recording(self, app: str) -> dict:
        with self.lock:
            session = self.sessions.get(app)
            if session is None:
                raise ValueError("Unknown app ID.")
            if session.recording is None:
                raise ValueError("This app has no recording. Use start_recording first.")
            return dict(session.recording.stop(), app=app)

    def list_apps(self) -> list[dict]:
        with self.lock:
            return [session.summary() for session in self.sessions.values()]

    @staticmethod
    def environment(session: Session) -> dict[str, str]:
        return dict(os.environ, WAYLAND_DISPLAY=session.display)

    def capture(self, app: str) -> tuple[dict, bytes]:
        with self.lock:
            session = self.get(app)
            png = self.run(["grim", "-"], env=self.environment(session))
            if len(png) > MAX_IMAGE_BYTES:
                raise RuntimeError("Screenshot exceeds the 20 MiB response limit.")
            with Image.open(BytesIO(png)) as image:
                if image.format != "PNG":
                    raise RuntimeError("Screenshot backend returned a non-PNG image.")
                width, height = image.size
                if not (0 < width <= 16384 and 0 < height <= 16384):
                    raise RuntimeError("Unsupported screenshot dimensions.")
                image.verify()
            session.frame_size = (width, height)
            metadata = {"app": app, "target": "linux-cage", "displayName": Path(session.executable).name,
                        "screenshot": {"mimeType": "image/png", "width": width, "height": height,
                                       "coordinateSpace": "image-pixels", "scale": 1},
                        "text": "Screenshot-only state. No accessibility tree or element indices.",
                        "capabilities": {"coordinates": True, "keyboard": True,
                                         "accessibility": False, "clipboard": False,
                                         "recording": True},
                        "recording": session.recording.summary() if session.recording else None}
            return metadata, png

    @staticmethod
    def point(session: Session, x: int | None, y: int | None):
        if session.frame_size is None:
            raise ValueError("Call get_app_state before coordinate actions.")
        if type(x) is not int or type(y) is not int:
            raise ValueError("Both x and y must be integer screenshot coordinates.")
        width, height = session.frame_size
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError(f"Coordinates are outside the last screenshot ({width}x{height}).")

    @staticmethod
    def connect_pointer(port: int) -> PointerConnection:
        return PointerConnection.connect(port)

    @staticmethod
    def sleep(seconds: float):
        time.sleep(seconds)

    def pointer(self, session: Session) -> PointerConnection:
        # Never reconnect: a new connection is a new pointer device, which
        # is exactly what drops input. WayVNC only goes away with the session.
        if session.pointer is None:
            raise RuntimeError("This app has no pointer connection; relaunch it.")
        return session.pointer

    def vnc_endpoint(self, app: str) -> dict:
        """Resolve only a live owned app for the local streaming gateway."""
        with self.lock:
            return {"host": "127.0.0.1", "port": self.get(app).port}

    def send_text(self, app: str, text: str):
        """Send composed Unicode text without capturing a screenshot."""
        if not isinstance(text, str) or len(text) > 10000 or "\0" in text:
            raise ValueError("Invalid text.")
        self.type_text(app, text)
        return {"sent": True}

    def interact(self, operation: str, app: str, *args) -> tuple[dict, bytes]:
        """Apply input and capture its result without interleaving another client."""
        if operation not in {"click", "drag", "scroll", "press_key", "type_text"}:
            raise ValueError("Unknown input operation.")
        with self.lock:
            getattr(self, operation)(app, *args)
            return self.settled_capture(app)

    def settled_capture(self, app: str) -> tuple[dict, bytes]:
        """Capture once the display stops changing, within a bounded wait."""
        with self.lock:
            started = time.monotonic()
            self.sleep(SETTLE_DELAY)
            metadata, png = self.capture(app)
            stable = False
            for _ in range(SETTLE_MAX_CAPTURES):
                if time.monotonic() - started >= SETTLE_TIMEOUT:
                    break
                self.sleep(SETTLE_INTERVAL)
                previous = png
                metadata, png = self.capture(app)
                if png == previous:
                    stable = True
                    break
            metadata["settle"] = {"stable": stable,
                                  "waitedMs": round((time.monotonic() - started) * 1000)}
            return metadata, png

    def click(self, app: str, x: int | None, y: int | None, mouse_button: Button,
              click_count: int, element_index: int | None):
        with self.lock:
            if element_index is not None:
                raise ValueError("Accessibility element_index is unsupported; use screenshot coordinates.")
            session = self.get(app)
            self.point(session, x, y)
            mask = BUTTON_MASKS[mouse_button]
            pointer = self.pointer(session)
            pointer.pointer(x, y, 0)
            self.sleep(MOVE_PAUSE)
            for index in range(click_count):
                if index:
                    self.sleep(CLICK_INTERVAL)
                pointer.pointer(x, y, mask)
                self.sleep(CLICK_HOLD)
                pointer.pointer(x, y, 0)

    def drag(self, app: str, from_x: int, from_y: int, to_x: int, to_y: int):
        with self.lock:
            session = self.get(app)
            self.point(session, from_x, from_y)
            self.point(session, to_x, to_y)
            # Interpolate a bounded path; pauses give the app time to process
            # motion while the button is held.
            pointer = self.pointer(session)
            steps = max(1, min(20, max(abs(to_x - from_x), abs(to_y - from_y))))
            pointer.pointer(from_x, from_y, 0)
            self.sleep(MOVE_PAUSE)
            pointer.pointer(from_x, from_y, 1)
            for step in range(1, steps + 1):
                self.sleep(DRAG_STEP_PAUSE)
                pointer.pointer(from_x + (to_x - from_x) * step // steps,
                                from_y + (to_y - from_y) * step // steps, 1)
            self.sleep(DRAG_STEP_PAUSE)
            pointer.pointer(to_x, to_y, 0)

    def scroll(self, app: str, direction: Direction, pages: int, x: int, y: int,
               element_index: int | None):
        with self.lock:
            if element_index is not None:
                raise ValueError("Accessibility element_index is unsupported; use screenshot coordinates.")
            session = self.get(app)
            self.point(session, x, y)
            mask = WHEEL_MASKS[direction]
            pointer = self.pointer(session)
            pointer.pointer(x, y, 0)
            self.sleep(MOVE_PAUSE)
            for _ in range(pages * 8):
                pointer.pointer(x, y, mask)
                pointer.pointer(x, y, 0)

    def type_text(self, app: str, text: str):
        with self.lock:
            if "\0" in text:
                raise ValueError("Text cannot contain NUL bytes.")
            session = self.get(app)
            self.run(["wtype", "-"], env=self.environment(session), data=text.encode())

    def press_key(self, app: str, key: str):
        with self.lock:
            session = self.get(app)
            parts = key.split("+")
            aliases = {"ctrl": "ctrl", "control": "ctrl", "shift": "shift",
                       "alt": "alt", "super": "logo", "meta": "logo", "logo": "logo"}
            try:
                modifiers = [aliases[item.lower()] for item in parts[:-1]]
            except KeyError as error:
                raise ValueError("Use ctrl, shift, alt, or super modifiers joined with '+'.") from error
            keysym = parts[-1]
            if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", keysym):
                raise ValueError("Use an XKB keysym such as Return, Tab, a, or plus.")
            command = ["wtype"]
            for modifier in modifiers:
                command += ["-M", modifier]
            command += ["-k", keysym]
            for modifier in reversed(modifiers):
                command += ["-m", modifier]
            self.run(command, env=self.environment(session))
