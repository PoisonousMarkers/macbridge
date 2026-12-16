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
import queue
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

try:  # native mouse events on the Mac; pynput covers the rest
    import Quartz
except ImportError:
    Quartz = None

try:  # plays the PC's microphone into a virtual sound device; optional
    import sounddevice
except (ImportError, OSError):
    sounddevice = None

from protocol import (APP_VERSION, AUDIO_RATE, CLIP_MAX, DISCOVER, MSG_AUDIO, MSG_FILE,
                      MSG_FRAME, MSG_JSON, MSG_MIC, MSG_REGION, MSG_VIDEO, PORT, VERSION,
                      FileInbox, SoundBuffer, auth_mac, recv_msg, send_file, send_json,
                      send_msg)

CONFIG_DIR = Path.home() / ".macbridge"
BUTTONS = {1: Button.left, 2: Button.middle, 3: Button.right}
AUTH_LOCK = threading.Lock()
HELPER_SRC = Path(__file__).resolve().with_name("capture.swift")
HELPER_BIN = Path(__file__).resolve().with_name(".build") / "mbcapture"
CLIPBOARD_OK = sys.platform == "darwin"
_UTF8 = {**os.environ, "LANG": "en_US.UTF-8"}


def clip_get():
    """Current clipboard text on the Mac ("" if it holds no text)."""
    out = subprocess.run(["pbpaste"], capture_output=True, timeout=3, env=_UTF8)
    return out.stdout.decode("utf-8", "replace")


def clip_set(text):
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=3, env=_UTF8)


