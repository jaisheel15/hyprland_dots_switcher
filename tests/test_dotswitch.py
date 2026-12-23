"""Tests run against a throwaway fake $HOME. They never touch your real ~/.config.

Run:  python -m unittest -v           (local, fake HOME in /tmp)
      ./scripts/test-docker.sh        (same tests inside an Arch container)
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from dotswitch.core import DotswitchError, Store

REPO = Path(__file__).resolve().parent.parent
REAL_HOME = Path(os.path.expanduser("~")).resolve()


def snapshot(root: Path) -> dict:
    """Everything under root: links (with targets), dirs, files (with content)."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for n in dirnames + filenames:
            p = Path(dirpath) / n
            rel = str(p.relative_to(root))
            if p.is_symlink():
                out[rel] = ("link", os.readlink(p))
            elif p.is_dir():
                out[rel] = ("dir",)
            else:
                out[rel] = ("file", p.read_bytes())
    return out


def write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


class FakeHome(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dotswitch-test-")
        self.home = Path(self._tmp.name).resolve()
        # Hard safety guard: never operate on the real home directory.
        assert not str(self.home).startswith(str(REAL_HOME) + "/.config"), self.home
        self.config = self.home / ".config"
        self.data = self.home / ".local" / "share"
        self._old_env = os.environ.copy()
        os.environ.update(
            HOME=str(self.home),
            XDG_CONFIG_HOME=str(self.config),
            XDG_DATA_HOME=str(self.data),
        )
        os.environ.pop("DOTSWITCH_HOME", None)
        os.environ.pop("DOTSWITCH_NO_HOOKS", None)
        os.environ.pop("HYPRLAND_INSTANCE_SIGNATURE", None)  # never reload a real Hyprland
        # Own runtime dir: quickshell/hyprctl lookups must never see the real session.
        (self.home / "run").mkdir(mode=0o700)
        os.environ["XDG_RUNTIME_DIR"] = str(self.home / "run")

        # A fake Caelestia-style setup, plus a dir we never manage.
        write(self.config / "hypr" / "hyprland.lua", "-- caelestia hypr\n")
        write(self.config / "hypr" / "scheme" / "current.lua", "-- colours\n")
        write(self.config / "caelestia" / "shell.json", '{"bar": true}\n')
        write(self.config / "foot" / "foot.ini", "font=caelestia\n")
        write(self.config / "fish" / "config.fish", "# unmanaged\n")
        os.symlink("scheme/current.lua", self.config / "hypr" / "theme.lua")  # relative link inside a profile

        # Another set of dots, as if cloned from git.
        self.other_src = self.home / "src" / "otherdots" / ".config"
        write(self.other_src / "hypr" / "hyprland.lua", "-- other hypr\n")
        write(self.other_src / "waybar" / "config.jsonc", "{}\n")
        write(self.other_src / "kitty" / "kitty.conf", "font_size 11\n")

        self.store = Store()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def setup_two(self):
        self.store.adopt("caelestia", ["hypr", "caelestia", "foot"])
        self.store.import_profile("other", self.other_src, ["hypr", "waybar", "kitty"])


class TestAdopt(FakeHome):
    def test_adopt_links_and_backs_up(self):
        before = snapshot(self.config)
        self.store.adopt("caelestia", ["hypr", "caelestia", "foot"])
        files = self.data / "dotswitch" / "profiles" / "caelestia" / "files"
        for p in ("hypr", "caelestia", "foot"):
            self.assertTrue((self.config / p).is_symlink())
            self.assertEqual(Path(os.readlink(self.config / p)), files / p)
        # Content seen through the links is unchanged, including inner symlinks.
        self.assertEqual((self.config / "hypr" / "hyprland.lua").read_text(), "-- caelestia hypr\n")
        self.assertEqual(os.readlink(self.config / "hypr" / "theme.lua"), "scheme/current.lua")
        self.assertEqual((self.config / "fish" / "config.fish").read_text(), "# unmanaged\n")
        self.assertEqual(self.store.active(), "caelestia")
        self.assertEqual(self.store.status(), {"hypr": "ok", "caelestia": "ok", "foot": "ok"})
        # Originals are kept in a backup, byte for byte.
        (bdir,) = (self.data / "dotswitch" / "backups").iterdir()
        backed = snapshot(bdir)
        for k, v in before.items():
            if k.split("/")[0] in ("hypr", "caelestia", "foot"):
                self.assertEqual(backed[k], v, k)

    def test_adopt_rejects_bad_input(self):
        before = snapshot(self.config)
        for paths in (["nope"], ["../etc"], ["/etc"], ["hypr", "hypr/scheme"], []):
            with self.assertRaises(DotswitchError, msg=paths):
                self.store.adopt("x", paths)
        with self.assertRaises(DotswitchError):
            self.store.adopt("bad/name", ["hypr"])
        self.assertEqual(snapshot(self.config), before)
        self.assertEqual(self.store.list_profiles(), [])

    def test_adopt_twice_refused(self):
        self.store.adopt("caelestia", ["hypr"])
        with self.assertRaises(DotswitchError):
            self.store.adopt("again", ["foot"])

    def test_adopt_failure_rolls_back(self):
        before = snapshot(self.config)

        def boom(i, op):
            if i == 3:
                raise OSError("simulated crash")

        self.store.before_op = boom
        with self.assertRaises(DotswitchError):
            self.store.adopt("caelestia", ["hypr", "caelestia", "foot"])
        self.assertEqual(snapshot(self.config), before)
        self.assertIsNone(self.store.active())
        self.assertEqual(self.store.list_profiles(), [])


class TestSwitch(FakeHome):
    def test_import_does_not_touch_config(self):
        before = snapshot(self.config)
        self.store.import_profile("other", self.other_src, ["hypr", "waybar", "kitty"])
        self.assertEqual(snapshot(self.config), before)
        self.assertIsNone(self.store.active())

    def test_switch_and_back(self):
        self.setup_two()
        self.store.use("other", run_hooks=False)
        self.assertEqual(self.store.active(), "other")
        self.assertEqual((self.config / "hypr" / "hyprland.lua").read_text(), "-- other hypr\n")
        self.assertTrue((self.config / "waybar" / "config.jsonc").exists())
        self.assertFalse((self.config / "caelestia").exists())  # not owned by "other"
        self.assertFalse((self.config / "foot").exists())
        self.assertEqual((self.config / "fish" / "config.fish").read_text(), "# unmanaged\n")

        # Edit while on "other": it must persist in that profile.
        write(self.config / "kitty" / "kitty.conf", "font_size 14\n")

        self.store.use("caelestia", run_hooks=False)
        self.assertEqual((self.config / "hypr" / "hyprland.lua").read_text(), "-- caelestia hypr\n")
        self.assertEqual((self.config / "caelestia" / "shell.json").read_text(), '{"bar": true}\n')
        self.assertFalse((self.config / "waybar").exists())
        self.assertFalse((self.config / "kitty").exists())

        self.store.use("other", run_hooks=False)
        self.assertEqual((self.config / "kitty" / "kitty.conf").read_text(), "font_size 14\n")

    def test_unmanaged_dir_in_the_way_is_backed_up(self):
        self.setup_two()
        write(self.config / "kitty" / "kitty.conf", "my own kitty\n")  # user's real dir, not in any profile
        self.store.use("other", run_hooks=False)
        self.assertEqual((self.config / "kitty" / "kitty.conf").read_text(), "font_size 11\n")
        found = list((self.data / "dotswitch" / "backups").glob("*-other/kitty/kitty.conf"))
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].read_text(), "my own kitty\n")

    def test_crash_at_every_step_rolls_back(self):
        self.setup_two()
        n_ops = len(self.store.plan("other"))
        self.assertGreater(n_ops, 3)
        for fail_at in range(n_ops):
            with self.subTest(fail_at=fail_at):
                cfg_before = snapshot(self.config)
                profiles_before = snapshot(self.store.profiles_dir)

                def boom(i, op, fail_at=fail_at):
                    if i == fail_at:
                        raise OSError("simulated crash")

                self.store.before_op = boom
                with self.assertRaises(DotswitchError):
                    self.store.use("other", run_hooks=False)
                self.store.before_op = None
                self.assertEqual(snapshot(self.config), cfg_before)
                self.assertEqual(snapshot(self.store.profiles_dir), profiles_before)
                self.assertEqual(self.store.active(), "caelestia")
        # And it still works afterwards.
        self.store.use("other", run_hooks=False)
        self.assertEqual(self.store.active(), "other")

    def test_dry_run_changes_nothing(self):
        self.setup_two()
        before = snapshot(self.home)
        ops = self.store.use("other", dry_run=True)
        self.assertTrue(ops)
        self.assertEqual(snapshot(self.home), before)

    def test_use_active_is_noop(self):
        self.setup_two()
        self.assertEqual(self.store.use("caelestia", run_hooks=False), [])

    def test_status_detects_tampering(self):
        self.store.adopt("caelestia", ["hypr", "caelestia", "foot"])
        (self.config / "foot").unlink()
        write(self.config / "foot" / "foot.ini", "someone replaced me\n")
        (self.config / "caelestia").unlink()
        self.assertEqual(self.store.status(), {"hypr": "ok", "caelestia": "missing", "foot": "replaced"})

    def test_unknown_profile(self):
        with self.assertRaises(DotswitchError):
            self.store.use("ghost")


