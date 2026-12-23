"""What a profile needs installed: declared packages plus programs its autostart runs."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field

from .core import Profile, missing_packages

# Shell words that are not programs to install.
_SHELL_WORDS = {"sleep", "env", "exec", "true", "false", "cd", "export", "test", "[", "echo", "printf", "sh", "bash"}


@dataclass
class Deps:
    missing_packages: list[str] = field(default_factory=list)   # declared in profile.toml, not installed
    missing_programs: list[str] = field(default_factory=list)   # run by autostart, not on PATH
    package_for: dict[str, str] = field(default_factory=dict)   # program -> package that provides it (if found)

    @property
    def to_install(self) -> list[str]:
        pkgs = list(self.missing_packages)
        for prog in self.missing_programs:
            pkg = self.package_for.get(prog)
            if pkg and pkg not in pkgs:
                pkgs.append(pkg)
        return pkgs

    @property
    def unknown(self) -> list[str]:
        return [p for p in self.missing_programs if p not in self.package_for]

    def __bool__(self) -> bool:
        return bool(self.missing_packages or self.missing_programs)


def autostart_programs(prof: Profile) -> list[str]:
    """First word of every command in the autostart list (each part of && / ; / | chains)."""
    progs: list[str] = []
    for cmd in prof.autostart:
        for words in _segments(cmd):
            while words and re.match(r"^\w+=", words[0]):  # FOO=bar cmd
                words = words[1:]
            if not words:
                continue
            w = words[0]
            if w in _SHELL_WORDS or "$" in w or w.startswith(("~", "/home/", "./")):
                continue  # scripts that ship with the dots, or shell builtins
            if w not in progs:
                progs.append(w)
    return progs


def _segments(cmd: str) -> list[list[str]]:
    """Split a shell command at && || ; | & (outside quotes) into word lists."""
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    segs: list[list[str]] = [[]]
    try:
        for tok in lex:
            if tok in ("&&", "||", ";", "|", "&", ";;"):
                segs.append([])
            else:
                segs[-1].append(tok)
    except ValueError:
        return []
    return [s for s in segs if s]


def _provider(program: str) -> str | None:
    """Best-effort package name for a missing program, without root or network."""
    if not shutil.which("pacman"):
        return None
    if program.startswith("/"):
        q = program.lstrip("/")
    else:
        q = f"usr/bin/{program}"
    try:
        r = subprocess.run(["pacman", "-F", "--machinereadable", q], capture_output=True, text=True, timeout=20)
        for line in r.stdout.splitlines():
            parts = line.split("\0")
            if len(parts) >= 2:
                return parts[1]
        name = os.path.basename(program)
        r = subprocess.run(["pacman", "-Si", name], capture_output=True, text=True, timeout=20)
        if r.returncode == 0:
            return name
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def check(prof: Profile) -> Deps:
    d = Deps(missing_packages=missing_packages(prof))
    for prog in autostart_programs(prof):
        found = os.path.exists(prog) if prog.startswith("/") else shutil.which(prog)
        if not found:
            d.missing_programs.append(prog)
            pkg = _provider(prog)
            if pkg:
                d.package_for[prog] = pkg
    return d


def install_command(pkgs: list[str]) -> list[str]:
    """paru/yay when present (AUR packages like quickshell-git), else pacman."""
    for helper in ("paru", "yay"):
        if shutil.which(helper):
            return [helper, "-S", "--needed", *pkgs]
    return ["sudo", "pacman", "-S", "--needed", *pkgs]
