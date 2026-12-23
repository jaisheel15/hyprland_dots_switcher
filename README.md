# dotswitch

Switch between Hyprland dotfile setups (Caelestia, others) without losing anything.

Each setup is a **profile** in `~/.local/share/dotswitch/profiles/<name>/`. When a profile is
active, the folders it owns in `~/.config` are symlinks into it, so your edits are saved in the profile.
Anything that's in the way gets moved to `~/.local/share/dotswitch/backups/`. Nothing is deleted.
If a switch fails halfway, it rolls back.

```bash
python -m dotswitch adopt caelestia hypr caelestia foot fuzzel --stop "caelestia shell -k" --start "caelestia shell -d"
python -m dotswitch import other ~/src/otherdots/.config hypr waybar kitty --start waybar --stop "pkill -x waybar"
python -m dotswitch use other --dry-run
python -m dotswitch use other
python -m dotswitch status
```

If dotswitch is killed mid-switch (crash, power cut), the next command refuses to run and tells you to recover:

```bash
python -m dotswitch recover           # undo the interrupted switch
python -m dotswitch recover --finish  # or complete it
```

Every step is an atomic rename/symlink/unlink, and a journal on disk records how far the switch got.

Set `DOTSWITCH_NO_HOOKS=1` to skip start/stop hooks and `hyprctl reload`.

## Testing (never touches your real ~/.config)

```bash
python -m unittest -v          # fake HOME in /tmp
scripts/test-docker.sh         # same tests in an Arch container: no network, read-only, tmpfs HOME
scripts/test-docker.sh --shell # explore inside the sandbox
```

## Nested Hyprland preview

Runs a second Hyprland in a window, with its own home folder (`~/.cache/dotswitch-preview/home`),
its own runtime folder and its own D-Bus session. Your real configs are copied into it once and never written to.

```bash
scripts/preview.sh start            # open the nested window (first run copies your Caelestia configs)
scripts/preview.sh setup            # save the copied Caelestia setup as a profile + add the demo profile
scripts/preview.sh dotswitch use demo
scripts/preview.sh dotswitch use caelestia
scripts/preview.sh status
scripts/preview.sh stop             # close it and everything it started
scripts/preview.sh reset            # stop + delete the sandbox
```

Not isolated: systemd user services and the system bus (logind, polkit, geoclue) are shared with your real session.
So the preview puts `preview/guard/` first in PATH: it blocks `loginctl lock-session`, `systemctl suspend`,
`shutdown` and similar, strips `--systemd` from `dbus-update-activation-environment`, and logs what it blocked to
`~/.cache/dotswitch-preview/guard.log`. Programs that call logind over D-Bus directly are not caught.

Trying end-4's dots (shallow clone with its submodule; its install script is never run):

```bash
git clone --depth 1 --recurse-submodules https://github.com/end-4/dots-hyprland ~/.cache/dotswitch-preview/src/end4
scripts/preview.sh import-end4
scripts/preview.sh dotswitch use end4
```

## Startup programs (autostart)

Most setups start programs only when Hyprland starts (`hl.on("hyprland.start", ...)`), so a plain config reload
would leave the old setup's programs running and never start the new one's. `adopt` and `import` detect these
`hl.exec_cmd(...)` lines and store them as `autostart` in `profile.toml`. Lines built from variables (`..`) can't be
read and are listed so you can add them by hand. `dotswitch autostart NAME [--detect]` shows or re-detects them.

On a switch, dotswitch:
- stops the old profile's programs: everything it started (tagged with `DOTSWITCH_OWNER=<profile>@<session>`, which
  survives forks and daemons), plus untagged programs of the same Hyprland session whose command line matches one of
  the old profile's autostart entries (started by Hyprland at login). It never stops its own parent processes.
- starts the new profile's autostart through `hyprctl dispatch 'hl.dsp.exec_cmd(...)'`, so they get Hyprland's env.

Not covered: programs started through D-Bus activation (e.g. a keyring daemon) and environment variables set by the
old profile's `hl.env(...)`, which stay until you log out.

### Things learned from real dots

- Hyprland 0.5x only reads `hyprland.lua`. With only `hyprland.conf` it silently writes and loads its own default
  Lua config. `import` and `use` warn about this.
- Dotfiles can use git submodules; a clone without them gives empty folders. `import` warns about this.
- Shells like end-4's start more than one quickshell instance. When leaving a profile, dotswitch also stops every
  quickshell instance whose config lives in that profile (only instances of the current session).
Keys like SUPER are usually grabbed by your real Hyprland, so drive the preview with `preview.sh` from a normal terminal.
