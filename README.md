# dotswitch

Switch between Hyprland dotfile setups (Caelestia, end-4, ML4W, ...) without losing anything.

Each setup is a **profile** in `~/.local/share/dotswitch/profiles/<name>/`. When a profile is active, the paths it
owns are symlinks into it, so your edits are saved in the profile. A switch also swaps the setup's startup programs
and its GTK/icon/cursor theme settings, and every step can be recovered after a crash.

## Install

dotswitch isn't on the AUR yet (new AUR accounts are paused for now), so install it one of these ways.

**Arch and Arch-based distros (CachyOS, EndeavourOS, ...): the ready-made package**

```bash
curl -LO https://github.com/jaisheel15/hyprland_dots_switcher/releases/download/v0.1.2/dotswitch-0.1.2-1-any.pkg.tar.zst
sudo pacman -U dotswitch-0.1.2-1-any.pkg.tar.zst
```

Download it first: pacman refuses unsigned packages straight from a link. It installs like any other package (`sudo pacman -R dotswitch` removes it) and needs only `python` and `git`.
It's built for Python 3.14; if `pacman -U` or `dotswitch` complains about Python, build it yourself instead:

**Arch: build the package yourself**

```bash
git clone https://github.com/jaisheel15/hyprland_dots_switcher
cd hyprland_dots_switcher/packaging/aur
makepkg -si                   # downloads the release, runs the tests, installs with pacman
```

**Any distro: just for your user**

```bash
git clone https://github.com/jaisheel15/hyprland_dots_switcher
cd hyprland_dots_switcher
scripts/install.sh            # puts the `dotswitch` command in ~/.local/bin (needs Python 3.11+)
scripts/install.sh --uninstall
```

Make sure `~/.local/bin` is in your `PATH`. Run `scripts/install.sh` again after a `git pull` to update.

Once it's on the AUR, `paru -S dotswitch` (or `yay -S dotswitch`) will work too.

## Use

```bash
# 1. Turn your current setup into a profile (originals are backed up first)
dotswitch adopt caelestia hypr caelestia foot fuzzel ~/.local/state/caelestia --stop "caelestia shell -k"

# 2. Add other dots straight from git: the layout and paths are detected, the installer is never run
dotswitch import end4 https://github.com/end-4/dots-hyprland --detect-only   # look first
dotswitch import end4 https://github.com/end-4/dots-hyprland --skip fish --skip mpv
dotswitch deps end4               # what it needs that isn't installed, and the paru/pacman command
dotswitch deps end4 --install

# 3. Switch
dotswitch use end4 --dry-run
dotswitch use end4
dotswitch undo                    # back to the previous profile
dotswitch menu                    # pick in fuzzel/rofi/wofi/tofi/walker/bemenu (DOTSWITCH_MENU to override)
```

Bind the picker in each profile's Hyprland config, e.g. `hl.bind("SUPER + SHIFT + D", hl.dsp.exec_cmd("dotswitch menu"))`.

Other commands: `list`, `current`, `status`, `autostart NAME [--detect]`, `remove NAME` (moves it to backups),
`backups [--prune --keep N]`, `recover [--finish]`.

### Updating a profile from its repo

```bash
dotswitch update end4 --dry-run   # see what would change
dotswitch update end4             # fetch the repo again and bring in its changes
dotswitch update end4 --add fastfetch   # also take a folder that is new upstream
```

Each imported profile keeps an untouched copy of the files as imported, so dotswitch can tell your edits
apart from the author's:

- a file only upstream changed is updated; a file only you changed is kept;
- a text file you both changed is merged when the changes don't overlap;
- otherwise it's a **conflict**: your version stays, upstream's is saved in backups as `<file>.upstream`;
- your startup list follows upstream's, unless you edited it.

The old version of the profile is kept in backups, and `recover` handles a crash mid-update. Works for
profiles imported from git or from a folder (it re-reads the folder). Running programs keep their old settings
until they reload: switch away and back to restart them.

### Settings shared by every profile

A profile owns all of `~/.config/hypr`, so your own Hyprland settings (monitor resolution and scale, touchpad,
cursor, your keybinds) would otherwise stay with whichever setup you made them in. Put them in one file that
every profile loads:

```bash
dotswitch shared on     # creates ~/.config/dotswitch/hyprland.lua; every profile loads it
dotswitch shared        # where things stand
dotswitch shared off    # stop loading it (the file is kept)
```

