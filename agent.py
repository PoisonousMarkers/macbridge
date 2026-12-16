"""MacBridge agent: run this on the Mac you want to control.

Streams the screen to the viewer and injects the mouse/keyboard events it
sends back. One viewer at a time.
"""
import argparse
import hmac
import io
import json
import math
import os
import secrets
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import mss
from PIL import Image, ImageChops
from pynput.keyboard import Controller as Keyboard, Key, KeyCode
from pynput.mouse import Button, Controller as Mouse

from protocol import (CLIP_MAX, MSG_FRAME, MSG_JSON, MSG_REGION, PORT, VERSION,
                      auth_mac, recv_msg, send_json, send_msg)

CONFIG_DIR = Path.home() / ".macbridge"
BUTTONS = {1: Button.left, 2: Button.middle, 3: Button.right}
AUTH_LOCK = threading.Lock()
CLIPBOARD_OK = sys.platform == "darwin"
_UTF8 = {**os.environ, "LANG": "en_US.UTF-8"}


def clip_get():
    """Current clipboard text on the Mac ("" if it holds no text)."""
    out = subprocess.run(["pbpaste"], capture_output=True, timeout=3, env=_UTF8)
    return out.stdout.decode("utf-8", "replace")


def clip_set(text):
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=3, env=_UTF8)


def load_code():
    path = CONFIG_DIR / "agent.json"
    if path.exists():
        return json.loads(path.read_text())["code"]
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = "".join(secrets.choice(alphabet) for _ in range(10))
    path.write_text(json.dumps({"code": code}))
    os.chmod(path, 0o600)
    return code


def ensure_cert():
    cert, key = CONFIG_DIR / "cert.pem", CONFIG_DIR / "key.pem"
    if not (cert.exists() and key.exists()):
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", str(key), "-out", str(cert), "-days", "3650",
             "-subj", "/CN=macbridge"],
            check=True, capture_output=True)
        os.chmod(key, 0o600)
    return cert, key


def check_permissions():
    """Report, and if missing request, the two macOS permissions the agent needs.

    Requesting makes macOS show its prompt and list this program under Privacy &
    Security, so the user only has to switch it on.
    """
    if sys.platform != "darwin":
        return
    try:
        import Quartz
        screen = bool(Quartz.CGPreflightScreenCaptureAccess())
        if not screen:
            Quartz.CGRequestScreenCaptureAccess()
    except Exception:
        screen = None
    try:
        import ApplicationServices as AS
        trusted = bool(AS.AXIsProcessTrusted())
        if not trusted:
            AS.AXIsProcessTrustedWithOptions({AS.kAXTrustedCheckOptionPrompt: True})
    except Exception:
        trusted = None
    word = {True: "granted", False: "NOT granted", None: "unknown"}
    print(f"  Screen Recording: {word[screen]}   Accessibility: {word[trusted]}")
    if screen is False or trusted is False:
        print("  Allow it under System Settings > Privacy & Security (Screen Recording")
        print("  shows the picture, Accessibility lets the viewer type and click),")
        print("  then restart the agent.")


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class Stats:
    """Per-stage timing, printed once a second when the agent runs with --stats."""

    STAGES = ("capture", "diff", "resize", "encode", "send")

    def __init__(self, show=True):
        self.show = show
        self.lock = threading.Lock()
        self.history = []  # one dict per second, for bench.py
        self._reset(time.perf_counter())

    def _reset(self, now):
        self.since = now
        self.ms = dict.fromkeys(self.STAGES, 0.0)
        self.n = dict.fromkeys(self.STAGES, 0)
        self.frames = self.full = self.bytes = self.grabs = 0
        self.age = self.waiting = 0.0

    def add(self, stage, seconds):
        with self.lock:
            self.ms[stage] += seconds * 1000
            self.n[stage] += 1

    def grabbed(self):
        with self.lock:
            self.grabs += 1

    def wait(self, seconds):
        with self.lock:
            self.waiting += seconds

    def frame(self, size, full, age):
        with self.lock:
            self.frames += 1
            self.full += full
            self.bytes += size
            self.age += age * 1000

    def tick(self):
        now = time.perf_counter()
        with self.lock:
            span = now - self.since
            if span < 1.0:
                return
            row = {s: self.ms[s] / self.n[s] if self.n[s] else 0.0 for s in self.STAGES}
            row.update(fps=self.frames / span, grabs=self.grabs / span,
                       full=self.full, frames=self.frames,
                       kb=self.bytes / 1024 / max(self.frames, 1),
                       mbit=self.bytes * 8 / 1e6 / span,
                       age=self.age / max(self.frames, 1),
                       waiting=100 * self.waiting / span)
            self._reset(now)
        self.history.append(row)
        if self.show:
            print("  " + self.line(row), flush=True)

    @staticmethod
    def line(r):
        return (f"{r['fps']:5.1f} fps sent ({r['grabs']:5.1f} grabbed) | "
                f"capture {r['capture']:4.1f}  diff {r['diff']:4.1f}  "
                f"resize {r['resize']:4.1f}  encode {r['encode']:4.1f}  "
                f"send {r['send']:4.1f} ms | grab-to-sent {r['age']:5.1f} ms | "
                f"{r['kb']:6.1f} KB/frame  {r['mbit']:5.1f} Mbit/s | "
                f"waiting on viewer {r['waiting']:3.0f}%")


