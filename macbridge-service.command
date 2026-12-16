#!/bin/bash
# Runs the MacBridge agent in the background on this Mac (a launchd LaunchAgent
# in your login session), so it starts at login and can be controlled over SSH.
#
#   ./macbridge-service.command install [agent options, e.g. --stats]
#   ./macbridge-service.command start | stop | restart | status | log | code
#   ./macbridge-service.command uninstall
set -u
cd "$(dirname "$0")" || exit 1
DIR="$(pwd -P)"
LABEL="com.macbridge.agent"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
CONF="$HOME/.macbridge"
LOG="$CONF/agent.log"
DOMAIN="gui/$(id -u)"
PY="$DIR/.venv/bin/python"

loaded() { launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; }

need_plist() {
  [ -f "$PLIST" ] && return 0
  echo "Not installed. Run: $0 install"; exit 1
}

need_session() {
  launchctl print "$DOMAIN" >/dev/null 2>&1 && return 0
  echo "No login session for $(id -un) on this Mac. Log in at the Mac's screen first;"
  echo "the agent needs the desktop session to see the screen."
  exit 1
}

rotate_log() {
  mkdir -p "$CONF"
  if [ -f "$LOG" ] && [ "$(stat -f %z "$LOG")" -gt 5000000 ]; then mv -f "$LOG" "$LOG.1"; fi
  touch "$LOG"; chmod 600 "$LOG"
}

xml() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

write_plist() {
  mkdir -p "$HOME/Library/LaunchAgents"
  {
    cat <<HEAD
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$(xml "$PY")</string>
    <string>-u</string>
    <string>$(xml "$DIR/agent.py")</string>
HEAD
    for arg in "$@"; do echo "    <string>$(xml "$arg")</string>"; done
    cat <<TAIL
  </array>
  <key>WorkingDirectory</key><string>$(xml "$DIR")</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>LimitLoadToSessionType</key><string>Aqua</string>
  <key>StandardOutPath</key><string>$(xml "$LOG")</string>
  <key>StandardErrorPath</key><string>$(xml "$LOG")</string>
</dict>
</plist>
TAIL
  } > "$PLIST"
  plutil -lint "$PLIST" >/dev/null || { echo "Generated plist is invalid: $PLIST"; exit 1; }
}

start() {
  need_plist; need_session; rotate_log
  if loaded; then
    launchctl kickstart "$DOMAIN/$LABEL"
  else
    launchctl bootstrap "$DOMAIN" "$PLIST" || { echo "Could not load $PLIST"; exit 1; }
  fi
}

stop() {
  if loaded; then
    launchctl bootout "$DOMAIN/$LABEL"
    for _ in 1 2 3 4 5 6 7 8 9 10; do loaded || break; sleep 0.5; done
  fi
}

status() {
  if [ ! -f "$PLIST" ]; then echo "MacBridge agent: not installed"; return 1; fi
  if ! loaded; then echo "MacBridge agent: installed, stopped"; return 1; fi
  local info pid
  info="$(launchctl print "$DOMAIN/$LABEL")"
  pid="$(printf '%s\n' "$info" | awk '$1=="pid" {print $3; exit}')"
  if [ -n "$pid" ]; then
    echo "MacBridge agent: running (pid $pid, started $(ps -o lstart= -p "$pid"))"
  else
    echo "MacBridge agent: loaded but not running; launchd retries every 10 s"
    printf '%s\n' "$info" | grep -E 'last exit code|runs = ' | sed 's/^[[:space:]]*/  /'
  fi
  echo "Command: $(/usr/libexec/PlistBuddy -c 'Print :ProgramArguments' "$PLIST" | sed -e '1d;$d' -e 's/^ *//' | tr '\n' ' ')"
  echo "Last lines of $LOG:"
  tail -n 8 "$LOG" 2>/dev/null | sed 's/^/  /'
}

case "${1:-}" in
  install)
    shift
    if [ ! -x "$PY" ]; then
      python3 -m venv .venv && "$PY" -m pip install -q -r requirements-mac.txt || exit 1
    fi
    need_session
    stop
    write_plist "$@"
    start
    sleep 2
    status
    cat <<NOTE

One-time step at the Mac: in System Settings > Privacy & Security, switch on
"Python" under both Screen Recording and Accessibility, then run
  $0 restart
See README.md ("Running in the background") for details.
NOTE
    ;;
  uninstall)
    stop
    rm -f "$PLIST"
    echo "MacBridge agent: uninstalled (pairing code and log stay in $CONF)"
    ;;
  start)   start; sleep 1; status ;;
  stop)    stop; echo "MacBridge agent: stopped (it starts again at next login; use uninstall to remove it)" ;;
  restart)
    need_plist; need_session; rotate_log
    if loaded; then launchctl kickstart -k "$DOMAIN/$LABEL"; else start; fi
    sleep 2; status ;;
  status)  status ;;
  log)     tail -n "${2:-40}" "$LOG" ;;
  code)    exec "$PY" agent.py --show-code ;;
  *)
    sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'
    exit 2 ;;
esac
