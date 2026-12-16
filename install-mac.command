#!/bin/bash
# One-time setup on the Mac. Double-click it (or run it in Terminal): it
# installs what the agent needs, sets it to start whenever you log in, walks
# you through the two permissions macOS requires, and shows the pairing code.
cd "$(dirname "$0")" || exit 1
DIR="$(pwd -P)"
LOG="$HOME/.macbridge/agent.log"
bold() { printf '\033[1m%s\033[0m\n' "$1"; }
step() { printf '\n\033[1m[%s] %s\033[0m\n' "$1" "$2"; }
stop_here() { echo; echo "$1"; echo; read -r -p "Press Return to close." _; exit 1; }

clear
bold "MacBridge setup"
echo "This Mac will be set up so your PC can see and control it."

step "1/4" "Checking for Python"
if ! xcode-select -p >/dev/null 2>&1 || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
  echo "Apple's command line tools (which include Python) are not installed."
  echo "A window is opening to install them. When it finishes, run this file again."
  xcode-select --install >/dev/null 2>&1
  stop_here "Setup is paused until the command line tools are installed."
fi
echo "Found $(python3 --version 2>&1)."

step "2/4" "Installing what the agent needs (this can take a minute)"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv || stop_here "Could not create the Python environment in $DIR/.venv."
fi
.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements-mac.txt \
  || stop_here "Could not download the agent's Python packages. Check the internet connection and run this again."
chmod +x macbridge-service.command start-agent.command 2>/dev/null
echo "Done."

step "3/4" "Starting MacBridge in the background"
./macbridge-service.command install >/dev/null 2>&1
sleep 3
if ! ./macbridge-service.command status >/dev/null 2>&1; then
  ./macbridge-service.command status
  stop_here "The agent did not start. The lines above are from its log."
fi
echo "Running. It will start by itself whenever you log in."

step "4/4" "Two permissions"
cat <<'NOTE'
macOS only lets a program show and control the screen if you allow it.
MacBridge runs as "Python", so that is the name to switch on, in two places:

  1. Screen & System Audio Recording  (so the PC can see the screen)
  2. Accessibility                    (so the PC can click and type)

If Python is not in a list, press +, then Cmd+Shift+G, and paste:
NOTE
PYAPP="$(.venv/bin/python -c '
import os, sys
exe = os.path.realpath(sys.executable)
app = exe.split("/Python.app/")[0] + "/Python.app" if "/Python.app/" in exe else ""
if not app:
    guess = os.path.join(os.path.realpath(sys.base_prefix), "Resources", "Python.app")
    app = guess if os.path.isdir(guess) else exe
print(app)
')"
echo "  $PYAPP"

granted() {  # reads what the agent itself reported when it last started
  tail -n 40 "$LOG" 2>/dev/null | grep "Screen Recording:" | tail -n 1
}
while true; do
  line="$(granted)"
  if printf '%s' "$line" | grep -q "Screen Recording: granted" && \
     printf '%s' "$line" | grep -q "Accessibility: granted"; then
    echo; echo "Both permissions are on."; break
  fi
  echo
  if ! printf '%s' "$line" | grep -q "Screen Recording: granted"; then
    echo "Opening Screen & System Audio Recording: switch on Python."
    open "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
    read -r -p "Press Return when it is on (or type s to skip for now): " answer
    [ "$answer" = "s" ] && break
  fi
  if ! printf '%s' "$line" | grep -q "Accessibility: granted"; then
    echo "Opening Accessibility: switch on Python."
    open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
    read -r -p "Press Return when it is on (or type s to skip for now): " answer
    [ "$answer" = "s" ] && break
  fi
  echo "Restarting the agent so the change takes effect..."
  ./macbridge-service.command restart >/dev/null 2>&1
  sleep 3
done

NAME="$(scutil --get ComputerName 2>/dev/null || hostname)"
CODE="$(.venv/bin/python agent.py --show-code 2>/dev/null)"
echo
bold "This Mac is ready."
echo
echo "  On your PC, run install-windows.bat and open MacBridge."
echo "  Pick this Mac from the list:   $NAME"
echo "  (or type this address:         $(hostname))"
echo
bold "  Pairing code:   $CODE"
echo
echo "Keep the code private: anyone on your network who has it can control this Mac."
echo "To see it again later:  ./macbridge-service.command code"
echo
read -r -p "Press Return to close." _