def answer_discovery(port):
    """Let viewers on the same network find this Mac: answer the broadcast
    question with this computer's name and address. Says nothing secret; the
    pairing code is still needed to connect."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", port))
    except OSError:
        return  # discovery is a convenience; the address can still be typed
    name = ""
    if sys.platform == "darwin":
        try:
            name = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True,
                                  timeout=3).stdout.decode("utf-8", "replace").strip()
        except (OSError, subprocess.SubprocessError):
            pass
    host = socket.gethostname()
    reply = json.dumps({"t": "macbridge", "name": name or host, "host": host,
                        "port": port, "v": VERSION}).encode("utf-8")
    while True:
        try:
            data, sender = sock.recvfrom(64)
            if data.strip() == DISCOVER:
                sock.sendto(reply, sender)
        except OSError:
            time.sleep(0.5)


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


HELPER_AUDIO = False  # the helper in use understands --audio
DISPLAY_SRC = Path(__file__).resolve().with_name("display.m")
DISPLAY_BIN = HELPER_BIN.with_name("mbdisplay")


def packaged(name):
    """A helper program that came built inside the packaged app (MacBridge.app),
    or None when running from the source files."""
    if not getattr(sys, "frozen", False):
        return None
    path = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / name
    return path if path.exists() else None


def display_helper():
    """Path of the virtual-display helper, compiled on first use, or None."""
    if packaged("mbdisplay"):
        return packaged("mbdisplay")
    if sys.platform != "darwin" or not DISPLAY_SRC.exists():
        return None
    if DISPLAY_BIN.exists() and DISPLAY_BIN.stat().st_mtime >= DISPLAY_SRC.stat().st_mtime:
        return DISPLAY_BIN
    try:
        DISPLAY_BIN.parent.mkdir(exist_ok=True)
        built = subprocess.run(
            ["xcrun", "clang", "-fobjc-arc", "-O2", "-framework", "Foundation",
             "-framework", "CoreGraphics", str(DISPLAY_SRC), "-o", str(DISPLAY_BIN)],
            capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"  display helper not built ({e!r})")
        return None
    if built.returncode != 0:
        lines = (built.stderr or built.stdout).strip().splitlines()
        errors = [line for line in lines if "error" in line]
        print(f"  display helper not built ({(errors or lines or ['clang failed'])[0]})")
        return None
    return DISPLAY_BIN


def capture_helper():
    """Path of the native capture and H.264 helper, compiled on first use.
    None if it cannot be built (no Xcode tools); the agent then sends JPEG."""
    global HELPER_AUDIO
    if packaged("mbcapture"):
        HELPER_AUDIO = True
        return packaged("mbcapture")
    if sys.platform != "darwin" or not HELPER_SRC.exists():
        return None
    if HELPER_BIN.exists() and HELPER_BIN.stat().st_mtime >= HELPER_SRC.stat().st_mtime:
        HELPER_AUDIO = True
        return HELPER_BIN
    print("  Building the video helper (once, about 10 seconds)...", flush=True)
    fresh = HELPER_BIN.with_name(HELPER_BIN.name + ".new")
    problem = None
    try:
        HELPER_BIN.parent.mkdir(exist_ok=True)
        built = subprocess.run(
            ["xcrun", "swiftc", "-O", "-swift-version", "5", str(HELPER_SRC),
             "-o", str(fresh)], capture_output=True, text=True, timeout=600)
        if built.returncode != 0:
            lines = (built.stderr or built.stdout).strip().splitlines()
            errors = [line for line in lines if "error:" in line]
            problem = (errors or lines or ["swiftc failed"])[0]
    except (OSError, subprocess.SubprocessError) as e:
        problem = repr(e)
    if problem is None:
        os.replace(fresh, HELPER_BIN)
        HELPER_AUDIO = True
        return HELPER_BIN
    if HELPER_BIN.exists():  # keep the one built from older source: video, no sound
        print(f"  Video helper not rebuilt ({problem}); using the previous one, without sound.")
        return HELPER_BIN
    print(f"  Video helper not built ({problem}); using JPEG. "
          "Install Xcode or its command line tools for video.")
    return None


def display_id(mon):
    """The macOS display that an mss monitor (left, top, ...) is."""
    err, ids, count = Quartz.CGGetActiveDisplayList(16, None, None)
    for did in list(ids or [])[:count]:
        bounds = Quartz.CGDisplayBounds(did)
        if int(bounds.origin.x) == mon["left"] and int(bounds.origin.y) == mon["top"]:
            return did
    return Quartz.CGMainDisplayID()


def display_modes(did):
    """The resolutions a display offers, largest first, as (width, height,
    sharp, mode). Only the ones the Mac's own Displays settings offers: where
    the display has sharp (HiDPI) modes only those, and one per width (the
    full-height one; the shorter twin just leaves the notch strip unused).
    The resolution in use is always in the list."""
    key = getattr(Quartz, "kCGDisplayShowDuplicateLowResolutionModes", None)
    modes = Quartz.CGDisplayCopyAllDisplayModes(did, {key: True} if key else None) or []
    best = {}
    for mode in modes:
        if not Quartz.CGDisplayModeIsUsableForDesktopGUI(mode):
            continue
        width, height = Quartz.CGDisplayModeGetWidth(mode), Quartz.CGDisplayModeGetHeight(mode)
        sharp = Quartz.CGDisplayModeGetPixelWidth(mode) > width
        rank = (sharp, Quartz.CGDisplayModeGetRefreshRate(mode))
        if (width, height) not in best or rank > best[(width, height)][0]:
            best[(width, height)] = (rank, mode)
    found = [(w, h, rank[0], mode) for (w, h), (rank, mode) in best.items()]
    if any(sharp for _, _, sharp, _ in found):
        found = [entry for entry in found if entry[2]]
    return common_modes(found, Quartz.CGDisplayCopyDisplayMode(did))[:8]


def common_modes(found, now=None):
    """One (width, height, sharp, mode) per width, largest first, keeping the
    resolution in use even if it is not the usual one for its width."""
    current = ((Quartz.CGDisplayModeGetWidth(now), Quartz.CGDisplayModeGetHeight(now))
               if now is not None else None)
    found = sorted(found, key=lambda entry: (-entry[0], -entry[1]))
    tallest = {}
    for entry in found:
        tallest.setdefault(entry[0], entry)
    return [entry for entry in found
            if tallest[entry[0]] is entry or (entry[0], entry[1]) == current]


def set_display_mode(did, mode):
    """Switch a display's resolution until logout (the Mac's own setting in
    System Settings is not rewritten)."""
    err, config = Quartz.CGBeginDisplayConfiguration(None)
    if err:
        return False
    Quartz.CGConfigureDisplayWithDisplayMode(config, did, mode, None)
    return Quartz.CGCompleteDisplayConfiguration(config, Quartz.kCGConfigureForSession) == 0


def copied_files():
    """Paths of the files copied in Finder (on the Mac's clipboard)."""
    from AppKit import NSURL, NSPasteboard
    urls = NSPasteboard.generalPasteboard().readObjectsForClasses_options_(
        [NSURL], {"NSPasteboardURLReadingFileURLsOnly": True}) or []
    paths = [str(url.path()) for url in urls if url.isFileURL()]
    return [path for path in paths if os.path.isfile(path)]


class MicOut:
    """Plays the PC's microphone into a virtual sound device (BlackHole), which
    Mac apps can choose as their microphone."""

    def __init__(self):
        self.stream = None
        self.buffer = SoundBuffer()
        self.device = self.find()

    @staticmethod
    def find():
        if sounddevice is None:
            return None
        try:
            for index, device in enumerate(sounddevice.query_devices()):
                if "blackhole" in device["name"].lower() and device["max_output_channels"] >= 2:
                    return index
        except Exception:
            pass
        return None

    def hint(self):
        if sounddevice is None:
            return "Run install-mac.command again on the Mac to add microphone support"
        if self.device is None:
            return "Install the free BlackHole 2ch sound device on the Mac first"
        return ""

    def play(self, sound):
        if self.device is None:
            return
        if self.stream is None:
            def fill(out, frames, when, status):
                out[:] = self.buffer.pull(len(out))
            self.stream = sounddevice.RawOutputStream(
                samplerate=AUDIO_RATE, channels=2, dtype="int16", device=self.device,
                latency="low", callback=fill)
            self.stream.start()
        self.buffer.push(sound)

    def close(self):
        stream, self.stream = self.stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass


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
        del self.history[:-3600]  # an hour is plenty
        if self.show:
            print("  " + self.line(row), flush=True)

    def summary(self):
        """Averages over the seconds in which frames were sent, for the log."""
        rows = [r for r in self.history if r["frames"]]
        if not rows:
            return "no frames sent"
        n = len(rows)
        return (f"{sum(r['fps'] for r in rows) / n:.1f} fps while the screen changed, "
                f"{sum(r['age'] for r in rows) / n:.1f} ms screen-to-sent, "
                f"{sum(r['mbit'] for r in rows) / n:.1f} Mbit/s, "
                f"waiting on viewer {sum(r['waiting'] for r in rows) / n:.0f}%")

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


def pixel_size(mon):
    """The monitor's size in real pixels (mss reports points)."""
    try:
        import Quartz
        err, ids, n = Quartz.CGGetDisplaysWithPoint((mon["left"] + 1, mon["top"] + 1), 1, None, None)
        mode = Quartz.CGDisplayCopyDisplayMode(ids[0])
        w, h = Quartz.CGDisplayModeGetPixelWidth(mode), Quartz.CGDisplayModeGetPixelHeight(mode)
        if w >= mon["width"] and h >= mon["height"]:
            return w, h
    except Exception:
        pass
    return mon["width"], mon["height"]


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


class Scroller(threading.Thread):
    """Plays mouse-wheel notches out as smooth pixel scrolling.

    A Mac expects the fine-grained scrolling of a trackpad. Each notch adds a
    distance to travel, which is then paid out in small steps that ease out;
    notches in quick succession travel further, and a notch the other way
    cancels what is left.
    """

    NOTCH = 90.0   # pixels for one wheel notch at speed 1 (about 3 lines of text)
    RATE = 120     # steps a second
    EASE = {"off": 0.0, "regular": 0.045, "high": 0.09}  # ease-out time constant, s
    QUICK = 0.12   # notches closer together than this count as a fast spin
    BOOST = 0.15   # extra distance per notch of a fast spin, up to...
    BOOST_MAX = 10  # ...this many notches (x2.5)
    CRAWL = 150.0  # slowest speed in px/s, so the tail of the ease-out ends

    def __init__(self, emit, speed=1.0, smooth="regular", reverse=False):
        super().__init__(daemon=True)
        self.emit = emit  # emit(right_px, up_px) with whole numbers
        self.speed = speed
        self.tau = self.EASE.get(smooth, self.EASE["regular"])
        self.reverse = reverse
        self.cv = threading.Condition()
        self.left = [0.0, 0.0]   # distance still to travel: [horizontal, vertical]
        self.carry = [0.0, 0.0]  # fractions of a pixel not yet sent
        self.last = [-1e9, -1e9]
        self.streak = [0, 0]
        self.start()

    def wheel(self, dx, dy):
        """Add wheel movement in notches (fractions allowed)."""
        now = time.perf_counter()
        if self.reverse:
            dy = -dy
        with self.cv:
            for axis, notches in ((0, dx), (1, dy)):
                if not notches:
                    continue
                opposite = self.left[axis] * notches < 0
                if opposite:  # stop at once and go the other way
                    self.left[axis] = self.carry[axis] = 0.0
                if opposite or now - self.last[axis] > self.QUICK:
                    self.streak[axis] = 0
                elif abs(notches) >= 1:
                    self.streak[axis] = min(self.streak[axis] + 1, self.BOOST_MAX)
                self.last[axis] = now
                gain = 1 + self.BOOST * self.streak[axis] if abs(notches) >= 1 else 1
                self.left[axis] += notches * self.NOTCH * self.speed * gain
            self.cv.notify()

    def halt(self):
        with self.cv:
            self.left = [0.0, 0.0]
            self.carry = [0.0, 0.0]

    def step(self, dt):
        """Whole pixels to send for a time step of dt seconds."""
        out = [0, 0]
        for axis in (0, 1):
            left = self.left[axis]
            if not left:
                continue
            if self.tau:
                move = left * (1 - math.exp(-dt / self.tau))
                floor = min(abs(left), self.CRAWL * dt)
                if abs(move) < floor:
                    move = math.copysign(floor, left)
            else:
                move = left
            self.left[axis] = left - move
            total = self.carry[axis] + move
            if abs(self.left[axis]) < 0.01:  # finished: send what is owed
                total, self.left[axis] = round(total), 0.0
            out[axis] = int(total)
            self.carry[axis] = total - out[axis] if self.left[axis] else 0.0
        return out

    def run(self):
        tick = 1.0 / self.RATE
        while True:
            with self.cv:
                while not (self.left[0] or self.left[1]):
                    self.cv.wait()
            before = time.perf_counter() - tick
            while True:
                now = time.perf_counter()
                with self.cv:
                    if not (self.left[0] or self.left[1]):
                        break
                    out = self.step(min(now - before, 0.05))
                before = now
                if out[0] or out[1]:
                    try:
                        self.emit(out[0], out[1])
                    except Exception:
                        pass
                time.sleep(max(tick - (time.perf_counter() - now), 0.001))


class MacPointer:
    """Mouse events posted straight to macOS, with what a real mouse provides:
    click counts (so double-click selects a word), drag events while a button
    is held, the modifier keys that are down, and pixel-precise scrolling."""

    KINDS = None

    def __init__(self):
        Q = Quartz
        self.KINDS = {
            1: (Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp,
                Q.kCGEventLeftMouseDragged, Q.kCGMouseButtonLeft),
            2: (Q.kCGEventOtherMouseDown, Q.kCGEventOtherMouseUp,
                Q.kCGEventOtherMouseDragged, Q.kCGMouseButtonCenter),
            3: (Q.kCGEventRightMouseDown, Q.kCGEventRightMouseUp,
                Q.kCGEventRightMouseDragged, Q.kCGMouseButtonRight),
        }
        self.held = []          # buttons down, oldest first
        self.mods = {}          # modifier keys the viewer holds: name -> flag
        self.pos = (0.0, 0.0)
        self.clicks = 1
        self.last_down = (None, -1e9, (0.0, 0.0))  # button, time, position
        try:
            from AppKit import NSEvent
            self.double = float(NSEvent.doubleClickInterval())
        except Exception:
            self.double = 0.5

    def flags(self):
        """Modifier keys the viewer is holding down right now.

        Kept by the agent itself (see hold) instead of asking macOS: after a
        shortcut is injected with Control set (Mission Control, switching
        desktops), macOS can go on reporting Control as down, and every click
        that copied it became a Control-click, which is a right-click."""
        flags = 0
        for mask in self.mods.values():
            flags |= mask
        return flags

    def hold(self, name, down):
        """Note a modifier key going down or up; name is the viewer's key name."""
        mask = {"cmd": Quartz.kCGEventFlagMaskCommand, "ctrl": Quartz.kCGEventFlagMaskControl,
                "alt": Quartz.kCGEventFlagMaskAlternate, "alt_r": Quartz.kCGEventFlagMaskAlternate,
                "shift": Quartz.kCGEventFlagMaskShift, "shift_r": Quartz.kCGEventFlagMaskShift}.get(name)
        if mask is None:
            return
        if down:
            self.mods[name] = mask
        else:
            self.mods.pop(name, None)

    def _post(self, kind, button):
        event = Quartz.CGEventCreateMouseEvent(None, kind, self.pos, button)
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventClickState, self.clicks)
        Quartz.CGEventSetFlags(event, self.flags())
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def move(self, pos):
        self.pos = pos
        if self.held:
            _, _, dragged, number = self.KINDS[self.held[0]]
            self._post(dragged, number)
        else:
            self._post(Quartz.kCGEventMouseMoved, Quartz.kCGMouseButtonLeft)

    def press(self, button):
        now = time.perf_counter()
        last, when, where = self.last_down
        near = abs(where[0] - self.pos[0]) <= 4 and abs(where[1] - self.pos[1]) <= 4
        again = last == button and now - when <= self.double and near
        self.clicks = self.clicks + 1 if again else 1
        self.last_down = (button, now, self.pos)
        down, _, _, number = self.KINDS[button]
        self._post(down, number)
        if button not in self.held:
            self.held.append(button)

    def release(self, button):
        _, up, _, number = self.KINDS[button]
        self._post(up, number)
        if button in self.held:
            self.held.remove(button)

    def scroll(self, right, up):
        """Scroll by whole pixels. Shift turns a vertical wheel sideways, as on
        Windows; Shift is then left off the event so macOS does not do it again."""
        flags = self.flags()
        if flags & Quartz.kCGEventFlagMaskShift and not right:
            right, up = -up, 0
            flags &= ~Quartz.kCGEventFlagMaskShift
        # Quartz counts up and LEFT as positive.
        event = Quartz.CGEventCreateScrollWheelEvent(
            None, Quartz.kCGScrollEventUnitPixel, 2, int(up), int(-right))
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGScrollWheelEventIsContinuous, 1)
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def tap(self, keycode, flags=0):
        """Press and release a key with exactly these modifiers, then put the
        modifiers back to what the viewer is really holding."""
        for down in (True, False):
            event = Quartz.CGEventCreateKeyboardEvent(None, keycode, down)
            Quartz.CGEventSetFlags(event, flags)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        # The shortcut's modifiers were never pressed as keys, so tell macOS
        # they are up; otherwise it may keep treating Control or Command as held.
        held = self.flags()
        for mask, key in ((Quartz.kCGEventFlagMaskControl, 59), (Quartz.kCGEventFlagMaskCommand, 55)):
            if flags & mask and not held & mask:
                event = Quartz.CGEventCreateKeyboardEvent(None, key, False)
                Quartz.CGEventSetFlags(event, held)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)