class TestHooks(FakeHome):
    def _wait_for(self, p: Path, timeout=5.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if p.exists():
                return True
            time.sleep(0.05)
        return False

    def test_hooks_run_on_switch(self):
        marks = self.home / "marks"
        marks.mkdir()
        self.store.adopt("caelestia", ["hypr"], stop=[f"touch {marks}/caelestia-stopped"],
                         start=[f"touch {marks}/caelestia-started"])
        self.store.import_profile("other", self.other_src, ["hypr"], start=[f"touch {marks}/other-started"])
        self.store.use("other")
        self.assertTrue((marks / "caelestia-stopped").exists())  # stop hooks are synchronous
        self.assertTrue(self._wait_for(marks / "other-started"))
        self.assertFalse((marks / "caelestia-started").exists())

    def test_leaving_profile_stops_its_quickshells_only(self):
        import dotswitch.core as core
        self.setup_two()
        killed = []
        fake = [
            {"id": "a", "pid": 11, "config_path": str(self.config / "caelestia" / "shell.qml")},   # in old profile
            {"id": "b", "pid": 12, "config_path": str(self.config / "hypr" / "x" / "welcome.qml")},  # in old profile
            {"id": "c", "pid": 13, "config_path": "/etc/xdg/quickshell/caelestia/shell.qml"},       # system config
            {"id": "d", "pid": 14, "config_path": str(self.home / "elsewhere" / "shell.qml")},      # unrelated
        ]
        orig = core._quickshell_instances, core._kill_quickshell
        core._quickshell_instances = lambda: fake
        core._kill_quickshell = killed.append
        try:
            self.store.use("other")
        finally:
            core._quickshell_instances, core._kill_quickshell = orig
        self.assertEqual(sorted(killed), [11, 12])

    def test_env_disables_hooks(self):
        marks = self.home / "marks"
        marks.mkdir()
        self.store.adopt("caelestia", ["hypr"], stop=[f"touch {marks}/stopped"])
        self.store.import_profile("other", self.other_src, ["hypr"], start=[f"touch {marks}/started"])
        os.environ["DOTSWITCH_NO_HOOKS"] = "1"
        self.store.use("other")
        time.sleep(0.3)
        self.assertEqual(list(marks.iterdir()), [])


class TestCLI(FakeHome):
    def run_cli(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "dotswitch", *args], cwd=REPO,
                              capture_output=True, text=True, env=os.environ.copy())

    def test_cli_flow(self):
        r = self.run_cli("adopt", "caelestia", "hypr", "caelestia", "foot", "--package", "definitely-not-a-pkg")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_cli("import", "other", str(self.other_src), "hypr", "waybar", "kitty")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_cli("list")
        self.assertEqual(r.stdout.split("\n")[:2], ["* caelestia", "  other"])
        r = self.run_cli("use", "other", "--dry-run")
        self.assertIn("would link", r.stdout)
        self.assertEqual(self.store.active(), "caelestia")
        r = self.run_cli("use", "other", "--no-hooks")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.run_cli("current").stdout.strip(), "other")
        self.assertEqual(self.run_cli("status").returncode, 0)
        r = self.run_cli("use", "caelestia", "--no-hooks")
        if Path("/usr/bin/pacman").exists():
            self.assertIn("missing packages: definitely-not-a-pkg", r.stderr)
        r = self.run_cli("use", "ghost")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no such profile", r.stderr)


