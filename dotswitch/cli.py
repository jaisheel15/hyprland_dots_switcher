from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .core import DotswitchError, Store, missing_packages, profile_warnings, source_warnings
from . import shared, __version__, deps, menu
from .update import update_profile
from .sources import clone, detect_layout, is_git_url


def _meta(args) -> dict:
    return {"packages": args.package or [], "start": args.start or [], "stop": args.stop or [],
            "autostart": args.autostart or None}  # None = detect from the profile's Hyprland config


def _add_meta_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--package", action="append", metavar="PKG", help="package this profile needs (repeatable)")
    p.add_argument("--start", action="append", metavar="CMD", help="command to start its shell/bar (repeatable)")
    p.add_argument("--stop", action="append", metavar="CMD", help="command to stop its shell/bar (repeatable)")
    p.add_argument("--autostart", action="append", metavar="CMD",
                   help="session program (repeatable); default: detected from hyprland.start in its Lua config")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="dotswitch", description="Switch between Hyprland dotfile setups.")
    ap.add_argument("--version", action="version", version=f"dotswitch {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list profiles (* = active)")
    sub.add_parser("current", help="print the active profile")
    sub.add_parser("status", help="check the active profile's links")

    p = sub.add_parser("adopt", help="turn your current ~/.config setup into the first profile")
    p.add_argument("name")
    p.add_argument("paths", nargs="+",
                   help="paths under ~/.config (e.g. hypr caelestia), or anywhere in home as '~/.local/state/x'")
    _add_meta_flags(p)

    p = sub.add_parser("import", help="create a profile from a git repo or a folder of dotfiles")
    p.add_argument("name")
    p.add_argument("source", help="git URL, or a folder (a repo, a home-like folder, or a .config folder)")
    p.add_argument("paths", nargs="*",
                   help="what the profile owns: config dirs (e.g. hypr) or '~/...' paths. "
                        "Default: everything detected in the source")
    p.add_argument("--ref", help="git branch or tag to clone")
    p.add_argument("--skip", action="append", metavar="PATH", default=[],
                   help="leave a detected path out (repeatable), e.g. --skip fish --skip mpv")
    p.add_argument("--detect-only", action="store_true", help="show what would be imported and stop")
    p.add_argument("--home-source", metavar="DIR",
                   help="the dots' home folder for '~/...' paths (default: parent of SOURCE if it is a .config dir)")
    _add_meta_flags(p)

    p = sub.add_parser("use", help="switch to a profile")
    p.add_argument("name")
    p.add_argument("--dry-run", "-n", action="store_true", help="show what would happen")
    p.add_argument("--no-hooks", action="store_true", help="don't run start/stop hooks or hyprctl reload")

    sub.add_parser("menu", help="pick a profile in fuzzel/rofi/wofi/... and switch (for a keybind)")

    p = sub.add_parser("undo", help="switch back to the profile you used before")
    p.add_argument("--no-hooks", action="store_true", help="don't run start/stop hooks or hyprctl reload")

    p = sub.add_parser("remove", help="remove a profile (it's moved into the backups folder)")
    p.add_argument("name")

    p = sub.add_parser("backups", help="list backups, or delete old ones")
    p.add_argument("--prune", action="store_true", help="delete old backups (never ones still needed)")
    p.add_argument("--keep", type=int, default=5, help="with --prune: how many to keep (default 5)")
    p.add_argument("--dry-run", "-n", action="store_true", help="with --prune: only show what would go")

    p = sub.add_parser("update", help="update an imported profile from its git repo or folder, keeping your edits")
    p.add_argument("name")
    p.add_argument("--dry-run", "-n", action="store_true", help="show what would change")
    p.add_argument("--add", action="append", metavar="PATH", default=[],
                   help="also take a path that is new upstream (repeatable), e.g. --add fastfetch")
    p.add_argument("--no-hooks", action="store_true", help="don't reload Hyprland afterwards")

    p = sub.add_parser("deps", help="show what a profile needs that isn't installed")
    p.add_argument("name")
    p.add_argument("--install", action="store_true", help="run the install command (paru/yay/pacman)")

    p = sub.add_parser("autostart", help="show a profile's session programs")
    p.add_argument("name")
    p.add_argument("--detect", action="store_true", help="re-detect them from its Hyprland config and save")

    p = sub.add_parser("shared", help="Hyprland settings of yours that every profile loads (monitors, input, "
                                      "your own keybinds)")
    p.add_argument("action", nargs="?", choices=["on", "off"],
                   help="on: create ~/.config/dotswitch/hyprland.lua and make every profile load it; "
                        "off: stop loading it (the file is kept). Without: show where things stand")
    p.add_argument("--no-hooks", action="store_true", help="don't run hyprctl reload")

    p = sub.add_parser("recover", help="clean up after a switch that was interrupted (crash, power loss)")
    p.add_argument("--finish", action="store_true", help="complete the interrupted switch instead of undoing it")
    p.add_argument("--no-hooks", action="store_true", help="don't run start hooks or hyprctl reload")
    return ap