def changed_box(prev, raw, width, height):
    """Bounding box (x0, y0, x1, y1) of the pixels that differ between two
    BGRX buffers of the same size, or None if they are identical."""
    if prev == raw:
        return None
    stride, step = width * 4, 32  # compare 32 rows at a time (slices memcmp)
    top = 0
    while prev[top * stride:(top + step) * stride] == raw[top * stride:(top + step) * stride]:
        top += step
    bottom = height
    while (bottom - step > top and prev[(bottom - step) * stride:bottom * stride]
           == raw[(bottom - step) * stride:bottom * stride]):
        bottom -= step
    if bottom - top > height // 2:  # most of the screen: exact edges gain little
        return 0, top, width, bottom
    size = (width, bottom - top)
    a = memoryview(prev)[top * stride:bottom * stride]
    b = memoryview(raw)[top * stride:bottom * stride]
    box = ImageChops.difference(Image.frombuffer("RGBX", size, a, "raw", "RGBX", 0, 1),
                                Image.frombuffer("RGBX", size, b, "raw", "RGBX", 0, 1)).getbbox()
    if box is None:
        return None
    return box[0], top + box[1], box[2], top + box[3]


def scaled_size(width, height, viewport):
    """Size the frame is sent at: fitted inside the viewer's window, never enlarged."""
    if not viewport:
        return width, height
    scale = min(viewport[0] / width, viewport[1] / height, 1.0)
    if scale >= 1.0:
        return width, height
    return max(int(width * scale), 1), max(int(height * scale), 1)


