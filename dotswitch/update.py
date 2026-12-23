"""Update an imported profile from its source (git repo or folder) without losing your edits.

Each imported profile keeps an untouched copy of the files as they were imported (upstream/). For every
file we compare three versions: that copy (base), the profile's current file (yours) and the new upstream
file (theirs):

    only upstream changed it  -> take upstream's        only you changed it -> keep yours
    both changed it           -> merge text files with `git merge-file` when the changes don't overlap;
                                 otherwise keep yours and save upstream's version in backups (a conflict)

The new version is built in a staging copy of the profile, then swapped in with two journaled renames,
so a crash is undone (or finished) by `dotswitch recover`. The old version stays in backups.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .core import (HOME_PREFIX, DotswitchError, Op, Profile, Store, _check_no_overlap, detect_autostart,
                   is_home_path, storage_rel, validate_rel_path, hooks_disabled)
from . import shared
from .sources import clone, detect_layout, is_git_url


@dataclass
class Change:
    path: str    # inside the profile, e.g. "hypr/hyprland.lua" or "@home/.local/state/x/f"
    action: str  # "upstream" (took upstream's) | "merged" | "conflict" (kept yours) | "added" (new path)
    detail: str = ""


@dataclass
class UpdateResult:
    changes: list[Change] = field(default_factory=list)
    kept_yours: int = 0                                     # files you changed and upstream didn't
    new_paths: list[str] = field(default_factory=list)      # upstream has them, the profile doesn't own them
    removed_paths: list[str] = field(default_factory=list)  # the profile owns them, upstream deleted them
    autostart: list[str] | None = None                      # the new autostart list, when it changed
    backup: Path | None = None                              # old version + conflicts
    applied: bool = False

    def count(self, action: str) -> int:
        return sum(1 for c in self.changes if c.action == action)


def _entry(p: Path):
    """What a file is, for comparing: None, ("link", target) or ("file", bytes)."""
    if p.is_symlink():
        return ("link", os.readlink(p))
    if p.is_file():
        return ("file", p.read_bytes())
    return None


def _files(root: Path) -> set[str]:
    """Relative paths of the files and links under root ("" when root itself is a file)."""
    if root.is_symlink() or root.is_file():
        return {""}
    if not root.is_dir():
        return set()
    out = set()
    for dirpath, dirnames, filenames in os.walk(root):
        for n in filenames + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]:
            out.add(os.path.relpath(os.path.join(dirpath, n), root))
    return out


def _same(paths: list[str], a: Path, b: Path) -> bool:
    """Do two copies (in profile layout) hold exactly the same files for these paths?"""
    for p in paths:
        ra, rb = a / storage_rel(p), b / storage_rel(p)
        fa, fb = _files(ra), _files(rb)
        if fa != fb or any(_entry(_sub(ra, rel)) != _entry(_sub(rb, rel)) for rel in fa):
            return False
    return True


def _sub(root: Path, rel: str) -> Path:
    return root / rel if rel else root


def _remove(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.is_dir():
        shutil.rmtree(p)


def _put(dst: Path, src: Path | None) -> None:
    """Make dst what src is (a copy, keeping modes and links), or remove it when src is None."""
    if os.path.lexists(dst):
        _remove(dst)
    if src is None:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        os.symlink(os.readlink(src), dst)
    elif src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst)


def _merge_text(ours: Path, base: Path, theirs: Path) -> bytes | None:
    """3-way merge of text files; None when the changes overlap (or the files aren't text)."""
    data = [p.read_bytes() for p in (ours, base, theirs)]
    if any(b"\0" in d for d in data) or not shutil.which("git"):
        return None
    r = subprocess.run(["git", "merge-file", "-p", "-q", str(ours), str(base), str(theirs)],
                       capture_output=True, timeout=30)
    return r.stdout if r.returncode == 0 else None


def _copy_paths(paths: list[str], cfg: Path, home: Path | None, out: Path) -> list[str]:
    """Copy each owned path from a source into out (profile layout). Returns the paths it doesn't have."""
    missing = []
    for p in paths:
        if is_home_path(p):
            src = home / p[len(HOME_PREFIX):] if home is not None else None
        else:
            src = cfg / p
        if src is None or not (src.exists() or src.is_symlink()):
            missing.append(p)
            continue
        dst = out / storage_rel(p)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir() and not src.is_symlink():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)
    return missing


