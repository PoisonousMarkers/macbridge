"""MacBridge benchmark: run this on the Mac, in Terminal, to check the agent
and time its stages.

    .venv/bin/python bench.py

It checks permissions, screen capture, input injection and the clipboard, then
times the old and the current pipeline against a stand-in viewer on this Mac
(no PC needed). Results are printed and saved to bench-results.txt.

The mouse pointer is nudged a few pixels and Shift is tapped during the check.
"""
import argparse
import io
import platform
import socket
import ssl
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

from PIL import Image, ImageDraw, ImageStat

import agent
from protocol import (MSG_FRAME, MSG_JSON, MSG_REGION, MSG_VIDEO, recv_msg,
                      send_json, send_msg)

OUT = []


def say(text=""):
    print(text, flush=True)
    OUT.append(text)


# ---- a stand-in viewer on the loopback interface --------------------------

def tls_pair():
    """A connected (agent side, viewer side) pair of TLS sockets."""
    agent.CONFIG_DIR.mkdir(exist_ok=True)
    cert, key = agent.ensure_cert()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, key)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.check_hostname = False
    client_ctx.verify_mode = ssl.CERT_NONE  # both ends are this process
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    result = {}

    def dial():
        raw = socket.create_connection(listener.getsockname())
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        result["viewer"] = client_ctx.wrap_socket(raw)

    t = threading.Thread(target=dial)
    t.start()
    raw, _ = listener.accept()
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    server = server_ctx.wrap_socket(raw, server_side=True)
    t.join()
    listener.close()
    return server, result["viewer"]


def viewer(sock, viewport, regions, counts, video=False):
    """Acks every frame straight away, like a viewer that keeps up."""
    try:
        view = {"t": "view", "w": viewport[0], "h": viewport[1]}
        if regions:
            view["regions"] = 1
        if video:
            view["video"] = 1
        send_json(sock, view)
        while True:
            kind, payload = recv_msg(sock)
            if kind in (MSG_FRAME, MSG_REGION, MSG_VIDEO):
                counts[kind] = counts.get(kind, 0) + 1
                counts["last"] = (kind, payload)
                send_json(sock, {"t": "a", "n": 1})
    except (OSError, ValueError):
        pass


# ---- the pipeline as it was before the mac-performance branch ----------------

def legacy_run(conn, args, viewport, stats, state):
    """The original single-threaded loop, with every grab treated as changed."""
    import mss
    clock = time.perf_counter
    interval = 1.0 / args.fps
    with (getattr(agent.mss, "MSS", None) or agent.mss.mss)() as sct:
        mon = sct.monitors[args.monitor]
        prev = None
        while state["alive"]:
            stats.tick()
            if state["sent"] - state["acked"] >= 2:
                time.sleep(0.002)
                continue
            start = clock()
            shot = sct.grab(mon)
            raw = shot.bgra
            changed = raw != prev  # the original compared; here it always sends
            prev = raw
            stats.add("capture", clock() - start)
            stats.grabbed()
            t0 = clock()
            img = Image.frombuffer("RGB", shot.size, raw, "raw", "BGRX", 0, 1)
            scale = min(viewport[0] / img.width, viewport[1] / img.height, 1.0)
            if scale < 1.0:
                size = (max(int(img.width * scale), 1), max(int(img.height * scale), 1))
                img = img.resize(size, Image.BILINEAR, reducing_gap=2.0)
            stats.add("resize", clock() - t0)
            t0 = clock()
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=args.quality)
            stats.add("encode", clock() - t0)
            t0 = clock()
            send_msg(conn, MSG_FRAME, buf.getvalue())
            now = clock()
            stats.add("send", now - t0)
            stats.frame(buf.tell(), True, now - start)
            state["sent"] += 1
            rest = interval - (clock() - start)
            if rest > 0:
                time.sleep(rest)


def legacy_reader(conn, state):
    try:
        while True:
            kind, m = recv_msg(conn)
            if kind == MSG_JSON and m.get("t") == "a":
                state["acked"] += int(m.get("n", 1))
    except (OSError, ValueError):
        pass


# ---- running one configuration -----------------------------------------------

