#!/usr/bin/env python3
"""Measure pointer drop rates for Firefox in a Cage session.

Manual live test: needs a Linux login session with systemd --user, Cage,
wayvnc, vncdo, grim and Firefox on PATH (as cage-session provides). It serves
pointer-probe.html, launches Firefox under cage-session with WAYLAND_DEBUG,
drives it with several input variants, and classifies each trial from the
page's DOM event log and Firefox's Wayland trace.

V0-V5 compare raw input paths and need only the standard library. CU drives
cage-use's own CageDesktop.interact (needs cage_use and Pillow importable) and
also reports how long each action's screenshot waited to settle.

    python3 tests/live/pointer_probe.py --trials 20
    PYTHONPATH=src uv run --no-project --with pillow \
        python3 tests/live/pointer_probe.py --variants CU
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import uuid

HERE = Path(__file__).resolve().parent
# Centres of the targets in pointer-probe.html (kiosk: client == screen pixels).
TARGETS = {"button": (200, 140), "link": (500, 140), "label1": (800, 140),
           "label2": (1100, 140), "checklabel": (200, 340)}
HANDLE, DROP = (500, 340), (800, 340)
# DOM event that proves the target was activated.
ACTIVATION = {"button": ("click", "button"), "link": ("hashchange", None),
              "label1": ("change", "radio1"), "label2": ("change", "radio2"),
              "checklabel": ("change", "check")}


# --- event collection --------------------------------------------------------

class Events:
    def __init__(self):
        self.items: list[dict] = []
        self.lock = threading.Lock()

    def add(self, batch):
        with self.lock:
            self.items.extend(batch)

    def mark(self) -> int:
        with self.lock:
            return len(self.items)

    def since(self, mark: int) -> list[dict]:
        with self.lock:
            return list(self.items[mark:])


def serve(events: Events) -> ThreadingHTTPServer:
    page = (HERE / "pointer-probe.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            events.add(json.loads(body))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# --- input paths ---------------------------------------------------------------

class RFB:
    """Minimal persistent RFB 3.8 client: security None, pointer events only."""

    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        version = self._read(12)
        if not version.startswith(b"RFB "):
            raise RuntimeError(f"not an RFB server: {version!r}")
        self.sock.sendall(b"RFB 003.008\n")
        count = self._read(1)[0]
        types = self._read(count)
        if 1 not in types:
            raise RuntimeError(f"security None unavailable: {list(types)}")
        self.sock.sendall(b"\x01")
        if struct.unpack(">I", self._read(4))[0] != 0:
            raise RuntimeError("RFB security handshake failed")
        self.sock.sendall(b"\x01")  # ClientInit: shared
        header = self._read(24)
        self._read(struct.unpack(">I", header[20:24])[0])
        self.sock.settimeout(None)
        self.mask = 0
        threading.Thread(target=self._drain, daemon=True).start()

    def _read(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise RuntimeError("RFB connection closed")
            data += chunk
        return data

    def _drain(self):
        try:
            while self.sock.recv(4096):
                pass
        except OSError:
            pass

    def event(self, x: int, y: int, mask: int):
        self.mask = mask
        self.sock.sendall(struct.pack(">BBHH", 5, mask, x, y))

    def close(self):
        self.sock.close()


def vncdo(port: int, *commands: str):
    subprocess.run(["vncdo", "-s", f"127.0.0.1::{port}", *commands], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=15)


def drag_commands(start, end) -> list[str]:
    # Same shape as CageDesktop.drag.
    (fx, fy), (tx, ty) = start, end
    steps = max(1, min(20, max(abs(tx - fx), abs(ty - fy))))
    commands = ["move", str(fx), str(fy), "mousedown", "1"]
    for step in range(1, steps + 1):
        commands += ["pause", "0.02", "move", str(fx + (tx - fx) * step // steps),
                     str(fy + (ty - fy) * step // steps)]
    return commands + ["pause", "0.02", "mouseup", "1"]


class Variant:
    """One way of sending a click and a drag."""

    def __init__(self, name: str, description: str, port: int):
        self.name, self.description, self.port = name, description, port
        self.rfb: RFB | None = None

    def start(self):
        pass

    def stop(self):
        if self.rfb:
            self.rfb.close()
            self.rfb = None

    def click(self, x, y):
        raise NotImplementedError

    def drag(self, start, end):
        vncdo(self.port, *drag_commands(start, end))


class VncdoVariant(Variant):
    def __init__(self, name, description, port, template, keepalive=False):
        super().__init__(name, description, port)
        self.template, self.keepalive = template, keepalive

    def start(self):
        if self.keepalive:
            # An idle second client: its pointer device keeps the seat's
            # pointer capability alive while vncdo still connects per call.
            self.rfb = RFB(self.port)
            time.sleep(0.5)

    def click(self, x, y):
        vncdo(self.port, *[part.format(x=x, y=y) for part in self.template])


class PersistentVariant(Variant):
    def __init__(self, name, description, port, move_pause, hold):
        super().__init__(name, description, port)
        self.move_pause, self.hold = move_pause, hold

    def start(self):
        self.rfb = RFB(self.port)
        time.sleep(0.5)

    def click(self, x, y):
        self.rfb.event(x, y, 0)
        time.sleep(self.move_pause)
        self.rfb.event(x, y, 1)
        time.sleep(self.hold)
        self.rfb.event(x, y, 0)

    def drag(self, start, end):
        (fx, fy), (tx, ty) = start, end
        self.rfb.event(fx, fy, 0)
        time.sleep(0.03)
        self.rfb.event(fx, fy, 1)
        steps = max(1, min(20, max(abs(tx - fx), abs(ty - fy))))
        for step in range(1, steps + 1):
            time.sleep(0.02)
            self.rfb.event(fx + (tx - fx) * step // steps, fy + (ty - fy) * step // steps, 1)
        time.sleep(0.02)
        self.rfb.event(tx, ty, 0)


class CageUseVariant(Variant):
    """cage-use's real input path, including the settled screenshot."""

    def __init__(self, desktop, app):
        super().__init__("CU", "cage-use CageDesktop.interact (persistent pointer)", 0)
        self.desktop, self.app = desktop, app
        self.settles: list[dict] = []

    def start(self):
        self.desktop.capture(self.app)

    def stop(self):
        pass

    def click(self, x, y):
        metadata, _ = self.desktop.interact("click", self.app, x, y, "left", 1, None)
        self.settles.append(metadata["settle"])

    def drag(self, start, end):
        metadata, _ = self.desktop.interact("drag", self.app, *start, *end)
        self.settles.append(metadata["settle"])


