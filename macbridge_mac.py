"""Entry point of the packaged Mac app (MacBridge.app).

    MacBridge                 the menu-bar app: runs the agent and shows its state
    MacBridge --agent ...     the agent itself (started by the menu-bar app)

Run from source, use agent.py and macbridge-service.command instead.
"""
import os
import plistlib
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

CONFIG = Path.home() / ".macbridge"
LOG = CONFIG / "agent.log"
STARTED_ONCE = CONFIG / "app-started"
LOGIN_ITEM = Path.home() / "Library" / "LaunchAgents" / "com.macbridge.app.plist"
OLD_SERVICE = Path.home() / "Library" / "LaunchAgents" / "com.macbridge.agent.plist"
SCREEN_PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
ACCESS_PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
SCREEN, ACCESS = "Screen & System Audio Recording", "Accessibility"


def agent_command(*options):
    if getattr(sys, "frozen", False):
        return [sys.executable, "--agent", *options]
    return [sys.executable, str(Path(__file__).resolve()), "--agent", *options]


class Agent:
    """Keeps the agent process running and reads its state from its log."""

    def __init__(self):
        self.proc = None
        self.wanted = True
        self.quick_exits = 0  # times in a row it stopped within seconds
        self.gave_up = False
        threading.Thread(target=self.keep_running, daemon=True).start()

    def keep_running(self):
        while self.wanted and not self.gave_up:
            CONFIG.mkdir(exist_ok=True)
            if LOG.exists() and LOG.stat().st_size > 5_000_000:
                LOG.replace(LOG.with_name("agent.log.1"))
            started = time.time()
            with open(LOG, "ab") as out:
                os.chmod(LOG, 0o600)
                self.proc = subprocess.Popen(agent_command(), stdout=out, stderr=subprocess.STDOUT,
                                             stdin=subprocess.DEVNULL)
                self.proc.wait()
            self.quick_exits = self.quick_exits + 1 if time.time() - started < 5 else 0
            if self.quick_exits >= 4:
                self.gave_up = True  # something else has the port, or it cannot start
            time.sleep(2)

    def restart(self):
        was_stopped = self.gave_up
        self.quick_exits, self.gave_up = 0, False
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)  # keep_running starts it again
        elif was_stopped:
            threading.Thread(target=self.keep_running, daemon=True).start()

    def stop(self):
        self.wanted = False
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def state(self):
        """(headline, missing permissions) from the agent's own log lines."""
        if self.gave_up:
            return "The agent keeps stopping (see the log)", []
        return read_state(LOG)


def read_state(log):
    """What the agent last reported in its log: (headline, missing permissions)."""
    try:
        with open(log, "rb") as f:
            f.seek(max(os.path.getsize(log) - 6000, 0))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return "Starting…", []
    start = max([i for i, line in enumerate(lines) if "MacBridge agent" in line] or [0])
    missing, headline = [], "Starting…"
    for line in lines[start:]:  # since the agent last started
        if "Screen Recording:" in line:
            headline = "Ready: waiting for the PC"
            missing = [name for name, word in ((SCREEN, "Screen Recording: granted"),
                                               (ACCESS, "Accessibility: granted"))
                       if word not in line]
        elif "viewer connected from" in line:
            headline = "Connected to " + line.rsplit(" ", 1)[-1]
        elif "viewer" in line and "disconnected" in line:
            headline = "Ready: waiting for the PC"
    if missing:
        headline = "Needs permission (see below)"
    return headline, missing


def pairing_code():
    try:
        done = subprocess.run(agent_command("--show-code"), capture_output=True, text=True, timeout=30)
        return done.stdout.strip().splitlines()[-1]
    except (OSError, subprocess.SubprocessError, IndexError):
        return ""


def open_command():
    """How to open this app the way a double-click does, so macOS ties the
    permissions to MacBridge.app and not to a bare program."""
    exe = Path(sys.executable).resolve()
    if getattr(sys, "frozen", False) and exe.parents[2].suffix == ".app":
        return ["/usr/bin/open", "-a", str(exe.parents[2])]
    return [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, str(Path(__file__).resolve())]


def login_item(on=None):
    """Whether MacBridge opens at login; with on given, set it."""
    if on is None:
        return LOGIN_ITEM.exists()
    if on:
        LOGIN_ITEM.parent.mkdir(parents=True, exist_ok=True)
        with open(LOGIN_ITEM, "wb") as f:
            plistlib.dump({"Label": "com.macbridge.app", "ProgramArguments": open_command(),
                           "RunAtLoad": True}, f)
    elif LOGIN_ITEM.exists():
        LOGIN_ITEM.unlink()
    return on


