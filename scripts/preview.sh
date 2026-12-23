#!/usr/bin/env bash
# Nested Hyprland preview: run a second Hyprland in a window, with its own sandboxed
# home, runtime dir and D-Bus session, and drive dotswitch inside it.
#
#   scripts/preview.sh start              seed the sandbox (first time) and open the nested window
#   scripts/preview.sh setup              adopt the copied Caelestia setup + import the demo profile
#   scripts/preview.sh dotswitch ARGS...  run dotswitch inside the sandbox (e.g. "use demo")
#   scripts/preview.sh run CMD...         run any command inside the sandbox session
#   scripts/preview.sh stop               close the nested session and everything it started
#   scripts/preview.sh reset              stop + delete the sandbox (next start re-copies your configs)
#   scripts/preview.sh status
#
# Your real configs are only ever READ (copied once into the sandbox). The nested session has a
# different HOME, XDG_RUNTIME_DIR and session bus, so hyprctl, `caelestia shell -k` and quickshell
# instance lookups only see the nested session. systemd --user and the system bus (logind, polkit,
# geoclue) are still shared, so preview/guard/ shadows loginctl, systemctl, shutdown etc. in PATH and
# logs what it blocked to guard.log. Programs that talk to logind over D-Bus directly are NOT caught.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
REAL_HOME="$HOME"
REAL_RT="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
SB="${DOTSWITCH_PREVIEW_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/dotswitch-preview}"
SBHOME="$SB/home"
SBRT="$REAL_RT/dswp"   # keep short: hypr socket paths must fit in 108 chars
CAELESTIA_PATHS=(hypr caelestia foot fuzzel)

die() { echo "preview: $*" >&2; exit 1; }

sandbox_env() {
  # Prints env assignments for the sandbox, given a WAYLAND_DISPLAY to use.
  echo HOME="$SBHOME"
  echo XDG_CONFIG_HOME="$SBHOME/.config"
  echo XDG_DATA_HOME="$SBHOME/.local/share"
  echo XDG_STATE_HOME="$SBHOME/.local/state"
  echo XDG_CACHE_HOME="$SBHOME/.cache"
  echo XDG_RUNTIME_DIR="$SBRT"
  # Guards first in PATH: block lock/suspend/systemd calls that would reach the real session.
  echo PATH="$REPO/preview/guard:$PATH"
  echo DOTSWITCH_GUARD_LOG="$SB/guard.log"
}

unset_session_vars=(-u HYPRLAND_INSTANCE_SIGNATURE -u DBUS_SESSION_BUS_ADDRESS -u DISPLAY
                    -u QS_CONFIG_PATH -u HYPRLAND_CMD -u XDG_SESSION_ID -u DOTSWITCH_HOME)

seed() {
  [[ -d "$SBHOME" ]] && return 0
  echo "preview: creating sandbox in $SB (copying your configs, read-only)"
  mkdir -p "$SBHOME/.config" "$SBHOME/.local/share" "$SBHOME/.local/state" "$SBHOME/.cache"
  for p in "${CAELESTIA_PATHS[@]}"; do
    [[ -e "$REAL_HOME/.config/$p" ]] && cp -a "$REAL_HOME/.config/$p" "$SBHOME/.config/"
  done
  [[ -d "$REAL_HOME/.local/state/caelestia" ]] && cp -a "$REAL_HOME/.local/state/caelestia" "$SBHOME/.local/state/"
  for d in .local/share/fonts .local/share/icons .icons Pictures/Wallpapers; do
    if [[ -d "$REAL_HOME/$d" ]]; then
      mkdir -p "$SBHOME/$(dirname "$d")"
      cp -a "$REAL_HOME/$d" "$SBHOME/$d"
    fi
  done
  # Stray paths baked into copied files must not point back at the real home's configs.
  if grep -rlsF "$REAL_HOME/.config" "$SBHOME/.config" >/dev/null; then
    echo "preview: note: some copied configs mention $REAL_HOME/.config by absolute path:" >&2
    grep -rlsF "$REAL_HOME/.config" "$SBHOME/.config" | sed 's/^/  /' >&2
  fi
}

session_pids() {
  # Every process whose environment points at the sandbox runtime dir.
  local pid
  for pid in $(pgrep -u "$(id -u)"); do
    [[ "$pid" == "$$" ]] && continue
    if { tr '\0' '\n' < "/proc/$pid/environ"; } 2>/dev/null | grep -qx "XDG_RUNTIME_DIR=$SBRT"; then
      echo "$pid"
    fi
  done
}

running() { [[ -n "$(session_pids)" ]]; }

