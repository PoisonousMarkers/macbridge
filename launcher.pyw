"""MacBridge for Windows: the one-click way in.

Checks whether the Mac's agent is reachable, opens the viewer when it is, and
otherwise shows what is wrong with a button to turn the agent on over SSH.
Runs without a console window (start it with pythonw).

    launcher.pyw              normal start
    launcher.pyw --install    put MacBridge shortcuts on the Desktop and Start menu
    launcher.pyw --service X  run a service command on the Mac (see restart-agent.bat)
"""
import ctypes
import json
import math
import queue
import socket
import ssl
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path

import pygame

import client as ui  # the viewer's title bar, icons and fonts
import updates
from protocol import MSG_JSON, PORT, discover, recv_msg

HERE = Path(__file__).resolve().parent
CONFIG_DIR = Path.home() / ".macbridge"
CLIENT_CFG = CONFIG_DIR / "client.json"      # host + pairing code (shared with client.py)
LAUNCH_CFG = CONFIG_DIR / "launcher.json"    # Mac login name + folder, for SSH
DEFAULT_DIR = "~/Documents/GitHub/macbridge"
SSH_KEY = Path.home() / ".ssh" / "macbridge_ed25519"  # optional; may only run the service script
NO_WINDOW = 0x08000000
NEW_CONSOLE = 0x00000010

BODY, MUTED, ACCENT = (30, 30, 32), (150, 154, 162), (10, 132, 255)
COLORS = {"up": (63, 185, 80), "off": (254, 188, 46), "busy": (254, 188, 46),
          "down": (255, 95, 87), "checking": MUTED, "error": (255, 95, 87)}