def make_args(fps):
    return types.SimpleNamespace(fps=fps, quality=80, monitor=1, view_only=True,
                                 clipboard=False, stats=False, helper=None, bitrate=20)


def summarize(history):
    rows = history[1:] or history  # the first second includes start-up
    if not rows:
        return None
    keys = rows[0].keys()
    out = {k: sum(r[k] for r in rows) / len(rows) for k in keys}
    out["frames"] = sum(r["frames"] for r in rows)
    out["full"] = sum(r["full"] for r in rows)
    return out


def run_case(label, pipeline, viewport, seconds, fps, force_full):
    server, client = tls_pair()
    counts = {}
    stats = agent.Stats(show=False)
    regions = pipeline == "new"
    threading.Thread(target=viewer, args=(client, viewport, regions, counts),
                     daemon=True).start()
    args = make_args(fps)
    if pipeline == "old":
        state = {"alive": True, "sent": 0, "acked": 0}
        threading.Thread(target=legacy_reader, args=(server, state), daemon=True).start()
        worker = threading.Thread(target=legacy_run,
                                  args=(server, args, viewport, stats, state), daemon=True)
        stop = lambda: state.update(alive=False)
    else:
        session = agent.Session(server, args, stats=stats)
        session.always_full = force_full
        worker = threading.Thread(target=session.run, daemon=True)
        stop = session.stop
    worker.start()
    time.sleep(seconds + 1.2)
    stop()
    worker.join(3)
    for s in (server, client):
        try:
            s.close()
        except OSError:
            pass
    r = summarize(stats.history)
    if r is None:
        say(f"{label:<34} no data")
        return None, counts
    say(f"{label:<34} {r['fps']:6.1f} {r['capture']:8.1f} {r['diff']:6.1f} "
        f"{r['resize']:7.1f} {r['encode']:7.1f} {r['send']:6.1f} {r['age']:9.1f} "
        f"{r['kb']:9.1f} {r['mbit']:8.1f}")
    return r, counts


HEADER = (f"{'':<34} {'fps':>6} {'capture':>8} {'diff':>6} {'resize':>7} "
          f"{'encode':>7} {'send':>6} {'grab>sent':>9} {'KB/frame':>9} {'Mbit/s':>8}")


# ---- synthetic screen, for runs without Screen Recording permission ----------

class FakeScreen:
    """Stands in for mss with a moving window over a page of text."""

    def __init__(self, size=(1710, 1112)):
        self.monitors = [dict(left=0, top=0, width=size[0], height=size[1])] * 2
        base = Image.new("RGB", size, (245, 245, 247))
        d = ImageDraw.Draw(base)
        for y in range(8, size[1], 18):
            d.text((12, y), "The quick brown fox jumps over the lazy dog 0123456789 " * 4,
                   fill=(30 + y % 60, 30, 40))
        for x in range(0, size[0], 190):
            d.rectangle((x, 300, x + 150, 420), fill=(x % 255, 120, 255 - x % 255))
        self.frames = []
        for i in range(12):
            f = base.copy()
            ImageDraw.Draw(f).rectangle((100 + i * 40, 500, 400 + i * 40, 700),
                                        fill=(20, 110, 220), outline=(0, 0, 0))
            self.frames.append(f.tobytes("raw", "BGRX"))
        self.size = size
        self.i = 0

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def grab(self, mon):
        self.i += 1
        return types.SimpleNamespace(size=self.size, bgra=self.frames[self.i % len(self.frames)])


# ---- checks --------------------------------------------------------------------