def variants(port: int) -> list[Variant]:
    return [
        VncdoVariant("V0", "vncdo move+click per call (current)", port,
                     ["move", "{x}", "{y}", "click", "1"]),
        VncdoVariant("V1", "vncdo move, pause 50ms, click", port,
                     ["move", "{x}", "{y}", "pause", "0.05", "click", "1"]),
        VncdoVariant("V2", "vncdo move, pause, down, hold 50ms, up", port,
                     ["move", "{x}", "{y}", "pause", "0.05", "mousedown", "1",
                      "pause", "0.05", "mouseup", "1"]),
        PersistentVariant("V3", "persistent RFB, no pauses", port, 0, 0),
        PersistentVariant("V4", "persistent RFB, 30ms move pause, 50ms hold", port, 0.03, 0.05),
        VncdoVariant("V5", "V0 with an idle second VNC client connected", port,
                     ["move", "{x}", "{y}", "click", "1"], keepalive=True),
    ]


# --- Wayland trace -------------------------------------------------------------

class Trace:
    """Reads the session log (Firefox's WAYLAND_DEBUG output) incrementally."""

    def __init__(self, path: Path):
        self.path = path

    def mark(self) -> int:
        return self.path.stat().st_size

    def since(self, mark: int) -> str:
        with self.path.open("rb") as handle:
            handle.seek(mark)
            return handle.read().decode(errors="replace")


