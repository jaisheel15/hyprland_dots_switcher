"""Core logic: profiles, the store, and safe switching with rollback.

Layout of the store (default: $XDG_DATA_HOME/dotswitch, override with DOTSWITCH_HOME):

    profiles/<name>/profile.toml   manifest
    profiles/<name>/files/<path>   the actual config dirs/files
    backups/<stamp>-<name>/<path>  anything we displaced from ~/.config
    state.json                     {"active": "<name>"}

A profile "owns" paths relative to $XDG_CONFIG_HOME (e.g. "hypr", "caelestia").
When a profile is active, each owned path in ~/.config is a symlink into the
profile's files/ dir, so edits made while using it land in the profile itself.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import functools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable

from . import shared


UNSCOPED_KILL = re.compile(r"\b(pkill|killall)\b")


class DotswitchError(Exception):
    pass


class RollbackIncomplete(DotswitchError):
    """In-process rollback failed part-way; the journal is kept so `recover` can finish the job."""


def config_home() -> Path:
    env = os.environ.get("XDG_CONFIG_HOME")
    return Path(env) if env else Path.home() / ".config"


def store_home() -> Path:
    env = os.environ.get("DOTSWITCH_HOME")
    if env:
        return Path(env)
    data = os.environ.get("XDG_DATA_HOME")
    return (Path(data) if data else Path.home() / ".local" / "share") / "dotswitch"


def hooks_disabled() -> bool:
    return os.environ.get("DOTSWITCH_NO_HOOKS", "") not in ("", "0")


HOME_PREFIX = "~/"
DEFAULT_SETTINGS = ["/org/gnome/desktop/interface/"]


def validate_dconf_dir(d: str) -> str:
    if not re.fullmatch(r"/([A-Za-z0-9_.-]+/)+", d) or any(part in (".", "..") for part in d.split("/")):
        raise DotswitchError(f"invalid dconf folder {d!r}: like /org/gnome/desktop/interface/")
    return d


def is_home_path(p: str) -> bool:
    return p.startswith(HOME_PREFIX)


def validate_rel_path(p: str) -> str:
    """An owned path: relative to the config dir ("hypr"), or to home with a "~/" prefix ("~/.local/state/x")."""
    home = is_home_path(p)
    rest = p[len(HOME_PREFIX):] if home else p
    pp = PurePosixPath(rest)
    if not rest or pp.is_absolute() or ".." in pp.parts or str(pp) in (".", ""):
        raise DotswitchError(f"invalid path {p!r}: must be relative (to ~/.config, or to ~ with a '~/' prefix), "
                             "without '..'")
    if home and pp.parts[0] == ".config":
        raise DotswitchError(f"invalid path {p!r}: write paths inside ~/.config without the prefix, e.g. "
                             f"{str(PurePosixPath(*pp.parts[1:])) or 'hypr'!r}")
    if not home and pp.parts[0] == "dotswitch":
        raise DotswitchError(f"invalid path {p!r}: ~/.config/dotswitch is dotswitch's own (shared settings)")
    return HOME_PREFIX + str(pp) if home else str(pp)


def storage_rel(p: str) -> str:
    """Where an owned path lives inside a profile's files/ dir."""
    return "@home/" + p[len(HOME_PREFIX):] if is_home_path(p) else p


def _check_no_overlap(paths: list[str]) -> None:
    parts = [("home" if is_home_path(p) else "cfg",) + PurePosixPath(storage_rel(p)).parts for p in paths]
    for i, a in enumerate(parts):
        for j, b in enumerate(parts):
            if i != j and b[: len(a)] == a:
                raise DotswitchError(f"paths overlap: {paths[i]!r} contains {paths[j]!r}")


def _locked(fn):
    """Run a Store method holding the store lock: one dotswitch command changes things at a time."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self.lock():
            return fn(self, *args, **kwargs)
    return wrapper


def _toml_multiline_list(items: list[str]) -> str:
    if not items:
        return "[]"
    return "[\n" + "".join(f"    {json.dumps(i)},\n" for i in items) + "]"


def _toml_list(items: list[str]) -> str:
    # JSON string escapes are valid TOML basic-string escapes.
    return "[" + ", ".join(json.dumps(i) for i in items) + "]"


@dataclass
class Profile:
    name: str
    root: Path
    paths: list[str]
    packages: list[str] = field(default_factory=list)
    start: list[str] = field(default_factory=list)
    stop: list[str] = field(default_factory=list)
    autostart: list[str] = field(default_factory=list)
    source: str = ""  # where it was imported from (git URL or folder); `update` fetches from here
    source_ref: str = ""     # git branch or tag it was cloned from ("" = the default branch)
    source_config: str = ""  # inside the source: the folder that maps to ~/.config ("." = its root)
    source_home: str = ""    # inside the source: the folder that maps to ~ ("" = none)
    # dconf folders saved when leaving the profile and loaded when entering it (GTK/icon/cursor theme, fonts...).
    settings: list[str] = field(default_factory=lambda: list(DEFAULT_SETTINGS))

    @property
    def files_dir(self) -> Path:
        return self.root / "files"

    def stored(self, p: str) -> Path:
        return self.files_dir / storage_rel(p)

    @property
    def manifest(self) -> Path:
        return self.root / "profile.toml"

    @property
    def upstream_dir(self) -> Path:
        """An untouched copy of the files as imported: tells your edits apart from upstream's."""
        return self.root / "upstream"

    @classmethod
    def load(cls, root: Path) -> "Profile":
        manifest = root / "profile.toml"
        try:
            data = tomllib.loads(manifest.read_text())
        except FileNotFoundError:
            raise DotswitchError(f"profile {root.name!r} has no profile.toml") from None
        except tomllib.TOMLDecodeError as e:
            raise DotswitchError(f"profile {root.name!r}: bad profile.toml: {e}") from None
        hooks = data.get("hooks", {})
        paths = [validate_rel_path(p) for p in data.get("paths", [])]
        _check_no_overlap(paths)
        return cls(
            name=root.name,
            root=root,
            paths=paths,
            packages=list(data.get("packages", [])),
            start=list(hooks.get("start", [])),
            stop=list(hooks.get("stop", [])),
            autostart=list(data.get("autostart", [])),
            source=str(data.get("source", "")),
            source_ref=str(data.get("source_ref", "")),
            source_config=str(data.get("source_config", "")),
            source_home=str(data.get("source_home", "")),
            settings=[validate_dconf_dir(d) for d in data.get("settings", DEFAULT_SETTINGS)],
        )

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        text = (
            f"name = {json.dumps(self.name)}\n"
            f"source = {json.dumps(self.source)}\n"
            f"# Where in the source the paths come from (used by `dotswitch update`).\n"
            f"source_ref = {json.dumps(self.source_ref)}\n"
            f"source_config = {json.dumps(self.source_config)}\n"
            f"source_home = {json.dumps(self.source_home)}\n"
            f"# Paths relative to $XDG_CONFIG_HOME that this profile owns.\n"
            f"paths = {_toml_list(self.paths)}\n"
            f"# Packages this profile needs (only checked, never installed automatically).\n"
            f"packages = {_toml_list(self.packages)}\n"
            f"# Programs this setup starts with the session (normally only at Hyprland start).\n"
            f"# dotswitch runs them when switching in and stops them when switching out.\n"
            f"autostart = {_toml_multiline_list(self.autostart)}\n"
            f"# dconf folders saved when you leave this profile and restored when you come back.\n"
            f"settings = {_toml_list(self.settings)}\n"
            f"\n[hooks]\n"
            f"# Shell commands run when leaving / entering this profile.\n"
            f"stop = {_toml_list(self.stop)}\n"
            f"start = {_toml_list(self.start)}\n"
        )
        tmp = self.manifest.with_suffix(".tmp")
        tmp.write_text(text)
        os.replace(tmp, self.manifest)  # never a half-written profile.toml