dotswitch adds a marked block at the end of each profile's `hyprland.lua` that loads the file (if it exists), so
your settings apply last and win over the setup's defaults. New imports get the block too, `dotswitch update`
merges without it, and `off` removes it again. Keep setup-specific things in the setup: a bind that opens one
shell's launcher means nothing in another. HyprMod can manage the file: point its config file at it
(`dconf write /io/github/bluemancz/hyprmod/config-path "'$HOME/.config/dotswitch/hyprland.lua'"`).

### What a profile owns

- Paths in `~/.config` (`hypr`, `quickshell`, `starship.toml`) and anywhere in home with `~/`
  (`~/.local/state/caelestia`, `~/.local/share/icons/x`). `import` picks these from the repo layout
  (`dots/.config` + `dots/.local`, a root `.config`, `config/`, or config folders at the repo root).
- **Your own files are safe.** Anything in the way is moved to `~/.local/share/dotswitch/backups/` and comes back
  automatically as soon as you switch to a profile that doesn't own that path. `status` lists what is set aside.
  `backups --prune` never deletes those, nor your setup from before dotswitch.
- **Apps that save over a link** (KDE apps, matugen: they write a new file and rename it into place) turn a
  linked file into a plain one (`status` shows `replaced`). The next switch moves that file back into the profile,
  so the edit is kept there; the profile's older copy goes to backups.
- **Leaving a profile stops its startup programs**, but never an app that has a window open, or anything running
  inside one (a shell in your terminal), even if you opened it from that profile's launcher.
- **Theme settings**: the dconf folders in `settings` (default `/org/gnome/desktop/interface/`: GTK/icon/cursor theme,
  colour scheme, fonts) are saved when you leave a profile and restored when you come back.

### Crash safety

If dotswitch is killed mid-switch (crash, power cut), the next command refuses to run and tells you to recover:

```bash
dotswitch recover           # undo the interrupted switch
dotswitch recover --finish  # or complete it
```

Every step is an atomic rename/symlink/unlink, and a journal on disk records how far the switch got.
Only one dotswitch command changes things at a time (a second one, e.g. a double-pressed menu key, is refused),
and `backups --prune` refuses to run while an interrupted switch still needs its backups.

Set `DOTSWITCH_NO_HOOKS=1` to skip start/stop hooks, autostart, theme settings and `hyprctl reload`.

### Limits

- Hyprland 0.5x only reads `hyprland.lua`: dots that only ship `hyprland.conf` won't work (dotswitch warns).
- Installers are never run, so things they set up (Python venvs, systemd services, packages) are up to you;
  `deps` covers packages, programs its autostart runs, and QML modules its shell (quickshell) imports.
- Programs started through D-Bus activation and env vars set with `hl.env(...)` stay until you log out.

## Testing (never touches your real ~/.config)

```bash
python -m unittest -v          # fake HOME in /tmp, never your real session bus
DOTSWITCH_RANDOM_RUNS=500 python -m unittest tests.test_random
                               # stress test: random switches, edits, updates and crashes, checking nothing is lost
scripts/test-docker.sh         # same tests in an Arch container: no network, read-only, tmpfs HOME
scripts/test-docker.sh --shell # explore inside the sandbox
```

## Test VM (a real Hyprland login)

`scripts/vm.sh` runs dotswitch in a QEMU virtual machine (official Arch cloud image, KVM, 3D through virgl):
a real login with its own kernel, users, D-Bus and systemd, so nothing is shared with your session.

```bash
scripts/vm.sh create      # download + verify the image (~570 MB), install Hyprland, quickshell, foot...
scripts/vm.sh headless && scripts/vm.sh ssh 'bash -s' < scripts/vm-caelestia.sh   # optional: build Caelestia
scripts/vm.sh start       # a window on your desktop: logs in and starts Hyprland
scripts/vm.sh hypr dotswitch status          # run commands inside the VM's Hyprland session
scripts/vm.sh hypr grim /tmp/s.png && scripts/vm.sh get /tmp/s.png .   # screenshot
scripts/vm.sh stop        # or: destroy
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
  the old profile's autostart entries (started by Hyprland at login). It never stops its own parent processes, and
  only stops programs in Hyprland's own cgroup: what systemd started (your XDG autostart, services, D-Bus
  activation) is left alone even if it has the same name as one of the setup's programs, or inherited the tag
  because the setup ran `dbus-update-activation-environment --all` (dotswitch also clears that leaked tag).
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
