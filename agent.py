"""MacBridge agent: run this on the Mac you want to control.

Streams the screen to the viewer and injects the mouse/keyboard events it
sends back. One viewer at a time.
"""
import argparse
import hmac
import io
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import mss
from PIL import Image
from pynput.keyboard import Controller as Keyboard, Key, KeyCode
from pynput.mouse import Button, Controller as Mouse

from protocol import (CLIP_MAX, MSG_FRAME, MSG_JSON, PORT, VERSION, auth_mac,
                      recv_msg, send_json, send_msg)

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


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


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
    def __init__(self, conn, args):
        self.conn = conn
        self.args = args
        self.alive = True
        self.sent = 0
        self.acked = 0
        self.viewport = None
        self.force = True
        self.inj = Injector()
        self.send_lock = threading.Lock()  # frames and clipboard share the socket
        self.clip_lock = threading.Lock()
        self.clip_last = None

    def reader(self):
        warned = False
        try:
            while self.alive:
                kind, m = recv_msg(self.conn)
                if kind != MSG_JSON or not isinstance(m, dict):
                    continue
                t = m.get("t")
                if t == "a":
                    self.acked += int(m.get("n", 1))
                elif t == "view":
                    self.viewport = (max(int(m["w"]), 64), max(int(m["h"]), 64))
                    self.force = True
                elif t == "clip":
                    self.clip_in(m.get("text"))
                elif not self.args.view_only:
                    try:
                        self.inj.handle(m)
                    except Exception as e:
                        if not warned:
                            print(f"  input injection failed: {e!r}")
                            warned = True
        except (OSError, ValueError, KeyError):
            pass
        finally:
            self.alive = False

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

    def run(self):
        threading.Thread(target=self.reader, daemon=True).start()
        if self.args.clipboard:
            threading.Thread(target=self.clip_watch, daemon=True).start()
        interval = 1.0 / self.args.fps
        prev = None
        try:
            with (getattr(mss, "MSS", None) or mss.mss)() as sct:
                mon = sct.monitors[self.args.monitor]
                self.inj.mon = mon
                while self.alive:
                    if self.sent - self.acked >= 2:  # viewer is behind
                        time.sleep(0.002)
                        continue
                    start = time.perf_counter()
                    shot = sct.grab(mon)
                    raw = shot.bgra
                    if raw != prev or self.force:
                        prev, self.force = raw, False
                        img = Image.frombuffer("RGB", shot.size, raw, "raw", "BGRX", 0, 1)
                        if self.viewport:
                            scale = min(self.viewport[0] / img.width,
                                        self.viewport[1] / img.height, 1.0)
                            if scale < 1.0:
                                size = (max(int(img.width * scale), 1),
                                        max(int(img.height * scale), 1))
                                img = img.resize(size, Image.BILINEAR, reducing_gap=2.0)
                        buf = io.BytesIO()
                        img.save(buf, "JPEG", quality=self.args.quality)
                        with self.send_lock:
                            send_msg(self.conn, MSG_FRAME, buf.getvalue())
                        self.sent += 1
                    rest = interval - (time.perf_counter() - start)
                    if rest > 0:
                        time.sleep(rest)
        except OSError:
            pass
        finally:
            self.alive = False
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
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--quality", type=int, default=80, help="JPEG quality 1-95")
    ap.add_argument("--monitor", type=int, default=1, help="1 = main display")
    ap.add_argument("--view-only", action="store_true", help="ignore viewer input")
    ap.add_argument("--no-clipboard", dest="clipboard", action="store_false",
                    help="do not share the clipboard")
    args = ap.parse_args()
    args.clipboard = args.clipboard and CLIPBOARD_OK

    CONFIG_DIR.mkdir(exist_ok=True)
    code = load_code()
    cert, key = ensure_cert()
    cert_der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", args.port))
    server.listen(4)
    server.settimeout(0.5)  # so Ctrl+C is noticed

    print("MacBridge agent running")
    print(f"  Address:      {lan_ip()}  (or {socket.gethostname()})  port {args.port}")
    print(f"  Pairing code: {code[:5]}-{code[5:]}")
    if sys.platform == "darwin":
        print("  First run: allow this terminal under System Settings > Privacy &")
        print("  Security > Screen Recording AND Accessibility, then restart the agent.")
    print("  Ctrl+C to stop.")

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
