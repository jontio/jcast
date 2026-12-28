#!/usr/bin/env bash
#
# jcast receiver installer for Debian and Ubuntu-like systems
# (Debian, Ubuntu, Mint, Pop!_OS, Raspberry Pi OS, ...).
#
#   ./install.sh               install or update, then start the receiver
#   ./install.sh --uninstall   remove it (keeps settings and paired phones)
#   ./install.sh --purge       remove it together with settings and paired phones
#   ./install.sh --xpi FILE    also hand the receiver a signed extension file,
#                              so phones can download it from http://<this computer>:8750/
#
# Run it as the user who is logged in to the desktop on the TV computer, not
# as root. It asks for the administrator password itself if it has to install
# packages or open the firewall. Running it again is safe: it updates in place.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/jcast"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/jcast"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/jcast"
UNIT_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/jcast.service"
AUTOSTART_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/autostart/jcast.desktop"
BIN_DIR="$HOME/.local/bin"
LAUNCHER="$BIN_DIR/jcast"

if [ -t 1 ]; then BOLD=$'\033[1m'; DIM=$'\033[2m'; OFF=$'\033[0m'; else BOLD=""; DIM=""; OFF=""; fi
step() { printf '\n%s%s%s\n' "$BOLD" "$*" "$OFF"; }
note() { printf '  %s\n' "$*"; }
die()  { printf '\njcast install: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

as_root() {
  if [ "$(id -u)" -eq 0 ]; then "$@"
  elif have sudo; then sudo "$@"
  else return 127
  fi
}

# Is there a systemd user session we can talk to? (Not over a bare `su`, for instance.)
user_systemd() { have systemctl && systemctl --user show-environment >/dev/null 2>&1; }

# Only ever delete directories that are unmistakably jcast's own.
remove_dir() {
  case "$1" in
    */jcast|*/jcast/app|*/jcast/bin) rm -rf -- "$1" ;;
    *) die "refusing to remove unexpected path: $1" ;;
  esac
}

stop_receiver() {
  if user_systemd; then
    systemctl --user stop jcast.service 2>/dev/null || true
  fi
  # A copy started by hand or by the desktop's autostart.
  pkill -u "$(id -u)" -f 'python3 -m jcast run' 2>/dev/null || true
}

uninstall() {
  local purge="$1"
  step "Removing jcast"
  stop_receiver
  if user_systemd; then
    systemctl --user disable jcast.service 2>/dev/null || true
  fi
  rm -f -- "$UNIT_FILE" "$AUTOSTART_FILE" "$LAUNCHER"
  if user_systemd; then systemctl --user daemon-reload || true; fi
  if [ "$purge" = yes ]; then
    for d in "$DATA_DIR" "$CONFIG_DIR" "$STATE_DIR"; do [ -e "$d" ] && remove_dir "$d"; done
    note "Removed the program, its downloads, settings and paired phones."
  else
    for d in "$DATA_DIR/app" "$DATA_DIR/bin"; do [ -e "$d" ] && remove_dir "$d"; done
    note "Removed the program. Settings and paired phones were kept in:"
    note "  $CONFIG_DIR and $STATE_DIR   (use --purge to remove those too)"
  fi
  note "System packages such as mpv were left installed."
}

# ------------------------------------------------------------------ options

MODE=install
XPI=""
while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) MODE=uninstall ;;
    --purge) MODE=purge ;;
    --xpi) shift; [ $# -gt 0 ] || die "--xpi needs a file"; XPI="$1" ;;
    -h|--help) sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
  shift
done

[ "$(id -u)" -ne 0 ] || die "run this as your normal desktop user, not as root. It asks for the password when it needs it."

if [ "$MODE" = uninstall ]; then uninstall no; exit 0; fi
if [ "$MODE" = purge ]; then uninstall yes; exit 0; fi