if __name__ == "__main__":
    unittest.main()


class TestCrashRecovery(FakeHome):
    """Kill the real CLI process with SIGKILL mid-switch (like a power cut), then recover."""

    def cli(self, *args, crash: str | None = None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["DOTSWITCH_NO_HOOKS"] = "1"
        if crash:
            env["DOTSWITCH_TEST_CRASH"] = crash
        return subprocess.run([sys.executable, "-m", "dotswitch", *args], cwd=REPO,
                              capture_output=True, text=True, env=env)

    def state(self):
        return snapshot(self.config), snapshot(self.store.profiles_dir), self.store.active()

    def assert_interrupted(self):
        self.assertIsNotNone(self.store.journal())
        r = self.cli("use", "caelestia")
        self.assertEqual(r.returncode, 1)
        self.assertIn("interrupted", r.stderr)
        self.assertEqual(self.cli("status").returncode, 2)

    def crash_points(self, n_ops):
        return [f"{i}:{w}" for i in range(n_ops) for w in ("before", "after")]

    def test_use_crash_then_undo(self):
        self.setup_two()
        before = self.state()
        for point in self.crash_points(len(self.store.plan("other"))):
            with self.subTest(point=point):
                r = self.cli("use", "other", crash=point)
                self.assertEqual(r.returncode, -9, r.stderr)
                self.assert_interrupted()
                r = self.cli("recover")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIsNone(self.store.journal())
                self.assertEqual(self.state(), before)

    def test_use_crash_then_finish(self):
        self.setup_two()
        before = self.state()
        for point in self.crash_points(len(self.store.plan("other"))):
            with self.subTest(point=point):
                r = self.cli("use", "other", crash=point)
                self.assertEqual(r.returncode, -9, r.stderr)
                self.assert_interrupted()
                r = self.cli("recover", "--finish")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.store.active(), "other")
                self.assertEqual(self.store.status(), {"hypr": "ok", "waybar": "ok", "kitty": "ok"})
                self.assertFalse(os.path.lexists(self.config / "caelestia"))
                # A clean switch back must land exactly where we started.
                self.assertEqual(self.cli("use", "caelestia").returncode, 0)
                self.assertEqual(self.state(), before)

    def test_adopt_crash_then_undo_or_finish(self):
        pristine = self.state()
        n_ops = 2 * 3  # backup + link per path
        for point in ["copy"] + self.crash_points(n_ops):
            for finish in (False, True):
                with self.subTest(point=point, finish=finish):
                    r = self.cli("adopt", "caelestia", "hypr", "caelestia", "foot", crash=point)
                    self.assertEqual(r.returncode, -9, r.stderr)
                    self.assert_interrupted()
                    if finish and point == "copy":
                        r = self.cli("recover", "--finish")
                        self.assertEqual(r.returncode, 1)  # profile copy never finished: only undo is allowed
                        self.assertIn("can only be undone", r.stderr)
                    if finish and point != "copy":
                        r = self.cli("recover", "--finish")
                        self.assertEqual(r.returncode, 0, r.stderr)
                        self.assertEqual(self.store.status(), {"hypr": "ok", "caelestia": "ok", "foot": "ok"})
                        self.assertEqual((self.config / "hypr" / "hyprland.lua").read_text(), "-- caelestia hypr\n")
                        self._unadopt()
                    else:
                        r = self.cli("recover")
                        self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(self.state(), pristine)

    def _unadopt(self):
        """Test helper: put the adopted originals back so the next subtest starts clean."""
        import shutil
        for p in ("hypr", "caelestia", "foot"):
            (self.config / p).unlink()
            shutil.copytree(self.store.profiles_dir / "caelestia" / "files" / p, self.config / p, symlinks=True)
        shutil.rmtree(self.store.profiles_dir / "caelestia")
        self.store.state_file.unlink()

    def test_recover_with_nothing_to_do(self):
        r = self.cli("recover")
        self.assertEqual(r.returncode, 1)
        self.assertIn("nothing to recover", r.stderr)