nested_env() {
  # Env for commands that should talk to the *nested* compositor.
  local sig wl bus
  sig="$(ls -1 "$SBRT/hypr" 2>/dev/null | head -1)"
  wl="$(cd "$SBRT" 2>/dev/null && ls -1 wayland-* 2>/dev/null | grep -v '\.lock$' | head -1)"
  bus="$(cat "$SB/bus" 2>/dev/null || true)"
  [[ -n "$sig" && -n "$wl" && -n "$bus" ]] || die "nested session not running (try: $0 start)"
  sandbox_env
  echo HYPRLAND_INSTANCE_SIGNATURE="$sig"
  echo WAYLAND_DISPLAY="$wl"
  echo DBUS_SESSION_BUS_ADDRESS="$bus"
}

in_sandbox() {
  local -a envs
  mapfile -t envs < <(nested_env)
  env "${unset_session_vars[@]}" "${envs[@]}" PYTHONPATH="$REPO" "$@"
}

cmd_start() {
  running && die "already running ($(session_pids | wc -l) processes). Use '$0 stop' first."
  [[ -n "${WAYLAND_DISPLAY:-}" ]] || die "run this from inside your Hyprland session"
  seed
  mkdir -p "$SBRT" && chmod 700 "$SBRT"
  rm -rf "$SBRT/hypr" "$SB/bus"
  local parent_wl="$WAYLAND_DISPLAY"
  [[ "$parent_wl" == /* ]] || parent_wl="$REAL_RT/$parent_wl"
  local -a envs
  mapfile -t envs < <(sandbox_env)
  echo "preview: launching nested Hyprland (log: $SB/hyprland.log)"
  setsid env "${unset_session_vars[@]}" "${envs[@]}" WAYLAND_DISPLAY="$parent_wl" \
    dbus-run-session -- sh -c 'printf %s "$DBUS_SESSION_BUS_ADDRESS" > "$1"; exec Hyprland' _ "$SB/bus" \
    > "$SB/hyprland.log" 2>&1 < /dev/null &
  for _ in $(seq 1 50); do
    sleep 0.2
    if ls "$SBRT"/hypr/*/.socket.sock >/dev/null 2>&1; then
      echo "preview: nested session up (instance $(ls -1 "$SBRT/hypr" | head -1))"
      return 0
    fi
  done
  echo "preview: nested Hyprland did not come up; last log lines:" >&2
  tail -20 "$SB/hyprland.log" >&2
  return 1
}

cmd_stop() {
  local pids
  pids="$(session_pids)"
  [[ -z "$pids" ]] && { echo "preview: not running"; return 0; }
  # shellcheck disable=SC2086
  kill -TERM $pids 2>/dev/null || true
  for _ in $(seq 1 25); do sleep 0.2; [[ -z "$(session_pids)" ]] && break; done
  pids="$(session_pids)"
  # shellcheck disable=SC2086
  [[ -n "$pids" ]] && kill -KILL $pids 2>/dev/null || true
  rm -rf "$SBRT"
  echo "preview: stopped"
}

cmd_setup() {
  in_sandbox python3 -m dotswitch adopt caelestia "${CAELESTIA_PATHS[@]}" \
    --package caelestia-shell --package quickshell-git \
    --stop "caelestia shell -k" --start "caelestia shell -d"
  in_sandbox python3 -m dotswitch import demo "$REPO/preview/demo-dots/.config" hypr
  in_sandbox python3 -m dotswitch list
}

case "${1:-}" in
  start) cmd_start ;;
  stop) cmd_stop ;;
  setup) cmd_setup ;;
  reset) cmd_stop; rm -rf "$SB"; echo "preview: sandbox deleted" ;;
  dotswitch) shift; in_sandbox python3 -m dotswitch "$@" ;;
  import-end4)
    # Needs the end-4 repo cloned to $SB/src/end4 (shallow clone; its install script is never run).
    src="$SB/src/end4/dots/.config"
    [[ -d "$src" ]] || die "clone https://github.com/end-4/dots-hyprland to $SB/src/end4 first"
    in_sandbox python3 -m dotswitch import end4 "$src" hypr quickshell foot fuzzel kitty matugen wlogout \
      --package quickshell-git --package matugen --package hypridle \
      --stop "qs -c ii kill" ;;  # its shell is in the autostart list detected from hyprland.start
  run) shift; in_sandbox "$@" ;;
  status)
    echo "sandbox: $SB ($( [[ -d "$SBHOME" ]] && echo exists || echo not created ))"
    if running; then
      echo "nested session: running ($(session_pids | wc -l) processes)"
      in_sandbox python3 -m dotswitch status || true
    else
      echo "nested session: not running"
    fi ;;
  *) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
