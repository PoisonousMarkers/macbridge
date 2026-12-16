#!/bin/bash
# Unattended setup on the Mac: no questions, no windows, plain output and an
# exit code, so it can run over SSH or from another script.
#
#   From a copy of MacBridge:   ./install-mac-headless.sh [options]
#   Without one (downloads it): curl -fsSL https://raw.githubusercontent.com/PoisonousMarkers/macbridge/main/install-mac-headless.sh | bash
#                               ... | bash -s -- [options]
#
# Options:
#   --dir PATH     where to put MacBridge when downloading (default ~/MacBridge)
#   --show-code    print the pairing code at the end (it is a secret: by
#                  default only the command that shows it is printed)
#   --             everything after this goes to the agent, e.g. -- --no-audio
#
# Exit code: 0 ready, 2 installed but macOS permissions are still missing,
# 1 failed. macOS does not let any program grant Screen Recording or
# Accessibility by itself: those two switches need a person at the Mac, once.
set -u
REPO="https://github.com/PoisonousMarkers/macbridge"
DEST="${MACBRIDGE_DIR:-$HOME/MacBridge}"
SHOW_CODE=0
AGENT_ARGS=()

say() { echo "macbridge: $*"; }
fail() { echo "macbridge: error: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dir) [ $# -ge 2 ] || fail "--dir needs a path"; DEST="$2"; shift 2 ;;
    --show-code) SHOW_CODE=1; shift ;;
    --) shift; AGENT_ARGS=("$@"); break ;;
    -h|--help) sed -n '2,18p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) fail "unknown option $1 (see --help)" ;;
  esac
done

[ "$(uname -s)" = "Darwin" ] || fail "this installer is for macOS"

# Python comes with Apple's command line tools. Installing those needs a click
# on the Mac's screen, so this can only report it.
if ! xcode-select -p >/dev/null 2>&1 || \
   ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
  fail "Python 3.9 or newer was not found. Install Apple's command line tools (run 'xcode-select --install' at the Mac and accept the window), then run this again."
fi

# Use the copy this script sits in, if it is part of one; otherwise download.
HERE=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "$(dirname "${BASH_SOURCE[0]}")/agent.py" ]; then
  HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
fi
if [ -n "$HERE" ]; then
  DEST="$HERE"
  say "using the copy in $DEST"
elif [ -d "$DEST/.git" ]; then
  say "updating $DEST"
  git -C "$DEST" pull --ff-only --quiet || fail "could not update $DEST (local changes?)"
elif [ -e "$DEST" ] && [ -n "$(ls -A "$DEST" 2>/dev/null)" ] && [ ! -f "$DEST/agent.py" ]; then
  fail "$DEST exists and is not a MacBridge folder; choose another with --dir"
elif command -v git >/dev/null 2>&1; then
  say "downloading into $DEST"
  git clone --depth 1 --quiet "$REPO" "$DEST" || fail "could not download from $REPO"
else
  say "downloading into $DEST"
  mkdir -p "$DEST" || fail "could not create $DEST"
  curl -fsSL "$REPO/archive/refs/heads/main.tar.gz" | tar -xz --strip-components 1 -C "$DEST" \
    || fail "could not download from $REPO"
fi
cd "$DEST" || fail "could not open $DEST"

say "installing the agent's Python packages"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv || fail "could not create the Python environment in $DEST/.venv"
fi
.venv/bin/python -m pip install -q --disable-pip-version-check -r requirements-mac.txt \
  || fail "could not install the Python packages (no internet?)"
chmod +x macbridge-service.command start-agent.command install-mac.command 2>/dev/null

say "starting the agent in the background (it will start at every login)"
if ! ./macbridge-service.command install ${AGENT_ARGS[@]+"${AGENT_ARGS[@]}"} >/dev/null 2>&1; then
  ./macbridge-service.command status 2>&1 | sed 's/^/  /'
  fail "the agent could not be started. It needs someone logged in at the Mac's screen."
fi
sleep 3
if ! ./macbridge-service.command status >/dev/null 2>&1; then
  ./macbridge-service.command status 2>&1 | sed 's/^/  /'
  fail "the agent did not stay running; the lines above are from its log"
fi

# What the agent itself reported about the two permissions when it started.
LINE="$(tail -n 40 "$HOME/.macbridge/agent.log" 2>/dev/null | grep "Screen Recording:" | tail -n 1)"
MISSING=""
printf '%s' "$LINE" | grep -q "Screen Recording: granted" || MISSING="Screen & System Audio Recording"
printf '%s' "$LINE" | grep -q "Accessibility: granted" || MISSING="${MISSING:+$MISSING and }Accessibility"

say "installed in $DEST"
say "this Mac's name: $(scutil --get ComputerName 2>/dev/null || hostname)   address: $(hostname)"
if [ "$SHOW_CODE" = 1 ]; then
  say "pairing code: $(.venv/bin/python agent.py --show-code 2>/dev/null)"
else
  say "pairing code: run '$DEST/macbridge-service.command code' (keep it private)"
fi
if [ -n "$MISSING" ]; then
  say "NOT READY: macOS still has to be told to allow it. At the Mac, open"
  say "System Settings > Privacy & Security and switch on Python under: $MISSING."
  say "Then run '$DEST/macbridge-service.command restart'."
  exit 2
fi
say "ready"