def scaled_region(box, src, dst):
    """Map a changed source box to whole destination pixels.

    Returns (dest_box, source_box). Resizing source_box to dest_box gives exactly
    the pixels a full-frame resize would put there, so patches leave no seams.
    """
    (w, h), (dw, dh) = src, dst
    pad = math.ceil(w / dw) + 1  # the resize filter reads this far sideways
    x0, y0 = max(box[0] - pad, 0), max(box[1] - pad, 0)
    x1, y1 = min(box[2] + pad, w), min(box[3] + pad, h)
    dx0, dy0 = x0 * dw // w, y0 * dh // h
    dx1, dy1 = min(-(-x1 * dw // w), dw), min(-(-y1 * dh // h), dh)
    return ((dx0, dy0, dx1, dy1),
            (dx0 * w / dw, dy0 * h / dh, dx1 * w / dw, dy1 * h / dh))


class Injector:
    """Turns viewer input messages into real mouse and keyboard events."""

    def __init__(self):
        self.mouse = Mouse()
        self.kb = Keyboard()
        self.mon = None
        self.keys = set()
        self.buttons = set()

    def _move(self, m):
        if self.mon is None:
            return
        x = min(max(float(m["x"]), 0.0), 1.0)
        y = min(max(float(m["y"]), 0.0), 1.0)
        self.mouse.position = (
            self.mon["left"] + x * (self.mon["width"] - 1),
            self.mon["top"] + y * (self.mon["height"] - 1))

    @staticmethod
    def _key(name):
        if not isinstance(name, str) or not name:
            return None
        if len(name) == 1:
            return KeyCode.from_char(name)
        return getattr(Key, name, None) if name.isidentifier() else None

    def handle(self, m):
        t = m.get("t")
        if t == "m":
            self._move(m)
        elif t == "b":
            button = BUTTONS.get(m.get("b"))
            if button is None:
                return
            self._move(m)
            if m.get("d"):
                self.mouse.press(button)
                self.buttons.add(button)
            else:
                self.mouse.release(button)
                self.buttons.discard(button)
        elif t == "s":
            self.mouse.scroll(int(m.get("dx", 0)), int(m.get("dy", 0)))
        elif t == "k":
            key = self._key(m.get("k"))
            if key is None:
                return
            if m.get("d"):
                self.kb.press(key)
                self.keys.add(key)
            else:
                self.kb.release(key)
                self.keys.discard(key)
        elif t == "relall":
            self.release_all()

    def release_all(self):
        for key in list(self.keys):
            try:
                self.kb.release(key)
            except Exception:
                pass
        for button in list(self.buttons):
            try:
                self.mouse.release(button)
            except Exception:
                pass
        self.keys.clear()
        self.buttons.clear()


class Session:
    IDLE_AFTER = 2.0   # seconds without change or input before capture slows down
    IDLE_FPS = 20

    def __init__(self, conn, args, stats=None):
        self.conn = conn
        self.args = args
        self.alive = True
        self.sent = 0
        self.acked = 0
        self.viewport = None
        self.regions = False  # viewer understands changed-region frames
        self.force = True
        self.always_full = False  # bench.py: treat every grab as a full change
        self.inj = Injector()
        self.stats = stats or Stats(show=getattr(args, "stats", False))
        self.send_lock = threading.Lock()  # frames and clipboard share the socket
        self.clip_lock = threading.Lock()
        self.clip_last = None
        self.cond = threading.Condition()  # guards shot, wakes the encoder
        self.shot = None                   # newest grab not yet encoded
        self.active = time.perf_counter()  # last screen change or viewer input

    def reader(self):
        warned = False
        try:
            while self.alive:
                kind, m = recv_msg(self.conn)
                if kind != MSG_JSON or not isinstance(m, dict):
                    continue
                t = m.get("t")
                if t == "a":
                    with self.cond:
                        self.acked += int(m.get("n", 1))
                        self.cond.notify_all()
                elif t == "view":
                    self.viewport = (max(int(m["w"]), 64), max(int(m["h"]), 64))
                    self.regions = bool(m.get("regions"))
                    self.force = True
                elif t == "clip":
                    self.clip_in(m.get("text"))
                elif not self.args.view_only:
                    self.active = time.perf_counter()
                    try:
                        self.inj.handle(m)
                    except Exception as e:
                        if not warned:
                            print(f"  input injection failed: {e!r}")
                            warned = True
        except (OSError, ValueError, KeyError):
            pass
        finally:
            self.stop()

    def stop(self):
        self.alive = False
        with self.cond:
            self.cond.notify_all()

    def clip_in(self, text):
        if not self.args.clipboard or not isinstance(text, str):
            return
        if not text or len(text) > CLIP_MAX:
            return
        try:
            with self.clip_lock:
                clip_set(text)
                self.clip_last = text  # so it is not echoed back
        except (OSError, subprocess.SubprocessError):
            pass

    def clip_watch(self):
        """Send the Mac's clipboard to the viewer whenever it changes."""
        try:
            self.clip_last = clip_get()  # only changes made from now on
            while self.alive:
                time.sleep(0.4)
                with self.clip_lock:
                    text = clip_get()
                    changed = bool(text) and text != self.clip_last
                    if changed:
                        self.clip_last = text
                if changed and len(text) <= CLIP_MAX:
                    with self.send_lock:
                        send_json(self.conn, {"t": "clip", "text": text})
        except (OSError, subprocess.SubprocessError):
            pass

    def capture(self):
        """Grab the screen at the frame rate and hand the newest grab to the
        encoder. Runs in its own thread so grabbing overlaps encoding."""
        try:
            with (getattr(mss, "MSS", None) or mss.mss)() as sct:
                mon = sct.monitors[self.args.monitor]
                self.inj.mon = mon
                last = None
                due = time.perf_counter()
                while self.alive:
                    start = time.perf_counter()
                    shot = sct.grab(mon)
                    raw = shot.bgra
                    self.stats.add("capture", time.perf_counter() - start)
                    self.stats.grabbed()
                    if raw != last or self.always_full:
                        last = raw
                        self.active = start
                        with self.cond:
                            self.shot = (start, shot.size, raw)
                            self.cond.notify_all()
                    idle = start - self.active > self.IDLE_AFTER
                    due += 1.0 / (min(self.args.fps, self.IDLE_FPS) if idle else self.args.fps)
                    now = time.perf_counter()
                    if due < now:  # fell behind: do not try to catch up
                        due = now
                    else:
                        time.sleep(due - now)
        except Exception as e:
            print(f"  screen capture stopped: {e!r}")
        finally:
            self.stop()

    def next_shot(self):
        """Wait up to a second for a grab the viewer is ready for, else None."""
        deadline = time.perf_counter() + 1.0
        with self.cond:
            waited = None
            while self.alive:
                behind = self.sent - self.acked >= 2  # viewer is behind
                if self.shot is not None and not behind:
                    break
                if behind and self.shot is not None and waited is None:
                    waited = time.perf_counter()
                left = deadline - time.perf_counter()
                if left <= 0:
                    break
                self.cond.wait(left)
            if waited is not None:
                self.stats.wait(time.perf_counter() - waited)
            if not self.alive or self.shot is None or self.sent - self.acked >= 2:
                return None
            shot, self.shot = self.shot, None
            return shot

    def encode(self, size, raw, prev):
        """Turn a grab into (message type, payload), or None if nothing visible
        changed since the grab the viewer already has (prev)."""
        stats, clock = self.stats, time.perf_counter
        width, height = size
        viewport, regions = self.viewport, self.regions
        target = scaled_size(width, height, viewport)
        t0 = clock()
        full = (self.force or self.always_full or prev is None
                or prev[0] != size or prev[2] != target)
        self.force = False
        box = (0, 0, width, height)
        if not full:
            box = changed_box(prev[1], raw, width, height)
            stats.add("diff", clock() - t0)
            if box is None:
                return None
            if not regions:
                box = (0, 0, width, height)
            full = box == (0, 0, width, height)
        t0 = clock()
        if full:
            head = b""
            img = Image.frombuffer("RGB", size, raw, "raw", "BGRX", 0, 1)
            if target != size:
                img = img.resize(target, Image.BILINEAR, reducing_gap=2.0)
        else:
            if target == size:
                dest = source = box
            else:
                dest, source = scaled_region(box, size, target)
            # Convert only the rows the patch needs (plus what the filter reads).
            pad = math.ceil(height / target[1]) + 1
            top = max(int(source[1]) - pad, 0)
            bottom = min(math.ceil(source[3]) + pad, height)
            rows = memoryview(raw)[top * width * 4:bottom * width * 4]
            img = Image.frombuffer("RGB", (width, bottom - top), rows, "raw", "BGRX", 0, 1)
            source = (source[0], source[1] - top, source[2], source[3] - top)
            head = struct.pack(">HH", dest[0], dest[1])
            if target == size:
                img = img.crop(source)
            else:
                img = img.resize((dest[2] - dest[0], dest[3] - dest[1]),
                                 Image.BILINEAR, box=source)
        stats.add("resize", clock() - t0)
        t0 = clock()
        buf = io.BytesIO()
        buf.write(head)
        img.save(buf, "JPEG", quality=self.args.quality)
        stats.add("encode", clock() - t0)
        return (MSG_FRAME if full else MSG_REGION), buf.getvalue(), target

    def run(self):
        threading.Thread(target=self.reader, daemon=True).start()
        if self.args.clipboard:
            threading.Thread(target=self.clip_watch, daemon=True).start()
        threading.Thread(target=self.capture, daemon=True).start()
        prev = None  # (size, raw, sent size) of the grab the viewer has
        try:
            while self.alive:
                self.stats.tick()
                shot = self.next_shot()
                if shot is None:
                    continue
                grabbed, size, raw = shot
                out = self.encode(size, raw, prev)
                if out is None:
                    continue
                kind, payload, target = out
                prev = (size, raw, target)
                t0 = time.perf_counter()
                with self.send_lock:
                    send_msg(self.conn, kind, payload)
                now = time.perf_counter()
                self.stats.add("send", now - t0)
                self.stats.frame(len(payload), kind == MSG_FRAME, now - grabbed)
                with self.cond:
                    self.sent += 1
        except OSError:
            pass
        finally:
            self.stop()
            self.inj.release_all()


def authenticate(conn, code, cert_der):
    nonce = secrets.token_hex(16)
    send_json(conn, {"t": "hello", "v": VERSION, "nonce": nonce})
    kind, m = recv_msg(conn)
    if kind != MSG_JSON or m.get("t") != "auth":
        return False
    expected = auth_mac(code, "c", nonce, cert_der)
    if not hmac.compare_digest(expected, str(m.get("mac", ""))):
        time.sleep(1.0)  # slows down guessing; AUTH_LOCK makes it global
        send_json(conn, {"t": "denied"})
        return False
    send_json(conn, {"t": "ok", "mac": auth_mac(code, "s", str(m["nonce"]), cert_der)})
    return True


def main():
    ap = argparse.ArgumentParser(description="MacBridge agent (run on the Mac)")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--fps", type=int, default=60, help="highest frame rate")
    ap.add_argument("--quality", type=int, default=80, help="JPEG quality 1-95")
    ap.add_argument("--monitor", type=int, default=1, help="1 = main display")
    ap.add_argument("--view-only", action="store_true", help="ignore viewer input")
    ap.add_argument("--stats", action="store_true",
                    help="print frame rate and per-stage timing every second")
    ap.add_argument("--show-code", action="store_true",
                    help="print the pairing code and exit")
    ap.add_argument("--no-clipboard", dest="clipboard", action="store_false",
                    help="do not share the clipboard")
    args = ap.parse_args()
    args.fps = min(max(args.fps, 1), 240)
    args.clipboard = args.clipboard and CLIPBOARD_OK

    CONFIG_DIR.mkdir(exist_ok=True)
    code = load_code()
    if args.show_code:
        print(f"{code[:5]}-{code[5:]}")
        return
    cert, key = ensure_cert()
    cert_der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(("0.0.0.0", args.port))
    except OSError as e:
        sys.exit(f"Cannot listen on port {args.port} ({e.strerror}). "
                 "Is another MacBridge agent already running?")
    server.listen(4)
    server.settimeout(0.5)  # so Ctrl+C is noticed

    print("MacBridge agent running")
    print(f"  Address:      {lan_ip()}  (or {socket.gethostname()})  port {args.port}")
    if sys.stdout.isatty():
        print(f"  Pairing code: {code[:5]}-{code[5:]}")
    else:  # output is going to a log file: keep the code out of it
        print("  Pairing code: not logged; run agent.py --show-code to see it")
    check_permissions()
    print("  Ctrl+C to stop.")

    def terminate(*_):  # launchd stops the agent with SIGTERM
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    try:
        while True:
            try:
                raw, addr = server.accept()
            except socket.timeout:
                continue
            raw.settimeout(10)
            raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                conn = ctx.wrap_socket(raw, server_side=True)
                with AUTH_LOCK:
                    ok = authenticate(conn, code, cert_der)
            except (OSError, ValueError, KeyError, AttributeError):
                raw.close()
                continue
            if not ok:
                print(f"  rejected {addr[0]} (wrong pairing code)")
                conn.close()
                continue
            print(f"  viewer connected from {addr[0]}")
            conn.settimeout(None)
            Session(conn, args).run()
            conn.close()
            print("  viewer disconnected")
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