def _print_autostart(store: Store, prof) -> None:
    print(f"autostart for {prof.name!r} ({len(prof.autostart)}):")
    for c in prof.autostart:
        print(f"  {c}")
    if store.autostart_skipped:
        print("could not read these (built with variables); add them to profile.toml by hand if needed:")
        for line in store.autostart_skipped:
            print(f"  {line}")


def _import(store: Store, args) -> int:
    store._check_name(args.name)
    if args.name in store.list_profiles() and not args.detect_only:
        raise DotswitchError(f"profile {args.name!r} already exists")
    if not is_git_url(args.source):
        return _import_from(store, args, Path(args.source).expanduser(), cloned=False)
    # A git source: clone into a scratch name, keep it only if the profile gets made.
    where = store.root / "sources" / (f".{args.name}.detect" if args.detect_only else args.name)
    print(f"cloning {args.source} (shallow, with submodules)...", file=sys.stderr)
    clone(args.source, where, args.ref)
    done = False
    try:
        rc = _import_from(store, args, where, cloned=True)
        done = not args.detect_only
        return rc
    finally:
        if not done:
            shutil.rmtree(where, ignore_errors=True)


def _import_from(store: Store, args, root: Path, cloned: bool) -> int:
    if not cloned and not root.is_dir():
        raise DotswitchError(f"{root} is not a folder")

    if args.home_source or (args.paths and not is_git_url(args.source)):
        # Explicit paths in a local folder: the folder is the config root, as given.
        layout = None
        src = root
        home_src = Path(args.home_source) if args.home_source else (root.parent if root.name == ".config" else None)
    else:
        layout = detect_layout(root)
        src, home_src = layout.config_root, layout.home_root
        print(f"config folder: {src}" + (f"\nhome folder:   {home_src}" if home_src else ""))
        for n in layout.notes:
            print(f"note: {n}", file=sys.stderr)

    paths = args.paths or (layout.paths if layout else [])
    if not paths:
        raise DotswitchError("no paths given and none detected")
    paths = [p for p in paths if p not in set(args.skip)]
    print(f"paths ({len(paths)}): " + " ".join(repr(p) if " " in p else p for p in paths))
    if args.detect_only:
        return 0
    for w in source_warnings(src, paths):
        print(f"warning: {w}", file=sys.stderr)
    meta = _meta(args)
    meta["source"] = args.source if is_git_url(args.source) else str(root.resolve())
    # Remember where in the source things came from, so `dotswitch update` can fetch them again.
    meta["source_ref"] = args.ref or ""
    meta["source_config"] = os.path.relpath(os.path.abspath(src), os.path.abspath(root))
    meta["source_home"] = os.path.relpath(os.path.abspath(home_src), os.path.abspath(root)) if home_src else ""
    prof = store.import_profile(args.name, src, paths, home_src=home_src, **meta)
    print(f"created profile {prof.name!r} with {len(prof.paths)} path(s)")
    _print_autostart(store, prof)
    for w in profile_warnings(prof):
        print(f"warning: {w}", file=sys.stderr)
    return 0


_LABELS = {"upstream": "updated ", "merged": "merged  ", "conflict": "CONFLICT", "added": "added   "}


