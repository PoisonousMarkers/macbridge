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

`--fps 30`, `--quality 80`, `--monitor 1`, `--view-only`, `--port 47800`.

## Security

The connection is TLS-encrypted and both sides must prove they know the
pairing code. Anyone with the code and network access can control the Mac,
so keep it private. Delete `~/.macbridge` on the Mac to get a new code.
