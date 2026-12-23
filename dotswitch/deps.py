"""What a profile needs installed: declared packages, programs its autostart runs, and QML modules its
shell (quickshell, ...) imports."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field

from .core import Profile, missing_packages, storage_rel

# Shell words that are not programs to install.
_SHELL_WORDS = {"sleep", "env", "exec", "true", "false", "cd", "export", "test", "[", "echo", "printf", "sh", "bash"}


@dataclass
class Deps:
    missing_packages: list[str] = field(default_factory=list)   # declared in profile.toml, not installed
    missing_programs: list[str] = field(default_factory=list)   # run by autostart, not on PATH
    missing_qml: list[str] = field(default_factory=list)        # QML modules its shell imports, not installed
    package_for: dict[str, str] = field(default_factory=dict)   # program or module -> package (if found)

    @property
    def to_install(self) -> list[str]:
        pkgs = list(self.missing_packages)
        for prog in self.missing_programs + self.missing_qml:
            pkg = self.package_for.get(prog)
            if pkg and pkg not in pkgs:
                pkgs.append(pkg)
        return pkgs

    @property
    def unknown(self) -> list[str]:
        return [p for p in self.missing_programs + self.missing_qml if p not in self.package_for]

    def __bool__(self) -> bool:
        return bool(self.missing_packages or self.missing_programs or self.missing_qml)

    @property
    def names(self) -> list[str]:
        """Everything missing, once each: for one-line warnings."""
        return list(dict.fromkeys(self.missing_packages + self.missing_programs + self.missing_qml))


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


_QML_IMPORT = re.compile(r"^\s*import\s+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\b(?!\s*\")", re.M)


def _qml_dirs() -> list[str]:
    """Where Qt looks for installed QML modules."""
    env = os.environ.get("DOTSWITCH_QML_PATH")  # test seam
    if env is not None:
        return [d for d in env.split(":") if d]
    dirs = []
    for var in ("QML_IMPORT_PATH", "QML2_IMPORT_PATH"):
        dirs += [d for d in os.environ.get(var, "").split(":") if d]
    return dirs + ["/usr/lib/qt6/qml"]


def qml_modules(prof: Profile) -> list[str]:
    """QML modules imported by the profile's .qml files that don't come with the profile itself."""
    imported: set[str] = set()
    local: set[str] = set()
    for p in prof.paths:
        root = prof.files_dir / storage_rel(p)
        if not root.is_dir():
            continue
        for dirpath, _, files in os.walk(root):
            for f in files:
                path = os.path.join(dirpath, f)
                if f == "qmldir":  # a module the dots ship themselves
                    try:
                        with open(path, errors="replace") as fh:
                            m = re.search(r"^\s*module\s+(\S+)", fh.read(), re.M)
                    except OSError:
                        continue
                    if m:
                        local.add(m.group(1))
                elif f.endswith(".qml"):
                    try:
                        with open(path, errors="replace") as fh:
                            imported.update(_QML_IMPORT.findall(fh.read()))
                    except OSError:
                        pass
    # "qs.*" are quickshell's imports of the shell's own folders.
    return sorted(m for m in imported if m != "qs" and not m.startswith("qs.") and m not in local)


def _qml_installed(module: str) -> bool:
    rel = module.replace(".", "/")
    return any(os.path.isfile(os.path.join(d, rel, "qmldir")) for d in _qml_dirs())


def _qml_provider(module: str) -> str | None:
    """Package that installs a QML module (needs pacman's file list: 'sudo pacman -Fy')."""
    if not shutil.which("pacman"):
        return None
    try:
        r = subprocess.run(["pacman", "-F", "--machinereadable", f"usr/lib/qt6/qml/{module.replace('.', '/')}/qmldir"],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in r.stdout.splitlines():
        parts = line.split("\0")
        if len(parts) >= 2:
            return parts[1]
    return None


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
    for mod in qml_modules(prof):
        if not _qml_installed(mod):
            d.missing_qml.append(mod)
            pkg = _qml_provider(mod)
            if pkg:
                d.package_for[mod] = pkg
    return d


def install_command(pkgs: list[str]) -> list[str]:
    """paru/yay when present (AUR packages like quickshell-git), else pacman."""
    for helper in ("paru", "yay"):
        if shutil.which(helper):
            return [helper, "-S", "--needed", *pkgs]
    return ["sudo", "pacman", "-S", "--needed", *pkgs]
