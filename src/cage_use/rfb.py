"""A persistent loopback RFB connection that sends only pointer events.

WayVNC creates a virtual pointer for each VNC client and destroys it when the
client disconnects. A headless Cage session has no other pointer, so a
connection per action makes the seat gain and lose its pointer capability
around every click, and apps drop events sent before they rebind their
pointer. Keeping one connection for the session's lifetime keeps one pointer.
"""
from __future__ import annotations

import socket
import struct
import threading

SECURITY_NONE = 1
POINTER_EVENT = 5


class PointerConnection:
    """RFB 3.8 client for an unauthenticated loopback WayVNC.

    It never requests framebuffer updates; a daemon thread discards anything
    the server sends unprompted (bell, clipboard). Callers serialize use.
    """

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.closed = threading.Event()

    @classmethod
    def connect(cls, port: int, *, host: str = "127.0.0.1", timeout: float = 5) -> PointerConnection:
        sock = socket.create_connection((host, port), timeout=timeout)
        try:
            version = _read(sock, 12)
            if not version.startswith(b"RFB 003."):
                raise RuntimeError("The session's VNC server did not speak RFB.")
            sock.sendall(b"RFB 003.008\n")
            count = _read(sock, 1)[0]
            if count == 0:
                length = struct.unpack(">I", _read(sock, 4))[0]
                reason = _read(sock, length).decode(errors="replace")
                raise RuntimeError(f"The session's VNC server refused the connection: {reason}")
            if SECURITY_NONE not in _read(sock, count):
                raise RuntimeError("The session's VNC server requires authentication.")
            sock.sendall(bytes([SECURITY_NONE]))
            if struct.unpack(">I", _read(sock, 4))[0] != 0:
                raise RuntimeError("The session's VNC server rejected the connection.")
            sock.sendall(b"\x01")  # ClientInit: share the desktop with viewers.
            server_init = _read(sock, 24)
            _read(sock, struct.unpack(">I", server_init[20:24])[0])
            sock.settimeout(None)
        except BaseException:
            sock.close()
            raise
        connection = cls(sock)
        threading.Thread(target=connection._drain, daemon=True).start()
        return connection

    def _drain(self):
        try:
            while self.sock.recv(65536):
                pass
        except OSError:
            pass
        self.closed.set()

    def pointer(self, x: int, y: int, mask: int):
        """Send one PointerEvent: absolute position and full button mask."""
        if self.closed.is_set():
            raise RuntimeError("The session's pointer connection closed; inspect state or relaunch the app.")
        try:
            self.sock.sendall(struct.pack(">BBHH", POINTER_EVENT, mask, x, y))
        except OSError as error:
            self.closed.set()
            raise RuntimeError("The session's pointer connection closed; "
                               "inspect state or relaunch the app.") from error

    def close(self):
        self.closed.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


def _read(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise RuntimeError("The session's VNC server closed the connection during setup.")
        data += chunk
    return bytes(data)