@dataclass
class Op:
    """One filesystem step of a switch, with enough info to undo it."""

    # "unlink" | "backup" | "link" | "restore" (move a set-aside path back from backups)
    # | "stash" (move a profile's stored copy into backups) | "absorb" (move a real file an app saved over
    #   a profile's link back into the profile)
    kind: str
    dest: Path
    target: Path | None = None  # link target (for unlink: the old one)
    backup_to: Path | None = None

    def to_dict(self) -> dict:
        return {"kind": self.kind, "dest": str(self.dest),
                "target": str(self.target) if self.target else None,
                "backup_to": str(self.backup_to) if self.backup_to else None}

    @classmethod
    def from_dict(cls, d: dict) -> "Op":
        return cls(d["kind"], Path(d["dest"]),
                   Path(d["target"]) if d.get("target") else None,
                   Path(d["backup_to"]) if d.get("backup_to") else None)

    def describe(self) -> str:
        if self.kind == "unlink":
            return f"remove link {self.dest} -> {self.target}"
        if self.kind == "backup":
            return f"back up {self.dest} -> {self.backup_to}"
        if self.kind == "restore":
            return f"restore your {self.dest} <- {self.backup_to}"
        if self.kind == "stash":
            return f"keep the profile's old copy {self.dest} -> {self.backup_to}"
        if self.kind == "absorb":
            return f"save {self.dest} (an app replaced the link with a file) back into the profile -> {self.target}"
        return f"link {self.dest} -> {self.target}"


