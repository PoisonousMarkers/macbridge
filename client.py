"""MacBridge viewer: run this on the PC. Shows the Mac in a window.

The status bar under the picture has buttons for the common actions.
Host key is Right Ctrl (tap it by itself for the list of shortcuts):
  Right Ctrl + F   fullscreen on/off
  Right Ctrl + B   show or hide the bottom bar
  Right Ctrl + G   capture system keys (Win, Alt+Tab) on/off
  Right Ctrl + Q   quit
  Right Ctrl + Up / Down        Mission Control / the current app's windows
  Right Ctrl + Left / Right     previous / next desktop
  Right Ctrl + D                show the desktop
"""
import argparse
import ctypes
import ctypes.wintypes
import io
import json
import math
import os
import secrets
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import traceback
import warnings
from pathlib import Path

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
import pygame

import updates

from protocol import (APP_VERSION, AUDIO_RATE, CLIP_MAX, MSG_AUDIO, MSG_FILE, MSG_FRAME,
                      MSG_JSON, MSG_MIC, MSG_REGION, MSG_VIDEO, PORT, FileInbox, SoundBuffer,
                      auth_mac, recv_msg, send_file, send_json, send_msg)

try:  # plays the Mac's sound and records the PC's microphone; optional
    import sounddevice
except (ImportError, OSError):
    sounddevice = None

try:  # H.264 video needs PyAV and NumPy; without them the agent sends JPEG
    import av
    import numpy
except ImportError:
    av = None

CONFIG = Path.home() / ".macbridge" / "client.json"
HOST_KEY = pygame.K_RCTRL

# PC key -> Mac key. Ctrl acts as Command so Ctrl+C / Ctrl+V / Ctrl+T work
# the way they do on Windows; the Windows key acts as Mac Control.
KEYS = {
    pygame.K_LCTRL: "cmd", pygame.K_LGUI: "ctrl", pygame.K_RGUI: "ctrl",
    pygame.K_LALT: "alt", pygame.K_RALT: "alt_r",
    pygame.K_LSHIFT: "shift", pygame.K_RSHIFT: "shift_r",
    pygame.K_RETURN: "enter", pygame.K_KP_ENTER: "enter",
    pygame.K_ESCAPE: "esc", pygame.K_BACKSPACE: "backspace",
    pygame.K_TAB: "tab", pygame.K_SPACE: "space", pygame.K_DELETE: "delete",
    pygame.K_UP: "up", pygame.K_DOWN: "down", pygame.K_LEFT: "left",
    pygame.K_RIGHT: "right", pygame.K_HOME: "home", pygame.K_END: "end",
    pygame.K_PAGEUP: "page_up", pygame.K_PAGEDOWN: "page_down",
    pygame.K_CAPSLOCK: "caps_lock",
    pygame.K_KP_PLUS: "+", pygame.K_KP_MINUS: "-", pygame.K_KP_MULTIPLY: "*",
    pygame.K_KP_DIVIDE: "/", pygame.K_KP_PERIOD: ".",
}
KEYS.update({getattr(pygame, f"K_F{i}"): f"f{i}" for i in range(1, 13)})
KEYS.update({getattr(pygame, f"K_KP{i}"): str(i) for i in range(10)})
# Right Ctrl + key: things a Mac does with trackpad gestures.
GESTURES = {
    pygame.K_UP: "mission", pygame.K_DOWN: "expose",
    pygame.K_LEFT: "space_left", pygame.K_RIGHT: "space_right",
    pygame.K_d: "desktop",
}
MODIFIERS = {"cmd", "ctrl", "alt", "alt_r", "shift", "shift_r", "caps_lock"}


def key_name(key):
    if key in KEYS:
        return KEYS[key]
    if 32 < key < 127:
        return chr(key)
    return None


ENDED = {"lost": False}  # how the last run() ended, for a second window's exit code


def viewer_command():
    """The start of a command line that runs the viewer: from the source files
    with this Python, or, in the packaged app, the app itself."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--viewer"]
    return [sys.executable, str(Path(__file__).resolve())]


def open_second_window(host, port, beside, size):
    """Start another viewer that shows the Mac's added display, placed against
    the window `beside`. Returns the process."""
    command = viewer_command() + [host, "--port", str(port), "--extra", "--beside",
                                  str(int(beside or 0)), "--size", f"{size[0]}x{size[1]}"]
    # All three given: started without a console (from the launcher) there are
    # no handles to pass on, and Windows refuses to start the process otherwise.
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def connect(host, port, code, extra=False):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # trust comes from the pairing code below
    raw = socket.create_connection((host, port), timeout=10)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock = ctx.wrap_socket(raw)
    cert_der = sock.getpeercert(binary_form=True)
    kind, hello = recv_msg(sock)
    if kind != MSG_JSON or hello.get("t") != "hello":
        raise ConnectionError("not a MacBridge agent")
    nonce = secrets.token_hex(16)
    send_json(sock, {"t": "auth", "nonce": nonce, "extra": int(extra),
                     "mac": auth_mac(code, "c", hello["nonce"], cert_der)})
    kind, reply = recv_msg(sock)
    if kind != MSG_JSON or reply.get("t") != "ok":
        raise PermissionError("wrong pairing code")
    if reply.get("mac") != auth_mac(code, "s", nonce, cert_der):
        raise PermissionError("agent could not prove it knows the pairing code")
    sock.settimeout(None)
    return sock


class Receiver(threading.Thread):
    """Queues frames for the main loop, which draws and acks them.

    A whole-screen frame (F, or a video key frame) replaces everything queued
    before it; changed regions (R) and other video frames (V) build on what
    came before them, so none may be dropped.
    """

    def __init__(self, sock, sound=None, inbox=None):
        super().__init__(daemon=True)
        self.sock = sock
        self.sound = sound   # SoundBuffer the Mac's sound goes into
        self.inbox = inbox   # FileInbox for files the Mac sends
        self.info = None     # the newest {"t": "info"} not yet taken
        self.notes = []      # file news for the main loop: (what, name)
        self.lock = threading.Lock()
        self.frames = []
        self.unacked = 0
        self.bytes = 0    # picture data received, for the status bar
        self.codec = ""
        self.clip = None
        self.dead = False

    def run(self):
        try:
            while True:
                kind, payload = recv_msg(self.sock)
                if kind in (MSG_FRAME, MSG_REGION, MSG_VIDEO):
                    with self.lock:
                        if kind == MSG_FRAME or (kind == MSG_VIDEO and payload[:1] == b"\x01"):
                            self.frames.clear()  # a whole picture: older ones are moot
                        self.frames.append((kind, payload))
                        self.unacked += 1
                        self.bytes += len(payload)
                        self.codec = "H.264" if kind == MSG_VIDEO else "JPEG"
                    wake()
                elif kind == MSG_AUDIO:
                    if self.sound is not None:
                        self.sound.push(payload)
                elif kind == MSG_FILE:
                    if self.inbox is not None:
                        self.inbox.part(payload)
                elif isinstance(payload, dict):
                    self.control(payload)
        except (OSError, ValueError, KeyError):
            self.dead = True
            if self.inbox is not None:
                self.inbox.close()
            wake()

    def control(self, m):
        t = m.get("t")
        note = None
        if t == "clip":
            with self.lock:
                self.clip = m.get("text")
            return
        if t == "info":
            with self.lock:
                self.info = m
        elif t in ("file", "file_end") and self.inbox is not None:
            note = self.inbox.message(m)
            if note and note[0] != "saved":
                note = None
        elif t == "file_done":
            note = ("sent" if m.get("ok") else "failed", str(m.get("name", "")))
        elif t == "file_none":
            note = ("none", "")
        elif t == "note":
            note = ("note", str(m.get("text", ""))[:200])
        if note:
            with self.lock:
                self.notes.append(note)
        wake()

    def take_news(self):
        with self.lock:
            info, notes = self.info, self.notes
            self.info, self.notes = None, []
        return info, notes

    def take(self):
        with self.lock:
            frames, n = self.frames, self.unacked
            self.frames, self.unacked = [], 0
        return frames, n

    def take_clip(self):
        with self.lock:
            clip, self.clip = self.clip, None
        return clip


WAKE = pygame.event.custom_type()


def wake():
    """Wake the main loop from the receiver thread as soon as a frame is in."""
    try:
        pygame.event.post(pygame.event.Event(WAKE))
    except pygame.error:
        pass  # queue full or pygame shut down; the loop wakes by itself soon


def draw(image, kind, data):
    """Apply one frame message. Returns the picture to show (None if unusable)."""
    if kind == MSG_FRAME:
        return pygame.image.load(io.BytesIO(data), "frame.jpg").convert()
    if image is None or len(data) < 4:
        return image
    x, y = struct.unpack(">HH", data[:4])
    patch = pygame.image.load(io.BytesIO(data[4:]), "frame.jpg")
    image.blit(patch, (x, y))
    return image


class VideoDecoder:
    """Decodes the agent's H.264 stream into pygame surfaces."""

    def __init__(self):
        self.ctx = None
        self.pending = None  # newest decoded picture not yet turned into a surface
        self.broken = False  # set when the stream cannot be decoded: ask for a key frame

    def feed(self, data):
        key = data[:1] == b"\x01"
        if key:
            self.ctx = av.CodecContext.create("h264", "r")
            self.ctx.thread_type = "SLICE"  # frame threading would delay pictures
        elif self.ctx is None:
            return  # joined mid-stream: wait for a key frame
        try:
            for frame in self.ctx.decode(av.Packet(data[1:])):
                self.pending = frame
        except Exception:  # av raises several error types for damaged data
            self.ctx = None
            self.broken = True

    def surface(self):
        """The newest picture as a surface, or None if nothing new was decoded."""
        frame, self.pending = self.pending, None
        if frame is None:
            return None
        # Odd widths come back with padded rows; pygame needs them packed.
        pixels = numpy.ascontiguousarray(frame.to_ndarray(format="bgra"))
        return pygame.image.frombuffer(pixels, (frame.width, frame.height), "BGRA").convert()


def set_grab(on):
    """Send system keys (Win, Alt+Tab) to the Mac instead of Windows."""
    try:
        if hasattr(pygame.event, "set_keyboard_grab"):
            pygame.event.set_keyboard_grab(on)
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                pygame.Window.from_display_module().grab_keyboard = on
    except Exception:
        pass