def summarize_trace(text: str) -> dict:
    return {
        "caps": len(re.findall(r"wl_seat#\d+\.capabilities\(", text)),
        "get_pointer": len(re.findall(r"-> wl_seat#\d+\.get_pointer\(", text)),
        "release": len(re.findall(r"-> wl_pointer#\d+\.release\(", text)),
        "enter": len(re.findall(r"wl_pointer#\d+\.enter\(", text)),
        "motion": len(re.findall(r"wl_pointer#\d+\.motion\(", text)),
        "button": len(re.findall(r"wl_pointer#\d+\.button\(", text)),
    }


# --- trials --------------------------------------------------------------------

def classify(target: str, events: list[dict]) -> str:
    downs = [e for e in events if e["type"] == "pointerdown"]
    if not downs:
        return "dropped"
    kind, element = ACTIVATION[target]
    if not any(e["id"] in (target, element) for e in downs):
        return "wrong-target"
    if any(e["type"] == kind and (element is None or e["id"] == element) for e in events):
        return "ok"
    return "incomplete"


def run_trial(variant, scenario, target, events, trace, settle):
    if scenario == "after-drag":
        variant.drag(HANDLE, DROP)
        time.sleep(settle)
    mark, tmark = events.mark(), trace.mark()
    started = time.monotonic()
    variant.click(*TARGETS[target])
    elapsed = time.monotonic() - started
    time.sleep(settle)
    new = events.since(mark)
    return {"variant": variant.name, "scenario": scenario, "target": target,
            "result": classify(target, new), "inputSeconds": round(elapsed, 3),
            "dom": [{k: e.get(k) for k in ("type", "id", "x", "y", "t")}
                    for e in new if e["type"] != "pointermove"],
            "moves": sum(e["type"] == "pointermove" for e in new),
            "wayland": summarize_trace(trace.since(tmark))}


