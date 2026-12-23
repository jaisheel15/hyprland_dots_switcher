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

import json
import os
import re
import shutil
import subprocess
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable


UNSCOPED_KILL = re.compile(r"\b(pkill|killall)\b")


class DotswitchError(Exception):
    pass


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


def validate_rel_path(p: str) -> str:
    """Owned paths must be plain relative paths inside the config dir."""
    pp = PurePosixPath(p)
    if not p or pp.is_absolute() or ".." in pp.parts or str(pp) in (".", ""):
        raise DotswitchError(f"invalid path {p!r}: must be relative to the config dir, without '..'")
    return str(pp)


def _check_no_overlap(paths: list[str]) -> None:
    parts = [PurePosixPath(p).parts for p in paths]
    for i, a in enumerate(parts):
        for j, b in enumerate(parts):
            if i != j and b[: len(a)] == a:
                raise DotswitchError(f"paths overlap: {paths[i]!r} contains {paths[j]!r}")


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

    @property
    def files_dir(self) -> Path:
        return self.root / "files"

    @property
    def manifest(self) -> Path:
        return self.root / "profile.toml"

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
        )

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        text = (
            f"name = {json.dumps(self.name)}\n"
            f"# Paths relative to $XDG_CONFIG_HOME that this profile owns.\n"
            f"paths = {_toml_list(self.paths)}\n"
            f"# Packages this profile needs (only checked, never installed automatically).\n"
            f"packages = {_toml_list(self.packages)}\n"
            f"\n[hooks]\n"
            f"# Shell commands run when leaving / entering this profile.\n"
            f"stop = {_toml_list(self.stop)}\n"
            f"start = {_toml_list(self.start)}\n"
        )
        self.manifest.write_text(text)


@dataclass
class Op:
    """One filesystem step of a switch, with enough info to undo it."""

    kind: str  # "unlink" | "backup" | "link"
    dest: Path
    target: Path | None = None  # link target (for unlink: the old one)
    backup_to: Path | None = None

    def describe(self) -> str:
        if self.kind == "unlink":
            return f"remove link {self.dest} -> {self.target}"
        if self.kind == "backup":
            return f"back up {self.dest} -> {self.backup_to}"
        return f"link {self.dest} -> {self.target}"