class TestWarnings(FakeHome):
    def test_conf_only_hypr_warns(self):
        src = self.home / "src" / "classic" / ".config"
        write(src / "hypr" / "hyprland.conf", "general {\n}\n")
        r = subprocess.run([sys.executable, "-m", "dotswitch", "import", "classic", str(src), "hypr"],
                           cwd=REPO, capture_output=True, text=True, env=os.environ.copy())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("only reads the Lua config", r.stderr)
        r = subprocess.run([sys.executable, "-m", "dotswitch", "import", "lua", str(self.other_src), "hypr"],
                           cwd=REPO, capture_output=True, text=True, env=os.environ.copy())
        self.assertNotIn("warning", r.stderr)

    def test_empty_submodule_warns(self):
        repo = self.home / "src" / "subdots"
        write(repo / ".gitmodules", '[submodule "x"]\n\tpath = dots/.config/qs/shapes\n\turl = https://example.invalid/x.git\n')
        write(repo / "dots" / ".config" / "qs" / "shell.qml", "")
        (repo / "dots" / ".config" / "qs" / "shapes").mkdir()
        src = repo / "dots" / ".config"
        r = subprocess.run([sys.executable, "-m", "dotswitch", "import", "sub", str(src), "qs"],
                           cwd=REPO, capture_output=True, text=True, env=os.environ.copy())
        self.assertIn("submodule", r.stderr)
        write(repo / "dots" / ".config" / "qs" / "shapes" / "a.js", "")
        r = subprocess.run([sys.executable, "-m", "dotswitch", "import", "sub2", str(src), "qs"],
                           cwd=REPO, capture_output=True, text=True, env=os.environ.copy())
        self.assertNotIn("submodule", r.stderr)