def scenarios(trials: int):
    rotation = list(TARGETS)
    yield "new-target", [rotation[i % len(rotation)] for i in range(trials)]
    yield "same-spot", ["button"] * trials
    # Alternate radios so every click should fire change.
    yield "radio-label", ["label1", "label2"] * (trials // 2)
    yield "after-drag", ["button"] * trials


def grim_timing(display: str, count: int = 10) -> float:
    env = dict(os.environ, WAYLAND_DISPLAY=display)
    started = time.monotonic()
    for _ in range(count):
        subprocess.run(["grim", "-"], env=env, stdout=subprocess.DEVNULL, check=True)
    return (time.monotonic() - started) / count


# --- session -------------------------------------------------------------------

def firefox_command(url: str, workdir: Path) -> list[str]:
    profile = workdir / "profile"
    profile.mkdir()
    # Quieter first run; nothing here affects input handling.
    (profile / "user.js").write_text(
        'user_pref("browser.shell.checkDefaultBrowser", false);\n'
        'user_pref("datareporting.policy.dataSubmissionEnabled", false);\n'
        'user_pref("browser.aboutwelcome.enabled", false);\n'
        'user_pref("trailhead.firstrun.didSeeAboutWelcome", true);\n')
    return ["env", "WAYLAND_DEBUG=client", "MOZ_ENABLE_WAYLAND=1", shutil.which("firefox"),
            "--no-remote", "--profile", str(profile), "--kiosk", url]


def launch_cage_use(url: str, workdir: Path):
    from cage_use.session import CageDesktop
    desktop = CageDesktop()
    command = firefox_command(url, workdir)
    app = desktop.launch(command[0], command[1:])["id"]
    session = desktop.sessions[app]
    log = Path(session.directory.name) / "session.log"
    return desktop, app, session.display, log


def launch(url: str, workdir: Path):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    name = "probe-" + uuid.uuid4().hex[:12]
    log = workdir / "session.log"
    with log.open("wb") as handle:
        process = subprocess.Popen(
            ["cage-session", "--port", str(port), "--name", name, "--",
             *firefox_command(url, workdir)],
            stdin=subprocess.DEVNULL, stdout=handle, stderr=handle, start_new_session=True)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        match = re.search(r"^Cage display: (\S+)$", log.read_text(errors="replace"), re.M)
        if match:
            return process, port, name, match[1], log
        if process.poll() is not None:
            break
        time.sleep(0.05)
    raise RuntimeError("Cage failed to start:\n" + log.read_text(errors="replace")[-2000:])


def stop(process, name):
    subprocess.run(["systemctl", "--user", "stop", f"cage-session-{name}.scope"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)


def wait_ready(events, log, exited):
    deadline = time.monotonic() + 30
    while not any(e["type"] == "ready" for e in events.since(0)):
        if time.monotonic() > deadline or exited() is not None:
            raise RuntimeError("Firefox never loaded the probe page:\n"
                               + log.read_text(errors="replace")[-3000:])
        time.sleep(0.1)
    time.sleep(1.5)  # let first paint and focus settle
    ready = next(e for e in events.since(0) if e["type"] == "ready")
    print(f"page ready: {ready['w']}x{ready['h']} at ({ready['sx']},{ready['sy']}) "
          f"dpr={ready['dpr']}")


def run_variants(chosen, events, trace, args):
    results = []
    for variant in chosen:
        variant.start()
        try:
            for scenario, targets in scenarios(args.trials):
                for target in targets:
                    results.append(run_trial(variant, scenario, target, events,
                                             trace, args.settle))
        finally:
            variant.stop()
            time.sleep(0.5)
        print(f"{variant.name} done: {variant.description}", flush=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--trials", type=int, default=20)
    parser.add_argument("--variants", default="V0,V1,V2,V3,V4,V5",
                        help="comma-separated: V0-V5 raw paths, CU for cage-use itself")
    parser.add_argument("--settle", type=float, default=0.6,
                        help="seconds to wait for DOM events after each click")
    parser.add_argument("--out", type=Path, help="write per-trial JSON here")
    args = parser.parse_args()

    events = Events()
    server = serve(events)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    wanted = args.variants.split(",")
    raw = [name for name in wanted if name != "CU"]
    results, settles = [], []
    try:
        if raw:
            with tempfile.TemporaryDirectory(prefix="pointer-probe-") as tmp:
                process, port, name, display, log = launch(url, Path(tmp))
                try:
                    wait_ready(events, log, process.poll)
                    print(f"grim: {grim_timing(display) * 1000:.0f} ms per capture")
                    chosen = [v for v in variants(port) if v.name in raw]
                    results += run_variants(chosen, events, Trace(log), args)
                finally:
                    stop(process, name)
        if "CU" in wanted:
            with tempfile.TemporaryDirectory(prefix="pointer-probe-") as tmp:
                events.items.clear()
                desktop, app, display, log = launch_cage_use(url, Path(tmp))
                try:
                    wait_ready(events, log, lambda: desktop.sessions[app].process.poll())
                    variant = CageUseVariant(desktop, app)
                    results += run_variants([variant], events, Trace(log), args)
                    settles = variant.settles
                finally:
                    desktop.close_all()
    finally:
        server.shutdown()

    table = defaultdict(lambda: defaultdict(int))
    for result in results:
        table[(result["variant"], result["scenario"])][result["result"]] += 1
    print(f"\n{'variant':8} {'scenario':12} {'ok':>4} {'dropped':>8} {'incompl':>8} {'wrong':>6}")
    for (variant, scenario), counts in table.items():
        print(f"{variant:8} {scenario:12} {counts['ok']:4} {counts['dropped']:8} "
              f"{counts['incomplete']:8} {counts['wrong-target']:6}")
    print("\nWayland trace totals per variant (summed over trials):")
    for variant in dict.fromkeys(r["variant"] for r in results):
        totals = defaultdict(int)
        for result in results:
            if result["variant"] == variant:
                for key, value in result["wayland"].items():
                    totals[key] += value
        print(f"  {variant}: " + ", ".join(f"{k}={v}" for k, v in totals.items()))
    if settles:
        waits = sorted(item["waitedMs"] for item in settles)
        unstable = sum(not item["stable"] for item in settles)
        print(f"\nCU settle: median {waits[len(waits) // 2]} ms, max {waits[-1]} ms, "
              f"{unstable}/{len(settles)} unstable")
    if args.out:
        args.out.write_text(json.dumps(results, indent=1))
        print(f"\nper-trial results: {args.out}")


if __name__ == "__main__":
    main()
