"""Hyprland settings shared by every profile: one file of yours, loaded at the end of each profile's hyprland.lua.

The loader is a marked block that dotswitch adds to (and removes from) the profiles' own hyprland.lua. It loads
the file only if it exists, so deleting the file never breaks a setup. The dofile("...") call is written out
literally so tools like HyprMod see that the file is already loaded.
"""
from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

BEGIN = "-- >>> dotswitch shared settings"
END = "-- <<< dotswitch shared settings"
_BLOCK = re.compile(r"\n*" + re.escape(BEGIN) + r".*?" + re.escape(END) + r"[^\n]*\n?", re.S)

TEMPLATE = """\
-- Your Hyprland settings, shared by every dotswitch setup: monitors, input, cursor, your own keybinds...
-- Each setup loads this file at the end of its hyprland.lua, so what you set here wins over its defaults.
-- Keep setup-specific things (binds that open one shell's launcher, its colours) in that setup's config.
-- After editing: hyprctl reload. HyprMod can manage this file too: point its config file here.
--
-- Examples:
-- hl.monitor({ output = "eDP-1", mode = "2880x1800@90", position = "0x0", scale = 1.6 })
-- hl.bind("SUPER + B", hl.dsp.exec_cmd("firefox"))
"""


def shared_file(config: Path) -> Path:
    return config / "dotswitch" / "hyprland.lua"


def entry(files_dir: Path) -> Path | None:
    """The profile's Hyprland entry point, if it has a Lua one dotswitch can edit."""
    p = files_dir / "hypr" / "hyprland.lua"
    return p if p.is_file() and not p.is_symlink() else None


def _lua_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def block(shared: Path) -> str:
    q = _lua_str(str(shared))
    return (f"{BEGIN} (added by dotswitch: loads {shared}; 'dotswitch shared off' removes it)\n"
            f"do local f = io.open({q}) if f then f:close() dofile({q}) end end\n"
            f"{END}\n")


def strip(text: str) -> str:
    """The text without dotswitch's block (as it was before the block was added)."""
    return _BLOCK.sub("\n", text).rstrip("\n") + "\n" if BEGIN in text else text


def has_block(text: str) -> bool:
    return BEGIN in text


def _write(p: Path, text: str) -> None:
    mode = p.stat().st_mode
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".dotswitch-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode & 0o7777)
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def add(files_dir: Path, shared: Path) -> bool:
    """Make the profile load the shared file (last). True if the file changed."""
    p = entry(files_dir)
    if p is None:
        return False
    old = p.read_text()
    new = strip(old).rstrip("\n") + "\n\n" + block(shared)
    if new == old:
        return False
    _write(p, new)
    return True


def remove(files_dir: Path) -> bool:
    p = entry(files_dir)
    if p is None:
        return False
    old = p.read_text()
    if not has_block(old):
        return False
    _write(p, strip(old))
    return True


def loads_it(files_dir: Path) -> bool | None:
    """True/False whether the profile loads the shared file; None if it has no Lua hyprland.lua."""
    p = entry(files_dir)
    return None if p is None else has_block(p.read_text())
