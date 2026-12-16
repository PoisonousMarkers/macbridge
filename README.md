# MacBridge

Control a Mac from a Windows PC on the same network. The Mac's screen shows
in a window on the PC, and your mouse and keyboard drive the real machine.

## On the Mac (once)

1. Copy this folder to the Mac (leave out `.venv`).
2. In Terminal: `chmod +x start-agent.command`, then double-click
   `start-agent.command` (or run `./start-agent.command`).
3. Allow Terminal under System Settings > Privacy & Security >
   **Screen Recording** and **Accessibility**, then start the agent again.
   The agent prints whether each one is granted when it starts.
4. Note the address and pairing code it prints.

To have it run by itself instead, see "Running in the background" below.

## On the PC

Double-click `MacBridge.bat`. The first time, enter the Mac's address and
the pairing code; they are remembered in `%USERPROFILE%\.macbridge`.

## Running in the background (start and restart from the PC)

On the Mac, once, in Terminal (or over SSH while you are logged in at the Mac):

    ./macbridge-service.command install

This sets the agent up as a launchd LaunchAgent (`com.macbridge.agent`) in your
login session: it starts when you log in, is restarted if it stops, and writes
to `~/.macbridge/agent.log`. Add agent options after `install`, for example
`install --stats`. Stop any agent running in Terminal first; only one can use
the port.

Started this way the agent is not covered by Terminal's permissions. macOS
treats it as the program **Python** (Apple's Python that comes with Xcode,
`com.apple.python3`), which needs its own permission, granted once at the Mac:

1. After `install`, macOS may show prompts for Screen Recording and
   Accessibility; choose **Open System Settings** on each.
2. In System Settings > Privacy & Security > **Screen & System Audio
   Recording**, switch on **Python**. Do the same under **Accessibility**.
   If Python is not listed, press **+**, press Cmd+Shift+G and enter
   `/Applications/Xcode.app/Contents/Developer/Library/Frameworks/Python3.framework/Versions/3.9/Resources/Python.app`
3. If macOS asks whether Python may access files in your Documents folder,
   allow it (the checkout lives there).
4. Run `./macbridge-service.command restart`, then `status`. The log should
   show `Screen Recording: granted   Accessibility: granted`.

Granting this covers anything run by that Python outside Terminal, not only
MacBridge. Without Screen Recording the viewer shows only the wallpaper;
without Accessibility it cannot click or type.

Commands, usable over SSH:

| Command | What it does |
| --- | --- |
| `./macbridge-service.command status` | running or not, and the last log lines |
| `./macbridge-service.command restart` | restart now (also picks up new code after `git pull`) |
| `./macbridge-service.command stop` / `start` | stop until the next login / start again |
| `./macbridge-service.command log [lines]` | show the end of the log |
| `./macbridge-service.command code` | show the pairing code |
| `./macbridge-service.command uninstall` | remove the LaunchAgent |

The pairing code is never written to the log; use `code` (or
`agent.py --show-code`) to see it. You must be logged in at the Mac: the agent
runs inside your desktop session and cannot start at the login window.

From the PC, double-click `restart-agent.bat` to restart the agent over SSH
(it asks for your Mac password; Remote Login must be on in System Settings >
General > Sharing). `restart-agent.bat status` and the other commands work the
same way. The Mac's user, address and folder are set at the top of that file.

## Keys

| PC key | Mac key |
| --- | --- |
| Left Ctrl | Command |
| Windows key | Control |
| Alt | Option |

Right Ctrl is the host key: `Right Ctrl+F` fullscreen, `Right Ctrl+G`
toggle capture of system keys (Win, Alt+Tab), `Right Ctrl+Q` quit.

## Mouse and scrolling

A Mac expects a trackpad, so the agent translates the PC mouse:

| On the PC | On the Mac |
| --- | --- |
| Wheel | Smooth pixel scrolling: each notch glides about 90 pixels over roughly 0.15 s, and spinning the wheel quickly travels further (up to 2.5x). Wheel up scrolls up, whatever "Natural scrolling" is set to on the Mac. |
| Shift + wheel, or tilting the wheel | Scroll sideways |
| Ctrl + wheel | Zoom in or out one step per notch (Command-plus / Command-minus) |
| Side buttons (back / forward) | Back / forward (Command-[ / Command-]) |
| Double-click, triple-click | Select a word, a line or paragraph |
| Middle click | Middle click (open a link in a new tab) |
| Right Ctrl + Up / Down | Mission Control / the current app's windows |
| Right Ctrl + Left / Right | Previous / next desktop |
| Right Ctrl + D | Show the desktop |

With system keys captured (the default; `Right Ctrl+G` toggles it), Win+arrow
keys reach the Mac as Control+arrows and do the same four things. These use
the standard shortcuts under System Settings > Keyboard > Keyboard Shortcuts >
Mission Control, which must be enabled there (F11 for Show Desktop).

Agent options to tune the wheel: `--scroll-speed 1.0` (distance multiplier,
for example 1.5 for longer notches), `--scroll-smooth off|regular|high` (no
glide, the default, or a longer glide) and `--scroll-reverse`. For the
background service, pass them to `./macbridge-service.command install`.

Both sides need this version for zoom, the side buttons and the Right Ctrl
gestures; smooth scrolling and click counts only need the new agent.

## Clipboard

Text you copy on one machine can be pasted on the other. The PC's clipboard
is sent to the Mac only while the viewer window is focused. Images and files
are not shared. Start either side with `--no-clipboard` to turn it off.

## Agent options

`--fps 60`, `--bitrate 20`, `--no-video`, `--quality 80`, `--monitor 1`,
`--view-only`, `--port 47800`, `--scroll-speed 1.0`,
`--scroll-smooth regular`, `--scroll-reverse`.

`--stats` prints the achieved frame rate, the time spent in each stage
(capture, diff, resize, encode, send), the data rate, and how much of the time
the agent was waiting for the viewer, once a second while a viewer is connected.

## Speed

With both sides on this version the Mac sends hardware-encoded H.264 video:
macOS hands over the screen already scaled to the viewer's window
(ScreenCaptureKit), up to 60 frames a second, and nothing is sent while the
screen is still. The first time it runs, the agent compiles a small helper
from `capture.swift` (about 10 seconds; needs Xcode or its command line
tools). On the PC, `MacBridge.bat` installs the two extra packages the viewer
needs to decode it (`av` and `numpy`).

If video is not possible (an older viewer or agent, the helper cannot be
built, `av` is missing, or capture fails) the agent falls back to JPEG: the
whole screen once, then only the parts that change. That path tops out around
35-40 frames a second on a Retina MacBook. The agent's log says which one is
in use ("sending H.264 video" or "using JPEG for this viewer").

Options: agent `--bitrate 20` (video data rate in Mbit/s; lower it on weak
Wi-Fi), agent or viewer `--no-video` to force JPEG, agent `--quality 80` and
`--fps 60`.

To check the Mac side and time it without the PC, run in Terminal on the Mac:

    .venv/bin/python bench.py

It reports whether Screen Recording and Accessibility are granted, tests
capture, input and the clipboard (the pointer moves a few pixels and Shift is
tapped), and times each stage of the JPEG path and then the video path.
Results are saved to `bench-results.txt`.

## Security

The connection is TLS-encrypted and both sides must prove they know the
pairing code. Anyone with the code and network access can control the Mac,
so keep it private. Delete `~/.macbridge` on the Mac to get a new code.