def fit_rect(image_size, window_size):
    iw, ih = image_size
    ww, wh = window_size
    scale = min(ww / iw, wh / ih)
    w, h = max(int(iw * scale), 1), max(int(ih * scale), 1)
    return pygame.Rect((ww - w) // 2, (wh - h) // 2, w, h)


BG = (16, 17, 20)
BAR_BG = (30, 30, 32)            # the same neutral dark as the title bar
BAR_LINE = (52, 52, 56)
BAR_FG = (226, 226, 230)
BAR_MUTED = (146, 146, 153)
BTN_BG = (46, 46, 50)
BTN_HOVER = (66, 66, 72)
KEYS_BG = (24, 62, 110)          # key capture switched on: macOS blue, dimmed
KEYS_FG = (120, 186, 255)
GOOD = (63, 185, 80)
STATUS = {"good": GOOD, "weak": (254, 188, 46), "lost": (255, 95, 87)}
TITLE_BG = (40, 40, 43)          # a dark macOS window's title bar
TITLE_BG_IDLE = (32, 32, 34)
LIGHTS = {"close": (255, 95, 87), "min": (254, 188, 46), "full": (40, 200, 64)}
LIGHT_IDLE = (78, 78, 82)
VIEW_CFG = Path.home() / ".macbridge" / "viewer.json"
HELP = [
    ("Right Ctrl + F", "Full screen on / off"),
    ("Right Ctrl + B", "Show or hide the bottom bar"),
    ("Right Ctrl + G", "Send Windows key and Alt+Tab to the Mac, or keep them here"),
    ("Right Ctrl + Up / Down", "Mission Control / this app's windows"),
    ("Right Ctrl + Left / Right", "Previous / next desktop"),
    ("Right Ctrl + D", "Show the desktop"),
    ("Right Ctrl + Q", "Disconnect"),
    ("Ctrl / Win / Alt", "Act as Command / Control / Option"),
    ("Ctrl + wheel", "Zoom"),
    ("Shift + wheel", "Scroll sideways"),
]


def link_quality(sock):
    """(round trip in ms, bytes resent, stalls, bytes waiting to be
    acknowledged, bytes acknowledged so far) for this connection, from
    Windows' own TCP statistics; None where those are not available."""
    try:
        c = ctypes

        class Info(c.Structure):  # TCP_INFO_v0
            _fields_ = [("State", c.c_uint32), ("Mss", c.c_uint32),
                        ("ConnectionTimeMs", c.c_uint64), ("Timestamps", c.c_ubyte),
                        ("RttUs", c.c_uint32), ("MinRttUs", c.c_uint32),
                        ("BytesInFlight", c.c_uint32), ("Cwnd", c.c_uint32),
                        ("SndWnd", c.c_uint32), ("RcvWnd", c.c_uint32),
                        ("RcvBuf", c.c_uint32), ("BytesOut", c.c_uint64),
                        ("BytesIn", c.c_uint64), ("BytesReordered", c.c_uint32),
                        ("BytesRetrans", c.c_uint32), ("FastRetrans", c.c_uint32),
                        ("DupAcksIn", c.c_uint32), ("TimeoutEpisodes", c.c_uint32),
                        ("SynRetrans", c.c_ubyte)]

        info, version, got = Info(), c.c_uint32(0), c.c_uint32(0)
        failed = c.windll.ws2_32.WSAIoctl(
            c.c_size_t(sock.fileno()), 0xD8000027, c.byref(version), 4,
            c.byref(info), c.sizeof(info), c.byref(got), None, None)
        if not failed:
            return (info.RttUs / 1000, info.BytesRetrans, info.TimeoutEpisodes, info.BytesInFlight,
                    info.BytesOut - info.BytesRetrans - info.BytesInFlight)
    except Exception:
        pass
    return None


def work_area(hwnd=None):
    """The usable part of the monitor the window (or else the pointer) is on."""
    try:
        from ctypes import wintypes

        class Info(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT),
                        ("work", wintypes.RECT), ("flags", wintypes.DWORD)]

        u = ctypes.windll.user32
        u.MonitorFromWindow.restype = u.MonitorFromPoint.restype = ctypes.c_void_p
        u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        u.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        if hwnd:
            monitor = u.MonitorFromWindow(hwnd, 2)
        else:
            point = wintypes.POINT()
            u.GetCursorPos(ctypes.byref(point))
            monitor = u.MonitorFromPoint(point, 2)
        info = Info()
        info.size = ctypes.sizeof(Info)
        if u.GetMonitorInfoW(monitor, ctypes.byref(info)):
            r = info.work
            return pygame.Rect(r.left, r.top, r.right - r.left, r.bottom - r.top)
    except Exception:
        pass
    try:
        return pygame.Rect((0, 0), pygame.display.get_desktop_sizes()[0])
    except (pygame.error, IndexError):
        return pygame.Rect(0, 0, 1920, 1080)


class TitleBarHook:
    """Windows only: takes the native title bar away so the viewer can draw
    its own, while Windows still does the dragging, edge resizing, snapping,
    double-click maximise and the window shadow."""

    WM_NCCALCSIZE, WM_NCHITTEST = 0x0083, 0x0084
    HTCLIENT, HTCAPTION, HTTOP, HTTOPLEFT, HTTOPRIGHT = 1, 2, 12, 13, 14

    def __init__(self):
        from ctypes import wintypes
        self.wintypes = wintypes
        self.height = 0      # height of the drawn title bar, in pixels
        self.grip = 6        # top edge strip that resizes the window
        self.buttons = []    # rects inside the title bar that take clicks
        self.enabled = True  # off in full screen
        self.sizable = True  # False for a fixed-size window (the launcher)
        self.aspect = 0.0    # picture width / height to hold while resizing; 0 = free
        self.chrome_h = 0    # height of our own bars, which sit outside the picture
        self.procs = {}      # window handle -> its original window procedure
        self.dock = None     # second window: keeps it attached to the main one
        u = self.u = ctypes.windll.user32
        result = ctypes.c_ssize_t
        args = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
        u.CallWindowProcW.restype = result
        u.CallWindowProcW.argtypes = [ctypes.c_void_p] + args
        u.DefWindowProcW.restype = result
        u.DefWindowProcW.argtypes = args
        u.SetWindowLongPtrW.restype = ctypes.c_void_p
        u.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        self.callback = ctypes.WINFUNCTYPE(result, *args)(self.proc)  # keep alive

    def attach(self):
        """Hook the current pygame window (a new one may appear after set_mode)."""
        hwnd = pygame.display.get_wm_info().get("window")
        if not hwnd or hwnd in self.procs:
            return
        self.procs[hwnd] = self.u.SetWindowLongPtrW(
            hwnd, -4, ctypes.cast(self.callback, ctypes.c_void_p))
        # Make Windows recalculate the frame with our rules.
        self.u.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0020)

    def resize(self, w, h, center=False):
        """Give the window exactly this inner size, kept on its monitor."""
        hwnd = pygame.display.get_wm_info().get("window")
        outer, inner = self.wintypes.RECT(), self.wintypes.RECT()
        self.u.GetWindowRect(hwnd, ctypes.byref(outer))
        self.u.GetClientRect(hwnd, ctypes.byref(inner))
        w += (outer.right - outer.left) - inner.right
        h += (outer.bottom - outer.top) - inner.bottom
        desk = work_area(hwnd)
        if center:
            x, y = desk.x + (desk.w - w) // 2, desk.y + (desk.h - h) // 2
        else:
            x = min(max(outer.left, desk.x), max(desk.right - w, desk.x))
            y = min(max(outer.top, desk.y), max(desk.bottom - h, desk.y))
        self.u.SetWindowPos(hwnd, 0, x, max(y, desk.y), w, h, 0x0004 | 0x0010)
        pygame.event.pump()

    def keep_shape(self, hwnd, edge, r):
        """While an edge or corner is dragged, adjust the proposed window so
        the picture area keeps the Mac's shape (no bars beside the picture)."""
        outer, inner = self.wintypes.RECT(), self.wintypes.RECT()
        self.u.GetWindowRect(hwnd, ctypes.byref(outer))
        self.u.GetClientRect(hwnd, ctypes.byref(inner))
        extra_w = (outer.right - outer.left) - inner.right
        extra_h = (outer.bottom - outer.top) - inner.bottom + self.chrome_h
        w = max(r.right - r.left - extra_w, 320)
        h = max(r.bottom - r.top - extra_h, 200)
        if edge in (3, 6):          # top or bottom edge: the height leads
            w = round(h * self.aspect)
        else:                       # sides and corners: the width leads
            h = round(w / self.aspect)
        if edge in (1, 4, 7):       # left side moves, right stays
            r.left = r.right - w - extra_w
        else:
            r.right = r.left + w + extra_w
        if edge in (3, 4, 5):       # top moves, bottom stays
            r.top = r.bottom - h - extra_h
        else:
            r.bottom = r.top + h + extra_h

    def proc(self, hwnd, msg, wparam, lparam):
        try:
            if self.dock is not None and msg in (0x0216, 0x0231, 0x0232):
                if msg == 0x0216:  # WM_MOVING: the window is being dragged
                    self.dock.moving(ctypes.cast(lparam, ctypes.POINTER(self.wintypes.RECT))[0])
                    return 1
                self.dock.dragging = msg == 0x0231  # between the start and end of a drag
            if self.enabled and msg == self.WM_NCCALCSIZE and wparam:
                # Default frame on the sides and bottom (so edge resizing is
                # native), nothing at the top: the picture area reaches the top.
                rect = ctypes.cast(lparam, ctypes.POINTER(self.wintypes.RECT))
                top = rect[0].top
                self.u.DefWindowProcW(hwnd, msg, wparam, lparam)
                if self.u.IsZoomed(hwnd):  # maximised windows hang over the edge
                    top += self.u.GetSystemMetrics(32) + self.u.GetSystemMetrics(92)
                rect[0].top = top
                return 0
            if self.enabled and self.aspect and msg == 0x0214:  # WM_SIZING
                self.keep_shape(hwnd, wparam, ctypes.cast(lparam, ctypes.POINTER(self.wintypes.RECT))[0])
                return 1
            if not self.sizable and msg == 0x00A3:
                return 0  # a fixed-size window ignores double-click to maximise
            if self.enabled and msg == self.WM_NCHITTEST:
                hit = self.u.DefWindowProcW(hwnd, msg, wparam, lparam)
                if hit != self.HTCLIENT:
                    # A fixed-size window's edges are plain border, not grips.
                    return hit if self.sizable or not 10 <= hit <= 17 else 18
                point = self.wintypes.POINT(ctypes.c_short(lparam & 0xFFFF).value,
                                            ctypes.c_short((lparam >> 16) & 0xFFFF).value)
                self.u.ScreenToClient(hwnd, ctypes.byref(point))
                if self.sizable and point.y < self.grip and not self.u.IsZoomed(hwnd):
                    client = self.wintypes.RECT()
                    self.u.GetClientRect(hwnd, ctypes.byref(client))
                    if point.x < self.grip * 2:
                        return self.HTTOPLEFT
                    if point.x >= client.right - self.grip * 2:
                        return self.HTTOPRIGHT
                    return self.HTTOP
                if point.y < self.height:
                    if any(r.collidepoint(point.x, point.y) for r in self.buttons):
                        return self.HTCLIENT
                    return self.HTCAPTION  # Windows drags the window from here
                return self.HTCLIENT
        except Exception:
            pass
        return self.u.CallWindowProcW(self.procs.get(hwnd), hwnd, msg, wparam, lparam)


def cursor_point():
    """The pointer's position on the Windows desktop, in pixels."""
    point = ctypes.wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y


def picture_spot(hwnd, point, top, bottom, shape=None):
    """Where a desktop point falls in another viewer window's picture, as
    (x, y) from 0 to 1, or None if it is not over that picture. top and bottom
    are the heights of that window's bars; shape is its picture's (w, h)."""
    from ctypes import wintypes
    u = ctypes.windll.user32
    hwnd = wintypes.HWND(hwnd)
    if not hwnd or not u.IsWindow(hwnd) or u.IsIconic(hwnd):
        return None
    client, origin = wintypes.RECT(), wintypes.POINT(0, 0)
    u.GetClientRect(hwnd, ctypes.byref(client))
    u.ClientToScreen(hwnd, ctypes.byref(origin))
    desk = work_area(hwnd)
    if client.right >= desk.w and client.bottom > desk.h:
        top = bottom = 0  # full screen: no bars
    area = pygame.Rect(origin.x, origin.y + top, client.right, max(client.bottom - top - bottom, 1))
    if shape and shape[0] and shape[1]:
        area = fit_rect(shape, area.size).move(area.topleft)
    if not area.collidepoint(point):
        return None
    return ((point[0] - area.x) / max(area.w - 1, 1), (point[1] - area.y) / max(area.h - 1, 1))


# Standard display sizes offered next to the Mac's own resolutions.
COMMON_SIZES = ((2560, 1440), (1920, 1080), (1600, 900), (1280, 720))