def load(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def port_open(host, port, timeout=2.5):
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except OSError:
        return False


def probe(host):
    """up = agent answering, busy = port open but silent, off = Mac reachable
    over SSH but no agent, down = Mac not reachable at all."""
    try:
        raw = socket.create_connection((host, PORT), timeout=3)
    except OSError:
        return "off" if port_open(host, 22) else "down"
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # only checking that it speaks; no secrets sent
        raw.settimeout(4)
        with ctx.wrap_socket(raw) as tls:
            kind, hello = recv_msg(tls)
        return "up" if kind == MSG_JSON and hello.get("t") == "hello" else "busy"
    except (OSError, ValueError):
        return "busy"
    finally:
        raw.close()


def pythonw():
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    return str(candidate if candidate.exists() else exe)


APP_ID = "MacBridge.App"  # the same in client.py: one taskbar button for both

# Stamps a shortcut with the app's ID, so a pinned MacBridge button and the
# windows it opens are one and the same button on the taskbar.
STAMP = r"""
Add-Type -TypeDefinition @'
using System; using System.Runtime.InteropServices; using System.Runtime.InteropServices.ComTypes;
public static class LnkAppId {
  [ComImport, Guid("00021401-0000-0000-C000-000000000046")] class ShellLink {}
  [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")]
  interface IPropertyStore {
    int GetCount(out uint n); int GetAt(uint i, out Key k); int GetValue(ref Key k, out Variant v);
    int SetValue(ref Key k, ref Variant v); int Commit(); }
  [StructLayout(LayoutKind.Sequential, Pack = 4)] public struct Key { public Guid fmtid; public uint pid; }
  [StructLayout(LayoutKind.Explicit, Size = 24)] public struct Variant {
    [FieldOffset(0)] public ushort vt; [FieldOffset(8)] public IntPtr p; }
  public static void Set(string path, string id) {
    object link = new ShellLink();
    ((IPersistFile)link).Load(path, 2);
    Key key = new Key { fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), pid = 5 };
    Variant v = new Variant { vt = 31, p = Marshal.StringToCoTaskMemUni(id) };
    IPropertyStore store = (IPropertyStore)link;
    store.SetValue(ref key, ref v); store.Commit();
    ((IPersistFile)link).Save(path, true);
    Marshal.FreeCoTaskMem(v.p);
  }
}
'@
"""


def install_shortcuts():
    """Desktop and Start-menu shortcuts that start the launcher with no console."""
    script = STAMP + (
        "$w = New-Object -ComObject WScript.Shell\n"
        "foreach ($d in @([Environment]::GetFolderPath('Desktop'), "
        "[Environment]::GetFolderPath('Programs'))) {\n"
        "$path = Join-Path $d 'MacBridge.lnk'; $s = $w.CreateShortcut($path); "
        f"$s.TargetPath = '{pythonw()}'; "
        f"$s.Arguments = '\"{HERE / 'launcher.pyw'}\"'; "
        f"$s.WorkingDirectory = '{HERE}'; "
        f"$s.IconLocation = '{HERE / 'macbridge.ico'}'; "
        "$s.Description = 'Control the Mac from this PC'; $s.Save(); "
        f"[LnkAppId]::Set($path, '{APP_ID}') }}\n"
        # A MacBridge button already pinned to the taskbar gets the ID too.
        "$pin = Join-Path $env:APPDATA 'Microsoft\\Internet Explorer\\Quick Launch\\"
        "User Pinned\\TaskBar\\MacBridge.lnk'\n"
        f"if (Test-Path $pin) {{ [LnkAppId]::Set($pin, '{APP_ID}') }}\n")
    import base64
    subprocess.run(["powershell", "-NoProfile", "-EncodedCommand",
                    base64.b64encode(script.encode("utf-16-le")).decode()],
                   check=True, creationflags=NO_WINDOW)


class App:
    """The launcher window, drawn with the viewer's own title bar and icons."""

    def __init__(self):
        self.client = load(CLIENT_CFG)
        self.launch = load(LAUNCH_CFG)
        self.events = queue.Queue()
        self.timers = []           # (when, function)
        self.state = "checking"
        self.title = self.detail = ""
        self.button = None         # label of the main button, if any
        self.viewer = None
        self.working = False       # an SSH action is running
        self.auto_open = True      # open the viewer as soon as the agent answers
        self.page = "main"         # or "settings", or "setup" (first run)
        self.step = "find"         # setup: "find" the Mac, then its "code"
        self.found = []            # setup: Macs that answered on the network
        self.looking = False
        self.chosen = None         # setup: {"name", "host"} being paired with
        self.note = ""             # setup: what went wrong, shown in red
        self.boxes = []
        self.fields = []           # settings: [label, key, secret, text]
        self.focus = 0
        self.running = True
        self.dirty = True
        self.update = None         # a newer release, from updates.check()
        self.updating = False
        self.update_note = ""      # why the update could not be installed

        pygame.init()
        self.hook = None
        try:
            self.hook = ui.TitleBarHook()
            self.hook.sizable = False
        except Exception:
            pass
        self.chrome = ui.Chrome(self.client.get("host", ""), self.hook is not None)
        s = self.s = self.chrome.scale
        self.width = int(500 * s)
        self.heights = {"main": self.chrome.title_h + int(214 * s),
                        "settings": self.chrome.title_h + int(388 * s),
                        "setup": self.chrome.title_h + int(400 * s)}
        try:
            pygame.display.set_icon(pygame.image.load(str(HERE / "macbridge.png")))
        except (pygame.error, OSError):
            pass
        # Resizable as far as the window system knows, so its size can be set
        # exactly; the title-bar hook is what stops the edges being dragged.
        self.screen = pygame.display.set_mode((self.width, self.heights["main"]),
                                              pygame.RESIZABLE if self.hook else 0)
        pygame.display.set_caption("MacBridge")
        pygame.key.set_repeat(400, 35)
        if self.hook:
            self.hook.height = self.chrome.title_h
            self.hook.attach()
            self.hook.resize(self.width, self.heights["main"], center=True)
            self.screen = pygame.display.get_surface()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.window = pygame.Window.from_display_module()

        threading.Thread(target=lambda: self.events.put(("update", updates.check())),
                         daemon=True).start()
        if self.client.get("host") and self.client.get("code"):
            self.check()
        else:
            self.show("error", "Not set up yet",
                      "Choose Settings to enter the Mac's address and pairing code.")
            self.setup()

    # ---------- window ----------
    def after(self, ms, function):
        self.timers.append((time.time() + ms / 1000, function))

    def show(self, state, title, detail, button=None):
        if (state, title) != (self.state, self.title) and self.page == "main":
            self.chrome.restart("page", 0.35)  # new status: a short fade
        self.state, self.title, self.detail, self.button = state, title, detail, button
        self.chrome.status = {"up": "good", "down": "lost", "error": "lost"}.get(state, "weak")
        words = {"up": "Ready:", "down": "Can't reach", "checking": "Checking",
                 "off": "Agent off on", "busy": "No answer from"}.get(state, "Mac:")
        self.chrome.tip = f"{words} {self.client.get('host') or 'no Mac set'}"
        self.dirty = True

    def set_page(self, page):
        """Switch page: draw() glides the window to the page's height and
        fades the new content in."""
        self.page = page
        self.chrome.restart("page")
        self.dirty = True

    def fit_height(self):
        height = round(self.chrome.glide("height", self.heights[self.page], 16.0))
        if height != self.screen.get_height():
            if self.hook:
                self.hook.resize(self.width, height)
            else:
                pygame.display.set_mode((self.width, height))
            self.screen = pygame.display.get_surface()

    def wrap(self, text, font, width):
        lines, line = [], ""
        for word in text.split():
            trial = f"{line} {word}".strip()
            if line and font.size(trial)[0] > width:
                lines.append(line)
                line = word
            else:
                line = trial
        return lines + [line] if line else lines

    def push_button(self, x, y, label, action, icon, primary=False, right=False):
        """Draw one button and remember where it is; returns its rectangle."""
        c, s = self.chrome, self.s
        dim = primary and self.working
        glyph, inner = int(16 * s), int(12 * s)
        words = c.text(c.font, label, (255, 255, 255) if primary else ui.BAR_FG)
        rect = pygame.Rect(x, y, glyph + words.get_width() + 3 * inner - int(4 * s), int(36 * s))
        if right:
            rect.right = x
        if dim:
            fill = (42, 53, 80)
        elif primary:
            fill = c.warm(action, ACCENT, (58, 120, 230))
        else:
            fill = c.warm(action, (50, 50, 54), ui.BTN_HOVER)
        pygame.draw.rect(self.screen, fill, rect, border_radius=int(8 * s))
        if dim:  # working: the icon becomes a spinner
            c.spinner(self.screen, (rect.x + inner + glyph // 2, rect.centery), glyph // 2,
                      (255, 255, 255))
        else:
            image = c.icon(icon, glyph, (255, 255, 255) if primary else ui.BAR_FG)
            self.screen.blit(image, image.get_rect(midleft=(rect.x + inner, rect.centery)))
        self.screen.blit(words, words.get_rect(midleft=(rect.x + inner + glyph + int(8 * s), rect.centery)))
        if not dim:
            c.buttons.append((rect, action))
        return rect

    def draw(self):
        c, s = self.chrome, self.s
        c.busy = False
        self.fit_height()
        screen = self.screen
        w, h = screen.get_size()
        screen.fill(BODY)
        c.buttons = []
        waiting = self.state == "checking" or self.working
        c.pulse = waiting
        pad = int(28 * s)
        top = c.title_h
        if self.page == "main":
            size = int(14 * s) | 1
            y = top + int(30 * s)
            title = c.text(c.big, self.title, ui.BAR_FG)
            if waiting:
                c.spinner(screen, (pad + size // 2, y + title.get_height() // 2 + 1),
                          size // 2 + int(2 * s), ui.BAR_FG)
            else:
                dot = c.icon("dot", size, COLORS.get(self.state, MUTED))
                screen.blit(dot, dot.get_rect(midleft=(pad, y + title.get_height() // 2 + 1)))
            screen.blit(title, (pad + size + int(12 * s), y))
            y += title.get_height() + int(12 * s)
            for line in self.wrap(self.detail, c.font, w - 2 * pad)[:4]:
                screen.blit(c.text(c.font, line, MUTED), (pad, y))
                y += c.font.get_linesize() + int(2 * s)
            if self.update:  # a row above the buttons
                y = h - pad - int(36 * s) - int(50 * s)
                pygame.draw.line(screen, (58, 58, 62), (pad, y - int(10 * s)), (w - pad, y - int(10 * s)))
                words = (self.update_note or "Downloading the update\u2026" if self.updating or self.update_note
                         else f"Version {self.update['version']} is available")
                if self.updating:
                    c.spinner(screen, (pad + int(8 * s), y + int(18 * s)), int(8 * s), ui.BAR_FG)
                screen.blit(c.text(c.font, words, MUTED),
                            (pad + (int(26 * s) if self.updating else 0),
                             y + int(18 * s) - c.font.get_linesize() // 2))
                if not self.updating:
                    self.push_button(w - pad, y, "Install" if updates.can_install(self.update)
                                     else "Open the page", "update", "refresh", right=True)
            y = h - pad - int(36 * s)
            x = pad
            if self.button:
                icon = {"Connect": "screen", "Turn on": "power"}.get(self.button, "refresh")
                x = self.push_button(x, y, self.button, "main", icon, primary=True).right + int(8 * s)
            x = self.push_button(x, y, "Check again", "check", "refresh").right + int(8 * s)
            self.push_button(x, y, "Settings", "sliders", "sliders")
        elif self.page == "settings":
            y = top + int(22 * s)
            self.boxes = []
            for i in range(len(self.fields)):
                y = self.draw_field(i, pad, y, w - 2 * pad) + int(12 * s)
            y = h - pad - int(36 * s)
            left = self.push_button(w - pad, y, "Save", "save", "check", primary=True, right=True).x
            self.push_button(left - int(8 * s), y, "Cancel", "cancel", "back", right=True)
            self.push_button(pad, y, "Find my Mac", "setup", "screen")
        else:
            self.draw_setup(pad, top, w, h)
        shown = c.glide("page", 1.0, 11.0, start=0.0)
        if shown < 1:  # new content fades in, rising a little
            area = pygame.Rect(0, top, w, h - top)
            layer = screen.subsurface(area).copy()
            screen.fill(BODY, area)
            layer.set_alpha(int(255 * shown))
            screen.blit(layer, (0, top + int((1 - shown) * 10 * s)))
        if c.title_h:
            tools = ("sliders", "status") if self.page == "main" else ("status",)
            c.draw_title(screen, pygame.key.get_focused(), False, tools=tools, off=("full",))
            if self.hook:
                self.hook.buttons = [r for r, _ in c.title_buttons]
        pygame.display.flip()
        self.dirty = False

    def draw_field(self, i, x, y, width):
        """One labelled text box of self.fields; returns the y below it."""
        c, s, screen = self.chrome, self.s, self.screen
        label, key, secret, text = self.fields[i]
        screen.blit(c.text(c.small, label, MUTED), (x, y))
        y += int(20 * s)
        box = pygame.Rect(x, y, width, int(34 * s))
        focused = i == self.focus
        pygame.draw.rect(screen, (44, 44, 48), box, border_radius=int(7 * s))
        pygame.draw.rect(screen, ACCENT if focused else (66, 66, 72), box,
                         max(int(1.5 * s), 1), border_radius=int(7 * s))
        shown = "•" * len(text) if secret else text
        words = c.font.render(shown, True, ui.BAR_FG)
        room = box.w - int(22 * s)
        cut = max(words.get_width() - room, 0)  # long text: keep the end in view
        screen.blit(words, (box.x + int(11 * s), box.centery - words.get_height() // 2),
                    (cut, 0, room, words.get_height()))
        if focused and int(time.time() * 2) % 2 == 0:
            cx = box.x + int(11 * s) + min(words.get_width(), room) + 1
            pygame.draw.line(screen, ui.BAR_FG, (cx, box.y + int(8 * s)), (cx, box.bottom - int(8 * s)))
        while len(self.boxes) <= i:
            self.boxes.append(box)
        self.boxes[i] = box
        return box.bottom

    def draw_setup(self, pad, top, w, h):
        """First run: pick the Mac, then type its pairing code."""
        c, s, screen = self.chrome, self.s, self.screen
        self.boxes = []
        y = top + int(26 * s)
        step = "1 of 2" if self.step == "find" else "2 of 2"
        screen.blit(c.text(c.small, f"Set up MacBridge  ·  step {step}", MUTED), (pad, y))
        y += int(22 * s)
        heading = "Find your Mac" if self.step == "find" else "Enter the pairing code"
        title = c.text(c.big, heading, ui.BAR_FG)
        screen.blit(title, (pad, y))
        y += title.get_height() + int(10 * s)
        if self.step == "find":
            help_text = ("On the Mac, open the MacBridge folder and double-click "
                         "install-mac.command. Macs on this network that are ready appear below.")
        else:
            help_text = (f"{self.chosen['name']} shows a 10-character code when its installer "
                         "finishes. To see it again, run ./macbridge-service.command code on the Mac.")
        for line in self.wrap(help_text, c.font, w - 2 * pad)[:3]:
            screen.blit(c.text(c.font, line, MUTED), (pad, y))
            y += c.font.get_linesize() + int(2 * s)
        y += int(12 * s)
        bottom = h - pad - int(36 * s)
        if self.step == "find":
            if self.found:
                for i, mac in enumerate(self.found[:3]):
                    row = pygame.Rect(pad, y, w - 2 * pad, int(40 * s))
                    pygame.draw.rect(screen, c.warm(f"mac:{i}", (44, 44, 48), ui.BTN_HOVER), row,
                                     border_radius=int(8 * s))
                    icon = c.icon("screen", int(18 * s), ui.BAR_FG)
                    screen.blit(icon, icon.get_rect(midleft=(row.x + int(12 * s), row.centery)))
                    name = c.text(c.bold, mac["name"], ui.BAR_FG)
                    screen.blit(name, name.get_rect(midleft=(row.x + int(42 * s), row.centery)))
                    where = c.text(c.small, mac["addr"], MUTED)
                    screen.blit(where, where.get_rect(midright=(row.right - int(12 * s), row.centery)))
                    c.buttons.append((row, f"mac:{i}"))
                    y = row.bottom + int(6 * s)
            else:
                radius = int(8 * s)
                words = c.text(c.font, "Looking for Macs on this network", ui.BAR_FG)
                c.spinner(screen, (pad + radius, y + int(10 * s) + words.get_height() // 2), radius)
                screen.blit(words, (pad + 2 * radius + int(10 * s), y + int(10 * s)))
            field_y = bottom - int(70 * s)
            self.draw_field(0, pad, field_y, w - 2 * pad - int(96 * s))
            self.push_button(w - pad, field_y + int(19 * s), "Next", "next", "right", right=True)
        else:
            shake = c.glide("shake", 0.0, 6.0)  # a refused code shakes its box, as macOS does
            self.draw_field(0, pad + int(math.sin(time.time() * 38) * 9 * s * shake), y, w - 2 * pad)
            if self.note:
                for n, line in enumerate(self.wrap(self.note, c.small, w - 2 * pad)[:2]):
                    screen.blit(c.text(c.small, line, COLORS["error"]),
                                (pad, y + int(64 * s) + n * (c.small.get_linesize() + 1)))
            label = "Connecting…" if self.working else "Connect"
            left = self.push_button(w - pad, bottom, label, "pair", "check", primary=True, right=True).x
            self.push_button(left - int(8 * s), bottom, "Back", "back", "back", right=True)

    def do(self, action):
        if action == "close":
            self.running = False
        elif action == "min":
            pygame.display.iconify()
        elif action == "main":
            self.main_action()
        elif action == "check":
            self.check()
        elif action == "update" and self.update and not self.updating:
            if updates.can_install(self.update):
                self.updating, self.update_note, self.dirty = True, "", True
                found = self.update
                threading.Thread(target=lambda: self.events.put(("installer", updates.install(found))),
                                 daemon=True).start()
            else:
                updates.open_page(self.update)
        elif action == "sliders":
            self.settings()
        elif action == "save":
            self.save()
        elif action == "cancel":
            self.set_page("main")
        elif action and action.startswith("mac:"):
            mac = self.found[int(action[4:])]
            self.choose(mac["name"], mac["host"], mac["addr"])
        elif action == "next":
            typed = self.fields[0][3].strip()
            if typed:
                self.choose(typed, "", typed)
        elif action in ("back", "setup"):
            self.setup()
        elif action == "pair":
            self.pair()

    def handle(self, e):
        c = self.chrome
        if e.type == pygame.QUIT:
            self.running = False
        elif e.type in (pygame.WINDOWFOCUSGAINED, pygame.WINDOWFOCUSLOST, pygame.WINDOWEXPOSED):
            self.dirty = True
        elif e.type == pygame.WINDOWLEAVE:
            c.hover, self.dirty = None, True
        elif e.type == pygame.MOUSEMOTION:
            over = c.button_at(e.pos)
            if over != c.hover:
                c.hover, self.dirty = over, True
        elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
            self.armed = c.button_at(e.pos)
            if self.page != "main":
                for i, box in enumerate(self.boxes):
                    if box.collidepoint(e.pos):
                        self.focus, self.dirty = i, True
        elif e.type == pygame.MOUSEBUTTONUP and e.button == 1:
            armed, self.armed = getattr(self, "armed", None), None
            if armed and c.button_at(e.pos) == armed:
                self.do(armed)
                self.dirty = True
        elif self.page != "main" and self.fields and e.type == pygame.TEXTINPUT:
            self.fields[self.focus][3] += e.text
            self.dirty = True
        elif self.page != "main" and self.fields and e.type == pygame.KEYDOWN:
            field = self.fields[self.focus]
            if e.key == pygame.K_BACKSPACE:
                field[3] = "" if e.mod & pygame.KMOD_CTRL else field[3][:-1]
            elif e.key == pygame.K_DELETE:
                field[3] = ""
            elif e.key == pygame.K_v and e.mod & pygame.KMOD_CTRL:
                try:
                    field[3] += pygame.scrap.get_text().strip().splitlines()[0]
                except (pygame.error, IndexError):
                    pass
            elif e.key in (pygame.K_TAB, pygame.K_DOWN, pygame.K_UP):
                back = e.key == pygame.K_UP or (e.key == pygame.K_TAB and e.mod & pygame.KMOD_SHIFT)
                self.focus = (self.focus + (-1 if back else 1)) % len(self.fields)
            elif e.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                self.do("save" if self.page == "settings" else
                        "next" if self.step == "find" else "pair")
            elif e.key == pygame.K_ESCAPE:
                if self.page == "settings":
                    self.set_page("main")
                elif self.step == "code":
                    self.setup()
            self.dirty = True

    def mainloop(self):
        blink = 0
        while self.running:
            moving = self.chrome.busy and not self.viewer  # animating: next frame soon
            for e in [pygame.event.wait(15 if moving else 100)] + pygame.event.get():
                self.handle(e)
            try:
                while True:
                    name, value = self.events.get_nowait()
                    getattr(self, "on_" + name)(value)
            except queue.Empty:
                pass
            now = time.time()
            due = [t for t in self.timers if t[0] <= now]
            self.timers = [t for t in self.timers if t[0] > now]
            for _, function in due:
                function()
            if self.page != "main" and int(now * 2) != blink:
                blink, self.dirty = int(now * 2), True  # the text cursor blinks
            if (self.dirty or self.chrome.busy) and not self.viewer:
                self.draw()
        pygame.quit()

    # ---------- background work ----------
    def on_update(self, found):
        if found:
            self.update = found
            self.heights["main"] += int(50 * self.s)
            self.dirty = True

    def on_installer(self, problem):
        self.updating, self.dirty = False, True
        if problem:
            self.update_note = f"Not installed: {problem}"
        else:
            self.running = False  # the installer is running and reopens MacBridge

    def check(self, quiet=False):
        host = self.client.get("host")
        if not host or self.viewer or self.working:
            return
        if not quiet:
            self.show("checking", "Looking for the Mac…", f"Checking {host}.")
        threading.Thread(target=lambda: self.events.put(("probe", probe(host))),
                         daemon=True).start()

    def on_probe(self, state):
        if self.viewer or self.working:
            return
        host = self.client.get("host")
        if state == "up":
            if self.auto_open:
                self.open_viewer()
            else:
                self.show("up", "The Mac is ready",
                          f"MacBridge is running on {host}.", "Connect")
            return
        if state == "off":
            self.show("off", "MacBridge is off on the Mac",
                      "The Mac is on and reachable, but its MacBridge agent is not "
                      "running.", "Turn on")
        elif state == "busy":
            self.show("busy", "The Mac isn't answering",
                      "The agent is running but not responding, possibly stuck on "
                      "another viewer.", "Restart agent")
        else:
            self.show("down", "Can't reach the Mac",
                      f"{host} is off, asleep, or not on the network. Wake it or "
                      "open its lid, then it will be picked up automatically.")
        self.auto_open = True
        self.after(4000, lambda: self.check(quiet=True) if self.state == state else None)

    def main_action(self):
        if self.state == "up":
            self.open_viewer()
        elif self.state == "off":
            self.service("start")
        elif self.state == "busy":
            self.service("restart")

    # ---------- viewer ----------
    def open_viewer(self):
        if self.viewer:
            return
        command = ([sys.executable, "--viewer"] if getattr(sys, "frozen", False)  # the packaged app
                   else [pythonw(), str(HERE / "client.py")])
        self.viewer = subprocess.Popen(command, cwd=HERE,
                                       stderr=subprocess.PIPE, creationflags=NO_WINDOW)
        self.window.hide()

        def wait(proc=self.viewer):
            err = proc.stderr.read().decode("utf-8", "replace").strip()
            self.events.put(("viewer_done", (proc.wait(), err)))
        threading.Thread(target=wait, daemon=True).start()

    def reappear(self):
        self.window.show()
        self.dirty = True

    def on_viewer_done(self, result):
        code, err = result
        self.viewer = None
        if code != 0:
            self.reappear()
            message = err.splitlines()[-1] if err else "The viewer stopped unexpectedly."
            if "Pairing failed" in message:
                self.show("error", "Pairing code rejected",
                          "The Mac did not accept the saved pairing code. Open "
                          "Settings and enter the current one.")
            elif "Could not reach" in message:
                self.auto_open = True
                self.check()
            else:
                self.show("error", "The viewer hit a problem", message[:240], None)
            return
        # Closed normally: quit if the Mac is still fine, otherwise the link dropped.
        host = self.client.get("host")
        threading.Thread(target=lambda: self.events.put(("after_viewer", probe(host))),
                         daemon=True).start()

    def on_after_viewer(self, state):
        if state == "up":
            self.running = False
            return
        self.reappear()
        self.auto_open = True
        self.on_probe(state)

    # ---------- turning the agent on ----------
    def ssh_command(self, action):
        user = self.launch.get("user", "")
        folder = self.launch.get("folder", DEFAULT_DIR)
        target = f"{user}@{self.client['host']}" if user else self.client["host"]
        return target, f"{folder}/macbridge-service.command {action}"

    def service(self, action):
        if not self.launch.get("user"):
            self.show("error", "Mac login name needed",
                      "To control the agent, add your Mac user name in Settings.")
            self.settings()
            return
        self.working = True
        self.show(self.state, "Talking to the Mac…",
                  f"Asking the Mac to {action} MacBridge.", self.button)
        target, remote = self.ssh_command(action)

        def run():
            try:
                key = ["-i", str(SSH_KEY), "-o", "IdentitiesOnly=yes"] if SSH_KEY.exists() else []
                out = subprocess.run(
                    ["ssh", *key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
                     target, remote],
                    capture_output=True, timeout=40, creationflags=NO_WINDOW)
                text = (out.stderr + out.stdout).decode("utf-8", "replace")
                self.events.put(("service", (action, out.returncode, text)))
            except (OSError, subprocess.TimeoutExpired) as e:
                self.events.put(("service", (action, -1, str(e))))
        threading.Thread(target=run, daemon=True).start()

    def on_service(self, result):
        action, code, text = result
        self.working = False
        self.dirty = True
        if code == 0:
            self.auto_open = True
            self.after(1500, self.check)
            return
        if "Permission denied" in text or "Host key verification" in text:
            # No SSH key set up: fall back to a console so the user can type
            # their Mac password themselves.
            target, remote = self.ssh_command(action)
            subprocess.Popen(["cmd", "/c", "ssh", target, remote, "&", "timeout", "/t", "3"],
                             creationflags=NEW_CONSOLE)
            self.show("checking", "Enter your Mac password",
                      "A window opened for your Mac password. It closes by itself, "
                      "then MacBridge connects.")
            self.auto_open = True
            self.after(6000, lambda: self.check(quiet=True))
            return
        last = text.strip().splitlines()[-1] if text.strip() else "No answer from the Mac."
        self.show("error", f"Couldn't {action} the agent", last[:240])

    # ---------- first-run setup ----------
    def setup(self):
        """Step 1: show the Macs that answer on this network."""
        self.step, self.note, self.chosen = "find", "", None
        self.fields = [["Or type the Mac's address or name", "host", False, ""]]
        self.focus = 0
        self.set_page("setup")
        self.look()

    def look(self):
        if self.page != "setup" or self.step != "find":
            return
        if not self.looking:
            self.looking = True
            threading.Thread(target=lambda: self.events.put(("found", discover())),
                             daemon=True).start()
        self.after(2500, self.look)

    def on_found(self, macs):
        self.looking = False
        if macs != self.found:
            if self.step == "find" and self.page == "setup":
                self.chrome.restart("page", 0.5)
            self.found, self.dirty = macs, True

    def choose(self, name, host, addr):
        """Step 2: ask for the pairing code of the Mac that was picked."""
        self.chosen = {"name": name, "host": host, "addr": addr}
        self.step, self.note = "code", ""
        self.fields = [["Pairing code", "code", False, ""]]
        self.focus = 0
        self.chrome.restart("page")
        self.dirty = True

    def pair(self):
        code = self.fields[0][3].replace("-", "").replace(" ", "").upper()
        if self.working or not code:
            return
        self.working, self.note, self.dirty = True, "", True
        chosen = dict(self.chosen)

        def run():
            # Prefer the Mac's name, which follows it when its address changes,
            # but only if this PC resolves that name to the same machine.
            host = chosen["addr"]
            try:
                if chosen["host"] and socket.gethostbyname(chosen["host"]) == chosen["addr"]:
                    host = chosen["host"]
            except OSError:
                pass
            try:
                ui.connect(host, PORT, code).close()
                self.events.put(("paired", ("ok", host, code)))
            except PermissionError:
                self.events.put(("paired", ("code", host, code)))
            except Exception:
                self.events.put(("paired", ("reach", host, code)))
        threading.Thread(target=run, daemon=True).start()

    def on_paired(self, result):
        outcome, host, code = result
        self.working, self.dirty = False, True
        if outcome != "ok":
            self.chrome.restart("shake", 1.0)
        if outcome == "code":
            self.note = "That code was not accepted. Check it against the one shown on the Mac."
        elif outcome == "reach":
            self.note = (f"Could not reach {self.chosen['name']}. Check that MacBridge is "
                         "running on the Mac and both are on the same network.")
        else:
            self.client = {"host": host, "code": code}
            CONFIG_DIR.mkdir(exist_ok=True)
            CLIENT_CFG.write_text(json.dumps(self.client))
            self.chrome.host = host
            self.set_page("main")
            self.auto_open = True
            self.check()

    # ---------- settings ----------
    def settings(self):
        self.fields = [["Mac address", "host", False, self.client.get("host", "")],
                       ["Pairing code", "code", True, self.client.get("code", "")],
                       ["Mac user name", "user", False, self.launch.get("user", "")],
                       ["MacBridge folder on the Mac", "folder", False,
                        self.launch.get("folder", DEFAULT_DIR)]]
        self.focus = 0
        self.boxes = []
        self.set_page("settings")

    def save(self):
        value = {key: text.strip() for _, key, _, text in self.fields}
        value["code"] = value["code"].replace("-", "").replace(" ", "").upper()
        self.client = {"host": value["host"], "code": value["code"]}
        self.launch = {"user": value["user"], "folder": value["folder"] or DEFAULT_DIR}
        CONFIG_DIR.mkdir(exist_ok=True)
        CLIENT_CFG.write_text(json.dumps(self.client))
        LAUNCH_CFG.write_text(json.dumps(self.launch))
        self.chrome.host = self.client["host"]
        self.set_page("main")
        self.auto_open = False
        self.check()


def service_from_console(action):
    """restart-agent.bat: run one service command on the Mac, in this console."""
    client, launch = load(CLIENT_CFG), load(LAUNCH_CFG)
    if action not in ("start", "stop", "restart", "status", "log", "code"):
        return f"Unknown command '{action}'. Use start, stop, restart, status, log or code."
    if not client.get("host") or not launch.get("user"):
        return ("The Mac's address or user name is not set. Open MacBridge, "
                "choose Settings and fill them in.")
    target = f"{launch['user']}@{client['host']}"
    remote = f"{launch.get('folder', DEFAULT_DIR)}/macbridge-service.command {action}"
    # The optional launcher key may be limited to these four commands.
    use_key = SSH_KEY.exists() and action in ("start", "stop", "restart", "status")
    key = ["-i", str(SSH_KEY)] if use_key else []
    return subprocess.call(["ssh", *key, target, remote])  # asks for the password if needed


def main():
    ui.log_crashes("launcher")
    if "--install" in sys.argv:
        install_shortcuts()
        return
    if "--service" in sys.argv:
        sys.exit(service_from_console((sys.argv[sys.argv.index("--service") + 1:] or [""])[0]))
    try:  # share one taskbar button with the viewer and the pinned shortcut
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    App().mainloop()


if __name__ == "__main__":
    main()