def _layout(prof: Profile, root: Path) -> tuple[Path, Path | None]:
    """The source's config and home folders: as recorded at import, or detected again."""
    if prof.source_config:
        cfg = Path(os.path.normpath(root / prof.source_config))
        home = Path(os.path.normpath(root / prof.source_home)) if prof.source_home else None
        return cfg, home  # paths missing there are reported as deleted upstream (yours are kept)
    lay = detect_layout(root)
    return lay.config_root, lay.home_root


def merge_into(paths: list[str], base: Path, ours: Path, theirs: Path, res: UpdateResult,
               conflicts: Path) -> None:
    """Apply upstream's changes (base -> theirs) to ours, in place. Conflicting upstream files go to conflicts/."""
    for p in paths:
        s = storage_rel(p)
        b_root, o_root, t_root = base / s, ours / s, theirs / s
        if not os.path.lexists(t_root):
            res.removed_paths.append(p)  # deleted upstream: keep yours, the profile needs the path
            continue
        for rel in sorted(_files(b_root) | _files(o_root) | _files(t_root)):
            bp, op, tp = _sub(b_root, rel), _sub(o_root, rel), _sub(t_root, rel)
            name = f"{s}/{rel}" if rel else s
            B, O, T = _entry(bp), _entry(op), _entry(tp)
            if O == T:
                continue
            if O == B:  # you didn't touch it: take upstream's (new, changed or deleted)
                if op.is_dir() and not op.is_symlink():  # a folder (maybe with your files) where upstream has a file
                    _put(conflicts / (name + ".upstream"), tp if T is not None else None)
                    res.changes.append(Change(name, "conflict", "a folder is in the way of upstream's file"))
                    continue
                try:
                    _put(op, tp if T is not None else None)
                except OSError as e:  # e.g. a folder in the way of a file
                    res.changes.append(Change(name, "conflict", f"couldn't apply upstream's change: {e}"))
                    continue
                res.changes.append(Change(name, "upstream", "deleted" if T is None else "added" if B is None
                                          else "changed"))
                continue
            if T == B:  # only you changed it
                res.kept_yours += 1
                continue
            # Both changed it.
            if B is not None and O is not None and T is not None and B[0] == O[0] == T[0] == "file":
                merged = _merge_text(op, bp, tp)
                if merged is not None:
                    mode = op.stat().st_mode
                    op.write_bytes(merged)
                    os.chmod(op, mode)
                    res.changes.append(Change(name, "merged"))
                    continue
            if T is not None:
                dst = conflicts / (name + ".upstream")
                _put(dst, tp)
            why = ("you deleted it, upstream changed it" if O is None else
                   "upstream deleted it, you changed it" if T is None else "you and upstream both changed it")
            res.changes.append(Change(name, "conflict", why))


