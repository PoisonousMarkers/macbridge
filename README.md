# MacBridge

Control a Mac from a Windows PC on the same network. The Mac's screen shows
in a window on the PC, and your mouse and keyboard drive the real machine.

## On the Mac (once)

1. Copy this folder to the Mac (leave out `.venv`).
2. In Terminal: `chmod +x start-agent.command`, then double-click
   `start-agent.command` (or run `./start-agent.command`).
3. Allow Terminal under System Settings > Privacy & Security >
   **Screen Recording** and **Accessibility**, then start the agent again.
4. Note the address and pairing code it prints.

## On the PC

Double-click `MacBridge.bat`. The first time, enter the Mac's address and
the pairing code; they are remembered in `%USERPROFILE%\.macbridge`.

## Keys

| PC key | Mac key |
| --- | --- |
| Left Ctrl | Command |
| Windows key | Control |
| Alt | Option |

Right Ctrl is the host key: `Right Ctrl+F` fullscreen, `Right Ctrl+G`
toggle capture of system keys (Win, Alt+Tab), `Right Ctrl+Q` quit.

## Clipboard

Text you copy on one machine can be pasted on the other. The PC's clipboard
is sent to the Mac only while the viewer window is focused. Images and files
are not shared. Start either side with `--no-clipboard` to turn it off.

## Agent options

`--fps 60`, `--quality 80`, `--monitor 1`, `--view-only`, `--port 47800`.

`--stats` prints the achieved frame rate, the time spent in each stage
(capture, diff, resize, encode, send), the data rate, and how much of the time
the agent was waiting for the viewer, once a second while a viewer is connected.

## Speed

The agent sends the whole screen once, then only the part that changed, so
typing and pointer movement cost very little. Both sides need this version for
that; an older viewer or agent still works and falls back to whole frames.
When nothing on screen changes and no input arrives for two seconds, the agent
checks the screen 20 times a second instead of 60 until something happens.

Full-screen video or fast scrolling still sends whole JPEG frames, which is a
lot of data for Wi-Fi. If that stutters, lower `--quality` (60 is still
readable) or make the viewer window smaller.

To check the Mac side and time it without the PC, run in Terminal on the Mac:

    .venv/bin/python bench.py

It reports whether Screen Recording and Accessibility are granted, tests
capture, input and the clipboard (the pointer moves a few pixels and Shift is
tapped), and times each stage. Results are saved to `bench-results.txt`.

## Security

The connection is TLS-encrypted and both sides must prove they know the
pairing code. Anyone with the code and network access can control the Mac,
so keep it private. Delete `~/.macbridge` on the Mac to get a new code.
