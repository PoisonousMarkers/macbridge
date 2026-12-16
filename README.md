# MacBridge

Control a Mac from a Windows PC. The Mac's real screen shows in a window on
the PC, and the PC's mouse, keyboard and clipboard drive it, like a virtual
machine that happens to be the actual Mac.

- Hardware-encoded H.264 video at up to 60 frames a second, with a JPEG fallback
- A PC mouse and wheel translated into what a Mac expects from a trackpad
- The Mac's sound on the PC, and the PC's microphone on the Mac
- Files both ways: drop them on the window, or fetch what was copied in Finder
- Switch between the Mac's displays and change its resolution from the PC
- Two-way text clipboard
- A one-click Windows launcher that can turn the Mac side on when it is off
- TLS encryption and a pairing code; no account, no cloud service

It is made of a small Python agent on the Mac (`agent.py`) and a viewer on the
PC (`client.py`, started by `launcher.pyw`).

![The viewer window showing a Mac desktop, with the title bar and bottom bar](docs/viewer.png)

| Setup finds your Mac | The launcher |
| --- | --- |
| ![First-run setup listing a Mac found on the network](docs/setup.png) | ![The launcher showing the Mac is ready](docs/launcher.png) |

## What you need

- A Mac with Xcode or Apple's command line tools, which include Python 3.9
  (the Mac installer offers to install them)
- A Windows 10 or 11 PC with Python 3.9 or newer (the Windows installer offers
  to install it)
- Both on the same network, or joined by a VPN (see "Networks" below)

## Install

Get this folder onto both machines first (`git clone`, or GitHub's
**Code > Download ZIP**).

**1. On the Mac:** double-click `install-mac.command`. If macOS refuses to
open it, right-click it and choose **Open**, or run `bash install-mac.command`
in Terminal. It:

- installs what the agent needs and sets it to start whenever you log in,
- opens the two settings pages where you switch on **Python** (Screen &
  System Audio Recording, and Accessibility), and checks that both took,
- finishes by showing this Mac's name and its **pairing code**.

**2. On the PC:** double-click `install-windows.bat`. It installs what the
viewer needs (offering to install Python if it is missing), puts **MacBridge**
on the Desktop and in the Start menu, and opens it.

**3. In MacBridge:** pick your Mac from the list (Macs on the same network
that are ready show up by themselves) and type the pairing code. That is the
whole setup; the address and code are remembered in `%USERPROFILE%\.macbridge`.

If your Mac does not appear in the list, type its name or address instead; the
Mac's installer prints both. The list only finds Macs on the same network
segment, so across a VPN you always type the address.

To run the agent by hand in a Terminal window instead of in the background,
use `./start-agent.command`; it prints the address and pairing code itself.

## Using it

From then on, opening MacBridge checks the Mac and goes straight to its
screen. If it cannot, the launcher says why:

| It says | Meaning | What you can do |
| --- | --- | --- |
| Can't reach the Mac | Off, asleep, or not on the network | Wake it; MacBridge connects by itself once it answers |
| MacBridge is off on the Mac | The Mac is reachable but the agent is not running | **Turn on** starts it over SSH |
| The Mac isn't answering | The agent is running but stuck | **Restart agent** |
| Pairing code rejected | The saved code is out of date | Enter the current one in **Settings** |

**Turn on** and **Restart agent** need the background service on the Mac (next
section), Remote Login switched on there (System Settings > General > Sharing)
and your Mac user name in MacBridge's Settings. They cannot wake a sleeping
Mac. By default a console window opens for your Mac password. To skip that,
make a key for the launcher on the PC and add it to the Mac:

    ssh-keygen -t ed25519 -N "" -f %USERPROFILE%\.ssh\macbridge_ed25519
    type %USERPROFILE%\.ssh\macbridge_ed25519.pub | ssh you@your-mac "cat >> ~/.ssh/authorized_keys"

The launcher uses that key when it exists. A key without a passphrase lets
anything running as you on the PC log in to the Mac, so consider limiting it to
the service script with a `command="..."` prefix in `authorized_keys`.

`MacBridge.bat` still starts the viewer directly in a console window, which is
useful for seeing error messages or passing options such as `--no-video`.

## The viewer window

- **Title bar:** red closes, yellow minimises, green is full screen. On the
  right are a connection dot, a switch for the bottom bar, and **?** for the
  list of shortcuts.
- **Connection dot:** green is connected, yellow is a weak connection (slow
  round trips or data being resent), red is no connection. Point at it to see
  the Mac's address.
- **Bottom bar:** on the left, frame rate, data rate, video type and
  round-trip time. In the middle, previous desktop, Mission Control and next
  desktop. On the right, the key-capture switch (blue when shortcuts such as
  Alt+Tab go to the Mac) and full screen. Point at a button to see its name.
  Hide or show the bar with its switch in the title bar or `Right Ctrl+B`.
- **Options** (the sliders button): sound, microphone, which display to show,
  the Mac's resolution, and files. See "Sound, displays and files" below.
- **Lost connection:** the window stays open, says so, and reconnects by
  itself when the Mac answers again.

## Sound, displays and files

All of these are in the viewer's **Options** menu (the sliders button in the
title bar, or in the bottom bar in full screen).

- **Sound:** "Play the Mac's sound here" is on by default. It needs video
  (not the JPEG fallback) and macOS 13 or newer. The Mac keeps playing through
  its own speakers too; turn its volume down there if you do not want both.
  The agent's `--no-audio` switches sound capture off altogether.