class Store:
    def __init__(self, root: Path | None = None, config: Path | None = None):
        self.root = Path(root) if root else store_home()
        self.config = Path(config) if config else config_home()
        # Test seam: called with the op index before each op runs.
        self.before_op: Callable[[int, Op], None] | None = None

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
        return sorted(p.name for p in self.profiles_dir.iterdir() if (p / "profile.toml").is_file())

    def get(self, name: str) -> Profile:
        self._check_name(name)
        root = self.profiles_dir / name
        if not root.is_dir():
            raise DotswitchError(f"no such profile: {name!r}")
        return Profile.load(root)

    def active(self) -> str | None:
        try:
            return json.loads(self.state_file.read_text()).get("active")
        except FileNotFoundError:
            return None

    def _set_active(self, name: str | None) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"active": name}) + "\n")
        os.replace(tmp, self.state_file)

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

    def _create_profile(self, name: str, paths: list[str], src_root: Path, **meta) -> Profile:
        """Copy src_root/<path> for each path into a new profile (staged, then renamed)."""
        self._check_name(name)
        paths = [validate_rel_path(p) for p in paths]
        if not paths:
            raise DotswitchError("give at least one path")
        _check_no_overlap(paths)
        final = self.profiles_dir / name
        if final.exists():
            raise DotswitchError(f"profile {name!r} already exists")
        for p in paths:
            src = src_root / p
            if not (src.exists() or src.is_symlink()):
                raise DotswitchError(f"{src} does not exist")
            if src.is_symlink() and self._points_into_store(src):
                raise DotswitchError(f"{src} is already managed by dotswitch")

        staging = self.profiles_dir / f".{name}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        try:
            for p in paths:
                src, dst = src_root / p, staging / "files" / p
                dst.parent.mkdir(parents=True, exist_ok=True)
                if src.is_dir() and not src.is_symlink():
                    shutil.copytree(src, dst, symlinks=True)
                else:
                    shutil.copy2(src, dst, follow_symlinks=False)
            prof = Profile(name=name, root=staging, paths=paths, **meta)
            prof.save()
            os.rename(staging, final)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        prof.root = final
        return prof

    def import_profile(self, name: str, src_root: Path, paths: list[str], **meta) -> Profile:
        """Create a profile from another directory (e.g. a cloned repo's .config). Touches nothing in ~/.config."""
        return self._create_profile(name, paths, Path(src_root), **meta)

    def adopt(self, name: str, paths: list[str], **meta) -> Profile:
        """Turn the current ~/.config setup into a profile and make it active.

        Originals are moved to backups/, then replaced by symlinks into the profile.
        """
        if self.active():
            raise DotswitchError(
                f"profile {self.active()!r} is already active; adopt is for the first, unmanaged setup. "
                "Use 'import' for additional profiles."
            )
        prof = self._create_profile(name, paths, self.config, **meta)
        # Now swap originals for links, using the same rollback machinery as `use`.
        bdir = self._new_backup_dir(f"adopt-{name}")
        ops: list[Op] = []
        for p in prof.paths:
            dest = self.config / p
            ops.append(Op("backup", dest, backup_to=bdir / p))
            ops.append(Op("link", dest, target=prof.files_dir / p))
        try:
            self._run_ops(ops)
        except BaseException:
            shutil.rmtree(prof.root, ignore_errors=True)
            raise
        self._set_active(name)
        return prof

    # ---- switching ----------------------------------------------------
    def plan(self, name: str) -> list[Op]:
        target = self.get(name)
        cur_name = self.active()
        current = self.get(cur_name) if cur_name and cur_name in self.list_profiles() else None

        for p in target.paths:
            src = target.files_dir / p
            if not (src.exists() or src.is_symlink()):
                raise DotswitchError(f"profile {name!r} declares {p!r} but {src} is missing")

        bdir = self._new_backup_dir(name)
        ops: list[Op] = []

        def clear(dest: Path, p: str) -> None:
            if dest.is_symlink():
                if self._points_into_store(dest):
                    ops.append(Op("unlink", dest, target=Path(os.readlink(dest))))
                else:
                    ops.append(Op("backup", dest, backup_to=bdir / p))
            elif dest.exists():
                ops.append(Op("backup", dest, backup_to=bdir / p))

        if current and current.name != target.name:
            for p in current.paths:
                if p not in target.paths:
                    clear(self.config / p, p)

        for p in target.paths:
            dest = self.config / p
            want = target.files_dir / p
            if dest.is_symlink() and Path(os.readlink(dest)) == want:
                continue
            clear(dest, p)
            ops.append(Op("link", dest, target=want))
        return ops

    def use(self, name: str, run_hooks: bool = True, dry_run: bool = False,
            log: Callable[[str], None] = lambda s: None) -> list[Op]:
        ops = self.plan(name)
        if dry_run:
            return ops
        run_hooks = run_hooks and not hooks_disabled()
        target = self.get(name)
        cur_name = self.active()
        current = self.get(cur_name) if cur_name and cur_name in self.list_profiles() else None
        switching = current is not None and current.name != name

        if run_hooks and switching:
            for cmd in current.stop:
                log(f"stop hook: {cmd}")
                if UNSCOPED_KILL.search(cmd):
                    log("  warning: pkill/killall match by name across ALL your sessions (including a "
                        "nested preview); prefer the shell's own stop command, e.g. 'caelestia shell -k'")
                _run_hook(cmd, wait=True, log=log)

        try:
            self._run_ops(ops)
        except BaseException:
            # Files are back as they were; bring the old shell back too.
            if run_hooks and switching:
                for cmd in current.start:
                    _run_hook(cmd, wait=False, log=log)
            raise

        self._set_active(name)

        if run_hooks:
            if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
                log("hyprctl reload")
                _run_hook("hyprctl reload", wait=True, log=log)
            if switching or ops:
                for cmd in target.start:
                    log(f"start hook: {cmd}")
                    _run_hook(cmd, wait=False, log=log)
        return ops

    def _run_ops(self, ops: list[Op]) -> None:
        done: list[Op] = []
        try:
            for i, op in enumerate(ops):
                if self.before_op:
                    self.before_op(i, op)
                if op.kind == "unlink":
                    op.dest.unlink()
                elif op.kind == "backup":
                    assert op.backup_to is not None
                    op.backup_to.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(op.dest), str(op.backup_to))
                elif op.kind == "link":
                    assert op.target is not None
                    op.dest.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(op.target, op.dest)
                else:
                    raise AssertionError(op.kind)
                done.append(op)
        except BaseException as e:
            errors = self._undo(done)
            msg = f"switch failed at step {len(done) + 1} ({e}); rolled back {len(done)} step(s)"
            if errors:
                msg += "; ROLLBACK INCOMPLETE: " + "; ".join(errors)
            raise DotswitchError(msg) from e

    @staticmethod
    def _undo(done: list[Op]) -> list[str]:
        errors = []
        for op in reversed(done):
            try:
                if op.kind == "unlink":
                    os.symlink(op.target, op.dest)
                elif op.kind == "backup":
                    shutil.move(str(op.backup_to), str(op.dest))
                elif op.kind == "link":
                    op.dest.unlink()
            except OSError as e:
                errors.append(f"{op.describe()}: {e}")
        return errors

    # ---- inspection ---------------------------------------------------
    def status(self) -> dict[str, str]:
        """Per owned path of the active profile: ok | missing | replaced | wrong-link."""
        name = self.active()
        if not name:
            return {}
        prof = self.get(name)
        out = {}
        for p in prof.paths:
            dest = self.config / p
            if dest.is_symlink():
                out[p] = "ok" if Path(os.readlink(dest)) == prof.files_dir / p else "wrong-link"
            elif dest.exists():
                out[p] = "replaced"
            else:
                out[p] = "missing"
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