class Store:
    def __init__(self, root: Path | None = None, config: Path | None = None):
        self.root = Path(root) if root else store_home()
        self.config = Path(config) if config else config_home()
        self.home = Path.home()
        # Test seam: called with the op index before each op runs.
        self.before_op: Callable[[int, Op], None] | None = None
        self._journal: dict | None = None
        # exec_cmd lines that autostart detection could not read (set by import/adopt).
        self.autostart_skipped: list[str] = []
        self._lock_depth = 0

    # ---- lock ---------------------------------------------------------
    @property
    def lock_file(self) -> Path:
        return self.root / "lock"

    @contextlib.contextmanager
    def lock(self):
        """Exclusive lock on the store. Released by the kernel if we crash; not inherited by children."""
        if self._lock_depth:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return
        self.root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_file, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise DotswitchError("another dotswitch command is running right now; try again when it has finished") from None
        self._lock_depth = 1
        try:
            yield
        finally:
            self._lock_depth = 0
            os.close(fd)

    def busy(self) -> bool:
        """Is another dotswitch command holding the lock right now?"""
        if self._lock_depth or not self.lock_file.exists():
            return False
        try:
            with self.lock():
                return False
        except DotswitchError:
            return True

    # ---- layout -------------------------------------------------------
    @property
    def profiles_dir(self) -> Path:
        return self.root / "profiles"

    @property
    def backups_dir(self) -> Path:
        return self.root / "backups"

    @property
    def state_file(self) -> Path:
        return self.root / "state.json"

    # ---- profiles -----------------------------------------------------
    def list_profiles(self) -> list[str]:
        if not self.profiles_dir.is_dir():
            return []
        return sorted(p.name for p in self.profiles_dir.iterdir()
                      if not p.name.startswith(".") and (p / "profile.toml").is_file())

    def get(self, name: str) -> Profile:
        self._check_name(name)
        root = self.profiles_dir / name
        if not root.is_dir():
            have = self.list_profiles()
            raise DotswitchError(f"no profile named {name!r}" + (f" (you have: {', '.join(have)})" if have else "")
                                 + ". Make one with 'dotswitch import' (or 'dotswitch adopt' for your current setup)")
        return Profile.load(root)

    def _state(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except FileNotFoundError:
            return {}

    def active(self) -> str | None:
        return self._state().get("active")

    def previous(self) -> str | None:
        """The profile that was active before the current one (for `undo`)."""
        prev = self._state().get("previous")
        return prev if prev in self.list_profiles() else None

    @_locked
    def remove(self, name: str) -> Path:
        """Move a profile out of the way (into backups/), so it can still be recovered by hand."""
        self.require_no_journal()
        prof = self.get(name)
        if self.active() == name:
            raise DotswitchError(f"{name!r} is active; switch to another profile first")
        dest = self._new_backup_dir(f"removed-{name}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(prof.root, dest)
        clone = self.root / "sources" / name  # its git clone (from `import NAME URL`) goes with it
        if clone.is_dir():
            os.rename(clone, dest / "git-source")
        return dest

    def backups(self) -> list[tuple[Path, int, bool]]:
        """(folder, size in bytes, still needed) for each backup, oldest first.

        "Still needed" = it holds one of your set-aside paths, which dotswitch will restore later.
        """
        if not self.backups_dir.is_dir():
            return []
        needed = {Path(b) for b in self.displaced().values()}
        j = self.journal()
        if j:  # an interrupted switch: `recover` needs every backup it made
            needed |= {Path(d["backup_to"]) for d in j["ops"] if d.get("backup_to")}
        out = []
        for d in sorted(p for p in self.backups_dir.iterdir() if p.is_dir()):
            size = 0
            for dirpath, _, files in os.walk(d):
                for f in files:
                    try:
                        size += os.lstat(os.path.join(dirpath, f)).st_size
                    except OSError:
                        pass
            out.append((d, size, any(n == d or d in n.parents for n in needed)))
        return out

    @_locked
    def prune_backups(self, keep: int, dry_run: bool = False) -> list[Path]:
        """Delete all but the newest `keep` backups; never one that holds a set-aside path."""
        if keep < 0:
            raise DotswitchError("--keep must be 0 or more")
        self.require_no_journal()  # recover still needs those backups
        # The adopt-* backup is your setup exactly as it was before dotswitch: always kept.
        removable = [d for d, _, needed in self.backups() if not needed and "-adopt-" not in d.name]
        doomed = removable[: max(0, len(removable) - keep)]
        if not dry_run:
            for d in doomed:
                shutil.rmtree(d)
        return doomed

    def displaced(self) -> dict[str, str]:
        """Your own (unmanaged) paths that a profile pushed aside: dest -> where it sits in backups/.

        They come back automatically as soon as no active profile owns that path.
        """
        return dict(self._state().get("displaced", {}))

    def _set_active(self, name: str | None, ops: list[Op] | None = None) -> None:
        """Record the active profile; for a `use`, also update the displaced list from its ops."""
        state = self._state()
        if state.get("active") and state.get("active") != name:
            state["previous"] = state["active"]
        state["active"] = name
        displaced = state.setdefault("displaced", {})
        for op in ops or []:
            if op.kind == "backup":
                displaced.setdefault(str(op.dest), str(op.backup_to))  # keep the oldest: your original
            elif op.kind == "restore":
                displaced.pop(str(op.dest), None)
        self._write_state(state)

    def _write_state(self, state: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        with open(tmp, "w") as f:
            f.write(json.dumps(state, indent=1) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_file)
        _fsync_dir(self.root)

    @staticmethod
    def _check_name(name: str) -> None:
        if not name or "/" in name or name.startswith(".") or name != name.strip():
            raise DotswitchError(f"invalid profile name: {name!r}")

    def _points_into_store(self, link: Path) -> bool:
        tgt = Path(os.path.abspath(link.parent / os.readlink(link)))
        return tgt.is_relative_to(os.path.abspath(self.profiles_dir))

    def _new_backup_dir(self, label: str) -> Path:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        d = self.backups_dir / f"{stamp}-{label}"
        n = 1
        while d.exists():
            n += 1
            d = self.backups_dir / f"{stamp}-{label}-{n}"
        return d

    def dest(self, p: str) -> Path:
        """Where an owned path lives in the user's home."""
        return self.home / p[len(HOME_PREFIX):] if is_home_path(p) else self.config / p

    @staticmethod
    def _src(p: str, src_root: Path, home_src: Path | None) -> Path:
        if is_home_path(p):
            if home_src is None:
                raise DotswitchError(f"{p!r} is relative to home, but the source has no home folder "
                                     "(pass --home-source)")
            return home_src / p[len(HOME_PREFIX):]
        return src_root / p

    @staticmethod
    def _normalize(p: str, src_root: Path, home_src: Path | None) -> str:
        """Accept absolute paths too (the shell expands "~/x" before we see it)."""
        if not os.path.isabs(p):
            return p
        ap = Path(os.path.abspath(p))
        for root, prefix in ((src_root, ""), (home_src, HOME_PREFIX)):
            if root is not None:
                root = Path(os.path.abspath(root))
                if ap != root and ap.is_relative_to(root):
                    return prefix + str(ap.relative_to(root))
        raise DotswitchError(f"{p} is not inside {src_root}" + (f" or {home_src}" if home_src else ""))

    def _precheck_create(self, name: str, paths: list[str], src_root: Path,
                         home_src: Path | None = None) -> list[str]:
        self._check_name(name)
        paths = [validate_rel_path(self._normalize(p, src_root, home_src)) for p in paths]
        if not paths:
            raise DotswitchError("give at least one path")
        _check_no_overlap(paths)
        final = self.profiles_dir / name
        if final.exists():
            raise DotswitchError(f"profile {name!r} already exists")
        for p in paths:
            src = self._src(p, src_root, home_src)
            if not (src.exists() or src.is_symlink()):
                raise DotswitchError(f"{src} does not exist")
            if src.is_symlink() and self._points_into_store(src):
                raise DotswitchError(f"{src} is already managed by dotswitch")
        return paths

    def _create_profile(self, name: str, paths: list[str], src_root: Path,
                        home_src: Path | None = None, keep_upstream: bool = False, **meta) -> Profile:
        """Copy each owned path from the source into a new profile (staged, then renamed)."""
        paths = self._precheck_create(name, paths, src_root, home_src)
        final = self.profiles_dir / name
        staging = self.profiles_dir / f".{name}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        try:
            for p in paths:
                src, dst = self._src(p, src_root, home_src), staging / "files" / storage_rel(p)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if src.is_dir() and not src.is_symlink():
                    shutil.copytree(src, dst, symlinks=True)
                else:
                    shutil.copy2(src, dst, follow_symlinks=False)
            if keep_upstream:
                shutil.copytree(staging / "files", staging / "upstream", symlinks=True)
            self.autostart_skipped = []
            if meta.get("autostart") is None:
                meta["autostart"], self.autostart_skipped = detect_autostart(staging / "files")
            prof = Profile(name=name, root=staging, paths=paths, **meta)
            prof.save()
            if _test_crash_point() == (-1, "copy"):
                os.kill(os.getpid(), signal.SIGKILL)
            os.rename(staging, final)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        prof.root = final
        return prof

    @_locked
    def import_profile(self, name: str, src_root: Path, paths: list[str],
                       home_src: Path | None = None, **meta) -> Profile:
        """Create a profile from another directory (e.g. a cloned repo's .config). Touches nothing in your home.

        "~/..." paths are taken from home_src, which defaults to src_root's parent when src_root is a ".config" dir.
        """
        src_root = Path(src_root)
        if home_src is None and src_root.name == ".config":
            home_src = src_root.parent
        prof = self._create_profile(name, paths, src_root, home_src, keep_upstream=True, **meta)
        self._ensure_shared(prof)  # after the upstream/ copy, which stays as the source has it
        return prof

    @_locked
    def adopt(self, name: str, paths: list[str], **meta) -> Profile:
        """Turn the current ~/.config setup into a profile and make it active.

        Originals are moved to backups/, then replaced by symlinks into the profile.
        """
        self.require_no_journal()
        if self.active():
            raise DotswitchError(
                f"profile {self.active()!r} is already active; adopt is for the first, unmanaged setup. "
                "Use 'import' for additional profiles."
            )
        paths = self._precheck_create(name, paths, self.config, self.home)
        files = self.profiles_dir / name / "files"
        bdir = self._new_backup_dir(f"adopt-{name}")
        ops: list[Op] = []
        for p in paths:
            dest = self.dest(p)
            ops.append(Op("backup", dest, backup_to=bdir / storage_rel(p)))
            ops.append(Op("link", dest, target=files / storage_rel(p)))
        # Journal first: a crash while copying or linking is then recoverable.
        self._journal_begin("adopt", name, previous=None, ops=ops)
        try:
            prof = self._create_profile(name, paths, self.config, self.home, **meta)
            self._run_ops(ops)
        except RollbackIncomplete:
            raise  # keep the journal and the profile copy for `recover`
        except BaseException:
            shutil.rmtree(self.profiles_dir / name, ignore_errors=True)
            self._journal_clear()
            raise
        self._set_active(name)
        self._journal_clear()
        self._ensure_shared(prof)
        return prof

    # ---- switching ----------------------------------------------------
    def plan(self, name: str) -> list[Op]:
        self.require_no_journal()
        target = self.get(name)
        cur_name = self.active()
        current = self.get(cur_name) if cur_name and cur_name in self.list_profiles() else None

        for p in target.paths:
            src = target.stored(p)
            if not (src.exists() or src.is_symlink()):
                raise DotswitchError(f"profile {name!r} declares {p!r} but {src} is missing")

        bdir = self._new_backup_dir(name)
        ops: list[Op] = []

        def clear(dest: Path, p: str) -> None:
            if dest.is_symlink():
                if self._points_into_store(dest):
                    ops.append(Op("unlink", dest, target=Path(os.readlink(dest))))
                else:
                    ops.append(Op("backup", dest, backup_to=bdir / storage_rel(p)))
            elif dest.exists():
                if current is not None and p in current.paths:
                    # A path of the active profile that is now a real file or folder: an app saved over our
                    # link (KDE apps, matugen... write a new file and rename it into place). Those are the
                    # profile's latest settings, not yours: move them into the profile, old copy to backups.
                    stored = current.stored(p)
                    if os.path.lexists(stored):
                        ops.append(Op("stash", stored, backup_to=bdir / "@replaced" / current.name / storage_rel(p)))
                    ops.append(Op("absorb", dest, target=stored))
                else:
                    ops.append(Op("backup", dest, backup_to=bdir / storage_rel(p)))

        if current and current.name != target.name:
            for p in current.paths:
                if p not in target.paths:
                    clear(self.dest(p), p)

        for p in target.paths:
            dest = self.dest(p)
            want = target.stored(p)
            if dest.is_symlink() and Path(os.readlink(dest)) == want:
                continue
            clear(dest, p)
            ops.append(Op("link", dest, target=want))

        # Bring back your own paths that are no longer owned by the profile we switch to.
        owned = {str(self.dest(p)) for p in target.paths}
        freed = {str(op.dest) for op in ops if op.kind in ("unlink", "backup", "absorb")}
        for dest_s, bk in sorted(self.displaced().items()):
            if dest_s in owned or not os.path.lexists(bk):
                continue
            if dest_s in freed or not os.path.lexists(dest_s):
                ops.append(Op("restore", Path(dest_s), backup_to=Path(bk)))
        return ops

    @_locked
    def use(self, name: str, run_hooks: bool = True, dry_run: bool = False,
            log: Callable[[str], None] = lambda s: None) -> list[Op]:
        ops = self.plan(name)
        if dry_run:
            return ops
        run_hooks = run_hooks and not hooks_disabled()
        target = self.get(name)
        self._ensure_shared(target)
        cur_name = self.active()
        current = self.get(cur_name) if cur_name and cur_name in self.list_profiles() else None
        switching = current is not None and current.name != name

        if run_hooks:
            _unset_session_tag()
        if run_hooks and switching:
            self._save_settings(current, log)
            for cmd in current.stop:
                log(f"stop hook: {cmd}")
                if UNSCOPED_KILL.search(cmd):
                    log("  warning: pkill/killall match by name across ALL your sessions (including a "
                        "nested preview); prefer the shell's own stop command, e.g. 'caelestia shell -k'")
                _run_hook(cmd, wait=True, log=log)
            # Hooks often stop only the main shell; catch every other quickshell instance (popups,
            # welcome screens) whose config lives in the profile we're leaving. Must run before the
            # links change, while ~/.config paths still resolve into the old profile.
            self._stop_profile_quickshells(current, log)
            _stop_autostart(current, log)

        if ops:
            self._journal_begin("use", name, previous=cur_name, ops=ops)
        try:
            self._run_ops(ops)
        except RollbackIncomplete:
            raise
        except BaseException:
            self._journal_clear()
            # Files are back as they were; bring the old shell back too.
            if run_hooks and switching:
                self._enter_hooks(current, log)
            raise

        self._set_active(name, ops)
        self._journal_clear()

        if run_hooks and (switching or current is None):
            self._enter_hooks(target, log)
        elif run_hooks and ops:
            # Repairing the active profile: its programs are already running; starting them again would
            # give you two bars. Just let Hyprland pick up the fixed files.
            self._reload_hyprland(log)
        return ops

    def _stop_profile_quickshells(self, prof: Profile, log: Callable[[str], None]) -> None:
        roots = [os.path.realpath(prof.files_dir)] + [os.path.abspath(self.dest(p)) for p in prof.paths]

        def inside(path: str) -> bool:
            return any(path == r or path.startswith(r + os.sep) for r in roots)

        for inst in _quickshell_instances():
            cp = str(inst.get("config_path", ""))
            if cp and (inside(os.path.realpath(cp)) or inside(os.path.abspath(cp))):
                log(f"stopping quickshell instance {inst.get('id')} ({cp})")
                _kill_quickshell(int(inst["pid"]))

    @staticmethod
    def _settings_file(prof: Profile, d: str) -> Path:
        return prof.root / "settings" / (d.strip("/").replace("/", ".") + ".ini")

    def _save_settings(self, prof: Profile, log: Callable[[str], None]) -> None:
        for d in prof.settings:
            out = _dconf(["dump", d])
            if out is None:
                return
            f = self._settings_file(prof, d)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(out)
            log(f"saved {d} settings for {prof.name!r}")

    def _load_settings(self, prof: Profile, log: Callable[[str], None]) -> None:
        for d in prof.settings:
            f = self._settings_file(prof, d)
            if not f.is_file():
                continue  # never saved (e.g. first time in an imported profile): keep what's there
            if _dconf(["reset", "-f", d]) is None:
                return
            _dconf(["load", d], input=f.read_text())
            log(f"restored {d} settings for {prof.name!r}")

    @staticmethod
    def _reload_hyprland(log: Callable[[str], None]) -> None:
        if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
            log("hyprctl reload")
            _run_hook("hyprctl reload", wait=True, log=log)

    def _enter_hooks(self, prof: Profile, log: Callable[[str], None]) -> None:
        self._load_settings(prof, log)
        self._reload_hyprland(log)
        for cmd in prof.start:
            log(f"start hook: {cmd}")
            _launch(cmd, prof.name, log)
        for cmd in prof.autostart:
            if cmd in prof.start:
                continue
            log(f"autostart: {cmd}")
            _launch(cmd, prof.name, log)

    # ---- journal & recovery --------------------------------------------
    # Every op is atomic (rename, symlink, unlink on one filesystem), and the journal on disk
    # records the full op list plus how many ops completed. After a crash (power loss, SIGKILL)
    # at most one op is in doubt, and `_is_applied` can tell from the filesystem whether it ran.

    @property
    def journal_file(self) -> Path:
        return self.root / "journal.json"

    def journal(self) -> dict | None:
        try:
            return json.loads(self.journal_file.read_text())
        except FileNotFoundError:
            return None

    def require_no_journal(self) -> None:
        j = self.journal()
        if j and self.busy():
            raise DotswitchError("another dotswitch command is switching right now; wait for it to finish")
        if j:
            raise DotswitchError(
                f"an earlier {j['kind']} of {j['profile']!r} was interrupted "
                f"({j['done']}/{len(j['ops'])} steps done). Run 'dotswitch recover' to undo it, "
                f"or 'dotswitch recover --finish' to complete it."
            )

    def _journal_write(self) -> None:
        assert self._journal is not None
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.journal_file.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(self._journal, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.journal_file)
        _fsync_dir(self.root)

    def _journal_begin(self, kind: str, profile: str, previous: str | None, ops: list[Op]) -> None:
        self._journal = {"kind": kind, "profile": profile, "previous": previous,
                         "ops": [op.to_dict() for op in ops], "done": 0}
        self._journal_write()

    def _journal_clear(self) -> None:
        self._journal = None
        if self.journal_file.exists():
            self.journal_file.unlink()
            _fsync_dir(self.root)

    def _run_ops(self, ops: list[Op]) -> None:
        crash_at = _test_crash_point()
        done: list[Op] = []
        try:
            for i, op in enumerate(ops):
                if self.before_op:
                    self.before_op(i, op)
                if crash_at == (i, "before"):
                    os.kill(os.getpid(), signal.SIGKILL)
                _apply(op)
                if crash_at == (i, "after"):
                    os.kill(os.getpid(), signal.SIGKILL)
                done.append(op)
                if self._journal is not None:
                    self._journal["done"] = i + 1
                    self._journal_write()
        except BaseException as e:
            errors = self._undo(done)
            msg = f"switch failed at step {len(done) + 1} ({e}); rolled back {len(done)} step(s)"
            if errors:
                raise RollbackIncomplete(
                    msg + "; ROLLBACK INCOMPLETE: " + "; ".join(errors) + ". Run 'dotswitch recover'."
                ) from e
            raise DotswitchError(msg) from e

    @staticmethod
    def _undo(ops: list[Op]) -> list[str]:
        """Revert ops in reverse, skipping any that turn out not to be applied (safe to re-run)."""
        errors = []
        for op in reversed(ops):
            try:
                if _is_applied(op):
                    _revert(op)
            except OSError as e:
                errors.append(f"{op.describe()}: {e}")
        return errors

    @_locked
    def recover(self, finish: bool = False, run_hooks: bool = True,
                log: Callable[[str], None] = lambda s: None) -> str:
        j = self.journal()
        if not j:
            raise DotswitchError("nothing to recover")
        run_hooks = run_hooks and not hooks_disabled()
        ops = [Op.from_dict(d) for d in j["ops"]]
        k = min(j["done"], len(ops))
        name, prev = j["profile"], j["previous"]

        if j["kind"] == "update":  # swapping in an updated copy of a profile; which profile is active doesn't change
            self._journal = j
            if finish:
                for i in range(k, len(ops)):
                    if not _is_applied(ops[i]):
                        _apply(ops[i])
                    self._journal["done"] = i + 1
                    self._journal_write()
            else:
                errors = self._undo(ops[: k + 1])
                if errors:
                    raise DotswitchError("recover incomplete (journal kept, safe to re-run): " + "; ".join(errors))
            self._journal_clear()
            shutil.rmtree(self.profiles_dir / f".{name}.update", ignore_errors=True)
            shutil.rmtree(self.root / "sources" / f"{name}.next", ignore_errors=True)
            if run_hooks and finish and self.active() == name:
                self._reload_hyprland(log)
            return (f"finished updating {name!r}" if finish else f"undid the interrupted update of {name!r}; "
                    "it is as it was before")

        if finish:
            if j["kind"] == "adopt" and not (self.profiles_dir / name / "profile.toml").is_file():
                raise DotswitchError("the profile copy never finished, so this can only be undone: run 'dotswitch recover'")
            self._journal = j
            for i in range(k, len(ops)):
                if not _is_applied(ops[i]):
                    _apply(ops[i])
                self._journal["done"] = i + 1
                self._journal_write()
            self._set_active(name, ops if j["kind"] == "use" else None)
            self._journal_clear()
            if run_hooks and prev == name:
                self._reload_hyprland(log)  # it was a repair of the active profile: its programs still run
            elif run_hooks:
                self._enter_hooks(self.get(name), log)
            return f"finished {j['kind']} of {name!r}; it is now active"

        # Undo: ops before k completed; op k may or may not have.
        errors = self._undo(ops[: k + 1])
        if errors:
            raise DotswitchError("recover incomplete (journal kept, safe to re-run): " + "; ".join(errors))
        if j["kind"] == "adopt":
            shutil.rmtree(self.profiles_dir / name, ignore_errors=True)
            shutil.rmtree(self.profiles_dir / f".{name}.staging", ignore_errors=True)
        self._set_active(prev)
        self._journal_clear()
        if run_hooks and prev == name:
            self._reload_hyprland(log)
        elif run_hooks and prev and prev in self.list_profiles():
            self._enter_hooks(self.get(prev), log)
        return f"undid interrupted {j['kind']} of {name!r}; " + (f"back on {prev!r}" if prev else "nothing is managed")

    @_locked
    def redetect_autostart(self, name: str) -> Profile:
        prof = self.get(name)
        prof.autostart, self.autostart_skipped = detect_autostart(prof.files_dir)
        prof.save()
        return prof

    # ---- inspection ---------------------------------------------------
    # ---- shared Hyprland settings ------------------------------------
    @property
    def shared_path(self) -> Path:
        return shared.shared_file(self.config)

    def shared_enabled(self) -> bool:
        return bool(self._state().get("shared"))

    def _ensure_shared(self, prof: Profile) -> bool:
        """If shared settings are on, make sure the profile loads them. True if its hyprland.lua changed."""
        return self.shared_enabled() and shared.add(prof.files_dir, self.shared_path)

    @_locked
    def set_shared(self, on: bool, run_hooks: bool = True,
                   log: Callable[[str], None] = lambda s: None) -> list[str]:
        """Turn shared settings on (create the file if needed, make every profile load it) or off (stop
        loading it; the file is kept). Returns the profiles whose hyprland.lua changed."""
        self.require_no_journal()
        if on and not self.shared_path.exists():
            self.shared_path.parent.mkdir(parents=True, exist_ok=True)
            self.shared_path.write_text(shared.TEMPLATE)
            log(f"created {self.shared_path}")
        state = self._state()
        state["shared"] = on
        self._write_state(state)
        changed = []
        for name in self.list_profiles():
            files = self.get(name).files_dir
            if shared.add(files, self.shared_path) if on else shared.remove(files):
                changed.append(name)
                log(f"{'now loads' if on else 'no longer loads'} shared settings: {name}")
        if run_hooks and not hooks_disabled() and self.active() in changed:
            self._reload_hyprland(log)
        return changed

    def status(self) -> dict[str, str]:
        """Per owned path of the active profile: ok | missing | replaced | wrong-link."""
        name = self.active()
        if not name:
            return {}
        prof = self.get(name)
        out = {}
        for p in prof.paths:
            dest = self.dest(p)
            if dest.is_symlink():
                out[p] = "ok" if Path(os.readlink(dest)) == prof.stored(p) else "wrong-link"
            elif dest.exists():
                out[p] = "replaced"
            else:
                out[p] = "missing"
        return out


def profile_warnings(prof: Profile) -> list[str]:
    """Problems that won't stop a switch but will make the profile not work as expected."""
    out = []
    hypr = prof.files_dir / "hypr"
    if "hypr" in prof.paths and (hypr / "hyprland.conf").exists() and not (hypr / "hyprland.lua").exists():
        out.append(
            "hypr/ has hyprland.conf but no hyprland.lua. Hyprland 0.5x+ only reads the Lua config: "
            "it will ignore hyprland.conf and write its own default hyprland.lua instead"
        )
    return out


def source_warnings(src_root: Path, paths: list[str]) -> list[str]:
    """Check an import source for git submodules that were never fetched (they show up as empty dirs)."""
    src_root = Path(os.path.abspath(src_root))
    repo = next((d for d in [src_root, *src_root.parents] if (d / ".gitmodules").is_file()), None)
    if repo is None:
        return []
    out = []
    for line in (repo / ".gitmodules").read_text().splitlines():
        key, _, val = line.strip().partition("=")
        if key.strip() != "path":
            continue
        sub = repo / val.strip()
        srcs = [src_root / p for p in paths if not is_home_path(p)]
        if src_root.name == ".config":
            srcs += [src_root.parent / p[len(HOME_PREFIX):] for p in paths if is_home_path(p)]
        inside = any(sub == q or q in sub.parents for q in srcs)
        if inside and (not sub.is_dir() or not any(sub.iterdir())):
            out.append(f"git submodule {val.strip()!r} is empty; run 'git submodule update --init' in {repo} "
                       "and import again, or this profile will be missing files")
    return out


def missing_packages(prof: Profile) -> list[str]:
    if not prof.packages or not shutil.which("pacman"):
        return []
    missing = []
    for pkg in prof.packages:
        r = subprocess.run(["pacman", "-Q", pkg], capture_output=True)
        if r.returncode != 0:
            missing.append(pkg)
    return missing


def _dconf(args: list[str], input: str | None = None) -> str | None:
    """Run dconf; None when it's unavailable or disabled (DOTSWITCH_NO_DCONF=1, used by the tests)."""
    if os.environ.get("DOTSWITCH_NO_DCONF", "") not in ("", "0") or not shutil.which("dconf"):
        return None
    try:
        r = subprocess.run(["dconf", *args], input=input, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def _quickshell_instances() -> list[dict]:
    """Quickshell instances of *this* session (quickshell keys its registry on XDG_RUNTIME_DIR)."""
    if not shutil.which("qs"):
        return []
    try:
        r = subprocess.run(["qs", "list", "--all", "-j"], capture_output=True, text=True, timeout=10)
        data = json.loads(r.stdout or "[]")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


def _kill_quickshell(pid: int) -> None:
    try:
        subprocess.run(["qs", "kill", "--pid", str(pid)], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _run_hook(cmd: str, wait: bool, log: Callable[[str], None]) -> None:
    try:
        if wait:
            r = subprocess.run(cmd, shell=True, timeout=15, capture_output=True, text=True)
            if r.returncode != 0:
                log(f"  (exit {r.returncode}) {r.stderr.strip()}")
        else:
            subprocess.Popen(cmd, shell=True, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"  hook failed: {e}")


# ---- atomic filesystem ops ---------------------------------------------------

def _readlink(p: Path) -> Path | None:
    return Path(os.readlink(p)) if p.is_symlink() else None


def _is_applied(op: Op) -> bool:
    """Look at the filesystem and say whether `op` has taken effect."""
    if op.kind == "unlink":
        return _readlink(op.dest) != op.target
    if op.kind in ("backup", "stash"):
        assert op.backup_to is not None
        return os.path.lexists(op.backup_to) and not os.path.lexists(op.dest)
    if op.kind == "absorb":
        assert op.target is not None
        return os.path.lexists(op.target) and not os.path.lexists(op.dest)
    if op.kind == "link":
        return _readlink(op.dest) == op.target
    if op.kind == "restore":
        assert op.backup_to is not None
        return os.path.lexists(op.dest) and not os.path.lexists(op.backup_to)
    raise AssertionError(op.kind)


def _apply(op: Op) -> None:
    if op.kind == "unlink":
        op.dest.unlink()
    elif op.kind in ("backup", "stash"):
        assert op.backup_to is not None
        op.backup_to.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(op.dest, op.backup_to)  # atomic; never a half-copied move
        except OSError as e:
            if e.errno == errno.EXDEV:
                raise DotswitchError(
                    f"{op.dest} and the dotswitch store are on different filesystems; "
                    "set DOTSWITCH_HOME to a folder on the same one"
                ) from None
            raise
    elif op.kind == "link":
        assert op.target is not None
        op.dest.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(op.target, op.dest)
    elif op.kind == "restore":
        assert op.backup_to is not None
        if os.path.lexists(op.dest):
            raise DotswitchError(f"won't restore over {op.dest}: something is already there")
        op.dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(op.backup_to, op.dest)
    elif op.kind == "absorb":
        assert op.target is not None
        if os.path.lexists(op.target):
            raise DotswitchError(f"won't overwrite {op.target}: something is already there")
        op.target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(op.dest, op.target)
        _fsync_dir(op.target.parent)
    else:
        raise AssertionError(op.kind)
    _fsync_dir(op.dest.parent)


def _revert(op: Op) -> None:
    if op.kind == "unlink":
        assert op.target is not None
        os.symlink(op.target, op.dest)
    elif op.kind in ("backup", "stash"):
        assert op.backup_to is not None
        os.rename(op.backup_to, op.dest)
    elif op.kind == "absorb":
        assert op.target is not None
        os.rename(op.target, op.dest)
    elif op.kind == "link":
        op.dest.unlink()
    elif op.kind == "restore":
        assert op.backup_to is not None
        os.rename(op.dest, op.backup_to)
    _fsync_dir(op.dest.parent)


def _fsync_dir(d: Path) -> None:
    try:
        fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _test_crash_point() -> tuple[int, str] | None:
    """Test seam: DOTSWITCH_TEST_CRASH="<op index>:<before|after>" SIGKILLs the process there."""
    v = os.environ.get("DOTSWITCH_TEST_CRASH")
    if not v:
        return None
    if v == "copy":
        return -1, "copy"
    i, _, when = v.partition(":")
    return int(i), when or "before"


# ---- autostart detection --------------------------------------------------------

_LUA_STR = r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\''
_EXEC_RE = re.compile(r'hl\.exec_cmd\(\s*(' + _LUA_STR + r')\s*\)')
_EXEC_ANY_RE = re.compile(r'hl\.exec_cmd\(')
_START_RE = re.compile(r'hl\.on\(\s*["\']hyprland\.start["\']')
_STRIP_STR_RE = re.compile(_LUA_STR)


def _lua_unquote(lit: str) -> str:
    body = lit[1:-1]
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), body)


def detect_autostart(files_dir: Path) -> tuple[list[str], list[str]]:
    """Find hl.exec_cmd("...") calls inside hl.on("hyprland.start", ...) blocks of a profile's hypr/ Lua files.

    Returns (commands, skipped) where skipped are exec_cmd lines built dynamically (e.g. with ..),
    which the user has to add by hand if they matter.
    """
    hypr = Path(files_dir) / "hypr"
    cmds: list[str] = []
    skipped: list[str] = []
    if not hypr.is_dir():
        return cmds, skipped
    for f in sorted(hypr.rglob("*.lua")):
        try:
            lines = f.read_text(errors="replace").splitlines()
        except OSError:
            continue
        i = 0
        while i < len(lines):
            if not _START_RE.search(lines[i]) or lines[i].lstrip().startswith("--"):
                i += 1
                continue
            depth = 0
            j = i
            while j < len(lines):
                line = lines[j]
                code = line.split("--", 1)[0] if not line.lstrip().startswith("--") else ""
                bare = _STRIP_STR_RE.sub('""', code)
                depth += len(re.findall(r"\b(function|if|do)\b", bare)) - len(re.findall(r"\bend\b", bare))
                if j > i and not line.lstrip().startswith("--") and _EXEC_ANY_RE.search(line):
                    m = _EXEC_RE.search(line)
                    if m:
                        cmds.append(_lua_unquote(m.group(1)))
                    else:
                        skipped.append(f"{f.relative_to(hypr.parent)}:{j + 1}: {line.strip()}")
                if depth <= 0 and j > i:
                    break
                j += 1
            i = j + 1
    seen: set[str] = set()
    return [c for c in cmds if not (c in seen or seen.add(c))], skipped


# ---- session processes ------------------------------------------------------------
# Programs dotswitch starts carry DOTSWITCH_OWNER=<profile>@<session> in their environment, which
# survives forks and daemonizing. Leaving a profile stops everything with that tag, plus untagged
# processes of the same Hyprland session whose command line matches one of the profile's autostart
# entries (those were started by Hyprland itself at login).
# The tag is also inherited by apps you open from the profile's launcher or bar, and an autostart entry
# like "kitty" also matches the terminals you opened yourself. So anything that owns a window, and
# everything running inside it, is never stopped. When Hyprland can't be asked for its windows, only
# processes whose command matches one of the profile's entries are stopped.

def _session_id() -> str:
    return os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or "nosession"


def _owner_tag(profile: str) -> str:
    return f"{profile}@{_session_id()}"


def _launch(cmd: str, profile: str, log: Callable[[str], None]) -> None:
    """Start cmd tagged with its profile; through Hyprland when possible so it gets Hyprland's env."""
    tag = _owner_tag(profile)
    full = f"env DOTSWITCH_OWNER={shlex.quote(tag)} sh -c {shlex.quote(cmd)}"
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl") and "]==]" not in full:
        try:
            r = subprocess.run(["hyprctl", "dispatch", f"hl.dsp.exec_cmd([==[{full}]==])"],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0 and r.stdout.strip().lower().endswith("ok"):
                return
            log(f"  hyprctl exec failed ({(r.stdout or r.stderr).strip()[:120]}); starting it directly")
        except (OSError, subprocess.TimeoutExpired) as e:
            log(f"  hyprctl exec failed ({e}); starting it directly")
    try:
        subprocess.Popen(["sh", "-c", cmd], env={**os.environ, "DOTSWITCH_OWNER": tag},
                         start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        log(f"  could not start {cmd!r}: {e}")


def _own_processes():
    """(pid, argv, env) for every process of this user that we can read."""
    uid = os.getuid()
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            if os.stat(f"/proc/{d}").st_uid != uid:
                continue
            with open(f"/proc/{d}/cmdline", "rb") as f:
                argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
            with open(f"/proc/{d}/environ", "rb") as f:
                env = dict(kv.decode(errors="replace").partition("=")[::2] for kv in f.read().split(b"\0") if kv)
        except OSError:
            continue
        if argv:
            yield int(d), argv, env


def _ancestors() -> set[int]:
    """Our own pid and every parent up the chain: never kill the terminal running dotswitch."""
    out, pid = set(), os.getpid()
    while pid > 1 and pid not in out:
        out.add(pid)
        try:
            with open(f"/proc/{pid}/stat") as f:
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return out


def _expand(cmd: str, env: dict[str, str]) -> str:
    return re.sub(r"\$(?:\{(\w+)\}|(\w+))", lambda m: env.get(m.group(1) or m.group(2), m.group(0)), cmd)


def _matches_autostart(cmd: str, argv: list[str], env: dict[str, str]) -> bool:
    """Is this process what `cmd` would have started? (Last command of an && / ; chain.)"""
    last = re.split(r"&&|\|\||;", cmd)[-1].strip()
    for c in {cmd.strip(), last, _expand(cmd.strip(), env), _expand(last, env)}:
        if len(argv) >= 3 and os.path.basename(argv[0]) in ("sh", "bash", "dash", "zsh") \
                and argv[1] == "-c" and argv[2].strip() == c:
            return True
        try:
            want = shlex.split(c)
        except ValueError:
            continue
        if want and len(argv) == len(want) and os.path.basename(argv[0]) == os.path.basename(want[0]) \
                and argv[1:] == want[1:]:
            return True
    return False


def _window_pids() -> set[int] | None:
    """PIDs of the processes that own a window in this Hyprland session; None if Hyprland can't be asked."""
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or not shutil.which("hyprctl"):
        return None
    try:
        r = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=10)
        data = json.loads(r.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    if r.returncode != 0 or not isinstance(data, list):
        return None
    return {c["pid"] for c in data if isinstance(c, dict) and isinstance(c.get("pid"), int) and c["pid"] > 1}


def _ppid(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return int(f.read().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def _unset_session_tag() -> None:
    """Remove DOTSWITCH_OWNER from systemd's and D-Bus's environment for new programs, where a setup's
    `dbus-update-activation-environment --all` may have copied it."""
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return
    # systemd first: D-Bus activation goes through it where it runs. Without it, blank it in D-Bus (which
    # can't unset); an empty tag matches no profile.
    for cmd in (["systemctl", "--user", "unset-environment", "DOTSWITCH_OWNER"],
                ["dbus-update-activation-environment", "DOTSWITCH_OWNER="]):
        if shutil.which(cmd[0]):
            try:
                if subprocess.run(cmd, capture_output=True, timeout=5).returncode == 0:
                    return
            except (OSError, subprocess.TimeoutExpired):
                pass


def _cgroup(pid: int) -> str | None:
    """The process's cgroup (v2) path; None if unknown or uninformative ("/", e.g. in a container)."""
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            for line in f:
                if line.startswith("0::"):
                    path = line[3:].strip()
                    return path if path not in ("", "/") else None
    except OSError:
        pass
    return None


def _compositor_cgroup() -> str | None:
    """The cgroup of this session's Hyprland. Programs Hyprland starts (exec_cmd) stay in it, even after they
    are reparented to systemd; programs systemd starts (XDG autostart, services) and launched apps don't."""
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not sig:
        return None
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    try:
        pid = int((Path(runtime) / "hypr" / sig / "hyprland.lock").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return _cgroup(pid)


def _stop_autostart(prof: Profile, log: Callable[[str], None]) -> None:
    tag, sid = _owner_tag(prof.name), _session_id()
    protected = _ancestors()
    windows = _window_pids()
    compositor = _compositor_cgroup()
    entries = list(dict.fromkeys(prof.autostart + prof.start))

    def in_window(pid: int) -> bool:
        seen: set[int] = set()
        while pid > 1 and pid not in seen:
            if pid in windows:
                return True
            seen.add(pid)
            pid = _ppid(pid)
        return False

    victims = []
    for pid, argv, env in _own_processes():
        if pid in protected:
            continue
        owner = env.get("DOTSWITCH_OWNER")
        if owner != tag and not (owner is None and sid != "nosession"
                                 and env.get("HYPRLAND_INSTANCE_SIGNATURE") == sid):
            continue
        if compositor is not None and _cgroup(pid) != compositor:
            # Only what Hyprland started (at login, or through dotswitch's hyprctl exec) runs in its cgroup.
            # A program systemd or D-Bus started isn't the setup's, even with the same name (nm-applet from
            # your XDG autostart) or with the setup's tag (setups that run `dbus-update-activation-environment
            # --all` copy DOTSWITCH_OWNER into everything systemd starts afterwards).
            continue
        listed = any(_matches_autostart(c, argv, env) for c in (entries if owner == tag else prof.autostart))
        if windows is not None and in_window(pid):
            continue  # an app you have open, or something running in it (a shell in your terminal)
        if owner == tag and (listed or windows is not None):
            victims.append((pid, argv))
        elif owner is None and listed:
            victims.append((pid, argv))
    if not victims:
        return
    for pid, argv in victims:
        log(f"stopping {prof.name} process {pid}: {' '.join(argv)[:80]}")
        _signal(pid, signal.SIGTERM)
    deadline = time.time() + 3
    while time.time() < deadline and any(_alive(p) for p, _ in victims):
        time.sleep(0.1)
    for pid, _ in victims:
        if _alive(pid):
            _signal(pid, signal.SIGKILL)


def _signal(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False