class Dock:
    """Windows only, second window: attaches to an edge of the main window when
    it is dragged close, then moves with it. Dragged away, it is free again."""

    def __init__(self, own, other, reach, on_gone):
        from ctypes import wintypes
        self.wintypes = wintypes
        self.u = ctypes.windll.user32
        self.u.MonitorFromRect.restype = ctypes.c_void_p
        self.own, self.other = wintypes.HWND(own), wintypes.HWND(other)
        self.reach = reach      # how close, in pixels, an edge has to come to attach
        self.side = None        # "right", "left", "below" or "above" the main window
        self.offset = 0         # how far along that edge
        self.dragging = False   # the user is moving or resizing this window
        self.paused = False     # full screen
        self.gone = False       # the main window has closed
        self.on_gone = on_gone

    def frame(self, hwnd):
        """The window as drawn: [left, top, right, bottom]. Windows reports a
        wider rectangle that includes an invisible resize border."""
        r = self.wintypes.RECT()
        try:
            failed = ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r),
                                                                 ctypes.sizeof(r))
        except (OSError, AttributeError):
            failed = True
        if failed:
            self.u.GetWindowRect(hwnd, ctypes.byref(r))
        return [r.left, r.top, r.right, r.bottom]

    def own_rect(self):
        """This window's reported rectangle and its invisible border widths."""
        r = self.wintypes.RECT()
        self.u.GetWindowRect(self.own, ctypes.byref(r))
        f = self.frame(self.own)
        return r, (f[0] - r.left, f[1] - r.top, r.right - f[2], r.bottom - f[3])

    def moving(self, r):
        """Adjust the rectangle Windows proposes during a drag so the window
        catches on the main window's edges."""
        _, (bl, bt, br, bb) = self.own_rect()
        v = [r.left + bl, r.top + bt, r.right - br, r.bottom - bb]
        o, reach = self.frame(self.other), self.reach
        beside = v[1] < o[3] and v[3] > o[1]
        stacked = v[0] < o[2] and v[2] > o[0]
        side, dx, dy = None, 0, 0
        if beside and abs(v[0] - o[2]) <= reach:
            side, dx = "right", o[2] - v[0]
        elif beside and abs(v[2] - o[0]) <= reach:
            side, dx = "left", o[0] - v[2]
        elif stacked and abs(v[1] - o[3]) <= reach:
            side, dy = "below", o[3] - v[1]
        elif stacked and abs(v[3] - o[1]) <= reach:
            side, dy = "above", o[1] - v[3]
        if side in ("right", "left"):  # line up the tops or the bottoms too
            if abs(v[1] - o[1]) <= reach:
                dy = o[1] - v[1]
            elif abs(v[3] - o[3]) <= reach:
                dy = o[3] - v[3]
            self.offset = v[1] + dy - o[1]
        elif side:
            if abs(v[0] - o[0]) <= reach:
                dx = o[0] - v[0]
            elif abs(v[2] - o[2]) <= reach:
                dx = o[2] - v[2]
            self.offset = v[0] + dx - o[0]
        self.side = side
        r.left, r.right, r.top, r.bottom = r.left + dx, r.right + dx, r.top + dy, r.bottom + dy

    def place(self):
        """Put this window where its attachment says, if it is not there."""
        if not self.side:
            return
        r, (bl, bt, br, bb) = self.own_rect()
        w, h = r.right - r.left - bl - br, r.bottom - r.top - bt - bb
        o = self.frame(self.other)
        x, y = {"right": (o[2], o[1] + self.offset), "left": (o[0] - w, o[1] + self.offset),
                "below": (o[0] + self.offset, o[3]), "above": (o[0] + self.offset, o[1] - h)}[self.side]
        if (x - bl, y - bt) == (r.left, r.top):
            return
        spot = self.wintypes.RECT(x, y, x + w, y + h)
        if not self.u.MonitorFromRect(ctypes.byref(spot), 0):
            return  # that would be off every monitor (the main window is full screen)
        self.u.SetWindowPos(self.own, None, x - bl, y - bt, 0, 0, 0x0001 | 0x0004 | 0x0010)

    def attach(self):
        """At the start: against the main window's right edge, or its left if
        there is no room on the right; free if neither fits."""
        r, (bl, _, br, _) = self.own_rect()
        w = r.right - r.left - bl - br
        o = self.frame(self.other)
        left, width = self.u.GetSystemMetrics(76), self.u.GetSystemMetrics(78)  # all monitors
        self.offset = 0
        self.side = ("right" if o[2] + w <= left + width else
                     "left" if o[0] - w >= left else None)
        self.place()

    def detach(self):
        """Let go of the main window and step clear of it, so it is plain to
        see that the two are apart."""
        self.side = None
        r, _ = self.own_rect()
        step = self.reach * 2
        self.u.SetWindowPos(self.own, None, r.left + step, r.top + step, 0, 0,
                            0x0001 | 0x0004 | 0x0010)

    def watch(self):
        """Runs in its own thread: follows the main window as it moves, is
        minimised, restored or brought to the front, and notices when it closes."""
        minimised = front = False
        while not self.gone:
            time.sleep(0.008)
            try:
                if not self.u.IsWindow(self.other):
                    self.gone = True
                    self.on_gone()
                    return
                small = bool(self.u.IsIconic(self.other))
                if small != minimised:
                    minimised = small
                    self.u.ShowWindowAsync(self.own, 6 if small else 9)
                if (small or self.paused or self.dragging or not self.side
                        or self.u.IsZoomed(self.own) or self.u.IsIconic(self.own)):
                    continue
                self.place()
                ahead = self.u.GetForegroundWindow() == self.other.value
                if ahead and not front:  # come forward with the main window, just behind it
                    self.u.SetWindowPos(self.own, self.other, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
                front = ahead
            except Exception:
                pass


class Speaker:
    """Plays the Mac's sound on the PC's default output."""

    def __init__(self):
        self.buffer = SoundBuffer()
        self.stream = None

    def start(self):
        if sounddevice is None or self.stream is not None:
            return self.stream is not None

        def fill(out, frames, when, status):
            out[:] = self.buffer.pull(len(out))
        try:
            self.stream = sounddevice.RawOutputStream(
                samplerate=AUDIO_RATE, channels=2, dtype="int16", latency="low", callback=fill)
            self.stream.start()
        except Exception:
            self.stream = None
        return self.stream is not None

    def stop(self):
        stream, self.stream = self.stream, None
        self.buffer.clear()
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass


class Microphone:
    """Records the PC's default microphone and hands the sound to deliver()
    as 16-bit stereo at 48 kHz, from its own thread."""

    def __init__(self, deliver):
        self.deliver = deliver
        self.stream = None
        self.waiting = None

    def start(self):
        if sounddevice is None or self.stream is not None:
            return self.stream is not None
        import queue
        self.waiting = waiting = queue.Queue(maxsize=50)

        def heard(data, frames, when, status):
            mono = bytes(data)
            both = bytearray(len(mono) * 2)  # the same sound on left and right
            both[0::4], both[1::4] = mono[0::2], mono[1::2]
            both[2::4], both[3::4] = mono[0::2], mono[1::2]
            try:
                waiting.put_nowait(bytes(both))
            except queue.Full:
                pass  # the network is behind: drop rather than build up delay

        def sender():
            while True:
                sound = waiting.get()
                if sound is None:
                    return
                self.deliver(sound)
        try:
            self.stream = sounddevice.RawInputStream(
                samplerate=AUDIO_RATE, channels=1, dtype="int16", latency="low",
                blocksize=AUDIO_RATE // 50, callback=heard)
            self.stream.start()
        except Exception:
            self.stream = None
            return False
        threading.Thread(target=sender, daemon=True).start()
        return True

    def stop(self):
        stream, self.stream = self.stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
            self.waiting.put(None)


class Chrome:
    """Everything drawn around the Mac's picture: title bar, bottom bar,
    messages and the shortcut list."""

    def __init__(self, host, custom_title):
        try:
            scale = ctypes.windll.user32.GetDpiForSystem() / 96
        except Exception:
            scale = 1.0
        self.scale = scale
        self.host = host
        self.title_h = int(36 * scale) if custom_title else 0
        self.bar_h = int(34 * scale)
        self.pad = int(10 * scale)
        self.font = pygame.font.SysFont("segoeui", int(14 * scale))
        self.small = pygame.font.SysFont("segoeui", int(12 * scale))
        self.bold = pygame.font.SysFont("segoeui", int(14 * scale), bold=True)
        self.big = pygame.font.SysFont("segoeui", int(22 * scale))
        self.title_buttons = []  # (rect, action), rebuilt whenever drawn
        self.buttons = []
        self.hover = None
        self.stats = ""
        self.status = "good"  # good, weak or lost: the colour of the status dot
        self.lost = ""        # what is being done about a lost connection
        self.tip = None       # the dot's hover text, when not about a connection
        self.anim = {}        # name -> (value, time): things gliding to a target
        self.busy = False     # something is still moving: draw another frame soon
        self.toast_shown = ""  # the message being faded out
        self.pulse = False    # make the status dot breathe (checking, reconnecting)
        self.menu = False     # the options menu is open
        self.menu_rect = pygame.Rect(0, 0, 0, 0)
        self.menu_rows = []   # (rect, action) of the open menu
        self.info = {}        # what the Mac offers: displays, resolutions, sound
        self.sound = False    # the Mac's sound is playing here
        self.mic = False      # the PC's microphone is going to the Mac
        self.update = None    # a newer release, from updates.check()
        self.updating = False
        self.sound_ok = self.mic_ok = False  # this PC can play / record
        self.view_size = (0, 0)  # the picture area, for "match this window"
        self.extra = False    # this is the second window, showing the added display
        self.docked = None    # second window: attached to the main one (None: cannot be)
        self.pill = False     # full screen: the control strip is wanted
        self.pill_rect = pygame.Rect(0, 0, 0, 0)
        self.pill_w = int(380 * scale)  # how wide a stretch of the top edge calls it
        self.pill_buttons = []
        self.toast = None
        self.toast_until = 0.0
        self.help = False
        self.cache = {}

    def text(self, font, string, color):
        key = (id(font), string, color)
        if key not in self.cache:
            if len(self.cache) > 300:
                self.cache.clear()
            self.cache[key] = font.render(string, True, color)
        return self.cache[key]

    def glide(self, name, target, speed=14.0, start=None):
        """A value that eases toward target a little more each drawn frame.
        The first time a name is seen it starts at start (default: target)."""
        now = time.time()
        value, last, aim = self.anim.get(name, (target if start is None else start, now, target))
        if aim != target:
            last = now  # it was at rest: the move starts from this frame
        value += (target - value) * (1 - math.exp(-speed * min(now - last, 0.1)))
        if abs(target - value) < 0.004:
            value = target
        else:
            self.busy = True
        self.anim[name] = (value, now, target)
        return value

    def restart(self, name, value=0.0):
        """Make a gliding value start over (for example to fade new content in)."""
        self.anim[name] = (value, time.time(), None)
        self.busy = True

    @staticmethod
    def mix(a, b, t):
        return tuple(int(x + (y - x) * t) for x, y in zip(a, b))

    def warm(self, action, cold, hot):
        """A button's colour, easing between its normal and pointed-at look."""
        return self.mix(cold, hot, self.glide("hover:" + str(action),
                                              1.0 if self.hover == action else 0.0, 18.0))

    def spinner(self, screen, center, radius, color=BAR_FG):
        """A macOS-style activity spinner: fading spokes going round."""
        self.busy = True
        spokes = 10
        lead = int(time.time() * spokes * 1.1) % spokes
        size = radius * 2 + 4
        layer = pygame.Surface((size, size), pygame.SRCALPHA)
        width = max(round(radius * 0.22), 2)
        for i in range(spokes):
            angle = math.tau * i / spokes
            age = (lead - i) % spokes
            alpha = int(255 * max(1 - age / spokes, 0.18))
            dx, dy = math.sin(angle), -math.cos(angle)
            start = (size / 2 + dx * radius * 0.45, size / 2 + dy * radius * 0.45)
            end = (size / 2 + dx * radius, size / 2 + dy * radius)
            pygame.draw.line(layer, (*color, alpha), start, end, width)
        screen.blit(layer, layer.get_rect(center=center))

    def say(self, message, seconds=2.0):
        self.toast, self.toast_until = message, time.time() + seconds

    def button_at(self, pos):
        menu = self.menu_rows if self.menu else []
        for rect, action in menu + self.pill_buttons + self.title_buttons + self.buttons:
            if rect.collidepoint(pos):
                return action
        return None

    def icon(self, name, size, color):
        """A small symbol, drawn four times too big and scaled down so its
        edges come out smooth at any display scale."""
        key = ("icon", name, size, color)
        if key in self.cache:
            return self.cache[key]
        n = size * 4
        big = pygame.Surface((n, n), pygame.SRCALPHA)
        stroke = max(round(n * 0.085), 2)

        def line(*points):
            pts = [(x * n, y * n) for x, y in points]
            pygame.draw.lines(big, color, False, pts, stroke)
            for p in pts:  # round ends and corners
                pygame.draw.circle(big, color, p, stroke / 2)

        def box(x, y, w, h, fill=False, r=0.08):
            pygame.draw.rect(big, color, (x * n, y * n, w * n, h * n),
                             0 if fill else stroke, border_radius=round(r * n))

        if name == "dot":
            pygame.draw.circle(big, color, (n / 2, n / 2), n / 2 - 1)
        elif name == "light":  # a window button: a disc with a slightly darker rim
            rim = tuple(int(c * 0.82) for c in color)
            pygame.draw.circle(big, rim, (n / 2, n / 2), n / 2 - 1)
            pygame.draw.circle(big, color, (n / 2, n / 2), n / 2 - 1 - n * 0.045)
        elif name == "close":
            line((0.33, 0.33), (0.67, 0.67))
            line((0.33, 0.67), (0.67, 0.33))
        elif name == "min":
            line((0.28, 0.5), (0.72, 0.5))
        elif name == "zoom":  # the two corner arrows of the green button
            pygame.draw.polygon(big, color, [(0.29 * n, 0.29 * n), (0.6 * n, 0.29 * n), (0.29 * n, 0.6 * n)])
            pygame.draw.polygon(big, color, [(0.71 * n, 0.71 * n), (0.4 * n, 0.71 * n), (0.71 * n, 0.4 * n)])
        elif name == "full":  # four corners pulling outwards
            for sx, sy in ((0, 0), (1, 0), (0, 1), (1, 1)):
                fx = (lambda v: 1 - v) if sx else (lambda v: v)
                fy = (lambda v: 1 - v) if sy else (lambda v: v)
                line((fx(0.16), fy(0.4)), (fx(0.16), fy(0.16)), (fx(0.4), fy(0.16)))
        elif name == "mission":  # one wide window over three small ones
            box(0.12, 0.14, 0.76, 0.36)
            for i in range(3):
                box(0.12 + i * 0.275, 0.64, 0.21, 0.2, fill=True, r=0.04)
        elif name == "left":
            line((0.6, 0.22), (0.34, 0.5), (0.6, 0.78))
        elif name == "right":
            line((0.4, 0.22), (0.66, 0.5), (0.4, 0.78))
        elif name == "keys":  # a keyboard
            box(0.06, 0.24, 0.88, 0.52, r=0.1)
            for i in range(4):
                pygame.draw.circle(big, color, ((0.26 + i * 0.16) * n, 0.42 * n), stroke * 0.6)
            line((0.32, 0.6), (0.68, 0.6))
        elif name in ("bar", "bar_off"):  # a window with its bottom strip
            box(0.12, 0.18, 0.76, 0.64)
            if name == "bar":
                box(0.12, 0.6, 0.76, 0.22, fill=True)
            else:
                line((0.14, 0.62), (0.86, 0.62))
        elif name == "help":
            pygame.draw.circle(big, color, (n / 2, n / 2), n * 0.4, stroke)
            mark = pygame.font.SysFont("segoeui", int(n * 0.56), bold=True).render("?", True, color)
            big.blit(mark, mark.get_rect(center=(n / 2, n * 0.5)))
        elif name == "sliders":  # settings: two sliders
            line((0.14, 0.34), (0.86, 0.34))
            line((0.14, 0.66), (0.86, 0.66))
            pygame.draw.circle(big, color, (0.62 * n, 0.34 * n), stroke * 1.5)
            pygame.draw.circle(big, color, (0.36 * n, 0.66 * n), stroke * 1.5)
        elif name == "power":
            line(*[(0.5 + 0.33 * math.cos(math.radians(a)), 0.54 - 0.33 * math.sin(math.radians(a)))
                   for a in range(125, 416, 10)])
            line((0.5, 0.14), (0.5, 0.48))
        elif name == "refresh":
            line(*[(0.5 + 0.32 * math.cos(math.radians(a)), 0.5 - 0.32 * math.sin(math.radians(a)))
                   for a in range(60, 331, 10)])
            pygame.draw.polygon(big, color, [(0.56 * n, 0.08 * n), (0.84 * n, 0.2 * n), (0.6 * n, 0.4 * n)])
        elif name == "screen":  # connect: a display on its stand
            box(0.1, 0.16, 0.8, 0.52)
            line((0.5, 0.68), (0.5, 0.84))
            line((0.32, 0.84), (0.68, 0.84))
        elif name == "back":
            line((0.56, 0.24), (0.3, 0.5), (0.56, 0.76))
            line((0.3, 0.5), (0.8, 0.5))
        elif name == "check":
            line((0.2, 0.52), (0.42, 0.74), (0.8, 0.28))
        elif name == "stats":  # a little activity trace
            line((0.1, 0.56), (0.3, 0.56), (0.42, 0.26), (0.58, 0.78), (0.7, 0.5), (0.9, 0.5))
        small = pygame.transform.smoothscale(big, (size, size))
        self.cache[key] = small
        return small

    def disc(self, screen, center, radius, color):
        dot = self.icon("dot", radius * 2 + 1, color)
        screen.blit(dot, dot.get_rect(center=center))

    def draw_title(self, screen, focused, bar_shown, tools=("help", "bar", "menu", "status"),
                   off=()):
        """A macOS-style title bar: window buttons, centred name, tools.
        Window buttons named in off are shown greyed and do nothing."""
        w, h = screen.get_width(), self.title_h
        s = self.scale
        pygame.draw.rect(screen, TITLE_BG if focused else TITLE_BG_IDLE, (0, 0, w, h))
        pygame.draw.line(screen, (22, 22, 24), (0, h - 1), (w, h - 1))
        self.title_buttons = []
        mid = h // 2
        # Window buttons, sized and spaced as on a Mac.
        size = int(12 * s) | 1
        x = int(13 * s) + size // 2
        lit = self.hover in LIGHTS
        for action, mark in (("close", "close"), ("min", "min"), ("full", "zoom")):
            live = action not in off
            color = LIGHTS[action] if live and (focused or lit) else LIGHT_IDLE
            light = self.icon("light", size, color)
            where = light.get_rect(center=(x, mid))
            screen.blit(light, where)
            if not live:
                x += int(20 * s)
                continue
            if lit:  # like macOS, the symbols appear when the pointer is over them
                ink = tuple(int(c * 0.38) for c in LIGHTS[action])
                screen.blit(self.icon(mark, size, ink), where)
            self.title_buttons.append((where.inflate(int(6 * s), int(6 * s)), action))
            x += int(20 * s)
        left_end = x
        # Tools on the right: shortcut list, bottom-bar switch, connection.
        side = h - int(10 * s)
        glyph = int(16 * s)
        x = w - int(8 * s)
        for action in tools:
            rect = pygame.Rect(x - side, (h - side) // 2, side, side)
            hot = self.hover == action
            if action != "status":
                base = TITLE_BG if focused else TITLE_BG_IDLE
                pygame.draw.rect(screen, self.warm(action, base, (64, 64, 68)), rect,
                                 border_radius=int(6 * s))
            if action == "status":
                dot = max(int(4 * s), 3)
                if self.pulse:  # breathing while waiting
                    self.busy = True
                    swell = (math.sin(time.time() * 4.2) + 1) / 2
                    halo = self.icon("dot", (dot + int(3 * s)) * 2 + 1, STATUS[self.status]).copy()
                    halo.set_alpha(int(70 * swell))
                    screen.blit(halo, halo.get_rect(center=rect.center))
                self.disc(screen, rect.center, dot, STATUS[self.status])
            else:
                name = ("bar" if bar_shown else "bar_off") if action == "bar" else action
                name = "sliders" if name == "menu" else name
                picture = self.icon(name, glyph, BAR_FG if hot else BAR_MUTED)
                screen.blit(picture, picture.get_rect(center=rect.center))
            self.title_buttons.append((rect, action))
            x = rect.x - int(2 * s)
        name = self.text(self.bold, "MacBridge", BAR_FG if focused else BAR_MUTED)
        if (w - name.get_width()) // 2 > left_end and (w + name.get_width()) // 2 < x:
            screen.blit(name, name.get_rect(center=(w // 2, mid)))
        if self.hover == "status":  # say what the dot means, and which Mac
            words = {"good": "Connected to", "weak": "Weak connection to",
                     "lost": "Not connected to"}[self.status]
            tip = self.text(self.small, self.tip or f"{words} {self.host}", BAR_FG)
            box = tip.get_rect().inflate(int(16 * s), int(10 * s))
            box.topright = (w - int(8 * s), h + int(6 * s))
            pygame.draw.rect(screen, (30, 30, 33), box, border_radius=int(6 * s))
            pygame.draw.rect(screen, (70, 70, 76), box, 1, border_radius=int(6 * s))
            screen.blit(tip, tip.get_rect(center=box.center))

    def draw_bar(self, screen, grab):
        """The bottom bar: readings on the left, the desktop controls as one
        capsule in the middle, key capture and full screen on the right.
        Buttons are icons; pointing at one says what it does."""
        w, h = screen.get_size()
        s = self.scale
        top = h - self.bar_h
        pygame.draw.rect(screen, BAR_BG, (0, top, w, self.bar_h))
        pygame.draw.line(screen, BAR_LINE, (0, top), (w, top))
        mid = top + self.bar_h // 2
        glyph = int(16 * s)
        gap = int(5 * s)
        inner = int(9 * s)
        tall = self.bar_h - 2 * gap
        round_ = tall // 2
        self.buttons = []
        tips = {"mission": "Mission Control", "space_left": "Previous desktop",
                "space_right": "Next desktop", "full": "Full screen", "help": "Shortcuts", "menu": "Options",
                "grab": "Shortcuts like Alt+Tab go to the Mac" if grab
                        else "Shortcuts like Alt+Tab stay on the PC"}

        def button(rect, picture, action, tint=None):
            glow = self.glide("hover:" + action, 1.0 if self.hover == action else 0.0, 18.0)
            if glow > 0:
                layer = pygame.Surface(rect.size, pygame.SRCALPHA)
                pygame.draw.rect(layer, (255, 255, 255, int(26 * glow)), layer.get_rect(),
                                 border_radius=round_)
                screen.blit(layer, rect)
            color = tint or self.mix(BAR_MUTED, BAR_FG, glow)
            image = self.icon(picture, glyph, color)
            self.buttons.append((rect, action))
            return image

        # Right: key capture (a switch that shows its state) and full screen.
        x = w - self.pad
        right = [("full", "full", "")]
        if not self.title_h:
            right.insert(0, ("help", "help", ""))
            right.append(("sliders", "menu", ""))
        for picture, action, _ in right:
            rect = pygame.Rect(x - tall - int(6 * s), top + gap, tall + int(6 * s), tall)
            image = button(rect, picture, action)
            screen.blit(image, image.get_rect(center=rect.center))
            x = rect.x - int(4 * s)
        on = self.glide("keys", 1.0 if grab else 0.0, 14.0)
        words = self.text(self.small, "Mac" if grab else "PC", self.mix(BAR_MUTED, KEYS_FG, on))
        rect = pygame.Rect(0, top + gap, glyph + words.get_width() + 2 * inner + int(6 * s), tall)
        rect.right = x
        pygame.draw.rect(screen, self.mix(BTN_BG, KEYS_BG, on), rect, border_radius=round_)
        image = button(rect, "keys", "grab", tint=self.mix(BAR_MUTED, KEYS_FG, on))
        screen.blit(image, image.get_rect(midleft=(rect.x + inner, mid)))
        screen.blit(words, words.get_rect(midleft=(rect.x + inner + glyph + int(6 * s), mid)))
        right_edge = rect.x - self.pad

        # Middle: previous desktop, Mission Control, next desktop, as one capsule.
        cell = tall + int(10 * s)
        group = pygame.Rect(0, top + gap, cell * 3, tall)
        group.centerx = w // 2
        if group.right > right_edge:
            group.right = right_edge
        left_edge = w
        if group.x >= self.pad:
            pygame.draw.rect(screen, BTN_BG, group, border_radius=round_)
            for i, (picture, action) in enumerate((("left", "space_left"), ("mission", "mission"),
                                                    ("right", "space_right"))):
                rect = pygame.Rect(group.x + i * cell, group.y, cell, tall)
                image = button(rect, picture, action)
                screen.blit(image, image.get_rect(center=rect.center))
            left_edge = group.x - self.pad
        else:
            left_edge = right_edge

        # Left: the readings, as much as fits.
        left = self.pad + int(2 * s)
        if not self.title_h:  # no title bar: connection and address go here
            radius = int(4 * s)
            self.disc(screen, (left + radius, mid), radius, STATUS[self.status])
            left += 2 * radius + self.pad
            name = self.text(self.bold, self.host, BAR_FG)
            if left + name.get_width() < left_edge:
                screen.blit(name, name.get_rect(midleft=(left, mid)))
                left += name.get_width() + self.pad * 2
        for i, part in enumerate(p for p in self.stats.split(" \u00b7 ") if p):
            surface = self.text(self.small, part, BAR_MUTED)
            if left + surface.get_width() + (self.pad * 2 if i else 0) > left_edge:
                break
            if i:  # a quiet divider between readings
                pygame.draw.line(screen, BAR_LINE, (left + self.pad, mid - int(5 * s)),
                                 (left + self.pad, mid + int(5 * s)))
                left += self.pad * 2
            screen.blit(surface, surface.get_rect(midleft=(left, mid)))
            left += surface.get_width()

        # What the pointed-at button does, just above it.
        shown = self.glide("bartip", 1.0 if self.hover in tips else 0.0, 16.0, start=0.0)
        if self.hover in tips:
            self.bar_tip = (tips[self.hover],
                            next((r for r, act in self.buttons if act == self.hover), None))
        label, anchor = getattr(self, "bar_tip", ("", None))
        if shown > 0 and anchor:
            tip = self.text(self.small, label, BAR_FG)
            box = tip.get_rect().inflate(int(16 * s), int(10 * s))
            box.midbottom = (anchor.centerx, top - int(6 * s) + int((1 - shown) * 4 * s))
            box.clamp_ip(pygame.Rect(int(6 * s), 0, w - int(12 * s), h))
            layer = pygame.Surface(box.size, pygame.SRCALPHA)
            pygame.draw.rect(layer, (30, 30, 33), layer.get_rect(), border_radius=int(6 * s))
            pygame.draw.rect(layer, (70, 70, 76), layer.get_rect(), 1, border_radius=int(6 * s))
            layer.blit(tip, tip.get_rect(center=layer.get_rect().center))
            layer.set_alpha(int(255 * shown))
            screen.blit(layer, box)

    def draw_pill(self, screen):
        """Full screen has no bars, so a small strip drops from the top centre
        when the pointer touches the edge there: the way out, and the options."""
        shown = self.glide("pill", 1.0 if self.pill else 0.0, 16.0, start=0.0)
        self.pill_buttons = []
        if shown <= 0:
            return
        s = self.scale
        glyph, inner, gap = int(16 * s), int(11 * s), int(4 * s)
        tall = int(32 * s)
        items = [("full", "Exit full screen", "full"), ("sliders", "Options", "menu"),
                 ("help", "Shortcuts", "help")]
        sized = []
        for picture, label, action in items:
            words = self.text(self.font, label, BAR_FG)
            sized.append((picture, words, action, glyph + words.get_width() + 2 * inner + int(7 * s)))
        width = sum(w for *_, w in sized) + gap * (len(sized) + 1)
        box = pygame.Rect(0, 0, width, tall + 2 * gap)
        box.midtop = (screen.get_width() // 2, int(8 * s) - int((1 - shown) * (tall + 16 * s)))
        layer = pygame.Surface(box.size, pygame.SRCALPHA)
        pygame.draw.rect(layer, (34, 34, 37, 245), layer.get_rect(), border_radius=box.h // 2)
        pygame.draw.rect(layer, (74, 74, 80), layer.get_rect(), 1, border_radius=box.h // 2)
        x = gap
        for picture, words, action, w in sized:
            rect = pygame.Rect(x, gap, w, tall)
            glow = self.glide("hover:pill:" + action, 1.0 if self.hover == action else 0.0, 18.0)
            if glow > 0:
                # A solid colour: drawing a see-through one here would punch a
                # hole in the strip and show the Mac's picture through it.
                pygame.draw.rect(layer, self.mix((34, 34, 37), (255, 255, 255), 0.11 * glow), rect,
                                 border_radius=tall // 2)
            image = self.icon(picture, glyph, BAR_FG)
            layer.blit(image, image.get_rect(midleft=(rect.x + inner, rect.centery)))
            layer.blit(words, words.get_rect(midleft=(rect.x + inner + glyph + int(7 * s), rect.centery)))
            self.pill_buttons.append((rect.move(box.topleft), action))
            x += w + gap
        layer.set_alpha(int(255 * shown))
        screen.blit(layer, box)
        self.pill_rect = box.inflate(int(24 * s), int(24 * s))  # forgiving edges
        self.pill_w = max(box.w, int(380 * s))

    def menu_items(self):
        """Rows of the options menu: (kind, label, action, ticked, hint)."""
        info = self.info
        if self.extra:
            virtual = info.get("virtual") or {}
            mine = (self.view_size[0] & ~1, self.view_size[1] & ~1)
            fits = (virtual.get("w"), virtual.get("h")) == mine
            window = []
            if self.docked is not None:
                window = [("head", "This window", None, False, ""),
                          ("row", "Detach from the main window" if self.docked
                           else "Attach to the main window", "menu:dock", False, ""),
                          ("note", "Or drag it away, and back near an edge", None, False, "")]
            now = (virtual.get("w"), virtual.get("h"))
            sizes = [("row", f"{w} \u00d7 {h}", f"menu:size:{w}x{h}", (w, h) == now, "")
                     for w, h in COMMON_SIZES]
            custom = now not in COMMON_SIZES and now != mine and now[0]
            return window + [
                ("head", "This display's resolution", None, False, "")] + sizes + [
                ("row", f"Match this window ({mine[0]} \u00d7 {mine[1]})",
                 None if fits else "menu:extend", fits, "")] + (
                [("note", f"Now {now[0]} \u00d7 {now[1]}", None, False, "")] if custom else []) + [
                ("row", "Remove this display", "menu:virtual_off", False, ""),
                ("head", "Files", None, False, ""),
                ("row", "Get the files copied on the Mac", "menu:fetch", False, ""),
                ("note", "Drop files on this window to send them to the Mac", None, False, "")]
        rows = [("head", "Sound", None, False, "")]
        sound_hint = ("" if self.sound_ok and info.get("audio") else
                      "needs the sounddevice package" if not self.sound_ok else "not available")
        rows.append(("row", "Play the Mac's sound here", None if sound_hint else "menu:sound",
                     self.sound and not sound_hint, sound_hint))
        mic_hint = ("" if self.mic_ok and info.get("mic") else
                    "needs the sounddevice package" if not self.mic_ok
                    else info.get("mic_hint") or "not available on the Mac")
        rows.append(("row", "Send this PC's microphone", None if mic_hint else "menu:mic",
                     self.mic and not mic_hint, ""))
        if mic_hint:
            rows.append(("note", mic_hint, None, False, ""))
        displays = info.get("displays") or []
        virtual = info.get("virtual") or None
        size = f"{self.view_size[0] & ~1} \u00d7 {self.view_size[1] & ~1}"
        extra = bool(virtual) and not virtual.get("mirror")
        if len(displays) > 1 or extra or (info.get("can_virtual") and not virtual):
            rows.append(("head", "Display", None, False, ""))
            for d in displays if len(displays) > 1 and not extra else []:
                rows.append(("row", f"{d.get('name')}  {d.get('w')} \u00d7 {d.get('h')}",
                             f"menu:display:{d.get('i')}", d.get("i") == info.get("display"), ""))
            if extra:
                rows.append(("row", "Close the second display", "menu:virtual_off", False, ""))
            elif info.get("can_virtual") and not virtual:
                rows.append(("row", f"Add a display in a second window ({size})",
                             "menu:extend", False, ""))
        modes = info.get("modes") or []
        if modes or info.get("can_virtual"):
            rows.append(("head", "Mac resolution", None, False, ""))
            matched = None
            if virtual and virtual.get("mirror"):
                matched = (virtual.get("w"), virtual.get("h"))
                rows.append(("row", "Back to the Mac's own screen", "menu:virtual_off", False, ""))
                modes = []
            for i, mode in enumerate(modes):
                rows.append(("row", f"{mode.get('w')} \u00d7 {mode.get('h')}", f"menu:mode:{i}",
                             i == info.get("mode"), ""))
            if info.get("can_virtual") and (matched or not virtual):
                # Standard sizes the Mac's own panel does not have, and this
                # window's size: the Mac gets a virtual display of that size.
                own = {(mode.get("w"), mode.get("h")) for mode in modes}
                for w, h in COMMON_SIZES:
                    if (w, h) not in own:
                        rows.append(("row", f"{w} \u00d7 {h}", f"menu:size:{w}x{h}",
                                     (w, h) == matched, ""))
                mine = (self.view_size[0] & ~1, self.view_size[1] & ~1)
                listed = matched in COMMON_SIZES
                rows.append(("row", f"Match this window ({size})", "menu:match",
                             bool(matched) and not listed and matched == mine, ""))
                if matched and not listed and matched != mine:
                    rows.append(("note", f"Now {matched[0]} \u00d7 {matched[1]}", None, False, ""))
        rows.append(("head", "Files", None, False, ""))
        rows.append(("row", "Get the files copied on the Mac", "menu:fetch", False, ""))
        rows.append(("note", "Drop files on this window to send them to the Mac", None, False, ""))
        if self.update:
            rows.append(("head", "Update", None, False, ""))
            if self.updating:
                rows.append(("note", "Downloading the update\u2026", None, False, ""))
            else:
                rows.append(("row", (f"Install version {self.update['version']}"
                                     if updates.can_install(self.update) else
                                     f"Version {self.update['version']} is out: open the page"),
                             "menu:update", False, ""))
            rows.append(("note", f"This is version {APP_VERSION}", None, False, ""))
        return rows

    def draw_menu(self, screen, area):
        shown = self.glide("menu", 1.0 if self.menu else 0.0, 16.0, start=0.0)
        if shown <= 0:
            self.menu_rows = []
            return
        s = self.scale
        rows = self.menu_items()
        pad, line = int(10 * s), self.font.get_linesize() + int(10 * s)
        tick = int(22 * s)
        width = int(300 * s)
        for kind, label, _, _, hint in rows:
            font = self.small if kind != "row" else self.font
            extra = self.small.size(hint)[0] + pad if hint and kind == "row" else 0
            width = max(width, font.size(label)[0] + tick + 2 * pad + extra)
        heights = [line if kind == "row" else int(line * 0.8) for kind, *_ in rows]
        box = pygame.Rect(0, 0, width, sum(heights) + pad)
        box.topright = (area.right - int(8 * s), area.y + int(8 * s))
        box.clamp_ip(area)
        layer = pygame.Surface(box.size, pygame.SRCALPHA)
        pygame.draw.rect(layer, (34, 34, 37, 255), layer.get_rect(), border_radius=int(10 * s))
        pygame.draw.rect(layer, (70, 70, 76), layer.get_rect(), 1, border_radius=int(10 * s))
        self.menu_rect, self.menu_rows = box, []
        y = pad // 2
        for (kind, label, action, ticked, hint), tall in zip(rows, heights):
            row = pygame.Rect(int(4 * s), y, width - int(8 * s), tall)
            if kind == "row":
                if action:
                    glow = self.glide("hover:" + action, 1.0 if self.hover == action else 0.0, 18.0)
                    if glow > 0:
                        pygame.draw.rect(layer, self.mix((34, 34, 37), (255, 255, 255), 0.095 * glow), row,
                                         border_radius=int(6 * s))
                    self.menu_rows.append((row.move(box.topleft), action))
                if ticked:
                    mark = self.icon("check", int(14 * s), KEYS_FG)
                    layer.blit(mark, mark.get_rect(center=(pad + tick // 2 - int(3 * s), row.centery)))
                words = self.text(self.font, label, BAR_FG if action else BAR_MUTED)
                layer.blit(words, words.get_rect(midleft=(pad + tick, row.centery)))
                if hint:
                    more = self.text(self.small, hint, BAR_MUTED)
                    layer.blit(more, more.get_rect(midright=(width - pad, row.centery)))
            else:
                words = self.text(self.small, label.upper() if kind == "head" else label, BAR_MUTED)
                where = pad if kind == "head" else pad + tick
                layer.blit(words, words.get_rect(midleft=(where, row.centery + int(2 * s))))
            y += tall
        layer.set_alpha(int(255 * shown))
        screen.blit(layer, (box.x, box.y - int((1 - shown) * 6 * s)))

    def draw_toast(self, screen, area):
        if self.toast:
            self.toast_shown = self.toast
        shown = self.glide("toast", 1.0 if self.toast else 0.0, 12.0, start=0.0)
        if shown <= 0 or not self.toast_shown:
            return
        surface = self.text(self.font, self.toast_shown, BAR_FG)
        box = surface.get_rect().inflate(self.pad * 3, self.pad * 2)
        box.midtop = (area.centerx, area.y + self.pad * 2 - int((1 - shown) * self.pad * 1.5))
        panel = pygame.Surface(box.size, pygame.SRCALPHA)
        pygame.draw.rect(panel, (20, 22, 27, 225), panel.get_rect(),
                         border_radius=box.h // 2)
        panel.blit(surface, surface.get_rect(center=panel.get_rect().center))
        panel.set_alpha(int(255 * shown))
        screen.blit(panel, box)

    def draw_lost(self, screen, area, active=True):
        """Dim the last picture and say the connection is gone."""
        shown = self.glide("lost", 1.0 if active else 0.0, 9.0, start=0.0)
        if shown <= 0:
            return
        title = self.text(self.big, "Connection lost", BAR_FG)
        detail = self.text(self.font, self.lost, BAR_FG)
        hint = self.text(self.font, "Right Ctrl + Q or the red button closes MacBridge", BAR_MUTED)
        pad, gap = self.pad * 3, self.pad
        radius = max(int(6 * self.scale), 4)
        width = max(title.get_width() + 3 * radius + gap, detail.get_width(), hint.get_width())
        box = pygame.Rect(0, 0, width + 2 * pad, title.get_height() + detail.get_height()
                          + hint.get_height() + 3 * gap + 2 * pad)
        box.center = (area.w // 2, area.h // 2)
        dim = pygame.Surface(area.size, pygame.SRCALPHA)
        dim.fill((0, 0, 0, 150))
        pygame.draw.rect(dim, (30, 30, 33, 245), box, border_radius=int(12 * self.scale))
        y = box.y + pad
        self.disc(dim, (box.x + pad + radius, y + title.get_height() // 2 + 1), radius, STATUS["lost"])
        dim.blit(title, (box.x + pad + 2 * radius + gap, y))
        y += title.get_height() + gap
        dim.blit(detail, (box.x + pad, y))
        if active and self.lost.startswith("Trying"):
            self.spinner(dim, (box.right - pad - radius, y + detail.get_height() // 2), radius + 2)
        y += detail.get_height() + 2 * gap
        dim.blit(hint, (box.x + pad, y))
        dim.set_alpha(int(255 * shown))
        screen.blit(dim, area.topleft)

    def draw_splash(self, screen, area, message):
        surface = self.text(self.big, message, BAR_MUTED)
        radius = int(13 * self.scale)
        self.spinner(screen, (area.centerx, area.centery - radius * 2), radius, BAR_MUTED)
        screen.blit(surface, surface.get_rect(center=(area.centerx, area.centery + radius)))

    def draw_help(self, screen, area):
        shown = self.glide("help", 1.0 if self.help else 0.0, 14.0, start=0.0)
        if shown <= 0:
            return
        rows = [(self.text(self.bold, keys, BAR_FG), self.text(self.font, what, BAR_MUTED))
                for keys, what in HELP]
        title = self.text(self.big, "MacBridge shortcuts", BAR_FG)
        foot = self.text(self.font, "Tap Right Ctrl to close", BAR_MUTED)
        line = self.font.get_linesize() + int(8 * self.scale)
        col = max(k.get_width() for k, _ in rows) + self.pad * 3
        width = max(col + max(v.get_width() for _, v in rows), title.get_width())
        pad = self.pad * 3
        box = pygame.Rect(0, 0, width + 2 * pad,
                          title.get_height() + line * (len(rows) + 2) + 2 * pad)
        box.center = (area.w // 2, area.h // 2)
        dim = pygame.Surface(area.size, pygame.SRCALPHA)
        dim.fill((0, 0, 0, 120))
        pygame.draw.rect(dim, (30, 30, 33, 245), box, border_radius=int(12 * self.scale))
        y = box.y + pad
        dim.blit(title, (box.x + pad, y))
        y += title.get_height() + line // 2
        for keys, what in rows:
            dim.blit(keys, (box.x + pad, y))
            dim.blit(what, (box.x + pad + col, y))
            y += line
        dim.blit(foot, (box.x + pad, y + line // 3))
        dim.set_alpha(int(255 * shown))
        screen.blit(dim, (area.x, area.y + int((1 - shown) * self.pad)))


def run(sock, quit_after=None, clipboard=True, video=True, host="Mac", reconnect=None,
        port=PORT, extra=None):
    """Show the Mac until the window closes. `extra` makes this the second
    window, for the Mac's added display: {"beside": main window handle,
    "size": (w, h) of the picture}."""
    ENDED["lost"] = False
    try:  # crisp pixels on scaled Windows displays
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    try:  # one taskbar button, shared with the launcher and its shortcut
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MacBridge.App")
    except Exception:
        pass
    pygame.init()
    hook = None
    if sys.platform == "win32" and os.environ.get("SDL_VIDEODRIVER") != "dummy":
        try:
            hook = TitleBarHook()
        except Exception:
            hook = None  # keep the ordinary Windows title bar
    chrome = Chrome(host, hook is not None)
    chrome.extra = extra is not None
    try:
        pygame.display.set_icon(pygame.image.load(str(Path(__file__).with_name("macbridge.png"))))
    except (pygame.error, OSError):
        pass
    try:
        settings = json.loads(VIEW_CFG.read_text())
    except (OSError, ValueError):
        settings = {}
    show_bar = bool(settings.get("bar", True))
    # Start at a MacBook's shape on the monitor the pointer is on (where the
    # window opens); it is fitted exactly once the first picture shows what
    # shape the Mac's screen really is.
    desk = work_area()
    start_w = min(int(desk.h * 0.78 * 1.54), int(desk.w * 0.9))
    windowed = (start_w, int(start_w / 1.54) + chrome.title_h + (chrome.bar_h if show_bar else 0))
    if extra and extra.get("size"):  # the same picture size as the display it shows
        w, h = extra["size"]
        windowed = (min(w, desk.w), min(h, desk.h - 80) + chrome.title_h
                    + (chrome.bar_h if show_bar else 0))
    screen = pygame.display.set_mode(windowed, pygame.RESIZABLE)
    pygame.display.set_caption(f"MacBridge – {host}" + (" – second display" if extra else ""))
    if hook:
        hook.height = chrome.title_h
        hook.grip = max(int(6 * chrome.scale), 4)
        hook.attach()
        hook.resize(*windowed, center=True)  # the inner size changed with the frame
        screen = pygame.display.get_surface()
    dock = None
    if hook and extra and extra.get("beside"):
        dock = Dock(pygame.display.get_wm_info().get("window"), extra["beside"],
                    int(18 * chrome.scale), wake)
        dock.attach()
        hook.dock = dock
        threading.Thread(target=dock.watch, daemon=True).start()
    pygame.key.set_repeat(400, 35)  # the Mac does not auto-repeat injected keys
    grab = True
    set_grab(grab)

    speaker = Speaker()
    inbox = FileInbox(Path.home() / "Downloads")
    rx = Receiver(sock, speaker.buffer, inbox)
    rx.start()

    send_lock = threading.Lock()  # the heartbeat thread writes too
    chrome.sound_ok = chrome.mic_ok = sounddevice is not None
    want_sound = bool(settings.get("sound", True)) and not extra
    child = None      # the second window's process
    child_want = None  # picture size of the second display, while one is wanted
    child_since = 0.0
    child_tries = 0
    child_ended = []  # processes that have finished, from their watcher threads

    def start_child():
        nonlocal child, child_since, child_want
        child_since = time.time()
        try:
            child = open_second_window(host, port, pygame.display.get_wm_info().get("window"),
                                       child_want)
        except OSError as e:
            child, child_want, child_want_failed = None, None, str(e)
            send({"t": "set", "virtual": 0})  # no window for it: take the display away again
            chrome.say(f"Could not open the second window ({child_want_failed})", 5.0)
            return

        def wait(proc=child):
            proc.wait()
            child_ended.append(proc)
            wake()
        threading.Thread(target=wait, daemon=True).start()

    def stop_child():
        nonlocal child
        if child is not None and child.poll() is None:
            child.terminate()
        child = None
    transfers = 0    # number of the last file sent to the Mac

    def save_settings():
        try:
            VIEW_CFG.parent.mkdir(exist_ok=True)
            VIEW_CFG.write_text(json.dumps(settings))
        except OSError:
            pass

    lost = False     # the connection dropped; the window stays and retries
    auto = True      # retry by itself (not after being bumped off repeatedly)
    bumps = 0        # reconnects in a row that lasted only seconds
    unanswered = 0.0  # since when the Mac has not acknowledged what we sent
    rejoined = 0.0   # when the last reconnect worked
    fresh = []       # a new connection, handed over by the retry thread
    weak_until = 0.0
    last_quality = None

    def send(obj):
        if lost:
            return
        try:
            with send_lock:
                send_json(sock, obj)
        except OSError:
            rx.dead = True
            wake()

    def send_raw(kind, payload):
        if lost:
            return
        try:
            with send_lock:
                send_msg(sock, kind, payload)
        except OSError:
            rx.dead = True
            wake()

    microphone = Microphone(lambda sound: send_raw(MSG_MIC, sound))

    def set_sound(on):
        """Play the Mac's sound here, or stop."""
        nonlocal want_sound
        want_sound = on
        chrome.sound = bool(on and speaker.start())
        if not chrome.sound:
            speaker.stop()
        send({"t": "set", "audio": int(chrome.sound)})

    def set_mic(on):
        chrome.mic = bool(on and microphone.start())
        if not chrome.mic:
            microphone.stop()

    def send_files(paths):
        """Send dropped files to the Mac's Downloads folder, one after another."""
        nonlocal transfers
        files = [p for p in paths if os.path.isfile(p)]
        if not files:
            chrome.say("Only files can be sent, not folders")
            return
        numbers = []
        for _ in files:
            transfers += 1
            numbers.append(transfers)
        link = sock

        def work():
            for number, path in zip(numbers, files):
                try:
                    send_file(link, send_lock, number, path, lambda: running and not lost)
                except OSError:
                    return
        threading.Thread(target=work, daemon=True).start()
        name = os.path.basename(files[0]) if len(files) == 1 else f"{len(files)} files"
        chrome.say(f"Sending {name} to the Mac\u2026", 4.0)

    def retry():
        while running and lost and not fresh:
            try:
                fresh.append(reconnect())
            except PermissionError:
                fresh.append(None)  # the pairing code is no longer accepted
            except Exception:
                # Not there yet (asleep, restarting, off the network): keep
                # trying for as long as the window is open.
                time.sleep(2)
                continue
            wake()

    def heartbeat():
        # From its own thread, so it keeps going while Windows blocks the main
        # loop (for example while the window is being dragged). The agent
        # drops a viewer it has not heard from for 15 seconds.
        while running:
            time.sleep(2)
            if not rx.dead:
                send({"t": "hb"})

    decoder = VideoDecoder() if (video and av is not None) else None

    image = scaled = None
    fullscreen = False
    fitted = extra is not None  # a second window already has its display's shape
    shape_shown = None  # second window: the resolution its display had last
    refit = None        # second window: a new resolution to fit the window to
    host_down = host_tap = False
    held = set()
    pressed = set()  # mouse buttons whose press went to the Mac
    armed = None     # our own button the left mouse button went down on
    frames = 0
    started = time.time()
    clipboard = clipboard and hasattr(pygame.scrap, "get_text")
    clip_last = None
    next_clip = 0.0
    shown = 0          # pictures drawn since the last stats line
    stats_at = started
    stats_bytes = 0
    running = True

    def edges():
        """Heights of our title bar and bottom bar right now."""
        if fullscreen:
            return 0, 0
        return chrome.title_h, (chrome.bar_h if show_bar else 0)

    def area_rect():
        """The part of the window the Mac's picture may use."""
        w, h = screen.get_size()
        top, bottom = edges()
        return pygame.Rect(0, top, w, max(h - top - bottom, 1))

    rect = area_rect()
    threading.Thread(target=heartbeat, daemon=True).start()
    update_done = []  # filled by the installer thread: None, or what went wrong

    def look_for_update():
        chrome.update = updates.check()
        if chrome.update:
            chrome.say(f"MacBridge {chrome.update['version']} is available: see Options", 5.0)

    def run_update():
        update_done.append(updates.install(chrome.update))

    if extra is None and not quit_after:
        threading.Thread(target=look_for_update, daemon=True).start()

    def send_view():
        area = area_rect()
        send({"t": "view", "w": area.w, "h": area.h, "regions": 1,
              "video": int(decoder is not None),
              "audio": int(sounddevice is not None and not extra), "hb": 1})

    send_view()

    def norm(pos):
        x = (pos[0] - rect.x) / max(rect.w - 1, 1)
        y = (pos[1] - rect.y) / max(rect.h - 1, 1)
        # The Mac's hot corners need the pointer in the exact corner, which is
        # nearly impossible to hit in a window, so the last few pixels of each
        # corner count as the corner itself.
        reach = max(int(6 * chrome.scale), 4)
        near_x = pos[0] - rect.x <= reach or rect.right - 1 - pos[0] <= reach
        near_y = pos[1] - rect.y <= reach or rect.bottom - 1 - pos[1] <= reach
        if near_x and near_y:
            x, y = float(x > 0.5), float(y > 0.5)
        return x, y

    other_window = [extra.get("beside") if extra else None]

    def sibling():
        """The other viewer window's handle (main for a second window, second
        for the main one), or None."""
        if sys.platform != "win32" or (not extra and child is None):
            return None
        u = ctypes.windll.user32
        if not extra and not u.IsWindow(ctypes.wintypes.HWND(other_window[0])):
            other_window[0] = u.FindWindowW(None, f"MacBridge \u2013 {host} \u2013 second display")
        return other_window[0] or None

    focus_tried = [0.0]

    def follow_pointer():
        """The pointer came over this window while the other viewer window has
        the keyboard: take it, so the pair works like one desktop and no click
        is spent on switching windows."""
        if pressed or time.time() - focus_tried[0] < 0.25:
            return
        focus_tried[0] = time.time()
        try:
            other = sibling()
            u = ctypes.windll.user32
            if other and u.GetForegroundWindow() == other:
                own = ctypes.wintypes.HWND(pygame.display.get_wm_info().get("window"))
                if not u.SetForegroundWindow(own):
                    # Refused: borrow the other window's standing for a moment.
                    theirs = u.GetWindowThreadProcessId(ctypes.wintypes.HWND(other), None)
                    ours = ctypes.windll.kernel32.GetCurrentThreadId()
                    u.AttachThreadInput(ours, theirs, True)
                    u.SetForegroundWindow(own)
                    u.AttachThreadInput(ours, theirs, False)
        except Exception:
            pass

    def allow_sibling():
        """Windows only lets a window take the keyboard if the program that
        has it agrees: agree, for when the pointer moves to the other window."""
        try:
            if sibling():
                ctypes.windll.user32.AllowSetForegroundWindow(ctypes.wintypes.DWORD(0xFFFFFFFF))
        except Exception:
            pass

    def spot(pos):
        """What to tell the Mac about the pointer at pos: its place in this
        picture, or, during a drag that has left this window for the other
        viewer window, its place on the display that one shows."""
        x, y = norm(pos)
        if not pressed or sys.platform != "win32" or screen.get_rect().collidepoint(pos):
            return {"x": x, "y": y}
        try:
            added = chrome.info.get("virtual") or {}
            shape = None if extra else (added.get("w"), added.get("h"))
            there = picture_spot(sibling(), cursor_point(), chrome.title_h,
                                 chrome.bar_h if show_bar else 0, shape)
        except Exception:
            there = None
        if there is None:
            return {"x": x, "y": y}
        return {"x": there[0], "y": there[1], "o": 1}

    def in_chrome(pos):
        top, bottom = edges()
        if chrome.menu and chrome.menu_rect.collidepoint(pos):
            return True
        if fullscreen and chrome.pill and chrome.pill_rect.collidepoint(pos):
            return True
        return pos[1] < top or pos[1] >= screen.get_height() - bottom

    def set_window(size, flags):
        nonlocal screen, scaled
        if hook:
            hook.enabled = not flags & pygame.FULLSCREEN
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # "resized by the OS": we fix it below
            screen = pygame.display.set_mode(size, flags)
        if hook:
            hook.attach()
            if hook.enabled:
                hook.resize(*size)
                screen = pygame.display.get_surface()
        set_grab(grab)
        send_view()
        scaled = None

    def toggle_fullscreen():
        nonlocal fullscreen, windowed, screen, scaled
        fullscreen = not fullscreen
        if dock:
            dock.paused = fullscreen
        chrome.pill = False
        chrome.pill_buttons = []
        # Whatever was held when the window changes would never be let go.
        send({"t": "relall"})
        held.clear()
        pressed.clear()
        try:
            # Borderless full screen on the same window: no display-mode switch
            # and no new window, either of which can leave mouse buttons stuck.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                window = pygame.Window.from_display_module()
            if hook:
                hook.enabled = not fullscreen
            if fullscreen:
                windowed = screen.get_size()
                window.set_fullscreen(True)
            else:
                window.set_windowed()
            pygame.event.pump()
            if hook and not fullscreen:
                hook.resize(*windowed)
            screen = pygame.display.get_surface()
            set_grab(grab)
            send_view()
            scaled = None
        except Exception:
            if fullscreen:
                windowed = screen.get_size()
                set_window((0, 0), pygame.FULLSCREEN)
            else:
                set_window(windowed, pygame.RESIZABLE)
        if fullscreen:
            chrome.say("Full screen  \u00b7  touch the top centre of the screen for controls"
                       "  \u00b7  Right Ctrl + F leaves", 4.5)

    def toggle_grab():
        nonlocal grab
        grab = not grab
        set_grab(grab)
        chrome.say("Windows key and Alt+Tab now go to the Mac" if grab
                   else "Windows key and Alt+Tab now stay on this PC")

    def toggle_bar():
        nonlocal show_bar, scaled, screen
        show_bar = not show_bar
        chrome.buttons = []
        settings["bar"] = show_bar
        save_settings()
        if not show_bar:
            chrome.say("Bottom bar hidden · Right Ctrl + B brings it back")
        if hook and not fullscreen and not hook.u.IsZoomed(pygame.display.get_wm_info().get("window")):
            # Grow or shrink the window by the bar, so the picture keeps its size.
            w, h = screen.get_size()
            hook.resize(w, h + (chrome.bar_h if show_bar else -chrome.bar_h))
            screen = pygame.display.get_surface()
        send_view()
        scaled = None

    def do(action):
        nonlocal child_want, child_tries
        nonlocal running
        if action == "full":
            toggle_fullscreen()
        elif action == "grab":
            toggle_grab()
        elif action == "bar":
            toggle_bar()
        elif action == "help":
            chrome.help = not chrome.help
        elif action == "close":
            running = False
        elif action == "min":
            pygame.display.iconify()
        elif action == "status":
            pass  # the dot only shows a tip when pointed at
        elif action == "menu":
            chrome.menu = not chrome.menu
        elif action == "menu:sound":
            set_sound(not chrome.sound)
            settings["sound"] = want_sound
            save_settings()
        elif action == "menu:mic":
            set_mic(not chrome.mic)
            if chrome.mic:
                chrome.say("Microphone on: pick BlackHole 2ch as the microphone in the Mac app", 5.0)
        elif action == "menu:fetch":
            chrome.menu = False
            send({"t": "fetch"})
        elif action == "menu:update" and chrome.update and not chrome.updating:
            chrome.menu = False
            if updates.can_install(chrome.update):
                chrome.updating = True
                chrome.say("Downloading the update: MacBridge will close and reopen", 60.0)
                threading.Thread(target=run_update, daemon=True).start()
            else:
                updates.open_page(chrome.update)
        elif action in ("menu:match", "menu:extend") or action.startswith("menu:size:"):
            chrome.menu = False
            area = area_rect()
            wanted = area.size
            if action.startswith("menu:size:"):
                wanted = tuple(int(n) for n in action[10:].split("x"))
            if action == "menu:extend" and not extra:
                child_want, child_tries = area.size, 0
            send({"t": "set", "virtual": {"w": wanted[0], "h": wanted[1],
                                          "mirror": int(action != "menu:extend")}})
            chrome.say("Opening a second display\u2026" if child_want else
                       "Changing the Mac's display\u2026", 4.0)
        elif action == "menu:dock" and dock:
            chrome.menu = False
            if dock.side:
                dock.detach()
            else:
                dock.attach()
        elif action == "menu:virtual_off":
            chrome.menu = False
            child_want = None
            send({"t": "set", "virtual": 0})
        elif action.startswith("menu:display:"):
            send({"t": "set", "display": int(action.rsplit(":", 1)[1])})
        elif action.startswith("menu:mode:"):
            chrome.menu = False
            send({"t": "set", "mode": int(action.rsplit(":", 1)[1])})
        elif action:
            send({"t": "act", "a": action})

    def compose():
        nonlocal rect, scaled
        area = area_rect()
        top, bottom = edges()
        chrome.busy = False
        chrome.pulse = lost
        chrome.view_size = area.size
        if dock:
            chrome.docked = bool(dock.side)
        screen.fill(BG)
        if image is not None:
            rect = fit_rect(image.get_size(), area.size).move(area.topleft)
            if scaled is None:
                scaled = (image if rect.size == image.get_size()
                          else pygame.transform.smoothscale(image, rect.size))
            screen.blit(scaled, rect)
            fade = chrome.glide("picture", 1.0, 7.0, start=0.0)  # the first picture fades in
            if fade < 1:
                veil = pygame.Surface(area.size)
                veil.fill(BG)
                veil.set_alpha(int(255 * (1 - fade)))
                screen.blit(veil, area.topleft)
        else:
            rect = area
            if not lost:
                chrome.draw_splash(screen, area, "Waiting for the Mac's picture…")
        chrome.draw_lost(screen, area, lost)
        if bottom:
            chrome.draw_bar(screen, grab)
        chrome.draw_menu(screen, area)
        if fullscreen:
            chrome.draw_pill(screen)
        below = chrome.pill_rect.h if fullscreen and chrome.pill else 0  # not under the strip
        chrome.draw_toast(screen, area.move(0, below))
        chrome.draw_help(screen, area)
        if top:
            chrome.draw_title(screen, pygame.key.get_focused(), show_bar)
            if hook:
                hook.buttons = [r for r, _ in chrome.title_buttons]
        if hook:  # resizing by hand keeps the Mac's shape
            hook.chrome_h = top + bottom
            hook.aspect = image.get_width() / image.get_height() if image is not None else 0.0
        pygame.display.flip()

    compose()
    while running:
        motion = None
        dirty = False
        if dock and dock.gone:
            break  # the main window closed
        if rx.dead and not lost:
            if reconnect is None:
                ENDED["lost"] = True
                break
            # Keep the window, show what happened and try to get back, for as
            # long as it takes (a restart, a network change). Only if several
            # reconnects in a row lasted just seconds is something else (a
            # second viewer) taking the Mac each time; then wait to be asked.
            bumps = bumps + 1 if time.time() - rejoined < 10 else 0
            auto = bumps < 3
            lost = True
            unanswered = 0.0
            try:
                sock.close()
            except OSError:
                pass
            held.clear()
            pressed.clear()
            set_mic(False)
            speaker.buffer.clear()
            chrome.menu = False
            chrome.status, chrome.stats = "lost", "Not connected"
            chrome.lost = "Trying to reconnect…" if auto else "Click here or press Enter to reconnect"
            if auto:
                threading.Thread(target=retry, daemon=True).start()
            dirty = True
        if lost and fresh:
            new = fresh.pop()
            if new is None:
                auto = False
                chrome.lost = "The Mac no longer accepts this pairing code"
            else:
                sock = new
                rx = Receiver(sock, speaker.buffer, inbox)
                rx.start()
                chrome.info = {}  # the Mac says again what it offers
                decoder = VideoDecoder() if (video and av is not None) else None
                lost, rejoined, last_quality = False, time.time(), None
                chrome.status, chrome.stats = "good", ""
                send_view()
                chrome.say("Reconnected")
            dirty = True
        # Sleep until input or a frame arrives (the receiver posts WAKE), so
        # neither waits for the next tick; the timeout keeps the clipboard and
        # disconnect checks running.
        first = pygame.event.wait(15 if chrome.busy else 50)  # animating: next frame soon
        for e in [first] + pygame.event.get():
            if e.type == pygame.QUIT:
                running = False
            elif lost and not auto and chrome.lost.startswith("Click") and (
                    (e.type == pygame.MOUSEBUTTONDOWN and e.button == 1 and not in_chrome(e.pos))
                    or (e.type == pygame.KEYDOWN and e.key in (pygame.K_RETURN, pygame.K_KP_ENTER))):
                auto, chrome.lost, dirty = True, "Trying to reconnect…", True
                threading.Thread(target=retry, daemon=True).start()
            elif e.type == pygame.VIDEORESIZE or e.type == pygame.WINDOWSIZECHANGED:
                send_view()
                scaled, dirty = None, True
            elif e.type == pygame.WINDOWFOCUSLOST:
                send({"t": "relall"})
                held.clear()
                pressed.clear()
                armed = None
                host_down = False
                dirty = True
            elif e.type == pygame.WINDOWFOCUSGAINED:
                allow_sibling()
                dirty = True
            elif e.type == pygame.WINDOWLEAVE:
                allow_sibling()
                if chrome.hover:
                    chrome.hover, dirty = None, True
            elif e.type == pygame.DROPFILE:
                if not lost:
                    send_files([e.file])
                    dirty = True
            elif e.type == pygame.MOUSEMOTION:
                if not pygame.key.get_focused():
                    follow_pointer()
                if fullscreen and not pressed:
                    # The strip comes when the pointer touches the top edge near
                    # the middle, and stays while the pointer is on it.
                    at_edge = e.pos[1] <= 1 and abs(e.pos[0] - screen.get_width() // 2) <= chrome.pill_w // 2
                    wanted = at_edge or (chrome.pill and chrome.pill_rect.collidepoint(e.pos))
                    if wanted != chrome.pill:
                        chrome.pill, dirty = wanted, True
                outside = in_chrome(e.pos) and not pressed
                over = chrome.button_at(e.pos) if outside else None
                if over != chrome.hover:
                    chrome.hover, dirty = over, True
                if not outside:
                    motion = e.pos
            elif e.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP):
                # 1-3 are left, middle, right; 6 and 7 are the side buttons
                # (back and forward). 4 and 5 are old-style wheel events.
                if e.button in (1, 2, 3, 6, 7):
                    down = e.type == pygame.MOUSEBUTTONDOWN
                    if down and chrome.menu and not in_chrome(e.pos) and not pressed:
                        chrome.menu, armed, dirty = False, None, True  # a click away closes it
                        continue
                    if down and in_chrome(e.pos) and not pressed:
                        if e.button == 1:  # a click on our own bars stays here
                            armed = chrome.button_at(e.pos)
                        continue
                    if not down and e.button not in pressed:
                        # Its press went to one of our bars. Act on release, so
                        # no button is down while the window changes.
                        if e.button == 1 and armed:
                            if chrome.button_at(e.pos) == armed:
                                do(armed)
                            armed, dirty = None, True
                        continue
                    if down:
                        pressed.add(e.button)
                    else:
                        pressed.discard(e.button)
                    motion = None
                    if not down:
                        pressed.add(e.button)  # still a drag while its end is placed
                    place = spot(e.pos)
                    if not down:
                        pressed.discard(e.button)
                    send({"t": "b", "b": e.button, "d": int(down), **place})
            elif e.type == pygame.MOUSEWHEEL:
                # precise_* carry the fractions of high-resolution wheels and
                # touchpads; x is a tilt wheel or sideways swipe.
                dx = getattr(e, "precise_x", e.x)
                dy = getattr(e, "precise_y", e.y)
                if "cmd" in held:  # Ctrl+wheel means zoom on a PC
                    send({"t": "z", "d": dy})
                else:
                    send({"t": "s", "dx": dx, "dy": dy})
            elif e.type in (pygame.KEYDOWN, pygame.KEYUP):
                down = e.type == pygame.KEYDOWN
                if e.key == HOST_KEY:
                    if down and not host_down:
                        host_tap = True
                    elif not down and host_tap:  # pressed and let go by itself
                        chrome.help = not chrome.help
                        dirty = True
                    host_down = down
                elif host_down:
                    host_tap = False
                    if down and e.key == pygame.K_q:
                        running = False
                    elif down and e.key == pygame.K_g:
                        toggle_grab()
                    elif down and e.key == pygame.K_b:
                        toggle_bar()
                    elif down and e.key in GESTURES:
                        send({"t": "act", "a": GESTURES[e.key]})
                    elif down and e.key == pygame.K_f:
                        toggle_fullscreen()
                    dirty = True
                else:
                    name = key_name(e.key)
                    if name is None:
                        continue
                    if down and name in held and name in MODIFIERS:
                        continue  # no auto-repeat for modifiers
                    if down:
                        held.add(name)
                    else:
                        held.discard(name)
                    send({"t": "k", "k": name, "d": int(down)})
        if pressed:
            # Safety net: if Windows swallowed a button's release (a window
            # change, a focus switch), let go of it on the Mac too.
            state = pygame.mouse.get_pressed(3)
            for number in [b for b in pressed if b <= 3 and not state[b - 1]]:
                place = spot(pygame.mouse.get_pos())
                pressed.discard(number)
                send({"t": "b", "b": number, "d": 0, **place})
        if motion is not None:
            send({"t": "m", **spot(motion)})

        queued, n = rx.take()
        for kind, data in queued:
            if kind == MSG_VIDEO:
                if decoder is not None:
                    decoder.feed(data)
                    frames += 1
                continue
            try:
                image = draw(image, kind, data)
                scaled, dirty = None, True
                frames += 1
                shown += 1
            except pygame.error:
                pass
        if decoder is not None:
            picture = decoder.surface()
            if picture is not None:
                image, scaled, dirty = picture, None, True
                shown += 1
            if decoder.broken:
                decoder.broken = False
                send({"t": "key"})
        if n:
            send({"t": "a", "n": n})

        news, notes = rx.take_news()
        if news is not None:
            first_info = not chrome.info
            chrome.info, dirty = news, True
            added = news.get("virtual") or None
            if extra and added and (added.get("w"), added.get("h")) != shape_shown:
                if shape_shown:  # its resolution changed: fit the window to the new shape
                    refit = (added.get("w"), added.get("h"))
                shape_shown = (added.get("w"), added.get("h"))
            if added and added.get("mirror"):
                added = None
            if child_want and added:
                child_want = (added.get("w"), added.get("h"))
                if child is None:
                    start_child()
            elif child_want and first_info and not news.get("virtual"):
                # Back after a lost connection: the Mac dropped the display.
                send({"t": "set", "virtual": {"w": child_want[0], "h": child_want[1], "mirror": 0}})
            elif not added:
                stop_child()
            if not news.get("audio"):
                chrome.sound = False
            elif first_info and want_sound and chrome.sound_ok:
                set_sound(True)
        while child_ended:
            finished = child_ended.pop()
            if finished is not child:
                continue
            child = None
            if finished.returncode == 0:  # its window was closed: the display goes too
                child_want = None
                send({"t": "set", "virtual": 0})
            elif child_want and not lost and (chrome.info.get("virtual") or {}).get("mirror") == 0:
                # It lost its connection or failed: open it again, a few times.
                child_tries = child_tries + 1 if time.time() - child_since < 10 else 0
                if child_tries < 3:
                    start_child()
                else:
                    child_want = None
                    send({"t": "set", "virtual": 0})
                    chrome.say("The second window could not connect", 4.0)
            dirty = True
        for what, name in notes:
            if what == "note":
                child_want = None  # the Mac could not make the display
            chrome.say({"note": name,
                        "saved": f"Saved {name} to Downloads",
                        "sent": f"{name} is in the Mac's Downloads",
                        "failed": f"The Mac could not save the file ({name})",
                        "none": "Copy files in Finder on the Mac first (Cmd+C)"}[what], 3.5)
            dirty = True

        now = time.time()
        if clipboard:
            incoming = rx.take_clip()
            if isinstance(incoming, str) and incoming and len(incoming) <= CLIP_MAX:
                try:  # the Mac copied something: put it on the PC clipboard
                    pygame.scrap.put_text(incoming)
                    clip_last = incoming
                    chrome.say("Copied from the Mac", 1.2)
                    dirty = True
                except pygame.error:
                    pass
            elif now >= next_clip and pygame.key.get_focused():
                next_clip = now + 0.4
                try:  # the PC copied something: send it while the viewer is in use
                    text = pygame.scrap.get_text().replace("\r\n", "\n")
                except pygame.error:
                    text = ""
                if text and text != clip_last and len(text) <= CLIP_MAX:
                    clip_last = text
                    send({"t": "clip", "text": text})

        if refit and image is not None and not fullscreen:
            iw, ih = image.get_size()
            if abs(iw / ih - refit[0] / refit[1]) < 0.02:  # the new shape's picture is here
                fitted, refit = False, None
        # Fit the window to the Mac's screen shape once, so there are no bars.
        if image is not None and not fitted:
            fitted = True
            if not fullscreen:
                iw, ih = image.get_size()
                area = area_rect()
                chrome_h = sum(edges())
                desk = work_area(pygame.display.get_wm_info().get("window"))
                h = min(area.h, int(desk.h * 0.94) - chrome_h)
                w = int(h * iw / ih)
                if w > desk.w * 0.96:
                    w = int(desk.w * 0.96)
                    h = int(w * ih / iw)
                if abs(w - area.w) > 2 or abs(h - area.h) > 2:
                    if hook:
                        hook.resize(w, h + chrome_h, center=True)
                        screen = pygame.display.get_surface()
                        send_view()
                        scaled = None
                    else:
                        set_window((w, h + chrome_h), pygame.RESIZABLE)
                    dirty = True

        if now - stats_at >= 1.0 and lost:
            shown, stats_at, stats_bytes = 0, now, rx.bytes
        elif now - stats_at >= 1.0:
            mbit = (rx.bytes - stats_bytes) * 8 / 1e6 / (now - stats_at)
            line = (f"{shown / (now - stats_at):.0f} fps · {mbit:.1f} Mbit/s"
                    if shown else "still")
            line += f" · {rx.codec}" if rx.codec else ""
            quality = link_quality(sock)
            if quality and len(quality) > 4:
                # A link that died without a word (cable pulled, Wi-Fi gone,
                # the Mac shut down) never reports an error; what gives it
                # away is that data is waiting and none of it gets
                # acknowledged. The heartbeat guarantees there is always data.
                stuck = quality[3] > 0 and last_quality is not None \
                    and len(last_quality) > 4 and quality[4] <= last_quality[4]
                unanswered = (unanswered or now) if stuck else 0.0
                if unanswered and now - unanswered >= 6:
                    rx.dead = True
                elif unanswered and now - unanswered >= 2:
                    weak_until = now + 2
            if quality:
                # Weak: slow round trips, or data had to be sent again.
                if quality[0] > 80 or (last_quality and (
                        quality[2] > last_quality[2] or quality[1] - last_quality[1] > 4000)):
                    weak_until = now + 4
                last_quality = quality
                line += f" · {quality[0]:.0f} ms"
            status = "weak" if now < weak_until else "good"
            if status != chrome.status:
                chrome.status, dirty = status, True
            if line != chrome.stats:
                chrome.stats, dirty = line, True
            shown, stats_at, stats_bytes = 0, now, rx.bytes
        if chrome.toast and now > chrome.toast_until:
            chrome.toast, dirty = None, True

        if dirty or chrome.busy:
            compose()

        if quit_after and time.time() - started > quit_after:
            running = False
        if update_done:
            problem = update_done.pop()
            chrome.updating = False
            if problem:
                chrome.say(f"Update not installed: {problem}", 6.0)
            else:
                running = False  # the installer is running and reopens MacBridge

    send({"t": "relall"})
    running = False
    microphone.stop()
    speaker.stop()
    inbox.close()
    for link in fresh + [sock]:
        try:
            link.close()
        except (OSError, AttributeError):
            pass
    stop_child()
    if dock:
        dock.gone = True
    pygame.quit()
    return frames


def log_crashes(name):
    """Keep unexpected errors in ~/.macbridge/<name>.log. Started from the
    shortcut there is no console, so without this they would vanish."""
    path = Path.home() / ".macbridge" / f"{name}.log"

    def record(kind, value, trace):
        try:
            path.parent.mkdir(exist_ok=True)
            old = path.read_text(encoding="utf-8")[-20000:] if path.exists() else ""
            report = "".join(traceback.format_exception(kind, value, trace))
            path.write_text(f"{old}--- {time.strftime('%Y-%m-%d %H:%M:%S')}  "
                            f"MacBridge {APP_VERSION}\n{report}\n", encoding="utf-8")
        except OSError:
            pass
        sys.__excepthook__(kind, value, trace)

    def from_thread(args):
        if not issubclass(args.exc_type, (OSError, SystemExit)):  # a dropped link is not a crash
            record(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = record
    threading.excepthook = from_thread


def main():
    log_crashes("viewer")
    ap = argparse.ArgumentParser(description="MacBridge viewer (run on the PC)")
    ap.add_argument("--version", action="version", version=f"MacBridge {APP_VERSION}")
    ap.add_argument("host", nargs="?", help="Mac address shown by the agent")
    ap.add_argument("--code", help="pairing code shown by the agent")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-clipboard", dest="clipboard", action="store_false",
                    help="do not share the clipboard")
    ap.add_argument("--no-video", dest="video", action="store_false",
                    help="ask for JPEG instead of H.264 video")
    ap.add_argument("--quit-after", type=float, help=argparse.SUPPRESS)
    # The second window, started by the first one for the Mac's added display.
    ap.add_argument("--extra", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--beside", type=int, default=0, help=argparse.SUPPRESS)
    ap.add_argument("--size", default="", help=argparse.SUPPRESS)
    args = ap.parse_args()

    saved = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    if args.extra:
        try:
            size = tuple(int(n) for n in args.size.split("x")) if args.size else None
            sock = connect(args.host, args.port, args.code or saved["code"], extra=True)
        except (OSError, ValueError, KeyError, TypeError):
            sys.exit(3)
        run(sock, args.quit_after, False, args.video, args.host, None, args.port,
            {"beside": args.beside, "size": size})
        sock.close()
        sys.exit(3 if ENDED["lost"] else 0)
    host = args.host or saved.get("host") or input("Mac address: ").strip()
    code = args.code or (saved.get("code") if host == saved.get("host") else None) \
        or input("Pairing code: ").strip()

    try:
        sock = connect(host, args.port, code)
    except PermissionError as e:
        sys.exit(f"Pairing failed: {e}. Run again with --code to re-enter it.")
    except OSError as e:
        sys.exit(f"Could not reach the agent at {host}:{args.port} ({e}).")

    CONFIG.parent.mkdir(exist_ok=True)
    CONFIG.write_text(json.dumps({"host": host, "code": code}))

    if args.video and av is None:
        print("Video decoding is not installed (pip install av numpy); using JPEG.")
    frames = run(sock, args.quit_after, args.clipboard, args.video, host,
                 None if args.quit_after else lambda: connect(host, args.port, code), args.port)
    sock.close()
    if args.quit_after:
        print(f"frames shown: {frames}")


if __name__ == "__main__":
    main()