# Things a trackpad or Magic Mouse does that a PC mouse cannot: (key code,
# modifiers). They are the standard macOS shortcuts (System Settings >
# Keyboard > Keyboard Shortcuts > Mission Control), so they must be enabled there.
if Quartz is not None:
    _CMD = Quartz.kCGEventFlagMaskCommand
    _CTRL_ARROW = (Quartz.kCGEventFlagMaskControl | Quartz.kCGEventFlagMaskSecondaryFn
                   | Quartz.kCGEventFlagMaskNumericPad)
    ACTIONS = {
        "back": (33, _CMD),            # Command-[
        "forward": (30, _CMD),         # Command-]
        "zoom_in": (24, _CMD),         # Command-=
        "zoom_out": (27, _CMD),        # Command--
        "mission": (126, _CTRL_ARROW),   # Control-Up: Mission Control
        "expose": (125, _CTRL_ARROW),    # Control-Down: this app's windows
        "space_left": (123, _CTRL_ARROW),   # Control-Left
        "space_right": (124, _CTRL_ARROW),  # Control-Right
        "desktop": (103, Quartz.kCGEventFlagMaskSecondaryFn),  # F11: show desktop
    }
else:
    ACTIONS = {}


class Injector:
    """Turns viewer input messages into real mouse and keyboard events."""

    def __init__(self, args=None):
        self.kb = Keyboard()
        self.mon = None
        self.keys = set()
        self.buttons = set()
        self.zoom = 0.0
        self.ptr = MacPointer() if Quartz is not None else None
        self.mouse = None if self.ptr else Mouse()
        self.scroller = None
        if self.ptr:
            self.scroller = Scroller(self.ptr.scroll,
                                     speed=getattr(args, "scroll_speed", 1.0),
                                     smooth=getattr(args, "scroll_smooth", "regular"),
                                     reverse=getattr(args, "scroll_reverse", False))

    def _move(self, m):
        if self.mon is None:
            return
        mon = m.get("_mon") or self.mon  # _mon: the other window's display, during a drag
        x = min(max(float(m["x"]), 0.0), 1.0)
        y = min(max(float(m["y"]), 0.0), 1.0)
        pos = (mon["left"] + x * (mon["width"] - 1),
               mon["top"] + y * (mon["height"] - 1))
        if not self.ptr:
            self.mouse.position = pos
        elif pos != self.ptr.pos:  # a click where the pointer already is needs no move
            self.ptr.move(pos)

    @staticmethod
    def _key(name):
        if not isinstance(name, str) or not name:
            return None
        if len(name) == 1:
            return KeyCode.from_char(name)
        return getattr(Key, name, None) if name.isidentifier() else None

    def act(self, name):
        if self.ptr and name in ACTIONS:
            self.ptr.tap(*ACTIONS[name])

    def _button(self, m):
        number, down = m.get("b"), bool(m.get("d"))
        if number in (6, 7):  # the mouse's side buttons
            if down:
                self.act("back" if number == 6 else "forward")
            return
        if number not in BUTTONS:
            return
        self._move(m)
        if self.ptr:
            if down:
                self.ptr.press(number)
                self.buttons.add(number)
            else:
                self.ptr.release(number)
                self.buttons.discard(number)
            return
        button = BUTTONS[number]
        if down:
            self.mouse.press(button)
            self.buttons.add(button)
        else:
            self.mouse.release(button)
            self.buttons.discard(button)

    def handle(self, m):
        t = m.get("t")
        if t == "m":
            self._move(m)
        elif t == "b":
            self._button(m)
        elif t == "s":
            dx, dy = float(m.get("dx", 0)), float(m.get("dy", 0))
            if not (math.isfinite(dx) and math.isfinite(dy)):
                return
            dx, dy = max(-50.0, min(dx, 50.0)), max(-50.0, min(dy, 50.0))
            if self.scroller:
                self.scroller.wheel(dx, dy)
            else:
                self.mouse.scroll(int(dx), int(dy))
        elif t == "z":  # Ctrl+wheel on the PC: zoom, one step per notch
            amount = float(m.get("d", 0))
            if not math.isfinite(amount):
                return
            if self.zoom * amount < 0:
                self.zoom = 0.0
            self.zoom += max(-10.0, min(amount, 10.0))
            while abs(self.zoom) >= 1:
                self.act("zoom_in" if self.zoom > 0 else "zoom_out")
                self.zoom -= math.copysign(1, self.zoom)
        elif t == "act":
            name = m.get("a")
            if name in ("mission", "expose", "space_left", "space_right", "desktop"):
                self.act(name)
        elif t == "k":
            key = self._key(m.get("k"))
            if key is None:
                return
            if self.ptr:
                self.ptr.hold(m.get("k"), bool(m.get("d")))
            if m.get("d"):
                self.kb.press(key)
                self.keys.add(key)
            else:
                self.kb.release(key)
                self.keys.discard(key)
        elif t == "relall":
            self.release_all()

    def release_all(self):
        if self.scroller:
            self.scroller.halt()
        for key in list(self.keys):
            try:
                self.kb.release(key)
            except Exception:
                pass
        for button in list(self.buttons):
            try:
                if self.ptr:
                    self.ptr.release(button)
                else:
                    self.mouse.release(button)
            except Exception:
                pass
        self.keys.clear()
        self.buttons.clear()
        if self.ptr:
            self.ptr.mods.clear()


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
        self.video = False    # viewer can decode H.264
        self.viewed = threading.Event()  # the viewer said how big its window is
        self.done = threading.Event()    # run() has finished and cleaned up
        self.heartbeat = False           # viewer promises a message every 2 s
        self.heard = time.perf_counter() # last message from the viewer
        self.why = None                  # reason the agent ended the session
        self.want_key = False
        self.mon_index = getattr(args, "monitor", 1)  # the display being shown
        self.epoch = 0             # goes up when capture has to start over
        self.can_audio = False     # viewer can play sound
        self.audio = False         # viewer wants sound now
        self.sounding = False      # the helper in use was started with sound
        self.streamed = False      # the helper in use has delivered video
        self.no_sound = False      # capture with sound would not start for this viewer
        self.virtual = None        # (process, width, height, mirror, number) of the added display
        self.owner = None          # second window: the main window's session
        self.extras = []           # main window: the sessions of its second windows
        self.switching = False     # the displays are being changed: capture waits
        self.mic = None            # MicOut, made when the first microphone sound arrives
        self.inbox = FileInbox(Path.home() / "Downloads")
        self.outgoing = 0          # number of the last file transfer sent
        self.helper_args = []  # extra helper options (tests)
        self.force = True
        self.always_full = False  # bench.py: treat every grab as a full change
        self.inj = Injector(args)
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
                self.heard = time.perf_counter()
                if kind == MSG_FILE and not self.args.view_only:
                    self.inbox.part(m)
                    continue
                if kind == MSG_MIC and not self.args.view_only:
                    self.mic_in(m)
                    continue
                if kind != MSG_JSON or not isinstance(m, dict):
                    continue
                t = m.get("t")
                if t == "hb":
                    continue
                if t in ("file", "file_end", "fetch", "set"):
                    if not self.args.view_only:
                        self.option(t, m)
                    continue
                if t == "a":
                    with self.cond:
                        self.acked += int(m.get("n", 1))
                        self.cond.notify_all()
                elif t == "view":
                    self.viewport = (max(int(m["w"]), 64), max(int(m["h"]), 64))
                    self.regions = bool(m.get("regions"))
                    self.video = bool(m.get("video"))
                    self.can_audio = bool(m.get("audio"))
                    self.heartbeat = bool(m.get("hb"))
                    self.force = True
                    self.viewed.set()
                    with self.cond:
                        self.cond.notify_all()
                elif t == "key":
                    self.want_key = True
                elif t == "clip":
                    self.clip_in(m.get("text"))
                elif not self.args.view_only:
                    self.active = time.perf_counter()
                    m.pop("_mon", None)
                    if m.get("o"):  # a drag carried into the viewer's other window
                        m["_mon"] = self.other_monitor()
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

    # ---------- sound, displays, resolutions, files ----------
    def tell(self, obj):
        try:
            with self.send_lock:
                send_json(self.conn, obj)
        except OSError:
            pass

    def mic_in(self, sound):
        try:
            if self.mic is None:
                self.mic = MicOut()
            self.mic.play(sound)
        except Exception as e:
            if self.mic is not None and self.mic.device is not None:
                print(f"  microphone playback failed: {e!r}")
                self.mic.device = None

    def info(self):
        """What the viewer's options menu needs to know about this Mac."""
        out = {"t": "info", "display": self.mon_index, "displays": [], "modes": [], "mode": -1,
               "audio": bool(HELPER_AUDIO and getattr(self.args, "helper", None)
                             and getattr(self.args, "audio", True) and self.video
                             and not self.no_sound),
               "files": 1, "mic": 0, "mic_hint": "", "virtual": 0,
               "can_virtual": int(sys.platform == "darwin"
                                  and bool(packaged("mbdisplay") or DISPLAY_SRC.exists()))}
        if self.owner is not None:  # a second window shows the added display and nothing else
            virtual = self.owner.virtual
            out.update(extra=1, audio=False)
            if virtual:
                out["virtual"] = {"w": virtual[1], "h": virtual[2], "mirror": 0}
            return out
        if self.virtual:
            out["virtual"] = {"w": self.virtual[1], "h": self.virtual[2],
                              "mirror": int(self.virtual[3]), "display": self.virtual[4]}
        try:
            probe = MicOut()
            out["mic"], out["mic_hint"] = int(probe.device is not None), probe.hint()
        except Exception:
            pass
        try:
            with (getattr(mss, "MSS", None) or mss.mss)() as sct:
                monitors = [dict(m) for m in sct.monitors[1:]]
            for number, mon in enumerate(monitors, 1):
                name = f"Display {number}"
                if Quartz is not None and Quartz.CGDisplayIsBuiltin(display_id(mon)):
                    name = "Built-in display"
                out["displays"].append({"i": number, "name": name,
                                        "w": mon["width"], "h": mon["height"]})
            if Quartz is not None and 1 <= self.mon_index <= len(monitors):
                did = display_id(monitors[self.mon_index - 1])
                now = Quartz.CGDisplayCopyDisplayMode(did)
                current = (Quartz.CGDisplayModeGetWidth(now), Quartz.CGDisplayModeGetHeight(now))
                for number, (w, h, sharp, _) in enumerate(display_modes(did)):
                    out["modes"].append({"w": w, "h": h, "sharp": int(sharp)})
                    if (w, h) == current:
                        out["mode"] = number
        except Exception as e:
            print(f"  could not list displays: {e!r}")
        return out

    def option(self, t, m):
        if t in ("file", "file_end"):
            try:
                note = self.inbox.message(m)
            except (OSError, ValueError, KeyError) as e:
                self.tell({"t": "file_done", "id": m.get("id"), "ok": 0, "name": str(e)})
                return
            if note and note[0] == "saved":
                print(f"  received {note[1]} into Downloads")
                self.tell({"t": "file_done", "id": m.get("id"), "ok": 1, "name": note[1]})
        elif t == "fetch":
            threading.Thread(target=self.fetch, daemon=True).start()
        elif t == "set":
            threading.Thread(target=self.change, args=(m,), daemon=True).start()

    def fetch(self):
        """Send the viewer the files copied in Finder."""
        try:
            paths = copied_files()
        except Exception as e:
            print(f"  could not read copied files: {e!r}")
            paths = []
        if not paths:
            self.tell({"t": "file_none"})
            return
        for path in paths[:50]:
            self.outgoing += 1
            try:
                send_file(self.conn, self.send_lock, self.outgoing, path, lambda: self.alive)
            except OSError:
                return

    def virtual_off(self, keep_windows=False):
        """Remove the added display; macOS puts the others back as they were."""
        virtual, self.virtual = self.virtual, None
        if not keep_windows:
            for extra in list(self.extras):
                extra.kick("its display was removed")
        if not virtual:
            return False
        proc = virtual[0]
        try:
            proc.stdin.close()
            proc.wait(3)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
        return True

    def virtual_on(self, width, height, mirror):
        """Give the Mac a display of this size. With mirror, its other displays
        show the same picture, so the whole desktop takes the size; without, it
        is an extra display that a second viewer window shows."""
        self.virtual_off(keep_windows=not mirror)
        helper = display_helper()
        if not helper:
            return "The Mac could not build its display helper"
        width = min(max(int(width), 640), 3840) & ~1
        height = min(max(int(height), 480), 2160) & ~1
        sharp = width * 2 <= 3840 and height * 2 <= 2160  # room to draw at Retina sharpness
        proc = subprocess.Popen(
            [str(helper), "--width", str(width), "--height", str(height),
             "--hidpi", str(int(sharp)), "--mirror", str(int(bool(mirror)))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        line = proc.stdout.readline()  # "id N", or nothing if it gave up
        if not line.startswith(b"id "):
            why = proc.stderr.read().decode("utf-8", "replace").strip() or "no reason given"
            print(f"  virtual display not made: {why}")
            proc.kill()
            return f"The Mac would not add a display ({why})"
        time.sleep(1.5)  # let macOS rearrange the desktop
        number = 1
        try:
            bounds = Quartz.CGDisplayBounds(int(line.split()[1]))
            with (getattr(mss, "MSS", None) or mss.mss)() as sct:
                for index, mon in enumerate(sct.monitors[1:], 1):
                    if (mon["left"], mon["top"]) == (int(bounds.origin.x), int(bounds.origin.y)):
                        number = index
        except Exception as e:
            print(f"  could not find the new display: {e!r}")
        self.virtual = (proc, width, height, bool(mirror), number)
        if mirror:
            self.mon_index = number
        print(f"  virtual display {width}x{height}" + (" (mirrored)" if mirror else " (extra)"))
        return ""

    def other_monitor(self):
        """The display the viewer's other window shows: the added display for
        the main window, the main window's display for a second window. None
        if there is no other window."""
        if self.owner is not None:
            number = self.owner.mon_index
        elif self.virtual and not self.virtual[3]:
            number = self.virtual[4]
        else:
            return None
        known = getattr(self, "_other", None)
        if known and known[0] == number and time.perf_counter() - known[1] < 1.0:
            return known[2]
        try:
            with (getattr(mss, "MSS", None) or mss.mss)() as sct:
                mon = dict(sct.monitors[number]) if 1 <= number < len(sct.monitors) else None
        except Exception:
            mon = None
        self._other = (number, time.perf_counter(), mon)
        return mon

    def retarget(self, sessions, work):
        """Run work() (which adds or removes a display) with these sessions'
        capture held back, then start their capture again on the new layout."""
        for session in sessions:
            session.switching = True
            session.epoch += 1
        try:
            return work()
        finally:
            virtual = self.virtual
            for session in sessions:
                if session.owner is not None and virtual:
                    session.mon_index = virtual[4]
                session.force = True
                session.switching = False

    def change(self, m):
        """Apply {"t": "set", ...} from the viewer's options menu."""
        if self.owner is not None:
            # A second window may only resize or remove its own display; the
            # main window's session owns it.
            if "virtual" in m:
                wanted = dict(m["virtual"], mirror=0) if m["virtual"] else 0
                self.owner.change({"t": "set", "virtual": wanted})
            self.tell(self.info())
            return
        try:
            if "virtual" in m:
                wanted = m["virtual"]

                def work():
                    if wanted:
                        return self.virtual_on(wanted.get("w", 1920), wanted.get("h", 1080),
                                               wanted.get("mirror", 1))
                    if self.virtual_off():
                        time.sleep(1.5)
                        self.mon_index = getattr(self.args, "monitor", 1)
                    return ""

                problem = self.retarget([self] + list(self.extras), work)
                if problem:
                    self.tell({"t": "note", "text": problem})
                for extra in list(self.extras):
                    extra.tell(extra.info())
            if "audio" in m:
                self.audio = bool(m["audio"])
                if self.audio and not self.sounding:
                    self.epoch += 1  # start the helper again, with sound
            if "display" in m:
                number = int(m["display"])
                with (getattr(mss, "MSS", None) or mss.mss)() as sct:
                    count = len(sct.monitors) - 1
                if 1 <= number <= count and number != self.mon_index:
                    self.mon_index = number
                    self.force = True
                    self.epoch += 1
            if "mode" in m and Quartz is not None:
                did = display_id(self.monitor())
                modes = display_modes(did)
                number = int(m["mode"])
                if 0 <= number < len(modes) and set_display_mode(did, modes[number][3]):
                    time.sleep(1.0)  # let the display settle before capturing it again
                    self.force = True
                    self.epoch += 1
        except Exception as e:
            print(f"  option not applied ({m}): {e!r}")
        self.tell(self.info())

    def stop(self):
        self.alive = False
        with self.cond:
            self.cond.notify_all()

    def kick(self, why):
        """End the session from outside: unblocks reads and sends on the socket."""
        if self.why is None:
            self.why = why
        self.stop()
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    SILENT_AFTER = 15.0   # viewer with heartbeat: seconds without any message
    STALLED_AFTER = 30.0  # older viewer: seconds without acknowledging frames

    def watchdog(self):
        """Drop a viewer that has gone away without closing the connection
        (PC asleep, viewer frozen, network gone), so it cannot hold the agent."""
        acked, since = self.acked, time.perf_counter()
        while self.alive:
            time.sleep(1.0)
            now = time.perf_counter()
            if self.acked != acked or self.sent == self.acked:
                acked, since = self.acked, now
            if self.heartbeat and now - self.heard > self.SILENT_AFTER:
                self.kick(f"no word from the viewer for {self.SILENT_AFTER:.0f} seconds")
            elif not self.heartbeat and now - since > self.STALLED_AFTER:
                self.kick("viewer stopped acknowledging frames")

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
                index = self.mon_index
                mon = sct.monitors[index]
                self.inj.mon = mon
                last = None
                due = time.perf_counter()
                epoch = self.epoch
                while self.alive:
                    if self.epoch != epoch:  # another display or resolution was chosen
                        return self.capture()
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

    def monitor(self):
        with (getattr(mss, "MSS", None) or mss.mss)() as sct:
            index = self.mon_index if 1 <= self.mon_index < len(sct.monitors) else 1
            return dict(sct.monitors[index])

    def run_video(self):
        """Stream H.264 from the capture helper. Returns when the session ends,
        or when video cannot continue and JPEG should take over."""
        helper = getattr(self.args, "helper", None)
        if not helper or not self.video:
            return
        restarts = 0  # times in a row the helper stopped soon after starting
        while self.alive and self.video:
            while self.alive and self.switching:
                time.sleep(0.1)  # a display is being added or removed
            mon = self.monitor()
            self.inj.mon = mon
            viewport, epoch = self.viewport, self.epoch
            # Video may use the display's real pixels, so a large viewer window
            # gets a sharper picture than the point size mss grabs.
            sharp = pixel_size(mon)
            width, height = scaled_size(sharp[0], sharp[1], viewport)
            cmd = [str(helper), "--width", str(width), "--height", str(height),
                   "--fps", str(self.args.fps),
                   "--bitrate", str(int(self.args.bitrate * 1_000_000)),
                   "--origin-x", str(mon["left"]), "--origin-y", str(mon["top"])]
            self.sounding = bool(self.audio and self.can_audio and HELPER_AUDIO
                                 and getattr(self.args, "audio", True) and not self.no_sound)
            if self.sounding:
                cmd += ["--audio", "1"]
            try:
                proc = subprocess.Popen(cmd + self.helper_args, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except OSError as e:
                print(f"  video helper did not start ({e}); using JPEG")
                return
            packets = queue.Queue()
            threading.Thread(target=self.helper_out, args=(proc, packets), daemon=True).start()
            threading.Thread(target=self.helper_err, args=(proc,), daemon=True).start()
            begun = time.perf_counter()
            self.streamed = False  # set once this helper's video reaches the viewer
            try:
                ended = self.pump_video(proc, packets, viewport, epoch)
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                proc.terminate()
                try:
                    proc.wait(2)
                except subprocess.TimeoutExpired:
                    proc.kill()
            if time.perf_counter() - begun > 8:
                restarts = 0
            if ended and self.alive and self.streamed and restarts < 6:
                # It had been working: the Mac's displays changed under it
                # (a display added, removed or resized). Start it again, with
                # sound as before.
                restarts += 1
                print("  video helper stopped; starting it again")
                self.force = True
                time.sleep(0.5)
                continue
            if ended and self.alive and self.sounding:
                # macOS can refuse capture that includes sound even though the
                # screen alone is allowed. Keep the video and go without sound,
                # for this viewer only: the next connection tries sound again.
                print("  video with sound did not start; carrying on without sound")
                self.no_sound = True
                self.tell(self.info())
                continue
            if ended:  # the helper stopped by itself
                if self.alive:
                    print("  video stopped; using JPEG for this viewer")
                return

    @staticmethod
    def helper_out(proc, packets):
        """Read [type][uint32 length][uint16 ms][H.264] packets from the helper."""
        read = proc.stdout.read
        try:
            while True:
                head = read(5)
                if len(head) < 5:
                    break
                (length,) = struct.unpack(">I", head[1:])
                body = read(length)
                if len(body) < length or length < 2:
                    break
                if head[:1] == b"A":
                    packets.put(("A", 0, body))
                    continue
                packets.put((head[:1] == b"K", struct.unpack(">H", body[:2])[0], body[2:]))
        except (OSError, ValueError):
            pass
        packets.put(None)

    @staticmethod
    def helper_err(proc):
        try:
            for line in proc.stderr:
                print("  video: " + line.decode("utf-8", "replace").rstrip(), flush=True)
        except (OSError, ValueError):
            pass

    def pump_video(self, proc, packets, viewport, epoch):
        """Forward packets until the window size changes (returns False) or the
        helper ends (returns True)."""
        stats = self.stats
        skipping = False  # viewer fell behind: drop until a fresh key frame
        asked = False
        started = time.perf_counter()
        first = True
        while self.alive:
            stats.tick()
            if self.viewport != viewport or self.epoch != epoch or not self.video:
                return False
            try:
                packet = packets.get(timeout=0.2)
            except queue.Empty:
                if first and time.perf_counter() - started > 5:
                    print("  video helper sent nothing in 5 seconds")
                    return True
                continue
            if packet is None:
                return True
            key, late, data = packet
            if key == "A":  # sound: pass it on unless the viewer is far behind
                if self.audio and self.sent - self.acked < 15:
                    with self.send_lock:
                        send_msg(self.conn, MSG_AUDIO, data)
                continue
            if first:
                print("  sending H.264 video", flush=True)
            first = False
            self.streamed = True
            behind = self.sent - self.acked
            if not skipping and behind >= 15:
                skipping, asked = True, False
            if self.want_key:
                self.want_key = False
                skipping, asked = True, False
            if skipping:
                if key and behind <= 3:
                    skipping = False
                else:
                    if not asked and behind <= 3:
                        asked = True
                        try:
                            proc.stdin.write(b"k\n")
                            proc.stdin.flush()
                        except OSError:
                            return True
                    continue
            t0 = time.perf_counter()
            with self.send_lock:
                send_msg(self.conn, MSG_VIDEO, (b"\x01" if key else b"\x00") + data)
            took = time.perf_counter() - t0
            stats.add("encode", late / 1000)
            stats.add("send", took)
            stats.frame(len(data), key, late / 1000 + took)
            stats.grabbed()
            with self.cond:
                self.sent += 1
        return False

    def run(self):
        threading.Thread(target=self.reader, daemon=True).start()
        if self.args.clipboard and self.owner is None:  # one clipboard link is enough
            threading.Thread(target=self.clip_watch, daemon=True).start()
        threading.Thread(target=self.watchdog, daemon=True).start()
        self.viewed.wait(3)  # sizes and abilities arrive in the first message
        try:
            self.tell(self.info())
            self.run_video()
            if self.alive:
                self.force = True
                self.tell(self.info())  # sound goes with video
                self.run_jpeg()
        except OSError:
            pass
        finally:
            self.stop()
            self.inj.release_all()
            self.inbox.close()
            self.virtual_off()
            if self.mic is not None:
                self.mic.close()
            self.done.set()

    def run_jpeg(self):
        threading.Thread(target=self.capture, daemon=True).start()
        prev = None  # (size, raw, sent size) of the grab the viewer has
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


def keepalive(sock):
    """Have TCP notice a viewer that vanished (about 10 seconds)."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        idle = getattr(socket, "TCP_KEEPALIVE", None) or getattr(socket, "TCP_KEEPIDLE", None)
        if idle is None and sys.platform == "darwin":
            idle = 0x10  # TCP_KEEPALIVE, missing from older Pythons
        if idle is not None:
            sock.setsockopt(socket.IPPROTO_TCP, idle, 5)
        if hasattr(socket, "TCP_KEEPINTVL"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 2)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
    except OSError:
        pass


def authenticate(conn, code, cert_der):
    nonce = secrets.token_hex(16)
    send_json(conn, {"t": "hello", "v": VERSION, "nonce": nonce})
    kind, m = recv_msg(conn)
    if kind != MSG_JSON or m.get("t") != "auth":
        return False
    expected = auth_mac(code, "c", nonce, cert_der)
    if not hmac.compare_digest(expected, str(m.get("mac", ""))):
        with AUTH_LOCK:  # one wrong guess a second in total, however many connect
            time.sleep(1.0)
        send_json(conn, {"t": "denied"})
        return False
    send_json(conn, {"t": "ok", "mac": auth_mac(code, "s", str(m["nonce"]), cert_der)})
    return m


def main():
    ap = argparse.ArgumentParser(description="MacBridge agent (run on the Mac)")
    ap.add_argument("--version", action="version", version=f"MacBridge {APP_VERSION}")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--fps", type=int, default=60, help="highest frame rate")
    ap.add_argument("--quality", type=int, default=80, help="JPEG quality 1-95")
    ap.add_argument("--monitor", type=int, default=1, help="1 = main display")
    ap.add_argument("--view-only", action="store_true", help="ignore viewer input")
    ap.add_argument("--no-video", dest="video", action="store_false",
                    help="always send JPEG, never H.264 video")
    ap.add_argument("--bitrate", type=float, default=20,
                    help="video data rate in Mbit/s (default 20)")
    ap.add_argument("--scroll-speed", type=float, default=1.0,
                    help="wheel distance multiplier (default 1.0)")
    ap.add_argument("--scroll-smooth", choices=("off", "regular", "high"),
                    default="regular", help="how much wheel scrolling glides")
    ap.add_argument("--scroll-reverse", action="store_true",
                    help="swap the wheel's up and down")
    ap.add_argument("--stats", action="store_true",
                    help="print frame rate and per-stage timing every second")
    ap.add_argument("--show-code", action="store_true",
                    help="print the pairing code and exit")
    ap.add_argument("--no-clipboard", dest="clipboard", action="store_false",
                    help="do not share the clipboard")
    ap.add_argument("--no-audio", dest="audio", action="store_false",
                    help="never capture the Mac's sound")
    args = ap.parse_args()
    args.fps = min(max(args.fps, 1), 240)
    args.bitrate = min(max(args.bitrate, 0.5), 200)
    args.scroll_speed = min(max(args.scroll_speed, 0.1), 10)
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
    server.listen(16)
    server.settimeout(0.5)  # so Ctrl+C is noticed

    print(f"MacBridge agent {APP_VERSION} running")
    print(f"  Address:      {lan_ip()}  (or {socket.gethostname()})  port {args.port}")
    if sys.stdout.isatty():
        print(f"  Pairing code: {code[:5]}-{code[5:]}")
    else:  # output is going to a log file: keep the code out of it
        print("  Pairing code: not logged; run agent.py --show-code to see it")
    threading.Thread(target=answer_discovery, args=(args.port,), daemon=True).start()
    check_permissions()
    args.helper = capture_helper() if args.video else None
    print("  Video: " + ("H.264 for viewers that support it, otherwise JPEG"
                         if args.helper else "off, sending JPEG"))
    print("  Ctrl+C to stop.")

    def terminate(*_):  # launchd stops the agent with SIGTERM
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    slot = threading.Lock()
    current = [None]                         # the session being served
    handshakes = threading.Semaphore(8)      # unauthenticated connections at once

    def serve(raw, addr):
        """One connection, in its own thread: handshake, pairing, then the
        session. A newly paired viewer takes over from the current one."""
        try:
            try:
                raw.settimeout(10)
                raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                keepalive(raw)
                conn = ctx.wrap_socket(raw, server_side=True)
                ok = authenticate(conn, code, cert_der)
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                raw.close()
                return
            finally:
                handshakes.release()
            if not ok:
                print(f"  rejected {addr[0]} (wrong pairing code)", flush=True)
                conn.close()
                return
            conn.settimeout(None)
            session = Session(conn, args)
            main_session = current[0]
            if ok.get("extra"):
                # A second window of the viewer that is already connected: it
                # shows the added display and does not take over.
                if (main_session is None or not main_session.alive
                        or not main_session.virtual or main_session.virtual[3]):
                    conn.close()
                    return
                session.owner = main_session
                session.mon_index = main_session.virtual[4]
                session.no_sound = True
                main_session.extras.append(session)
                print(f"  second window connected from {addr[0]}", flush=True)
                try:
                    session.run()
                finally:
                    if session in main_session.extras:
                        main_session.extras.remove(session)
            else:
                with slot:
                    old, current[0] = current[0], session
                if old is not None:
                    old.kick("another viewer connected")
                    old.done.wait(5)
                print(f"  viewer connected from {addr[0]}", flush=True)
                session.run()
                with slot:
                    if current[0] is session:
                        current[0] = None
            try:
                conn.close()
            except OSError:
                pass
            why = f"{session.why}; " if session.why else ""
            print(f"  viewer {addr[0]} disconnected ({why}{session.stats.summary()})",
                  flush=True)
        except Exception as e:  # never let one connection take the agent down
            print(f"  connection from {addr[0]} failed: {e!r}", flush=True)

    try:
        while True:
            try:
                raw, addr = server.accept()
            except socket.timeout:
                continue
            except OSError:
                time.sleep(0.2)
                continue
            if not handshakes.acquire(blocking=False):
                raw.close()  # too many connections that have not paired yet
                continue
            threading.Thread(target=serve, args=(raw, addr), daemon=True).start()
    except KeyboardInterrupt:
        session = current[0]
        if session is not None:  # let go of any keys and buttons held down
            session.kick("agent stopped")
            session.done.wait(3)
        print("\nstopped")


if __name__ == "__main__":
    main()