def update_profile(store: Store, name: str, dry_run: bool = False, add: list[str] | None = None,
                   run_hooks: bool = True, log: Callable[[str], None] = lambda s: None) -> UpdateResult:
    add = [validate_rel_path(p) for p in (add or [])]
    with store.lock():
        store.require_no_journal()
        prof = store.get(name)
        if not prof.source:
            raise DotswitchError(f"{name!r} wasn't imported from a repo or folder (it was adopted), so there is "
                                 "nothing to update it from")
        for p in add:
            if p in prof.paths:
                raise DotswitchError(f"{name!r} already owns {p!r}")
        _check_no_overlap(prof.paths + add)

        if store.active() == name and any(v != "ok" for v in store.status().values()):
            # An app saved over some of its links: put those files back into the profile first, so the
            # update compares against what you actually have.
            log(f"saving app changes into {name!r} first")
            store.use(name, run_hooks=False)
            prof = store.get(name)

        git = is_git_url(prof.source)
        old_clone = store.root / "sources" / name
        next_clone = store.root / "sources" / f"{name}.next"
        staging = store.profiles_dir / f".{name}.update"
        tmp = Path(tempfile.mkdtemp(prefix=".update-", dir=store.root))
        swapped = False
        try:
            # 1. The base: what the profile was imported from.
            if prof.upstream_dir.is_dir():
                base = prof.upstream_dir
            elif git and old_clone.is_dir():  # imported before upstream/ was kept: the clone is still as imported
                base = tmp / "base"
                cfg, home = _layout(prof, old_clone)
                base.mkdir()
                _copy_paths(prof.paths, cfg, home, base)
            else:
                raise DotswitchError(f"can't tell your edits in {name!r} apart from upstream's (no copy of the "
                                     "original files). Import it again under a new name instead")

            # 2. Theirs: fetch the source again.
            if git:
                log(f"fetching {prof.source}" + (f" ({prof.source_ref})" if prof.source_ref else ""))
                clone(prof.source, next_clone, prof.source_ref or None)
                src_root = next_clone
            else:
                src_root = Path(prof.source)
                if not src_root.is_dir():
                    raise DotswitchError(f"{src_root} (where {name!r} was imported from) is gone")
            cfg, home = _layout(prof, src_root)
            theirs = tmp / "theirs"
            theirs.mkdir()
            missing_new = _copy_paths(add, cfg, home, theirs)
            if missing_new:
                raise DotswitchError("not in the source: " + ", ".join(missing_new))
            _copy_paths(prof.paths, cfg, home, theirs)

            # 3. Ours, in a staging copy of the whole profile.
            if staging.exists():
                shutil.rmtree(staging)
            shutil.copytree(prof.root, staging, symlinks=True)
            # dotswitch's shared-settings loader isn't an edit of yours: merge without it, add it back after.
            shared.remove(staging / "files")
            res = UpdateResult()
            bk = store._new_backup_dir(f"update-{name}")
            conflicts = (tmp / "conflicts") if dry_run else (bk / "conflicts")
            merge_into(prof.paths, base, staging / "files", theirs, res, conflicts)
            for p in add:
                _put(staging / "files" / storage_rel(p), theirs / storage_rel(p))
                res.changes.append(Change(storage_rel(p), "added", "new path"))

            try:
                detected = detect_layout(src_root)
                owned = set(prof.paths) | set(add)
                same_root = detected.config_root == cfg
                res.new_paths = [p for p in detected.paths if p not in owned and same_root]
            except DotswitchError:
                pass

            # The autostart list follows upstream unless you edited it.
            if prof.autostart == detect_autostart(base)[0]:
                new_auto = detect_autostart(staging / "files")[0]
                if new_auto != prof.autostart:
                    res.autostart = new_auto

            if dry_run:
                return res
            if not res.changes and res.autostart is None and _same(prof.paths, base, theirs):
                return res  # nothing new upstream: leave the profile alone

            # 4. Swap it in.
            store._ensure_shared(Profile(**{**prof.__dict__, "root": staging}))
            upstream = staging / "upstream"
            if upstream.exists():
                shutil.rmtree(upstream)
            os.rename(theirs, upstream)
            new = Profile(**{**prof.__dict__, "root": staging, "paths": prof.paths + add,
                             "autostart": res.autostart if res.autostart is not None else prof.autostart})
            new.save()
            res.backup = bk
            ops = [Op("stash", prof.root, backup_to=bk / "profile"), Op("absorb", staging, target=prof.root)]
            store._journal_begin("update", name, previous=store.active(), ops=ops)
            try:
                store._run_ops(ops)
            except BaseException:
                store._journal_clear()
                raise
            store._journal_clear()
            swapped = True
            res.applied = True
            if git:
                if old_clone.exists():
                    shutil.rmtree(old_clone)
                os.rename(next_clone, old_clone)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            if not swapped:
                shutil.rmtree(staging, ignore_errors=True)
                shutil.rmtree(next_clone, ignore_errors=True)
                if not dry_run and 'bk' in locals() and bk.is_dir() and not (bk / "profile").exists():
                    shutil.rmtree(bk, ignore_errors=True)

    if run_hooks and not hooks_disabled() and store.active() == name and res.changes:
        store._reload_hyprland(log)
    return res
