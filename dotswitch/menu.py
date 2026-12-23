"""A small picker for switching profiles from a keybind: fuzzel / rofi / wofi / tofi / walker / bemenu."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess

PICKERS = [
    ("fuzzel", ["fuzzel", "--dmenu", "--prompt", "dots ❯ "]),
    ("rofi", ["rofi", "-dmenu", "-p", "dots"]),
    ("wofi", ["wofi", "--dmenu", "--prompt", "dots"]),
    ("tofi", ["tofi", "--prompt-text", "dots: "]),
    ("walker", ["walker", "--dmenu"]),
    ("bemenu", ["bemenu", "-p", "dots"]),
]
ACTIVE_MARK = "● "
OTHER_MARK = "   "


def picker_command() -> list[str] | None:
    """DOTSWITCH_MENU overrides (any dmenu-style command), else the first picker installed."""
    custom = os.environ.get("DOTSWITCH_MENU")
    if custom:
        return shlex.split(custom)
    for name, cmd in PICKERS:
        if shutil.which(name):
            return cmd
    return None


def choose(profiles: list[str], active: str | None) -> str | None:
    cmd = picker_command()
    if cmd is None:
        raise RuntimeError("no picker found: install fuzzel, rofi, wofi, tofi, walker or bemenu "
                           "(or set DOTSWITCH_MENU)")
    lines = [(ACTIVE_MARK if p == active else OTHER_MARK) + p for p in profiles]
    r = subprocess.run(cmd, input="\n".join(lines) + "\n", capture_output=True, text=True)
    picked = r.stdout.strip()
    if r.returncode != 0 or not picked:
        return None
    for mark in (ACTIVE_MARK.strip(), OTHER_MARK.strip()):
        if mark and picked.startswith(mark):
            picked = picked[len(mark):]
    picked = picked.strip()
    return picked if picked in profiles else None


def notify(summary: str, body: str = "", error: bool = False) -> None:
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "dotswitch", *(["-u", "critical"] if error else []), summary, body],
                       capture_output=True)