def run_video(viewport, seconds):
    """The H.264 path on the real screen. It only sends when the picture changes."""
    helper = agent.capture_helper()
    if helper is None:
        say("video helper not available (could not be built)")
        return
    server, client = tls_pair()
    counts = {}
    stats = agent.Stats(show=False)
    threading.Thread(target=viewer, args=(client, viewport, True, counts, True),
                     daemon=True).start()
    args = make_args(60)
    args.helper = helper
    session = agent.Session(server, args, stats=stats)
    worker = threading.Thread(target=session.run, daemon=True)
    worker.start()
    time.sleep(seconds + 1.2)
    session.stop()
    worker.join(3)
    for s in (server, client):
        try:
            s.close()
        except OSError:
            pass
    busy = [r for r in stats.history if r["frames"]]
    say(f"H.264 frames: {counts.get(MSG_VIDEO, 0)}, JPEG frames (fallback): "
        f"{counts.get(MSG_FRAME, 0) + counts.get(MSG_REGION, 0)}")
    say(f"Average: {stats.summary()}")
    if busy:
        best = max(busy, key=lambda r: r["fps"])
        say(f"Busiest second: {best['fps']:.1f} fps, {best['encode']:.1f} ms from screen "
            f"update to encoded, {best['kb']:.1f} KB/frame, {best['mbit']:.1f} Mbit/s")


def check_environment():
    say("== Environment ==")
    say(f"macOS {platform.mac_ver()[0]}, {platform.machine()}, Python {platform.python_version()}")
    try:
        chip = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"],
                              capture_output=True, text=True).stdout.strip()
        say(f"Chip: {chip}")
    except OSError:
        pass
    ok = {"screen": None, "ax": None}
    try:
        import Quartz
        d = Quartz.CGMainDisplayID()
        mode = Quartz.CGDisplayCopyDisplayMode(d)
        say(f"Main display: {Quartz.CGDisplayModeGetPixelWidth(mode)}x"
            f"{Quartz.CGDisplayModeGetPixelHeight(mode)} pixels, shown as "
            f"{Quartz.CGDisplayPixelsWide(d)}x{Quartz.CGDisplayPixelsHigh(d)} points")
        ok["screen"] = bool(Quartz.CGPreflightScreenCaptureAccess())
        say(f"Screen Recording permission: {'yes' if ok['screen'] else 'NO'}")
    except Exception as e:
        say(f"Quartz query failed: {e!r}")
    try:
        import ApplicationServices
        ok["ax"] = bool(ApplicationServices.AXIsProcessTrusted())
        say(f"Accessibility permission:    {'yes' if ok['ax'] else 'NO'}")
    except Exception as e:
        say(f"Accessibility query failed: {e!r}")
    return ok


def check_capture():
    say("\n== Screen capture ==")
    try:
        with (getattr(agent.mss, "MSS", None) or agent.mss.mss)() as sct:
            shot = sct.grab(sct.monitors[1])
        img = Image.frombuffer("RGB", shot.size, shot.bgra, "raw", "BGRX", 0, 1)
        small = img.resize((320, 208))
        spread = max(ImageStat.Stat(small).stddev)
        colors = len(small.getcolors(320 * 208) or [])
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        say(f"Captured {shot.size[0]}x{shot.size[1]}; colour spread {spread:.1f}, "
            f"{colors} distinct colours in a 320x208 thumbnail, "
            f"{buf.tell() / 1024:.0f} KB as JPEG")
        if spread < 3:
            say("RESULT: FLAT image - looks blank; Screen Recording is probably not granted.")
        else:
            say("RESULT: real picture content. (Without the permission macOS returns "
                "only the wallpaper, so also check the permission line above.)")
    except Exception as e:
        say(f"RESULT: capture FAILED: {e!r}")


def check_input():
    say("\n== Input injection ==")
    try:
        import Quartz
        from pynput.keyboard import Controller as Keyboard, Key
        from pynput.mouse import Controller as Mouse
        mouse = Mouse()
        x, y = mouse.position
        nx = x + 7 if x < 200 else x - 7
        mouse.position = (nx, y)
        time.sleep(0.15)
        moved = abs(mouse.position[0] - nx) < 2
        mouse.position = (x, y)
        say(f"Mouse move: {'ok' if moved else 'FAILED (pointer did not move)'}")
        kb = Keyboard()
        state = Quartz.kCGEventSourceStateCombinedSessionState
        kb.press(Key.shift)
        time.sleep(0.15)
        down = bool(Quartz.CGEventSourceKeyState(state, 56))
        kb.release(Key.shift)
        time.sleep(0.1)
        up = not Quartz.CGEventSourceKeyState(state, 56)
        say(f"Key press (Shift): {'ok' if down and up else 'FAILED (key state did not change)'}")
    except Exception as e:
        say(f"Input injection FAILED: {e!r}")


