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

There are two ways: the apps (nothing else to install), or from this folder
(needs Python on both machines; this is the way to go if you want to change
the code).

### The apps

Download both from the
[Releases page](https://github.com/PoisonousMarkers/macbridge/releases).

**On the Mac:** open `MacBridge.dmg` and drag **MacBridge** onto
**Applications**, then open it from there. It lives in the menu bar (no Dock
icon) and its menu shows what it is doing. The app needs a Mac with Apple
silicon and macOS 14 or newer; on an older or Intel Mac, install from this
folder instead.

- The first time, macOS says it cannot check the app, because it is not
  signed with a paid Apple certificate. Open **System Settings > Privacy &
  Security**, scroll down and choose **Open Anyway** (on older versions of
  macOS: right-click the app and choose **Open**).
- macOS then asks for two permissions, Screen & System Audio Recording and
  Accessibility. Switch **MacBridge** on in both; the menu has a shortcut to
  each page, and an entry to restart once both are on.
- **Show the pairing code** in the menu gives the code the PC asks for.
- It opens by itself at login; **Open at login** in the menu switches that off.
- After installing a newer version, macOS asks for the two permissions again.
  That is also a consequence of the app not being signed.
- If you used `install-mac.command` on this Mac before, remove that version
  first (`./macbridge-service.command uninstall`): two agents cannot share
  the connection.

**On the PC:** run `MacBridge-Setup.exe`. Windows may show "Windows protected
your PC" for the same reason (not signed): choose **More info > Run anyway**.
It installs for your user only, without an administrator prompt, adds
MacBridge to the Start menu, and can be removed from **Settings > Apps**.

Then pick your Mac in MacBridge and type the pairing code, as in step 3 below.

**Updates.** MacBridge asks GitHub for the latest release when it starts
(the Mac app also a few times a day) and tells you when there is a newer one.
Nothing else is sent, and nothing is installed without a click.

- On the PC: **Options > Install version X** in the viewer, or the row in
  the MacBridge window. It downloads the installer, closes, installs and
  reopens; the Mac and its pairing code are kept.
- On the Mac: **Update to version X** in the menu opens the download. Quit
  MacBridge, drag the new one onto Applications and allow the two
  permissions again. Do this at the Mac: the PC cannot reconnect until both
  are back on.
- Installed from this folder instead: you are told a version is out, and
  update with `git pull` on both sides, then
  `./macbridge-service.command restart` on the Mac.

The apps are built by GitHub from this repository
(`.github/workflows/build.yml`) whenever a version tag such as `v1.0.0` is
pushed. To build them yourself: `python -m PyInstaller --noconfirm
packaging/windows.spec` on Windows (then Inno Setup with
`packaging/windows-installer.iss` for the installer), and
`packaging/build-mac.sh` on a Mac.

### From this folder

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

### Installing without questions (over SSH, or from a script)

Both sides also have an installer that asks nothing, prints plain lines and
ends with an exit code. Each downloads MacBridge itself if it is not run from
a copy of it.

On the Mac (into `~/MacBridge`):

```
curl -fsSL https://raw.githubusercontent.com/PoisonousMarkers/macbridge/main/install-mac-headless.sh | bash
```

- It ends with exit code 0 when the Mac is ready, 2 when it is installed but
  the two macOS permissions are still off, 1 when it failed.
- macOS does not let any program switch on Screen Recording or Accessibility
  for itself, so those two switches still need a person at the Mac, once.
  The same goes for Apple's command line tools if Python is missing.
- Someone has to be logged in at the Mac's screen: the agent runs in that
  login session.
- The pairing code is not printed unless you add `--show-code`
  (`... | bash -s -- --show-code`); otherwise it prints the command that
  shows it. `--dir PATH` chooses the folder, and anything after `--` goes to
  the agent (for example `-- --no-audio`).

On the PC, in PowerShell (into `%USERPROFILE%\MacBridge`):

```
irm https://raw.githubusercontent.com/PoisonousMarkers/macbridge/main/install-windows-headless.ps1 | iex
```

or, from a copy of MacBridge, with options:

```
powershell -ExecutionPolicy Bypass -File install-windows-headless.ps1 -Mac my-mac.local -Start
```

- `-Mac ADDRESS` saves the Mac so MacBridge does not ask for it. The pairing
  code is taken from the environment variable `MACBRIDGE_CODE` (or `-Code`,
  which leaves it in the command history); without one, MacBridge asks for it
  the first time.
- `-NoShortcuts` leaves the Desktop and Start menu alone, `-Start` opens
  MacBridge when done, `-Dir PATH` chooses the folder.
- `-InstallPython` installs Python with winget if it is missing, accepting
  winget's agreements for you. Without it, a missing Python is an error.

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
title bar). In full screen, touch the top centre of the screen: a small strip
drops down with Exit full screen, Options and Shortcuts.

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
  The Mac's own resolutions come first (one per width). Below them are the
  standard sizes its screen does not have (2560 x 1440, 1920 x 1080,
  1600 x 900, 1280 x 720); those use the virtual display described next.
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
  the first window and it attaches again and moves with it. Its Options menu
  has the same as two buttons: "Detach from the main window" and "Attach to
  the main window".
  - The second display has its own resolution: its Options menu lists the
    standard sizes and "Match this window". Changing it recreates the display
    on the Mac, so Mac windows on it move back to the main display.
  - Drag a Mac window from one MacBridge window into the other: keep the
    button held and move over the other window's picture.
  - The keyboard follows the pointer between the two windows, so no click is
    needed to switch.
  - Closing the second window, or "Remove this display", takes the display
    away. Sound, the microphone and the clipboard stay with the first window.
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
| `install-mac-headless.sh`, `install-windows-headless.ps1` | the same setup with no questions, for SSH and scripts |
| `macbridge_app.py`, `macbridge_mac.py` | what the packaged Windows app and Mac menu-bar app start with |
| `updates.py` | the check for a newer release |
| `packaging/`, `.github/workflows/build.yml` | recipes that build `MacBridge-Setup.exe` and `MacBridge.dmg` |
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