def _update(store: Store, args) -> int:
    res = update_profile(store, args.name, dry_run=args.dry_run, add=args.add, run_hooks=not args.no_hooks,
                         log=lambda s: print(s, file=sys.stderr))
    would = "would be " if args.dry_run else ""
    for c in res.changes:
        print(f"{_LABELS[c.action]} {c.path}" + (f"  ({c.detail})" if c.detail else ""))
    n_up, n_merged, n_conf = res.count("upstream"), res.count("merged"), res.count("conflict")
    if not res.changes:
        print(f"{args.name!r} is up to date" + (f" (keeping {res.kept_yours} file(s) you changed)" if res.kept_yours else ""))
    else:
        print(f"{would}updated {args.name!r}: {n_up} from upstream, {n_merged} merged with your edits, "
              f"{res.kept_yours} of yours kept as they are, {n_conf} conflict(s)")
    if n_conf:
        where = f" in {res.backup / 'conflicts'}" if res.backup else ""
        print(f"conflicts keep your version; upstream's is saved{where or ' in backups'} as <file>.upstream")
    if res.autostart is not None:
        print(f"autostart {would}updated to follow upstream ({len(res.autostart)} entries)")
    if res.removed_paths:
        print("deleted upstream, kept yours: " + " ".join(res.removed_paths))
    if res.new_paths:
        print("new upstream, not in this profile: " + " ".join(res.new_paths)
              + f"\n  take them with: dotswitch update {args.name} " + " ".join(f"--add {p}" for p in res.new_paths))
    if res.backup and res.applied:
        print(f"the previous version is in {res.backup / 'profile'}")
    if res.applied and store.active() == args.name:
        print("running programs keep their old settings until they reload; switch away and back to restart them")
    return 0


def _menu(store: Store) -> int:
    try:
        name = menu.choose(store.list_profiles(), store.active())
    except RuntimeError as e:
        menu.notify("dotswitch", str(e), error=True)
        raise DotswitchError(str(e)) from None
    if not name or name == store.active():
        return 0
    lines: list[str] = []
    menu.notify("dotswitch", f"switching to {name}...")
    try:
        store.use(name, log=lines.append)
    except DotswitchError as e:
        menu.notify("dotswitch: switch failed", str(e), error=True)
        raise
    d = deps.check(store.get(name))
    menu.notify(f"switched to {name}", f"missing: {' '.join(d.names)}" if d else "")
    print(f"switched to {name!r}")
    return 0


class _PipeSafe:
    """Wraps stdout/stderr: if the reader goes away (`dotswitch ... | head -1`), drop further output instead
    of raising in the middle of a switch."""

    def __init__(self, stream):
        self._s = stream

    def _broken(self) -> None:
        try:  # point the fd at /dev/null so the interpreter's final flush is quiet too
            os.dup2(os.open(os.devnull, os.O_WRONLY), self._s.fileno())
        except (OSError, ValueError):
            pass

    def write(self, text):
        try:
            return self._s.write(text)
        except BrokenPipeError:
            self._broken()
            return len(text)

    def flush(self):
        try:
            self._s.flush()
        except BrokenPipeError:
            self._broken()

    def __getattr__(self, name):
        return getattr(self._s, name)