def run_app():
    import objc
    from AppKit import (NSAlert, NSApplication, NSApplicationActivationPolicyAccessory, NSImage,
                        NSMenu, NSMenuItem, NSPasteboard, NSPasteboardTypeString, NSStatusBar,
                        NSVariableStatusItemLength, NSWorkspace)
    from Foundation import NSURL, NSObject, NSTimer
    from PyObjCTools import AppHelper

    class Controller(NSObject):
        @objc.python_method
        def start(self):
            self.agent = Agent()
            self.item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
            picture = None
            if hasattr(NSImage, "imageWithSystemSymbolName_accessibilityDescription_"):
                for symbol in ("macbook.and.iphone", "display"):
                    picture = picture or NSImage.imageWithSystemSymbolName_accessibilityDescription_(
                        symbol, "MacBridge")
            if picture is not None:
                picture.setTemplate_(True)
                self.item.button().setImage_(picture)
            else:
                self.item.button().setTitle_("MB")
            self.menu = NSMenu.alloc().init()
            self.menu.setAutoenablesItems_(False)
            self.headline = self.add("Starting…", None)
            self.headline.setEnabled_(False)
            self.menu.addItem_(NSMenuItem.separatorItem())
            self.screen = self.add("Allow Screen Recording…", "openScreen:")
            self.access = self.add("Allow Accessibility…", "openAccess:")
            self.after = self.add("I have allowed them: restart the agent", "restart:")
            self.gap = NSMenuItem.separatorItem()
            self.menu.addItem_(self.gap)
            self.newer = self.add("Update available…", "update:")
            self.newer.setHidden_(True)
            self.update = None
            self.checked = 0.0
            self.add("Show the pairing code…", "showCode:")
            self.login = self.add("Open at login", "toggleLogin:")
            self.add("Restart the agent", "restart:")
            self.add("Show the log", "showLog:")
            self.menu.addItem_(NSMenuItem.separatorItem())
            self.add("Quit MacBridge", "quit:")
            self.item.setMenu_(self.menu)
            self.timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                2.0, self, "tick:", None, True)
            self.tick_(None)
            if OLD_SERVICE.exists():
                self.say("MacBridge is also installed the older way on this Mac",
                         "The script version is set to start at login and uses the same "
                         "connection, so the two would get in each other's way. In its folder, "
                         "run:  ./macbridge-service.command uninstall")
            elif not STARTED_ONCE.exists():
                login_item(True)
                CONFIG.mkdir(exist_ok=True)
                STARTED_ONCE.write_text("1")
                self.say("MacBridge is running in the menu bar",
                         "macOS will ask you to allow two things, Screen Recording and "
                         "Accessibility: switch MacBridge on in both, then choose "
                         "“I have allowed them” in MacBridge's menu.\n\n"
                         "The pairing code your PC asks for is under “Show the pairing "
                         "code”. MacBridge will open by itself at login; that can be "
                         "switched off in the same menu.")

        @objc.python_method
        def add(self, title, action):
            entry = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, "")
            entry.setTarget_(self)
            self.menu.addItem_(entry)
            return entry

        @objc.python_method
        def say(self, title, text, extra=None):
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            alert = NSAlert.alloc().init()
            alert.setMessageText_(title)
            alert.setInformativeText_(text)
            alert.addButtonWithTitle_("OK")
            if extra:
                alert.addButtonWithTitle_(extra)
            return alert.runModal()

        def tick_(self, timer):
            headline, missing = self.agent.state()
            self.headline.setTitle_(headline)
            self.screen.setHidden_(SCREEN not in missing)
            self.access.setHidden_(ACCESS not in missing)
            self.after.setHidden_(not missing)
            self.gap.setHidden_(not missing)
            self.login.setState_(1 if login_item() else 0)
            if time.time() - self.checked > 6 * 3600:  # at start, then a few times a day
                self.checked = time.time()
                threading.Thread(target=self.lookForUpdate, daemon=True).start()
            if self.update:
                self.newer.setTitle_(f"Update to version {self.update['version']}…")
                self.newer.setHidden_(False)

        @objc.python_method
        def lookForUpdate(self):
            import updates
            self.update = updates.check() or self.update

        def update_(self, sender):
            import updates
            pressed = self.say(f"MacBridge {self.update['version']} is available",
                               "Download it, quit MacBridge from this menu, then drag the new "
                               "one onto Applications and open it.\n\nmacOS will ask for Screen "
                               "Recording and Accessibility again, so do this when you are at "
                               "the Mac: the PC cannot reconnect until both are switched on.",
                               "Download")
            if pressed == 1001:  # the second button
                updates.open_page(self.update, updates.MAC_ASSET)

        def openScreen_(self, sender):
            NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(SCREEN_PANE))

        def openAccess_(self, sender):
            NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(ACCESS_PANE))

        def restart_(self, sender):
            self.agent.restart()

        def showCode_(self, sender):
            code = pairing_code()
            if not code:
                self.say("The pairing code could not be read", "See the log for the reason.")
                return
            pressed = self.say("Pairing code:  " + code,
                               "Type it into MacBridge on your PC. Keep it private: anyone on "
                               "your network who has it can control this Mac.", "Copy")
            if pressed == 1001:  # the second button
                board = NSPasteboard.generalPasteboard()
                board.clearContents()
                board.setString_forType_(code, NSPasteboardTypeString)

        def toggleLogin_(self, sender):
            login_item(not login_item())
            self.tick_(None)

        def showLog_(self, sender):
            NSWorkspace.sharedWorkspace().openURL_(NSURL.fileURLWithPath_(str(LOG)))

        def quit_(self, sender):
            self.agent.stop()
            NSApplication.sharedApplication().terminate_(None)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)  # menu bar only, no Dock icon
    controller = Controller.alloc().init()
    controller.start()
    AppHelper.runEventLoop()


def main():
    if "--agent" in sys.argv[1:]:
        sys.argv.remove("--agent")
        import agent
        agent.main()
        return
    run_app()


if __name__ == "__main__":
    main()
