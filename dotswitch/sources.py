"""Getting dotfiles from somewhere: git clones and working out a repo's layout.

Repos are laid out in a few common ways:
    dots/.config/hypr, dots/.local/...      (end-4: a mini home folder)
    .config/hypr, .local/...                 (a home folder at the repo root)
    config/hypr                              (JaKooLit-style: a config folder, no home)
    hypr/                                    (Caelestia-style: config dirs at the repo root)
We find the Hyprland folder, take its parent as the config root, and its grandparent as the
home root when the config root is called ".config".
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .core import HOME_PREFIX, DotswitchError

# Never owned: VCS and repo furniture.
_ALWAYS_SKIP = re.compile(r"^(\.git.*|\.github|\.gitlab.*|\.direnv|node_modules|__pycache__)$", re.I)
# At a repo root that doubles as the config root, also skip docs/assets/installers.
_REPO_JUNK = re.compile(
    r"^(readme.*|license.*|licence.*|copying|changelog.*|contributing.*|code_of_conduct.*|security.*|"
    r"docs?|assets?|screenshots?|previews?|images?|media|install.*|setup.*|uninstall.*|update.*|"
    r"makefile|justfile|flake\.(nix|lock)|default\.nix|shell\.nix|pkgbuild|.*\.md|.*\.txt|.*\.sh|.*\.fish|"
    r".*\.py|.*\.json|.*\.ya?ml|.*\.toml|.*\.png|.*\.jpe?g|.*\.gif|.*\.webp|\..*)$", re.I)
# Shared folders in ~/.local/share: own the entries inside, not the whole folder.
_SHARED = {"fonts", "icons", "themes", "applications", "color-schemes", "konsole", "kxmlgui5", "sounds",
           "backgrounds", "wallpapers", "plasma", "kio", "dbus-1", "systemd"}
_INSTALLERS = re.compile(r"^(install.*|setup.*|.*\.install|bootstrap.*)$", re.I)


@dataclass
class Layout:
    root: Path
    config_root: Path
    home_root: Path | None
    paths: list[str]
    notes: list[str] = field(default_factory=list)


def _find_hypr(root: Path) -> list[Path]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not _ALWAYS_SKIP.match(d))
        if Path(dirpath).name == "hypr" and ({"hyprland.lua", "hyprland.conf"} & set(filenames)):
            found.append(Path(dirpath))
            dirnames[:] = []
    return sorted(found, key=lambda p: (len(p.relative_to(root).parts), str(p)))


def detect_layout(root: Path) -> Layout:
    root = Path(os.path.abspath(root))
    candidates = _find_hypr(root)
    if not candidates:
        raise DotswitchError(f"no hypr/ folder with hyprland.lua or hyprland.conf found under {root}")
    hypr = candidates[0]
    config_root = hypr.parent
    home_root = config_root.parent if config_root.name == ".config" else None
    notes = []
    if len(candidates) > 1:
        notes.append("several hypr/ folders found; using " + str(hypr.relative_to(root)) + " (others: "
                     + ", ".join(str(c.relative_to(root)) for c in candidates[1:4]) + ")")

    at_repo_root = config_root == root
    paths = []
    for e in sorted(config_root.iterdir(), key=lambda p: p.name):
        if _ALWAYS_SKIP.match(e.name) or (at_repo_root and (_REPO_JUNK.match(e.name) or not e.is_dir())):
            continue
        paths.append(e.name)

    if home_root is not None:
        for e in sorted(home_root.iterdir(), key=lambda p: p.name):
            if e.name in (".config", ".local") or _ALWAYS_SKIP.match(e.name) or not e.name.startswith("."):
                continue
            paths.append(HOME_PREFIX + e.name)
        local = home_root / ".local"
        if local.is_dir():
            for sub in sorted(local.iterdir(), key=lambda p: p.name):
                if not sub.is_dir():
                    continue
                for e in sorted(sub.iterdir(), key=lambda p: p.name):
                    rel = f".local/{sub.name}/{e.name}"
                    if sub.name == "share" and e.name in _SHARED and e.is_dir():
                        paths += [f"{HOME_PREFIX}{rel}/{x.name}" for x in sorted(e.iterdir(), key=lambda p: p.name)]
                    else:
                        paths.append(HOME_PREFIX + rel)

    installers = [e.name for e in root.iterdir() if e.is_file() and _INSTALLERS.match(e.name)]
    if installers:
        notes.append(f"this repo has an installer ({', '.join(sorted(installers))}). dotswitch never runs it; "
                     "it may install packages or set things up (venvs, services) that the profile needs")
    return Layout(root=root, config_root=config_root, home_root=home_root, paths=paths, notes=notes)


def is_git_url(s: str) -> bool:
    return bool(re.match(r"^(https?://|git@|ssh://|git://|file://)", s)) or s.endswith(".git")


def clone(url: str, dest: Path, ref: str | None = None) -> None:
    """Shallow clone with submodules into dest (replaced if it exists)."""
    if not shutil.which("git"):
        raise DotswitchError("git is not installed")
    tmp = dest.with_name(dest.name + ".cloning")
    if tmp.exists():
        shutil.rmtree(tmp)
    cmd = ["git", "clone", "--depth", "1", "--recurse-submodules", "--shallow-submodules"]
    if ref:
        cmd += ["--branch", ref]
    try:
        r = subprocess.run(cmd + ["--", url, str(tmp)], capture_output=True, text=True)
    except BaseException:  # Ctrl+C: don't leave a half-downloaded copy behind
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    if r.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise DotswitchError(f"git clone failed: {r.stderr.strip()[-400:]}")
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.rename(tmp, dest)