class TestAutostart(FakeHome):
    def setUp(self):
        super().setUp()
        import uuid
        self.sid = f"dstest-{uuid.uuid4().hex[:8]}"
        os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = self.sid  # fake session; hyprctl can't reach it (own runtime dir)
        self.spawned: list[subprocess.Popen] = []

    def tearDown(self):
        import dotswitch.core as core
        for pid, argv, env in core._own_processes():
            if self.sid in env.get("DOTSWITCH_OWNER", "") or env.get("HYPRLAND_INSTANCE_SIGNATURE") == self.sid:
                core._signal(pid, 9)
        for p in self.spawned:
            p.kill()
            p.wait()
        super().tearDown()

    def spawn(self, argv, session=None, owner=None):
        env = os.environ.copy()
        env["HYPRLAND_INSTANCE_SIGNATURE"] = session or self.sid
        env.pop("DOTSWITCH_OWNER", None)
        if owner:
            env["DOTSWITCH_OWNER"] = owner
        p = subprocess.Popen(argv, env=env)
        self.spawned.append(p)
        return p

    def tagged(self, profile, argv):
        import dotswitch.core as core
        want = f"{profile}@{self.sid}"
        return [pid for pid, a, env in core._own_processes() if env.get("DOTSWITCH_OWNER") == want and a == argv]

    def wait_for(self, fn, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end:
            if fn():
                return True
            time.sleep(0.05)
        return False

    def test_detect_from_lua(self):
        from dotswitch.core import detect_autostart
        write(self.home / "p" / "hypr" / "hyprland" / "execs.lua", """
local vars = require("variables")
hl.on("hyprland.start", function()
    hl.exec_cmd("wl-paste --type text --watch cliphist store")
    --hl.exec_cmd("commented-out")
    if vars.x then
        hl.exec_cmd('single "quoted"')
    end
    hl.exec_cmd("hyprctl setcursor " .. vars.cursor)
    hl.exec_cmd("sleep 1 && gammastep") -- trailing comment
end)
hl.bind("SUPER + T", hl.dsp.exec_cmd("foot"))
hl.exec_cmd("outside-the-start-block")
""")
        cmds, skipped = detect_autostart(self.home / "p")
        self.assertEqual(cmds, ["wl-paste --type text --watch cliphist store", 'single "quoted"', "sleep 1 && gammastep"])
        self.assertEqual(len(skipped), 1)
        self.assertIn("setcursor", skipped[0])

    def test_switch_stops_old_and_starts_new(self):
        self.store.adopt("caelestia", ["hypr"], autostart=["sleep 4242", "sleep 1 && sleep 4243"])
        self.store.import_profile("other", self.other_src, ["hypr"], autostart=["sleep 4244"])
        # What Hyprland itself started at login (untagged), plus decoys that must survive.
        login_a = self.spawn(["sleep", "4242"])
        login_b = self.spawn(["sleep", "4243"])
        other_session = self.spawn(["sleep", "4242"], session="some-other-session")
        unrelated = self.spawn(["sleep", "4245"])
        foreign_tag = self.spawn(["sleep", "4246"], owner=f"caelestia@some-other-session")

        self.store.use("other")
        self.assertTrue(self.wait_for(lambda: login_a.poll() is not None and login_b.poll() is not None))
        for p in (other_session, unrelated, foreign_tag):
            self.assertIsNone(p.poll(), p.args)
        self.assertTrue(self.wait_for(lambda: self.tagged("other", ["sleep", "4244"])))

        self.store.use("caelestia")
        self.assertTrue(self.wait_for(lambda: not self.tagged("other", ["sleep", "4244"])))
        self.assertTrue(self.wait_for(lambda: self.tagged("caelestia", ["sleep", "4242"])))
        self.assertTrue(self.wait_for(lambda: self.tagged("caelestia", ["sleep", "4243"]), timeout=6))

        # And the tagged ones it started are stopped again when leaving.
        self.store.use("other")
        self.assertTrue(self.wait_for(lambda: not self.tagged("caelestia", ["sleep", "4242"])))

    def test_never_kills_its_own_parent(self):
        self.store.adopt("caelestia", ["hypr"], autostart=["sleep 4247"])
        self.store.import_profile("other", self.other_src, ["hypr"], autostart=[])
        env = os.environ.copy()
        env["DOTSWITCH_OWNER"] = f"caelestia@{self.sid}"  # e.g. a terminal that caelestia's autostart opened
        r = subprocess.run(["sh", "-c", f"{sys.executable} -m dotswitch use other --no-hooks; "
                                        f"{sys.executable} -m dotswitch use caelestia; "
                                        f"{sys.executable} -m dotswitch use other; echo parent-survived"],
                           cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
        self.assertIn("parent-survived", r.stdout, r.stderr)