[ -f "$HERE/receiver/jcast/__main__.py" ] || die "run this from a copy of the jcast project (receiver/ is missing next to install.sh)."
have apt-get || die "this installer is for Debian and Ubuntu-like systems, and apt-get was not found. It needs mpv and Python 3.9 or newer."
[ -z "$XPI" ] || [ -f "$XPI" ] || die "extension file not found: $XPI"

# ----------------------------------------------------------------- packages

step "1/5  System packages"
need=()
have mpv || need+=(mpv)
have python3 || need+=(python3)
[ -e /etc/ssl/certs/ca-certificates.crt ] || need+=(ca-certificates)
if [ ${#need[@]} -gt 0 ]; then
  note "Installing: ${need[*]}   (this needs the administrator password)"
  as_root apt-get update -qq || die "could not refresh the package list. Install these yourself and run this again: ${need[*]}"
  as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "${need[@]}" \
    || die "could not install: ${need[*]}"
else
  note "mpv and Python are already installed."
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || die "Python 3.9 or newer is needed; this system has $(python3 -V 2>&1)."

case "$(uname -m)" in
  x86_64|amd64|aarch64|arm64) ;;
  *) note "Note: this is a $(uname -m) system. YouTube lookups need a JavaScript runtime, and Deno only"
     note "comes for 64-bit Intel/AMD and ARM. Install Node.js 20 or newer and jcast will use that." ;;
esac

# ------------------------------------------------------------------ program

step "2/5  jcast"
stop_receiver
mkdir -p "$DATA_DIR" "$BIN_DIR"
[ -e "$DATA_DIR/app" ] && remove_dir "$DATA_DIR/app"
mkdir -p "$DATA_DIR/app"
cp -r "$HERE/receiver/jcast" "$DATA_DIR/app/"
find "$DATA_DIR/app" -name '__pycache__' -type d -prune -exec rm -rf {} +
cat > "$LAUNCHER" <<EOF
#!/bin/sh
# Starts jcast from its installed copy. Written by install.sh.
# PYTHONSAFEPATH: do not load Python files from whatever folder this is run in (Python 3.11 and newer).
PYTHONSAFEPATH=1 PYTHONPATH="$DATA_DIR/app\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m jcast "\$@"
EOF
chmod +x "$LAUNCHER"
note "Installed $("$LAUNCHER" --version) to $DATA_DIR/app"
note "Command: $LAUNCHER"
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) note "${DIM}($BIN_DIR is not on your PATH yet; it will be after you next log in.)${OFF}" ;;
esac

