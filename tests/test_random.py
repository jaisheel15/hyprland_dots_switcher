"""Randomized stress test: random switches, edits, app saves over links, crashes at random steps
(then recover or recover --finish), undo, prune, remove and import, in a throwaway home.
After every step it checks that none of your files and no profile edit was lost.

    python -m unittest tests.test_random              # fixed seeds (part of the normal run)
    DOTSWITCH_RANDOM_RUNS=500 python -m unittest tests.test_random   # more
"""
import os, sys, random, shutil, subprocess, tempfile, traceback, unittest
from pathlib import Path

from dotswitch.core import Store, DotswitchError, is_home_path
from dotswitch.update import update_profile

REPO = str(Path(__file__).resolve().parent.parent)
POOL = ["hypr", "foot", "kitty", "kdeglobals", "~/.local/state/x", "~/.icons/t"]
FILES = {"kdeglobals"}


class Run:
    def __init__(self, seed, steps):
        self.r = random.Random(seed)
        self.seed, self.steps = seed, steps
        self.tmp = tempfile.mkdtemp(prefix="dsfuzz-")
        self.home = Path(self.tmp)
        self.env = dict(os.environ, HOME=self.tmp, XDG_CONFIG_HOME=f"{self.tmp}/.config",
                        XDG_DATA_HOME=f"{self.tmp}/.local/share", DOTSWITCH_NO_DCONF="1",
                        DOTSWITCH_NO_HOOKS="1", XDG_RUNTIME_DIR=f"{self.tmp}/run", PYTHONPATH=REPO)
        for k in ("HYPRLAND_INSTANCE_SIGNATURE", "DBUS_SESSION_BUS_ADDRESS", "DOTSWITCH_HOME"):
            self.env.pop(k, None)
        os.environ.clear(); os.environ.update(self.env)
        (self.home / "run").mkdir(mode=0o700)
        (self.home / ".config").mkdir()
        self.n = 0
        self.user = set()      # markers of your own files: must never be lost
        self.latest = {}       # (profile, path) -> marker of its newest content
        self.base = {}         # (profile, path) -> marker in its clean copy (as last imported/updated)
        self.upstream = {}     # (profile, path) -> marker in its source folder now
        self.srcs = {}         # profile -> its source folder (a home-like folder)
        self.log = []
        self.replaced = set()  # app-saved since the last switch: status 'replaced' is expected
        self.s = Store()

    def mark(self):
        self.n += 1
        return f"M{self.n:05d}"

    def dest(self, p):
        return self.s.dest(p)

    def content_file(self, base: Path, p):
        return base if p in FILES else base / "f.txt"

    def write_at(self, base: Path, p, m):
        f = self.content_file(base, p)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(m)

    # ---- setup -------------------------------------------------------
    def setup(self):
        r = self.r
        mine = [p for p in POOL if r.random() < 0.7] or ["hypr"]
        for p in mine:
            m = self.mark(); self.write_at(self.dest(p), p, m); self.user.add(m)
        adopt = [p for p in mine if r.random() < 0.6] or [mine[0]]
        self.s.adopt("base", adopt)
        for p in adopt:  # adopted: now that content belongs to the profile (originals also in adopt backup)
            m = self.content_file(self.s.get("base").stored(p), p).read_text()
            self.user.discard(m); self.latest[("base", p)] = m
        for i in range(r.randint(2, 3)):
            self.new_profile(f"p{i}")

    def new_profile(self, name):
        src = self.home / "src" / name
        paths = [p for p in POOL if self.r.random() < 0.5] or ["hypr"]
        for p in paths:
            base = (src / "home" / p[2:]) if is_home_path(p) else (src / "home/.config" / p)
            self.write_at(base, p, m := self.mark())
            self.latest[(name, p)] = self.base[(name, p)] = self.upstream[(name, p)] = m
        self.srcs[name] = src / "home"
        self.s.import_profile(name, src / "home/.config", paths, source=str(src / "home"),
                              source_config=".config", source_home=".")

    def src_file(self, name, p):
        root = self.srcs[name]
        return self.content_file(root / p[2:] if is_home_path(p) else root / ".config" / p, p)

    def expect_update(self, name):
        for (n, p), up in self.upstream.items():
            if n != name or (n, p) not in self.latest:
                continue
            if self.latest[(n, p)] == self.base[(n, p)]:
                self.latest[(n, p)] = up  # you hadn't changed it: upstream's
            self.base[(n, p)] = up        # otherwise yours stays (changed by you only, or a conflict)

    # ---- actions -----------------------------------------------------
    def act(self):
        r, s = self.r, self.s
        active = s.active()
        prof = s.get(active)
        names = s.list_profiles()
        a = r.choices(["use", "crash", "edit", "appsave", "userfile", "undo", "prune", "remove", "import",
                       "upstream", "update", "crashupdate"],
                      [30, 15, 15, 10, 10, 5, 5, 3, 3, 10, 8, 4])[0]
        if a == "use":
            t = r.choice(names); self.log.append(f"use {t}"); s.use(t, run_hooks=False); self.replaced.clear()
        elif a == "crash":
            t = r.choice(names)
            ops = s.plan(t)
            if not ops:
                return
            at = f"{r.randrange(len(ops))}:{r.choice(['before', 'after'])}"
            subprocess.run([sys.executable, "-m", "dotswitch", "use", t, "--no-hooks"], env={**self.env,
                           "DOTSWITCH_TEST_CRASH": at}, capture_output=True, cwd="/")
            finish = r.random() < 0.5
            self.log.append(f"crash use {t} at {at}, recover{' --finish' if finish else ''}")
            if s.journal() is None:
                raise AssertionError("crash left no journal")
            if r.random() < 0.3:  # someone prunes first: must refuse
                try:
                    s.prune_backups(0); raise AssertionError("prune ran during an interrupted switch")
                except DotswitchError:
                    pass
            s.recover(finish=finish, run_hooks=False)
            if finish:
                self.replaced.clear()
        elif a == "edit":  # edit through the link
            p = r.choice(prof.paths); m = self.mark()
            self.log.append(f"edit {p} -> {m}")
            self.write_at(self.dest(p), p, m); self.latest[(active, p)] = m
        elif a == "appsave":  # replace the link with a real file/folder
            p = r.choice(prof.paths); m = self.mark(); d = self.dest(p)
            self.log.append(f"appsave {p} -> {m}")
            if p in FILES:
                tmp = d.with_name(d.name + ".new"); tmp.write_text(m); os.replace(tmp, d)
            else:
                if d.is_symlink():
                    d.unlink(); d.mkdir()
                (d / "f.txt").write_text(m)
            self.latest[(active, p)] = m
            self.replaced.add(p)
        elif a == "userfile":  # you create your own file where no profile is linked
            free = [p for p in POOL if p not in prof.paths and not os.path.lexists(self.dest(p))]
            if not free:
                return
            p = r.choice(free); m = self.mark()
            self.log.append(f"userfile {p} -> {m}")
            self.write_at(self.dest(p), p, m); self.user.add(m)
        elif a == "undo":
            prev = s.previous()
            if prev:
                self.log.append(f"undo -> {prev}"); s.use(prev, run_hooks=False); self.replaced.clear()
        elif a == "prune":
            k = r.randint(0, 2); self.log.append(f"prune keep {k}"); s.prune_backups(k)
        elif a == "remove":
            cand = [n for n in names if n != active]
            if len(names) > 2 and cand:
                t = r.choice(cand); self.log.append(f"remove {t}"); s.remove(t)
                for k in [k for k in self.latest if k[0] == t]:
                    del self.latest[k]
        elif a == "upstream":  # the dots author changes a file
            name = r.choice([n for n in names if n in self.srcs] or [None])
            if name is None:
                return
            p = r.choice(s.get(name).paths); m = self.mark()
            self.log.append(f"upstream {name} {p} -> {m}")
            f = self.src_file(name, p); f.parent.mkdir(parents=True, exist_ok=True); f.write_text(m)
            self.upstream[(name, p)] = m
        elif a == "update":
            name = r.choice([n for n in names if n in self.srcs] or [None])
            if name is None:
                return; self.log.append(f"update {name}")
            update_profile(s, name, run_hooks=False)
            if name == active:
                self.replaced.clear()  # it saved app changes into the profile first
            self.expect_update(name)
        elif a == "crashupdate":
            name = r.choice([n for n in names if n in self.srcs] or [None])
            if name is None:
                return
            if name == active and self.replaced:
                return  # it would repair the links first; that is covered by "update"
            at = f"{r.randrange(2)}:{r.choice(['before', 'after'])}"
            out = subprocess.run([sys.executable, "-m", "dotswitch", "update", name, "--no-hooks"], env={**self.env,
                                 "DOTSWITCH_TEST_CRASH": at}, capture_output=True, text=True, cwd="/")
            finish = r.random() < 0.5
            self.log.append(f"crash update {name} at {at}, recover{' --finish' if finish else ''}")
            if s.journal() is None and "is up to date" in out.stdout:
                return  # nothing new upstream: it changed nothing, so there was nothing to crash in
            if s.journal() is None:
                raise AssertionError(f"crashed update left no journal: {out.stdout[-300:]} {out.stderr[-500:]}")
            s.recover(finish=finish, run_hooks=False)
            if finish:
                self.expect_update(name)
        elif a == "import":
            t = f"n{self.n}"; self.log.append(f"import {t}"); self.new_profile(t)

    # ---- invariants --------------------------------------------------
    def present(self):
        out = set()
        for dp, dn, fn in os.walk(self.home):
            for f in fn:
                p = os.path.join(dp, f)
                if not os.path.islink(p):
                    try:
                        with open(p) as fh:
                            out.add(fh.read())
                    except (OSError, UnicodeDecodeError):
                        pass
        return out

    def check(self):
        s = self.s
        assert s.journal() is None, "journal left behind"
        have = self.present()
        lost_user = self.user - have
        assert not lost_user, f"YOUR files lost: {sorted(lost_user)}"
        lost = {k: m for k, m in self.latest.items() if m not in have}
        assert not lost, f"profile edits lost: {lost}"
        active = s.active()
        st = s.status()
        assert all(v == "ok" or (v == "replaced" and p in self.replaced) for p, v in st.items()), f"status not ok: {st}"
        prof = s.get(active)
        for p in prof.paths:
            got = self.content_file(self.dest(p), p).read_text()
            assert got == self.latest[(active, p)], f"{p}: shows {got}, want {self.latest[(active, p)]}"
        for p in POOL:
            d = self.dest(p)
            if p not in prof.paths and d.is_symlink():
                assert not s._points_into_store(d), f"{p} still links into a profile it doesn't belong to"
        # your own files that are set aside must come back when nothing owns them
        for d, b in s.displaced().items():
            owned = {str(self.dest(p)) for p in prof.paths}
            assert d in owned or os.path.lexists(d), f"{d} set aside but nothing owns it (in {b})"

    def go(self):
        try:
            self.setup(); self.check()
            for i in range(self.steps):
                self.act(); self.check()
            return None
        except Exception:
            return f"seed {self.seed} step {len(self.log)}: {traceback.format_exc(limit=3)}\n  last: {self.log[-6:]}"
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)




class TestRandom(unittest.TestCase):
    def test_random_sequences_lose_nothing(self):
        runs = int(os.environ.get("DOTSWITCH_RANDOM_RUNS", "12"))
        saved = os.environ.copy()
        try:
            for seed in range(runs):
                err = Run(seed, 30).go()
                self.assertIsNone(err, err)
        finally:
            os.environ.clear()
            os.environ.update(saved)
