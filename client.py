"""MacBridge viewer: run this on the PC. Shows the Mac in a window.

Host key is Right Ctrl:
  Right Ctrl + F   fullscreen on/off
  Right Ctrl + G   capture system keys (Win, Alt+Tab) on/off
  Right Ctrl + Q   quit
  Right Ctrl + Up / Down        Mission Control / the current app's windows
  Right Ctrl + Left / Right     previous / next desktop
  Right Ctrl + D                show the desktop
"""
import argparse
import ctypes
import io
import json
import os
import secrets
import socket
import ssl
import struct
import sys
import threading
import time
import warnings
from pathlib import Path

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
import pygame

from protocol import (CLIP_MAX, MSG_FRAME, MSG_JSON, MSG_REGION, MSG_VIDEO, PORT,
                      auth_mac, recv_msg, send_json)

try:  # H.264 video needs PyAV and NumPy; without them the agent sends JPEG
    import av
    import numpy
except ImportError:
    av = None

CONFIG = Path.home() / ".macbridge" / "client.json"
HOST_KEY = pygame.K_RCTRL
TITLE = "MacBridge  |  Right Ctrl+F fullscreen  |  Right Ctrl+Q quit"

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


def connect(host, port, code):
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
    send_json(sock, {"t": "auth", "nonce": nonce,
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

    def __init__(self, sock):
        super().__init__(daemon=True)
        self.sock = sock
        self.lock = threading.Lock()
        self.frames = []
        self.unacked = 0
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
                    wake()
                elif isinstance(payload, dict) and payload.get("t") == "clip":
                    with self.lock:
                        self.clip = payload.get("text")
        except (OSError, ValueError):
            self.dead = True
            wake()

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


def run(sock, quit_after=None, clipboard=True, video=True):
    try:  # crisp pixels on scaled Windows displays
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    pygame.init()
    windowed = (1440, 900)
    screen = pygame.display.set_mode(windowed, pygame.RESIZABLE)
    pygame.display.set_caption(TITLE)
    pygame.key.set_repeat(400, 35)  # the Mac does not auto-repeat injected keys
    grab = True
    set_grab(grab)

    rx = Receiver(sock)
    rx.start()

    send_lock = threading.Lock()  # the heartbeat thread writes too

    def send(obj):
        try:
            with send_lock:
                send_json(sock, obj)
        except OSError:
            rx.dead = True
            wake()

    def heartbeat():
        # From its own thread, so it keeps going while Windows blocks the main
        # loop (for example while the window is being dragged). The agent
        # drops a viewer it has not heard from for 15 seconds.
        while not rx.dead:
            time.sleep(2)
            send({"t": "hb"})

    threading.Thread(target=heartbeat, daemon=True).start()

    decoder = VideoDecoder() if (video and av is not None) else None

    def send_view():
        send({"t": "view", "w": screen.get_width(), "h": screen.get_height(),
              "regions": 1, "video": int(decoder is not None), "hb": 1})

    send_view()

    image = scaled = None
    rect = screen.get_rect()
    fullscreen = False
    host_down = False
    held = set()
    frames = 0
    started = time.time()
    clipboard = clipboard and hasattr(pygame.scrap, "get_text")
    clip_last = None
    next_clip = 0.0

    def norm(pos):
        return ((pos[0] - rect.x) / max(rect.w - 1, 1),
                (pos[1] - rect.y) / max(rect.h - 1, 1))

    running = True
    while running and not rx.dead:
        motion = None
        dirty = False
        # Sleep until input or a frame arrives (the receiver posts WAKE), so
        # neither waits for the next tick; the timeout keeps the clipboard and
        # disconnect checks running.
        first = pygame.event.wait(50)
        for e in [first] + pygame.event.get():
            if e.type == pygame.QUIT:
                running = False
            elif e.type == pygame.VIDEORESIZE or e.type == pygame.WINDOWSIZECHANGED:
                send_view()
                scaled, dirty = None, True
            elif e.type == pygame.WINDOWFOCUSLOST:
                send({"t": "relall"})
                held.clear()
                host_down = False
            elif e.type == pygame.MOUSEMOTION:
                motion = e.pos
            elif e.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP):
                # 1-3 are left, middle, right; 6 and 7 are the side buttons
                # (back and forward). 4 and 5 are old-style wheel events.
                if e.button in (1, 2, 3, 6, 7):
                    motion = None
                    x, y = norm(e.pos)
                    send({"t": "b", "b": e.button, "x": x, "y": y,
                          "d": int(e.type == pygame.MOUSEBUTTONDOWN)})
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
                    host_down = down
                elif host_down:
                    if down and e.key == pygame.K_q:
                        running = False
                    elif down and e.key == pygame.K_g:
                        grab = not grab
                        set_grab(grab)
                    elif down and e.key in GESTURES:
                        send({"t": "act", "a": GESTURES[e.key]})
                    elif down and e.key == pygame.K_f:
                        fullscreen = not fullscreen
                        if fullscreen:
                            windowed = screen.get_size()
                            screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
                        else:
                            screen = pygame.display.set_mode(windowed, pygame.RESIZABLE)
                        set_grab(grab)
                        send_view()
                        scaled, dirty = None, True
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
        if motion is not None:
            x, y = norm(motion)
            send({"t": "m", "x": x, "y": y})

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
            except pygame.error:
                pass
        if decoder is not None:
            picture = decoder.surface()
            if picture is not None:
                image, scaled, dirty = picture, None, True
            if decoder.broken:
                decoder.broken = False
                send({"t": "key"})
        if n:
            send({"t": "a", "n": n})

        if clipboard:
            incoming = rx.take_clip()
            now = time.time()
            if isinstance(incoming, str) and incoming and len(incoming) <= CLIP_MAX:
                try:  # the Mac copied something: put it on the PC clipboard
                    pygame.scrap.put_text(incoming)
                    clip_last = incoming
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

        if dirty and image is not None:
            rect = fit_rect(image.get_size(), screen.get_size())
            if scaled is None:
                scaled = (image if rect.size == image.get_size()
                          else pygame.transform.smoothscale(image, rect.size))
            screen.fill((0, 0, 0))
            screen.blit(scaled, rect)
            pygame.display.flip()

        if quit_after and time.time() - started > quit_after:
            running = False

    send({"t": "relall"})
    pygame.quit()
    return frames


def main():
    ap = argparse.ArgumentParser(description="MacBridge viewer (run on the PC)")
    ap.add_argument("host", nargs="?", help="Mac address shown by the agent")
    ap.add_argument("--code", help="pairing code shown by the agent")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-clipboard", dest="clipboard", action="store_false",
                    help="do not share the clipboard")
    ap.add_argument("--no-video", dest="video", action="store_false",
                    help="ask for JPEG instead of H.264 video")
    ap.add_argument("--quit-after", type=float, help=argparse.SUPPRESS)
    args = ap.parse_args()

    saved = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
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
    frames = run(sock, args.quit_after, args.clipboard, args.video)
    sock.close()
    if args.quit_after:
        print(f"frames shown: {frames}")


if __name__ == "__main__":
    main()