def main(argv: list[str] | None = None) -> int:
    if not isinstance(sys.stdout, _PipeSafe):
        sys.stdout, sys.stderr = _PipeSafe(sys.stdout), _PipeSafe(sys.stderr)
    args = build_parser().parse_args(argv)
    store = Store()
    try:
        if args.cmd == "list":
            active = store.active()
            for name in store.list_profiles():
                print(f"{'*' if name == active else ' '} {name}")
        elif args.cmd == "current":
            print(store.active() or "(none)")
        elif args.cmd == "status":
            j = store.journal()
            if j:
                print(f"INTERRUPTED: {j['kind']} of {j['profile']!r} stopped after {j['done']}/{len(j['ops'])} steps.")
                print("  run 'dotswitch recover' to undo it, or 'dotswitch recover --finish' to complete it")
                return 2
            st = store.status()
            if not st:
                print("no active profile")
                return 0
            print(f"active: {store.active()}")
            for p, s in st.items():
                print(f"  {s:10} {p}")
            aside = store.displaced()
            if aside:
                print(f"{len(aside)} of your own path(s) are set aside; they come back when no profile owns them:")
                for d, b in sorted(aside.items()):
                    print(f"  {d}  (in {b})")
            if store.shared_enabled():
                print(f"shared settings: on ({store.shared_path})")
            return 0 if all(s == "ok" for s in st.values()) else 1
        elif args.cmd == "adopt":
            prof = store.adopt(args.name, args.paths, **_meta(args))
            print(f"adopted {len(prof.paths)} path(s) into profile {prof.name!r}; originals backed up in {store.backups_dir}")
            _print_autostart(store, prof)
        elif args.cmd == "import":
            return _import(store, args)
        elif args.cmd == "use":
            store.require_no_journal()
            for w in profile_warnings(store.get(args.name)):
                print(f"warning: {w}", file=sys.stderr)
            d = deps.check(store.get(args.name))
            if d:
                print(f"warning: {args.name!r} needs things that aren't installed: {' '.join(d.names)}. "
                      f"See 'dotswitch deps {args.name}'", file=sys.stderr)
            ops = store.use(args.name, run_hooks=not args.no_hooks, dry_run=args.dry_run,
                            log=lambda s: print(s, file=sys.stderr))
            prefix = "would " if args.dry_run else ""
            for op in ops:
                print(f"{prefix}{op.describe()}")
            if not ops:
                print(f"{args.name!r} is already active")
            elif not args.dry_run:
                print(f"switched to {args.name!r}")
        elif args.cmd == "menu":
            return _menu(store)
        elif args.cmd == "undo":
            prev = store.previous()
            if not prev:
                raise DotswitchError("no previous profile to go back to")
            args.name, args.dry_run = prev, False
            ops = store.use(prev, run_hooks=not args.no_hooks, log=lambda s: print(s, file=sys.stderr))
            print(f"switched back to {prev!r}" if ops else f"{prev!r} is already active")
        elif args.cmd == "remove":
            where = store.remove(args.name)
            print(f"removed {args.name!r}; its files are in {where} if you want them back")
        elif args.cmd == "backups":
            if args.prune:
                gone = store.prune_backups(args.keep, dry_run=args.dry_run)
                for d in gone:
                    print(("would delete " if args.dry_run else "deleted ") + str(d))
                if not gone:
                    print("nothing to delete")
            else:
                items = store.backups()
                for d, size, needed in items:
                    print(f"{size / 1e6:8.1f} MB  {d.name}" + ("  (still needed: kept)" if needed else
                                                                 "  (your setup before dotswitch: kept)"
                                                                 if "-adopt-" in d.name else ""))
                if not items:
                    print("no backups")
        elif args.cmd == "update":
            return _update(store, args)
        elif args.cmd == "deps":
            d = deps.check(store.get(args.name))
            if not d:
                print(f"{args.name!r}: everything it lists is installed")
                return 0
            if d.missing_packages:
                print("packages listed in profile.toml but not installed: " + " ".join(d.missing_packages))
            for prog in d.missing_programs:
                pkg = d.package_for.get(prog)
                print(f"program its autostart runs, not found: {prog}" + (f"  (package: {pkg})" if pkg else ""))
            for mod in d.missing_qml:
                pkg = d.package_for.get(mod)
                print(f"QML module its shell imports, not installed: {mod}" + (f"  (package: {pkg})" if pkg else ""))
            if d.unknown:
                print("couldn't tell which package provides: " + " ".join(d.unknown)
                      + " (run 'sudo pacman -Fy' once to let pacman look it up, or search the AUR)")
            if d.to_install:
                cmd = deps.install_command(d.to_install)
                print("install with:\n  " + " ".join(cmd))
                if args.install:
                    return subprocess.call(cmd)
            return 1
        elif args.cmd == "autostart":
            prof = store.redetect_autostart(args.name) if args.detect else store.get(args.name)
            _print_autostart(store, prof)
        elif args.cmd == "shared":
            if args.action:
                changed = store.set_shared(args.action == "on", run_hooks=not args.no_hooks,
                                           log=lambda s: print(s, file=sys.stderr))
                if not changed:
                    print("no profile needed changing")
            on = store.shared_enabled()
            print(f"shared settings: {'on' if on else 'off'}  ({store.shared_path}"
                  + ("" if store.shared_path.exists() else ", doesn't exist yet") + ")")
            for name in store.list_profiles():
                loads = shared.loads_it(store.get(name).files_dir)
                print(f"  {name}: " + ("no Lua hyprland.lua, can't load it" if loads is None
                                      else "loads it" if loads else "doesn't load it"))
            if on and not args.action:
                print("edit the file, then 'hyprctl reload'. With HyprMod, point its config file at it to manage it there")
            elif not on:
                print("turn on with: dotswitch shared on")
        elif args.cmd == "recover":
            print(store.recover(finish=args.finish, run_hooks=not args.no_hooks,
                                log=lambda s: print(s, file=sys.stderr)))
    except DotswitchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        j = store.journal()
        if j:
            print(f"\nstopped. The {j['kind']} of {j['profile']!r} was interrupted: run 'dotswitch recover' to undo "
                  "it, or 'dotswitch recover --finish' to complete it", file=sys.stderr)
        else:
            print("\nstopped (nothing was left half-done)", file=sys.stderr)
        return 130
    return 0