def check_clipboard():
    say("\n== Clipboard ==")
    try:
        old = agent.clip_get()
        probe = "MacBridge ✓ żółć 日本語 \U0001f600\nline 2"
        agent.clip_set(probe)
        ok = agent.clip_get() == probe
        agent.clip_set(old)
        say(f"clip_set / clip_get round trip: {'ok' if ok else 'FAILED'} (clipboard restored)")
    except Exception as e:
        say(f"Clipboard FAILED: {e!r}")


def check_retina_grab():
    """Cost of grabbing every Retina pixel, which mss does not do."""
    try:
        import Quartz
        clock = time.perf_counter
        d = Quartz.CGMainDisplayID()
        n, total, size = 10, 0.0, None
        for _ in range(n):
            t0 = clock()
            image = Quartz.CGWindowListCreateImage(
                Quartz.CGDisplayBounds(d), Quartz.kCGWindowListOptionOnScreenOnly,
                Quartz.kCGNullWindowID, Quartz.kCGWindowImageBestResolution)
            data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(image))
            total += clock() - t0
            size = (Quartz.CGImageGetWidth(image), Quartz.CGImageGetHeight(image), len(data))
        say(f"Full Retina grab alone ({size[0]}x{size[1]}): {total / n * 1000:.1f} ms per grab")
    except Exception as e:
        say(f"Full Retina grab not measured: {e!r}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seconds", type=float, default=5, help="length of each timing run")
    ap.add_argument("--synthetic", action="store_true",
                    help="time a generated moving picture instead of the real screen")
    ap.add_argument("--skip-checks", action="store_true")
    ap.add_argument("--out", default=str(Path(__file__).with_name("bench-results.txt")))
    a = ap.parse_args()

    say(f"MacBridge bench, {time.strftime('%Y-%m-%d %H:%M:%S')}")
    if not a.skip_checks:
        check_environment()
        check_capture()
        check_input()
        check_clipboard()

    if a.synthetic:
        agent.mss = types.SimpleNamespace(MSS=FakeScreen())
        native = FakeScreen().size
        say("\n(timing a SYNTHETIC moving picture, not the real screen)")
    else:
        with (getattr(agent.mss, "MSS", None) or agent.mss.mss)() as sct:
            m = sct.monitors[1]
            native = (m["width"], m["height"])

    say("\n== Timing (milliseconds per frame; every frame sent whole = video or "
        "scrolling, the worst case) ==")
    say(HEADER)
    sizes = [((1440, 900), "1440x900 window"), (native, f"native {native[0]}x{native[1]}")]
    results = {}
    for viewport, name in sizes:
        results["old30", name], _ = run_case(f"old, 30 fps cap, {name}", "old",
                                             viewport, a.seconds, 30, True)
        results["old", name], _ = run_case(f"old, no cap, {name}", "old",
                                           viewport, a.seconds, 1000, True)
        results["new", name], _ = run_case(f"new, 60 fps cap, {name}", "new",
                                           viewport, a.seconds, 60, True)
        results["newmax", name], _ = run_case(f"new, no cap, {name}", "new",
                                              viewport, a.seconds, 240, True)

    say("\n== Timing (the screen as it is now; only changed parts are sent) ==")
    say(HEADER)
    r, counts = run_case("new, 60 fps cap, 1440x900 window", "new", (1440, 900),
                         a.seconds, 60, False)
    say(f"  whole frames: {counts.get(MSG_FRAME, 0)}, changed regions: "
        f"{counts.get(MSG_REGION, 0)}  (0 fps here just means nothing on screen changed)")

    if not a.synthetic:
        say("")
        check_retina_grab()
        say("\n== H.264 video, 1440x900 window ==")
        print(">>> For the next 10 seconds, drag a window around or scroll a page, "
              "so there is motion to measure. <<<", flush=True)
        run_video((1440, 900), 10)

    Path(a.out).write_text("\n".join(OUT) + "\n")
    print(f"\nSaved to {a.out}")


if __name__ == "__main__":
    main()