- **Microphone:** "Send this PC's microphone" plays your microphone into a
  virtual sound device on the Mac, which Mac apps can then use as their
  microphone. macOS has no such device built in, so install the free
  [BlackHole 2ch](https://existential.audio/blackhole/) on the Mac once, then
  choose **BlackHole 2ch** as the input in the Mac app (or in System Settings >
  Sound > Input).
- **Display:** with more than one display on the Mac, pick the one to show.
- **Mac resolution:** changes the resolution of the display being shown, as
  System Settings > Displays would. It lasts until you log out of the Mac.
  The list only goes as high as the Mac's own screen allows.
- **Match this window:** gives the Mac a virtual display exactly the size of
  the viewer's picture and makes the Mac's own screen mirror it, so the whole
  desktop takes that size (go full screen first to match your monitor). The
  Mac's own screen shows the same picture, letterboxed. "Back to the Mac's own
  screen" undoes it, and so does closing the viewer. Up to 3840 x 2160; sizes
  up to 1920 x 1080 are drawn at Retina sharpness.
- **Add a display in a second window:** the same virtual display, but as an
  extra screen beside the Mac's own, shown in a second MacBridge window. The
  second window opens attached to the first. Drag it away to use it on its own
  (on another monitor, or full screen there), or drag it back near any edge of
  the first window and it attaches again and moves with it. Its own Options
  menu can fit the display to the window's size or remove it; closing the
  window removes the display too. Sound, the microphone and the clipboard
  stay with the first window.
  Both of these use a part of macOS that Apple does not document, so a future
  macOS update could stop them working; nothing else depends on them.
- **Files:** drop files on the viewer window and they land in the Mac's
  Downloads folder. To bring files the other way, copy them in Finder
  (Cmd+C) and choose "Get the files copied on the Mac"; they are saved to the
  PC's Downloads folder. Folders are not sent, only files.

## Running in the background (start and restart from the PC)

`install-mac.command` does everything in this section for you; read on if you
want to do it by hand, change the agent's options, or understand what it set up.

On the Mac, in Terminal (or over SSH while you are logged in at the Mac):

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

From the PC, the launcher's **Turn on** and **Restart agent** buttons do this
for you. `restart-agent.bat` does the same from a console (it asks for your
Mac password unless the launcher key is set up), and takes the other commands
too, for example `restart-agent.bat status`. It uses the Mac address, user
name and folder saved in MacBridge's Settings.

## Keys

| PC key | Mac key |
| --- | --- |
| Left Ctrl | Command |
| Windows key | Control |
| Alt | Option |

Right Ctrl is the host key. Tap it by itself for the list of shortcuts.

| Shortcut | What it does |
| --- | --- |
| `Right Ctrl+F` | Full screen on or off |
| `Right Ctrl+B` | Show or hide the bottom bar |
| `Right Ctrl+G` | Send the Windows key and Alt+Tab to the Mac, or keep them on the PC |
| `Right Ctrl+Q` | Disconnect |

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
tools). On the PC, `install-windows.bat` installs the two extra packages the
viewer needs to decode it (`av` and `numpy`).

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

## Networks

MacBridge connects straight from the PC to the Mac on port 47800, so the two
must be able to reach each other: the same home or office network, wired or
Wi-Fi.

To use it from somewhere else, join both machines with a private VPN such as
Tailscale or WireGuard and enter the Mac's VPN address in Settings. Do not
forward the port on your router: the connection is encrypted and needs the
pairing code, but it has not been hardened for exposure to the whole internet.

The agent listens on every network the Mac is connected to. On a network you
do not trust, such as public Wi-Fi, stop it
(`./macbridge-service.command stop`) or block the port with the Mac's firewall.

## Troubleshooting

| What you see | What to try |
| --- | --- |
| The Mac is not in the setup list | Both machines must be on the same network. Check the agent is running (`./macbridge-service.command status` on the Mac), or type the Mac's name or address instead. Networks that isolate devices from each other (guest Wi-Fi) block the list and the connection. |
| "Can't reach the Mac" | The Mac is off, asleep or on another network. If its address changed, use **Settings > Find my Mac**. |
| Only the wallpaper shows, no windows | Screen Recording is not switched on for Python on the Mac. Run `install-mac.command` again; it opens the right page. |
| The picture shows but clicks and keys do nothing | Accessibility is not switched on for Python on the Mac. Same fix. |
| "That code was not accepted" | Run `./macbridge-service.command code` on the Mac and type the code it prints. |
| The picture is soft or stutters | The network is the limit: prefer a cable or 5 GHz Wi-Fi, or lower the data rate with the agent's `--bitrate`. |
| After an update the Mac asks again to allow "mbcapture", although it is already switched on | macOS ties the permission to the exact build of the capture helper, which was rebuilt. In Screen & System Audio Recording, select **mbcapture**, press **−**, reconnect, and allow it again. |
| The window closes or will not open | Errors are kept in `%USERPROFILE%\.macbridge\viewer.log` and `launcher.log` on the PC, and `~/.macbridge/agent.log` on the Mac. |

## What is in this folder

| File | What it is |
| --- | --- |
| `install-mac.command`, `install-windows.bat` | one-time setup for each side |
| `agent.py`, `capture.swift`, `display.m` | the Mac agent and its screen-capture and virtual-display helpers |
| `launcher.pyw`, `client.py` | the Windows launcher and viewer |
| `protocol.py` | what the two sides say to each other |
| `macbridge-service.command`, `start-agent.command` | run the agent in the background, or in a Terminal window |
| `restart-agent.bat`, `MacBridge.bat` | console helpers on the PC: control the agent, or start the viewer with its output visible |
| `bench.py` | checks and times the Mac side without a PC |

## Security

The connection is TLS-encrypted and both sides must prove they know the
pairing code. Anyone with the code and network access can control the Mac,
so keep it private. Delete `~/.macbridge` on the Mac to get a new code.

The pairing code is stored in plain text in `~/.macbridge` on both machines.

## Licence

MIT. See [LICENSE](LICENSE).
