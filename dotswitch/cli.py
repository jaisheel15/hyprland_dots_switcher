from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .core import DotswitchError, Store, missing_packages, profile_warnings, source_warnings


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
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list profiles (* = active)")
    sub.add_parser("current", help="print the active profile")
    sub.add_parser("status", help="check the active profile's links")

    p = sub.add_parser("adopt", help="turn your current ~/.config setup into the first profile")
    p.add_argument("name")
    p.add_argument("paths", nargs="+", help="paths under ~/.config, e.g. hypr caelestia foot")
    _add_meta_flags(p)

    p = sub.add_parser("import", help="create a profile from another dir (e.g. a cloned repo's .config)")
    p.add_argument("name")
    p.add_argument("source", help="directory that contains the config dirs")
    p.add_argument("paths", nargs="+")
    _add_meta_flags(p)

    p = sub.add_parser("use", help="switch to a profile")
    p.add_argument("name")
    p.add_argument("--dry-run", "-n", action="store_true", help="show what would happen")
    p.add_argument("--no-hooks", action="store_true", help="don't run start/stop hooks or hyprctl reload")

    p = sub.add_parser("autostart", help="show a profile's session programs")
    p.add_argument("name")
    p.add_argument("--detect", action="store_true", help="re-detect them from its Hyprland config and save")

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


def main(argv: list[str] | None = None) -> int:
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
            return 0 if all(s == "ok" for s in st.values()) else 1
        elif args.cmd == "adopt":
            prof = store.adopt(args.name, args.paths, **_meta(args))
            print(f"adopted {len(prof.paths)} path(s) into profile {prof.name!r}; originals backed up in {store.backups_dir}")
            _print_autostart(store, prof)
        elif args.cmd == "import":
            for w in source_warnings(Path(args.source), args.paths):
                print(f"warning: {w}", file=sys.stderr)
            prof = store.import_profile(args.name, args.source, args.paths, **_meta(args))
            print(f"created profile {prof.name!r} with {len(prof.paths)} path(s)")
            _print_autostart(store, prof)
            for w in profile_warnings(prof):
                print(f"warning: {w}", file=sys.stderr)
        elif args.cmd == "use":
            store.require_no_journal()
            for w in profile_warnings(store.get(args.name)):
                print(f"warning: {w}", file=sys.stderr)
            missing = missing_packages(store.get(args.name))
            if missing:
                print(f"warning: missing packages: {' '.join(missing)}", file=sys.stderr)
            ops = store.use(args.name, run_hooks=not args.no_hooks, dry_run=args.dry_run,
                            log=lambda s: print(s, file=sys.stderr))
            prefix = "would " if args.dry_run else ""
            for op in ops:
                print(f"{prefix}{op.describe()}")
            if not ops:
                print(f"{args.name!r} is already active")
            elif not args.dry_run:
                print(f"switched to {args.name!r}")
        elif args.cmd == "autostart":
            prof = store.redetect_autostart(args.name) if args.detect else store.get(args.name)
            _print_autostart(store, prof)
        elif args.cmd == "recover":
            print(store.recover(finish=args.finish, run_hooks=not args.no_hooks,
                                log=lambda s: print(s, file=sys.stderr)))
    except DotswitchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0