if [ -z "$XPI" ]; then
  # Pick up a signed extension left next to the installer or in dist/.
  for candidate in "$HERE"/jcast.xpi "$HERE"/dist/*.xpi; do
    [ -f "$candidate" ] && XPI="$candidate"
  done
fi
if [ -n "$XPI" ]; then
  cp -- "$XPI" "$DATA_DIR/jcast.xpi"
  note "Phones can download the extension from this computer (see the end of this output)."
fi
# The newest unsigned package, for a phone to fetch and upload to Mozilla for signing.
# There is none in a fresh copy of the project, and that must not end the installation.
PACKAGE="$(ls -1 "$HERE"/dist/jcast-*.zip 2>/dev/null | sort -V | tail -n 1 || true)"
if [ -n "$PACKAGE" ]; then
  cp -- "$PACKAGE" "$DATA_DIR/jcast-extension.zip"
fi

# ------------------------------------------------------------------ helpers

step "3/5  YouTube helpers"
note "Downloading yt-dlp and Deno into $DATA_DIR/bin if they are not there yet..."
"$LAUNCHER" setup | sed 's/^/  /' || note "Could not download everything. Check the internet connection and run:  jcast setup"

# ------------------------------------------------------------------ service

step "4/5  Start with the desktop"
if user_systemd; then
  mkdir -p "$(dirname "$UNIT_FILE")"
  cat > "$UNIT_FILE" <<EOF
[Unit]
Description=jcast receiver (plays what a paired phone is watching, on this screen)
After=graphical-session.target network-online.target

[Service]
ExecStart=$LAUNCHER run
Restart=on-failure
RestartSec=3
TimeoutStopSec=15

[Install]
WantedBy=default.target
EOF
  rm -f -- "$AUTOSTART_FILE"
  systemctl --user daemon-reload
  systemctl --user enable jcast.service >/dev/null 2>&1 || die "could not enable the jcast service (systemctl --user enable jcast)"
  systemctl --user restart jcast.service || die "the jcast service did not start. See: journalctl --user -u jcast -n 30"
  note "Running now, and it will start by itself whenever you log in."
  note "${DIM}Logs: journalctl --user -u jcast -f${OFF}"
else
  # No systemd user session: fall back to the desktop's own autostart list.
  mkdir -p "$(dirname "$AUTOSTART_FILE")" "$STATE_DIR"
  cat > "$AUTOSTART_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=jcast receiver
Comment=Plays what a paired phone is watching, on this screen
Exec=$LAUNCHER run
X-GNOME-Autostart-enabled=true
NoDisplay=true
EOF
  nohup "$LAUNCHER" run >>"$STATE_DIR/receiver.log" 2>&1 &
  note "Running now, and it will start with the desktop when you log in."
  note "${DIM}Log: $STATE_DIR/receiver.log${OFF}"
fi

PORT="$(python3 - "$CONFIG_DIR/config.json" <<'EOF'
import json, sys
try:
    print(int(json.load(open(sys.argv[1])).get("port", 8750)))
except Exception:
    print(8750)
EOF
)"

# Open the port if a firewall is in the way. Only the two common ones are handled.
if [ -r /etc/ufw/ufw.conf ] && grep -q '^ENABLED=yes' /etc/ufw/ufw.conf; then
  note "The ufw firewall is on: opening port $PORT for the home network (needs the administrator password)."
  as_root ufw allow "$PORT"/tcp comment 'jcast receiver' >/dev/null \
    || note "Could not open it. Run this yourself:  sudo ufw allow $PORT/tcp"
elif have firewall-cmd && firewall-cmd --state >/dev/null 2>&1; then
  note "firewalld is on: opening port $PORT (needs the administrator password)."
  { as_root firewall-cmd --quiet --permanent --add-port="$PORT"/tcp && as_root firewall-cmd --quiet --reload; } \
    || note "Could not open it. Run:  sudo firewall-cmd --permanent --add-port=$PORT/tcp && sudo firewall-cmd --reload"
fi

# -------------------------------------------------------------------- check

step "5/5  Check"
for _ in $(seq 1 40); do
  "$LAUNCHER" status >/dev/null 2>&1 && break
  sleep 0.25
done
"$LAUNCHER" doctor | sed 's/^/  /' || true

ADDRESS="$(python3 - <<'EOF'
import socket
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect(("192.0.2.1", 9))          # sends nothing; just asks which address we would use
    print(s.getsockname()[0])
except OSError:
    print("")
EOF
)"
HOST="$(hostname 2>/dev/null || echo this-computer)"
SUFFIX=""; [ "$PORT" = 8750 ] || SUFFIX=":$PORT"

step "Done. Next: connect your phone"
note "1. Put the jcast extension on the phone's Firefox (README.md, section \"Phone\")."
if [ -f "$DATA_DIR/jcast.xpi" ]; then
  note "   The phone can download it from:  http://${ADDRESS:-$HOST.local}:$PORT/jcast.xpi"
fi
note "2. In the extension's settings, enter this computer's address:"
[ -n "$ADDRESS" ] && note "       ${BOLD}${ADDRESS}${SUFFIX}${OFF}"
note "       ${DIM}or ${HOST}.local${SUFFIX} if your network supports .local names${OFF}"
note "3. Type the six-digit code that appears on this screen into the phone."
note "4. Open a video on the phone (YouTube, Vimeo, Dailymotion, Twitch, TED, the Internet Archive"
note "   or BBC iPlayer) and tap the round jcast button."
note ""
note "To try the TV side without a phone:  jcast play https://youtu.be/aqz-KE-bpKQ   (then: jcast stop)"
