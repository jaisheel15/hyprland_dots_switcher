"""Tests run against a throwaway fake $HOME. They never touch your real ~/.config.

Run:  python -m unittest -v           (local, fake HOME in /tmp)
      ./scripts/test-docker.sh        (same tests inside an Arch container)
"""

from __future__ import annotations

import os
import shutil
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
        # Never reach the real session bus: dconf writes there would change your real theme.
        os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
        os.environ["DOTSWITCH_NO_DCONF"] = "1"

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
            self.assertIn("aren't installed: definitely-not-a-pkg", r.stderr)
        r = self.run_cli("use", "ghost")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no profile named", r.stderr)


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

    def test_login_programs_not_started_by_hyprland_survive(self):
        # Your own nm-applet, started by systemd's XDG autostart, while the setup you leave also lists it.
        def _cgroup(pid):
            try:
                return next((l[3:].strip() for l in open(f"/proc/{pid}/cgroup") if l.startswith("0::")), None)
            except OSError:
                return None
        if _cgroup(os.getpid()) in (None, "/") or _cgroup(os.getpid()) == _cgroup(1):
            self.skipTest("no distinct cgroups here")
        self.store.adopt("caelestia", ["hypr"], autostart=["sleep 4280"])
        self.store.import_profile("other", self.other_src, ["hypr"], autostart=[])
        lock = self.home / "run" / "hypr" / self.sid / "hyprland.lock"
        write(lock, "1\nwayland-1\n")  # "Hyprland" lives in another cgroup than this process's children
        systemd_started = self.spawn(["sleep", "4280"])
        # Started by systemd after a setup leaked its tag (dbus-update-activation-environment --all).
        leaked_tag = self.spawn(["sleep", "4281"], owner=f"caelestia@{self.sid}")
        self.store.use("other")
        time.sleep(0.5)
        self.assertIsNone(systemd_started.poll(), "stopped a program Hyprland didn't start")
        self.assertIsNone(leaked_tag.poll(), "stopped a systemd program that only inherited the tag")
        self.store.use("caelestia")
        write(lock, f"{os.getpid()}\nwayland-1\n")  # now "Hyprland" shares its cgroup: it started it
        hyprland_started = self.spawn(["sleep", "4280"])
        shell_helper = self.spawn(["sleep", "4282"], owner=f"caelestia@{self.sid}")
        self._windows([])  # Hyprland can be asked about windows: unlisted helpers of the shell go too
        self.store.use("other")
        self.assertTrue(self.wait_for(lambda: hyprland_started.poll() is not None))
        self.assertTrue(self.wait_for(lambda: shell_helper.poll() is not None))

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


    def _windows(self, pids):
        import dotswitch.core as core
        old = core._window_pids
        core._window_pids = lambda: set(pids)
        self.addCleanup(setattr, core, "_window_pids", old)

    def test_open_apps_are_never_stopped(self):
        # Apps opened from the profile's launcher inherit its tag; an autostart "kitty" matches your own kitty.
        self.store.adopt("caelestia", ["hypr"], autostart=["sleep 4260"])
        self.store.import_profile("other", self.other_src, ["hypr"], autostart=[])
        tag = f"caelestia@{self.sid}"
        window_app = self.spawn(["sleep", "4261"], owner=tag)                    # e.g. firefox from the launcher
        terminal = self.spawn(["sh", "-c", "sleep 4262; :"], owner=tag)          # a terminal...
        self.assertTrue(self.wait_for(lambda: any(a == ["sleep", "4262"] for _, a, _ in __import__(
            "dotswitch.core", fromlist=["x"])._own_processes())))
        own_same_name = self.spawn(["sleep", "4260"])                            # your own copy, with a window
        helper = self.spawn(["sleep", "4263"], owner=tag)                        # a background helper of the shell
        self._windows([window_app.pid, terminal.pid, own_same_name.pid])
        self.store.use("other")
        self.assertTrue(self.wait_for(lambda: helper.poll() is not None))
        for p in (window_app, terminal, own_same_name):
            self.assertIsNone(p.poll(), p.args)
        import dotswitch.core as core
        self.assertTrue(any(a == ["sleep", "4262"] for _, a, _ in core._own_processes()), "app inside the terminal")

    def test_repairing_the_active_profile_does_not_start_things_twice(self):
        write(self.other_src / "kdeglobals", "v1\n")
        self.store.adopt("caelestia", ["hypr"], autostart=[])
        self.store.import_profile("other", self.other_src, ["hypr", "kdeglobals"], autostart=["sleep 4270"])
        self.store.use("other")
        self.assertTrue(self.wait_for(lambda: len(self.tagged("other", ["sleep", "4270"])) == 1))
        k = self.config / "kdeglobals"
        tmp = k.with_name("kdeglobals.new"); tmp.write_text("edited\n"); os.replace(tmp, k)
        self.assertTrue(self.store.use("other"))  # repairs the link
        time.sleep(1)
        self.assertEqual(len(self.tagged("other", ["sleep", "4270"])), 1)
        self.assertEqual(self.store.status()["kdeglobals"], "ok")

    def test_without_window_info_only_listed_programs_stop(self):
        self.store.adopt("caelestia", ["hypr"], autostart=["sleep 4264"])
        self.store.import_profile("other", self.other_src, ["hypr"], autostart=[])
        tag = f"caelestia@{self.sid}"
        listed = self.spawn(["sleep", "4264"], owner=tag)
        launched = self.spawn(["sleep", "4265"], owner=tag)  # opened from the shell; can't tell if it has a window
        self.store.use("other")  # the fake session has no Hyprland to ask
        self.assertTrue(self.wait_for(lambda: listed.poll() is not None))
        self.assertIsNone(launched.poll())


class TestHomePaths(FakeHome):
    def test_home_paths_switch_and_back(self):
        write(self.home / ".local" / "state" / "caelestia" / "scheme.json", '{"mode": "dark"}\n')
        write(self.home / ".local" / "bin" / "cae-tool", "#!/bin/sh\n")
        other_home = self.other_src.parent
        write(other_home / ".local" / "state" / "quickshell" / "states.json", "{}\n")
        before = snapshot(self.home)

        # Absolute paths (what the shell turns "~/x" into) are accepted too.
        self.store.adopt("caelestia", ["hypr", "~/.local/state/caelestia", str(self.home / ".local/bin/cae-tool")])
        self.assertEqual(self.store.get("caelestia").paths, ["hypr", "~/.local/state/caelestia", "~/.local/bin/cae-tool"])
        self.assertTrue((self.home / ".local" / "state" / "caelestia").is_symlink())
        self.assertEqual((self.home / ".local/state/caelestia/scheme.json").read_text(), '{"mode": "dark"}\n')

        self.store.import_profile("other", self.other_src, ["hypr", "~/.local/state/quickshell"])
        self.store.use("other", run_hooks=False)
        self.assertFalse(os.path.lexists(self.home / ".local/state/caelestia"))
        self.assertFalse(os.path.lexists(self.home / ".local/bin/cae-tool"))
        self.assertTrue((self.home / ".local/state/quickshell/states.json").exists())
        self.assertEqual(self.store.status(), {"hypr": "ok", "~/.local/state/quickshell": "ok"})

        self.store.use("caelestia", run_hooks=False)
        self.assertEqual((self.home / ".local/state/caelestia/scheme.json").read_text(), '{"mode": "dark"}\n')
        self.assertFalse(os.path.lexists(self.home / ".local/state/quickshell"))
        # Every file outside the store reads the same as before adopting (through the links).
        for k, v in before.items():
            if v[0] == "file" and not k.startswith(".local/share/dotswitch"):
                self.assertEqual((self.home / k).read_bytes(), v[1], k)

    def test_bad_home_paths(self):
        for p in ("~/.config/hypr", "~/../etc", "~/", "/etc/passwd"):
            with self.assertRaises(DotswitchError, msg=p):
                self.store.adopt("x", [p])

    def test_import_home_path_needs_home_source(self):
        flat = self.home / "flat"
        write(flat / "hypr" / "hyprland.lua", "--\n")
        with self.assertRaises(DotswitchError):
            self.store.import_profile("flat", flat, ["hypr", "~/.local/state/x"])


class TestSources(FakeHome):
    def make_repo(self, name: str, files: dict[str, str]) -> Path:
        repo = self.home / "repos" / name
        for rel, text in files.items():
            write(repo / rel, text)
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
        return repo

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "dotswitch", *args], cwd=REPO,
                              capture_output=True, text=True, env=os.environ.copy())

    def test_layouts(self):
        from dotswitch.sources import detect_layout
        end4 = self.make_repo("end4", {
            "README.md": "", "setup": "#!/bin/sh\n",
            "dots/.config/hypr/hyprland.lua": "--\n", "dots/.config/quickshell/ii/shell.qml": "",
            "dots/.config/starship.toml": "", "dots/.local/share/icons/ii.svg": "",
            "dots/.local/state/quickshell/x.json": "{}", "dots/.zshrc.d/a": "",
        })
        L = detect_layout(end4)
        self.assertEqual(L.config_root, end4 / "dots" / ".config")
        self.assertEqual(L.home_root, end4 / "dots")
        self.assertEqual(L.paths, ["hypr", "quickshell", "starship.toml", "~/.zshrc.d",
                                   "~/.local/share/icons/ii.svg", "~/.local/state/quickshell"])
        self.assertTrue(any("installer" in n for n in L.notes))

        cae = self.make_repo("cae", {
            "hypr/hyprland.lua": "--\n", "foot/foot.ini": "", "fish/config.fish": "",
            "README.md": "", "install.fish": "", "LICENSE": "", "assets/x.png": "", ".github/w.yml": "",
        })
        L = detect_layout(cae)
        self.assertEqual((L.config_root, L.home_root), (cae, None))
        self.assertEqual(L.paths, ["fish", "foot", "hypr"])

        jako = self.make_repo("jako", {"config/hypr/hyprland.conf": "", "config/waybar/config": ""})
        L = detect_layout(jako)
        self.assertEqual(L.paths, ["hypr", "waybar"])

        with self.assertRaises(DotswitchError):
            detect_layout(self.make_repo("nohypr", {"README.md": ""}))

    def test_detect_only_and_failed_imports_leave_no_download(self):
        repo = self.make_repo("dots", {"hypr/hyprland.lua": "--\n", "foot/foot.ini": ""})
        sources = self.store.root / "sources"
        r = self.cli("import", "dots", f"file://{repo}", "--detect-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("paths (2): foot hypr", r.stdout)
        self.assertEqual(list(sources.iterdir()) if sources.exists() else [], [], "detect-only left its clone")
        r = self.cli("import", "dots", f"file://{repo}", "--skip", "hypr", "--skip", "foot")  # nothing left
        self.assertEqual(r.returncode, 1)
        self.assertEqual(list(sources.iterdir()), [], "a failed import left its clone")
        r = self.cli("import", "dots", f"file://{repo}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([p.name for p in sources.iterdir()], ["dots"])  # kept for `update`
        # Checking again under a name that exists works, and leaves the real clone alone.
        r = self.cli("import", "dots", f"file://{repo}", "--detect-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([p.name for p in sources.iterdir()], ["dots"])
        self.assertIn("already exists", self.cli("import", "dots", f"file://{repo}").stderr)

    def test_missing_profile_and_ctrl_c_messages(self):
        self.store.adopt("caelestia", ["hypr"])
        r = self.cli("deps", "antiquity")
        self.assertIn("no profile named 'antiquity' (you have: caelestia)", r.stderr)
        self.assertIn("dotswitch import", r.stderr)
        import contextlib, io
        import dotswitch.cli as cli
        old = cli.Store.list_profiles
        cli.Store.list_profiles = lambda self: (_ for _ in ()).throw(KeyboardInterrupt)
        self.addCleanup(setattr, cli.Store, "list_profiles", old)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["list"])
        self.assertEqual(rc, 130)
        self.assertIn("stopped (nothing was left half-done)", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_import_from_git_url(self):
        repo = self.make_repo("end4", {
            "dots/.config/hypr/hyprland.lua": 'hl.on("hyprland.start", function()\n    hl.exec_cmd("qs -c ii")\nend)\n',
            "dots/.config/fish/config.fish": "", "dots/.config/kitty/kitty.conf": "",
            "dots/.local/state/quickshell/x.json": "{}",
        })
        r = self.cli("import", "end4", f"file://{repo}", "--detect-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("paths (4): fish hypr kitty ~/.local/state/quickshell", r.stdout)
        self.assertEqual(self.store.list_profiles(), [])

        r = self.cli("import", "end4", f"file://{repo}", "--skip", "fish")
        self.assertEqual(r.returncode, 0, r.stderr)
        prof = self.store.get("end4")
        self.assertEqual(prof.paths, ["hypr", "kitty", "~/.local/state/quickshell"])
        self.assertEqual(prof.autostart, ["qs -c ii"])
        self.assertEqual(prof.source, f"file://{repo}")
        self.assertTrue((prof.files_dir / "@home/.local/state/quickshell/x.json").exists())
        # Nothing in the real home was touched by importing.
        self.assertFalse(os.path.lexists(self.home / ".local" / "state" / "quickshell"))

        self.store.adopt("caelestia", ["hypr"])
        self.store.use("end4", run_hooks=False)
        self.assertEqual(self.store.status(), {"hypr": "ok", "kitty": "ok", "~/.local/state/quickshell": "ok"})

    def test_import_bad_git_url(self):
        r = self.cli("import", "x", f"file://{self.home}/does-not-exist.git")
        self.assertEqual(r.returncode, 1)
        self.assertIn("git clone failed", r.stderr)
        self.assertEqual(self.store.list_profiles(), [])


class TestDisplaced(FakeHome):
    def setUp(self):
        super().setUp()
        self.setup_two()  # caelestia: hypr caelestia foot / other: hypr waybar kitty
        write(self.config / "kitty" / "kitty.conf", "my own kitty\n")  # yours, in no profile

    def test_your_files_come_back(self):
        self.store.use("other", run_hooks=False)
        self.assertEqual((self.config / "kitty" / "kitty.conf").read_text(), "font_size 11\n")
        self.assertEqual(list(self.store.displaced()), [str(self.config / "kitty")])
        self.store.use("caelestia", run_hooks=False)
        self.assertFalse((self.config / "kitty").is_symlink())
        self.assertEqual((self.config / "kitty" / "kitty.conf").read_text(), "my own kitty\n")
        self.assertEqual(self.store.displaced(), {})
        # Round trip again: still fine, and edits you made meanwhile survive.
        write(self.config / "kitty" / "kitty.conf", "my edited kitty\n")
        self.store.use("other", run_hooks=False)
        self.store.use("caelestia", run_hooks=False)
        self.assertEqual((self.config / "kitty" / "kitty.conf").read_text(), "my edited kitty\n")

    def test_stays_aside_while_another_profile_owns_it(self):
        self.store.import_profile("third", self.other_src, ["kitty"])
        self.store.use("other", run_hooks=False)
        self.store.use("third", run_hooks=False)
        self.assertEqual((self.config / "kitty" / "kitty.conf").read_text(), "font_size 11\n")
        self.assertIn(str(self.config / "kitty"), self.store.displaced())
        self.store.use("caelestia", run_hooks=False)
        self.assertEqual((self.config / "kitty" / "kitty.conf").read_text(), "my own kitty\n")

    def test_crash_during_restore(self):
        self.store.use("other", run_hooks=False)
        env = os.environ.copy()
        env["DOTSWITCH_NO_HOOKS"] = "1"
        cli = lambda *a, crash=None: subprocess.run(
            [sys.executable, "-m", "dotswitch", *a], cwd=REPO, capture_output=True, text=True,
            env={**env, **({"DOTSWITCH_TEST_CRASH": crash} if crash else {})})
        n = len(self.store.plan("caelestia"))
        self.assertEqual(self.store.plan("caelestia")[-1].kind, "restore")
        for point in [f"{i}:{w}" for i in range(n) for w in ("before", "after")]:
            with self.subTest(point=point):
                before = snapshot(self.config), self.store.displaced()  # backup folder changes each round
                self.assertEqual(cli("use", "caelestia", crash=point).returncode, -9)
                self.assertEqual(cli("recover").returncode, 0)
                self.assertEqual((snapshot(self.config), self.store.displaced()), before)
                self.assertEqual(cli("use", "caelestia", crash=point).returncode, -9)
                self.assertEqual(cli("recover", "--finish").returncode, 0)
                self.assertEqual((self.config / "kitty" / "kitty.conf").read_text(), "my own kitty\n")
                self.assertEqual(self.store.displaced(), {})
                self.assertEqual(cli("use", "other").returncode, 0)


class TestSettings(FakeHome):
    def test_settings_saved_and_restored(self):
        import dotswitch.core as core
        db = {"/org/gnome/desktop/interface/": "[/]\ngtk-theme='caelestia-gtk'\n"}
        calls = []

        def fake_dconf(args, input=None):
            calls.append(args[0])
            d = args[-1]
            if args[0] == "dump":
                return db.get(d, "")
            if args[0] == "reset":
                db[d] = ""
            if args[0] == "load":
                db[d] = input
            return ""

        orig = core._dconf
        core._dconf = fake_dconf
        try:
            self.setup_two()
            self.store.use("other")  # first time in "other": nothing saved for it, theme left alone
            self.assertIn("caelestia-gtk", db["/org/gnome/desktop/interface/"])
            self.assertNotIn("load", calls)
            db["/org/gnome/desktop/interface/"] = "[/]\ngtk-theme='other-gtk'\n"  # e.g. its theme tool ran
            self.store.use("caelestia")
            self.assertIn("caelestia-gtk", db["/org/gnome/desktop/interface/"])
            self.store.use("other")
            self.assertIn("other-gtk", db["/org/gnome/desktop/interface/"])
        finally:
            core._dconf = orig

    def test_bad_settings_dir_rejected(self):
        from dotswitch.core import validate_dconf_dir
        for d in ("org/gnome", "/org/gnome", "/a b/", "/../"):
            with self.assertRaises(DotswitchError, msg=d):
                validate_dconf_dir(d)
        self.assertEqual(validate_dconf_dir("/org/gnome/desktop/interface/"), "/org/gnome/desktop/interface/")


class TestDeps(FakeHome):
    def test_programs_from_autostart(self):
        from dotswitch.core import Profile
        from dotswitch.deps import autostart_programs, check
        prof = Profile(name="x", root=self.home, paths=["hypr"], autostart=[
            "sleep 1 && gammastep", "$HOME/.config/hypr/scripts/a.sh", "FOO=1 waybar -c x",
            "wl-paste --watch bash -c 'cliphist store && qs ipc call x'", "/usr/lib/polkit-agent",
            "dotswitch-test-missing-prog-xyz --flag",
        ])
        self.assertEqual(autostart_programs(prof),
                         ["gammastep", "waybar", "wl-paste", "/usr/lib/polkit-agent", "dotswitch-test-missing-prog-xyz"])
        d = check(Profile(name="y", root=self.home, paths=["hypr"], autostart=["sh -c true",
                                                                              "dotswitch-test-missing-prog-xyz"]))
        self.assertEqual(d.missing_programs, ["dotswitch-test-missing-prog-xyz"])
        self.assertIn("dotswitch-test-missing-prog-xyz", d.unknown)


    def test_qml_modules_its_shell_imports(self):
        from dotswitch.core import Profile
        from dotswitch.deps import check, qml_modules
        files = self.home / "store" / "files"
        write(files / "quickshell" / "ii" / "shell.qml",
              'import QtQuick\nimport QtQuick.Layouts 1.15\nimport org.kde.kirigami as Kirigami\n'
              'import qs.modules.common\nimport qs\nimport "./widgets"\nimport "util.js" as U\n'
              'import Shipped.Thing\n// import Not.AnImport\nItem {}\n')
        write(files / "quickshell" / "ii" / "plugin" / "qmldir", "module Shipped.Thing\n")
        write(files / "hypr" / "x.qml", "  import Quickshell.Io\n")
        prof = Profile(name="q", root=self.home / "store", paths=["quickshell", "hypr"])
        self.assertEqual(qml_modules(prof),
                         ["QtQuick", "QtQuick.Layouts", "Quickshell.Io", "org.kde.kirigami"])
        installed = self.home / "qml"
        for m in ("QtQuick", "QtQuick/Layouts", "Quickshell/Io"):
            write(installed / m / "qmldir", "module x\n")
        os.environ["DOTSWITCH_QML_PATH"] = str(installed)
        self.addCleanup(os.environ.pop, "DOTSWITCH_QML_PATH", None)
        d = check(prof)
        self.assertEqual(d.missing_qml, ["org.kde.kirigami"])
        self.assertIn("org.kde.kirigami", d.names)
        self.assertTrue(d)


class TestShared(FakeHome):
    def lua_of(self, name):
        return (self.store.get(name).stored("hypr") / "hyprland.lua").read_text()

    def test_on_and_off(self):
        self.setup_two()
        before = {n: self.lua_of(n) for n in ("caelestia", "other")}
        upstream = snapshot(self.store.get("other").upstream_dir)
        self.assertEqual(self.store.set_shared(True, run_hooks=False), ["caelestia", "other"])
        self.assertTrue(self.store.shared_path.read_text().startswith("-- Your Hyprland settings"))
        q = f'dofile("{self.store.shared_path}")'
        for n in ("caelestia", "other"):
            lua = self.lua_of(n)
            self.assertTrue(lua.startswith(before[n]), "the profile's own config changed")
            self.assertIn(q, lua.splitlines()[-2])  # loaded last, so your settings win
        self.assertEqual(snapshot(self.store.get("other").upstream_dir), upstream)  # clean copy untouched
        self.assertEqual(self.store.set_shared(True, run_hooks=False), [])  # idempotent
        self.store.use("other", run_hooks=False)
        self.assertIn(q, (self.config / "hypr" / "hyprland.lua").read_text())
        self.assertIn("shared settings: on", self.cli_out("status"))

        self.assertEqual(self.store.set_shared(False, run_hooks=False), ["caelestia", "other"])
        self.assertEqual({n: self.lua_of(n) for n in before}, before)  # exactly as before
        self.assertTrue(self.store.shared_path.exists(), "off must keep your file")
        self.store.use("caelestia", run_hooks=False)
        self.assertEqual(self.lua_of("caelestia"), before["caelestia"])  # off stays off on the next switch

    def cli_out(self, *args):
        r = subprocess.run([sys.executable, "-m", "dotswitch", *args], cwd=REPO, capture_output=True, text=True,
                           env=os.environ.copy())
        return r.stdout + r.stderr

    def test_new_profiles_load_it_and_missing_ones_get_it_on_use(self):
        self.store.adopt("caelestia", ["hypr", "caelestia", "foot"])
        self.store.set_shared(True, run_hooks=False)
        self.store.import_profile("other", self.other_src, ["hypr", "waybar", "kitty"])
        self.assertIn("dotswitch shared settings", self.lua_of("other"))
        self.assertNotIn("dotswitch shared settings",
                         (self.store.get("other").upstream_dir / "hypr" / "hyprland.lua").read_text())
        # Loader lost (e.g. you rewrote the file): the next switch puts it back.
        lua = self.store.get("other").stored("hypr") / "hyprland.lua"
        lua.write_text("-- rewritten\n")
        self.store.use("other", run_hooks=False)
        self.assertIn("dotswitch shared settings", lua.read_text())
        out = self.cli_out("shared")
        self.assertIn("caelestia: loads it", out)
        self.assertIn("other: loads it", out)

    def test_profile_without_lua_config(self):
        write(self.home / "w" / "waybar" / "config", "{}\n")
        self.store.import_profile("bar", self.home / "w", ["waybar"])
        self.assertEqual(self.store.set_shared(True, run_hooks=False), [])
        self.assertIn("bar: no Lua hyprland.lua", self.cli_out("shared"))

    def test_config_dir_is_reserved(self):
        write(self.config / "dotswitch" / "hyprland.lua", "-- mine\n")
        with self.assertRaises(DotswitchError):
            self.store.adopt("x", ["dotswitch"])

    @unittest.skipUnless(shutil.which("lua") or shutil.which("luajit"), "no lua interpreter")
    def test_loader_runs_and_tolerates_a_missing_file(self):
        self.setup_two()
        self.store.set_shared(True, run_hooks=False)
        lua = shutil.which("lua") or shutil.which("luajit")
        entry = self.config / "hypr" / "hyprland.lua"
        self.store.shared_path.write_text('shared_loaded = "yes"\n')
        r = subprocess.run([lua, "-e", f'dofile("{entry}") print(shared_loaded)'], capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "yes", r.stderr)
        self.store.shared_path.unlink()  # deleted by hand: the setup must still load
        r = subprocess.run([lua, "-e", f'dofile("{entry}") print(shared_loaded)'], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "nil"), r.stderr)


class TestHousekeeping(FakeHome):
    def test_undo(self):
        self.setup_two()
        self.assertIsNone(self.store.previous())
        self.store.use("other", run_hooks=False)
        self.assertEqual(self.store.previous(), "caelestia")
        r = subprocess.run([sys.executable, "-m", "dotswitch", "undo", "--no-hooks"], cwd=REPO,
                           capture_output=True, text=True, env=os.environ.copy())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store.active(), "caelestia")
        self.assertEqual(self.store.previous(), "other")

    def test_remove_moves_to_backups(self):
        self.setup_two()
        with self.assertRaises(DotswitchError):
            self.store.remove("caelestia")  # active
        where = self.store.remove("other")
        self.assertEqual(self.store.list_profiles(), ["caelestia"])
        self.assertTrue((where / "files" / "waybar" / "config.jsonc").exists())

    def test_remove_takes_its_git_clone_along(self):
        self.setup_two()
        write(self.store.root / "sources" / "other" / "README.md", "clone\n")
        where = self.store.remove("other")
        self.assertFalse((self.store.root / "sources" / "other").exists())
        self.assertTrue((where / "git-source" / "README.md").exists())

    def test_prune_keeps_needed_backups(self):
        self.setup_two()
        write(self.config / "kitty" / "kitty.conf", "mine\n")
        self.store.use("other", run_hooks=False)  # sets your kitty aside (needed)
        for _ in range(3):
            self.store.use("caelestia", run_hooks=False)
            self.store.use("other", run_hooks=False)
        before = self.store.backups()
        needed = [d for d, _, n in before if n]
        self.assertEqual(len(needed), 1)
        gone = self.store.prune_backups(keep=0)
        left = [d for d, _, _ in self.store.backups()]
        self.assertEqual([d for d in left if "-adopt-" not in d.name], needed)
        self.assertEqual(len([d for d in left if "-adopt-" in d.name]), 1)  # pre-dotswitch originals kept
        self.assertTrue(gone)
        self.store.use("caelestia", run_hooks=False)
        self.assertEqual((self.config / "kitty" / "kitty.conf").read_text(), "mine\n")


class TestMenu(FakeHome):
    def test_menu_switches_with_any_dmenu_picker(self):
        self.setup_two()
        picker = self.home / "picker.sh"
        # A fake dmenu: records what it was shown, picks the line containing "other".
        write(picker, f"#!/bin/sh\ntee {self.home}/shown.txt | grep other\n")
        picker.chmod(0o755)
        env = {**os.environ, "DOTSWITCH_MENU": str(picker), "DOTSWITCH_NO_HOOKS": "1", "PATH": "/usr/bin:/bin"}
        r = subprocess.run([sys.executable, "-m", "dotswitch", "menu"], cwd=REPO, capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store.active(), "other")
        self.assertEqual((self.home / "shown.txt").read_text(), "● caelestia\n   other\n")

    def test_menu_cancel_does_nothing(self):
        self.setup_two()
        env = {**os.environ, "DOTSWITCH_MENU": "false", "DOTSWITCH_NO_HOOKS": "1"}
        r = subprocess.run([sys.executable, "-m", "dotswitch", "menu"], cwd=REPO, capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store.active(), "caelestia")


class TestReviewFixes(FakeHome):
    def crash_use(self, name, at):
        env = {**os.environ, "DOTSWITCH_TEST_CRASH": at}
        subprocess.run([sys.executable, "-m", "dotswitch", "use", name, "--no-hooks"], cwd=REPO, env=env,
                       capture_output=True)
        self.assertIsNotNone(self.store.journal())

    def test_prune_never_deletes_what_recover_needs(self):
        self.store.import_profile("other", self.other_src, ["hypr"])
        self.crash_use("other", "1:before")  # your hypr was moved to backups, then the power went out
        self.assertTrue(all(n for d, _, n in self.store.backups()))
        with self.assertRaisesRegex(DotswitchError, "recover"):
            self.store.prune_backups(keep=0)
        self.store.recover(run_hooks=False)
        self.assertEqual((self.config / "hypr" / "hyprland.lua").read_text(), "-- caelestia hypr\n")

    def replace_file(self, path: Path, text: str):
        tmp = path.with_name(path.name + ".new")  # how KDE apps / matugen save: new file renamed over the link
        tmp.write_text(text)
        os.replace(tmp, path)

    def test_file_an_app_saved_over_the_link_stays_in_the_profile(self):
        write(self.other_src / "kdeglobals", "v1\n")
        self.store.import_profile("other", self.other_src, ["hypr", "kdeglobals"])
        self.store.import_profile("third", self.other_src, ["hypr"])
        k = self.config / "kdeglobals"
        self.store.use("other", run_hooks=False)
        self.replace_file(k, "edited by app\n")
        self.assertEqual(self.store.status()["kdeglobals"], "replaced")

        self.store.use("other", run_hooks=False)  # using it again repairs the link, keeping the edit
        self.assertEqual(self.store.status()["kdeglobals"], "ok")
        self.assertEqual(k.read_text(), "edited by app\n")

        self.replace_file(k, "edited twice\n")
        self.store.use("third", run_hooks=False)
        self.assertFalse(os.path.lexists(k), "the profile's file must not be left behind as if it were yours")
        self.assertNotIn(str(k), self.store.displaced())
        self.assertEqual(self.store.get("other").stored("kdeglobals").read_text(), "edited twice\n")
        self.store.use("other", run_hooks=False)
        self.assertEqual(k.read_text(), "edited twice\n")
        old = [p for d, _, _ in self.store.backups() for p in d.rglob("kdeglobals")]
        self.assertEqual(sorted(p.read_text() for p in old), ["edited by app\n", "v1\n"])  # old copies kept

    def test_crash_while_saving_a_replaced_file_rolls_back(self):
        write(self.other_src / "kdeglobals", "v1\n")
        self.setup_two()
        self.store.import_profile("withk", self.other_src, ["hypr", "kdeglobals"])
        self.store.use("withk", run_hooks=False)
        self.replace_file(self.config / "kdeglobals", "edited\n")
        n_ops = len(self.store.plan("other"))
        for fail_at in range(n_ops):
            with self.subTest(fail_at=fail_at):
                cfg, profs = snapshot(self.config), snapshot(self.store.profiles_dir)

                def boom(i, op, fail_at=fail_at):
                    if i == fail_at:
                        raise OSError("simulated crash")

                self.store.before_op = boom
                with self.assertRaises(DotswitchError):
                    self.store.use("other", run_hooks=False)
                self.store.before_op = None
                self.assertEqual(snapshot(self.config), cfg)
                self.assertEqual(snapshot(self.store.profiles_dir), profs)
        for at in range(n_ops):  # and real crashes, undone by recover
            with self.subTest(crash_at=at):
                cfg, profs = snapshot(self.config), snapshot(self.store.profiles_dir)
                self.crash_use("other", f"{at}:after")
                self.store.recover(run_hooks=False)
                self.assertEqual(snapshot(self.config), cfg)
                self.assertEqual(snapshot(self.store.profiles_dir), profs)
        self.store.use("other", run_hooks=False)
        self.assertEqual(self.store.get("withk").stored("kdeglobals").read_text(), "edited\n")

    def test_only_one_command_at_a_time(self):
        self.setup_two()
        seen = []

        def second_command(i, op):
            if i == 0:
                other = Store()
                for fn in (lambda: other.use("caelestia", run_hooks=False), lambda: other.prune_backups(0),
                           lambda: other.require_no_journal()):
                    try:
                        fn()
                        seen.append("ran")
                    except DotswitchError as e:
                        seen.append(str(e))

        self.store.before_op = second_command
        self.store.use("other", run_hooks=False)
        self.store.before_op = None
        self.assertEqual(len(seen), 3)
        self.assertIn("another dotswitch command is running", seen[0])
        self.assertIn("another dotswitch command is running", seen[1])
        self.assertIn("switching right now", seen[2])  # not "run recover" while it is still running
        self.assertEqual(self.store.active(), "other")
        Store().use("caelestia", run_hooks=False)  # free again afterwards

    def test_profile_toml_written_atomically(self):
        self.setup_two()
        self.store.redetect_autostart("other")
        self.assertEqual([p.name for p in self.store.get("other").root.iterdir() if p.suffix == ".tmp"], [])


class TestUpdate(TestSources):
    LUA_V1 = ("-- top\n-- a\n-- b\n-- c\n-- d\n"
              'hl.on("hyprland.start", function()\n    hl.exec_cmd("qs -c ii")\nend)\n-- bottom\n')

    def commit(self, repo: Path, files: dict[str, str | None], msg="v2"):
        for rel, text in files.items():
            if text is None:
                (repo / rel).unlink()
            else:
                write(repo / rel, text)
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", msg], check=True)

    def setup_repo(self):
        repo = self.make_repo("dots", {
            "dots/.config/hypr/hyprland.lua": self.LUA_V1,
            "dots/.config/hypr/old.lua": "-- old\n",
            "dots/.config/hypr/scripts/run.sh": "#!/bin/sh\necho v1\n",
            "dots/.config/kitty/kitty.conf": "font_size 11\n",
            "dots/.local/state/x/a.json": '{"v": 1}\n',
        })
        os.chmod(repo / "dots/.config/hypr/scripts/run.sh", 0o755)
        self.commit(repo, {}, "chmod")
        r = self.cli("import", "dots", f"file://{repo}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.store.adopt("caelestia", ["hypr"])
        self.store.use("dots", run_hooks=False)
        # Your edits, made while using it.
        cfg = self.config
        (cfg / "hypr/hyprland.lua").write_text(self.LUA_V1.replace("-- top", "-- top (mine)"))
        (cfg / "kitty/kitty.conf").write_text("font_size 14\n")
        (self.home / ".local/state/x/a.json").write_text('{"v": "mine"}\n')
        # Upstream's new version.
        self.commit(repo, {
            "dots/.config/hypr/hyprland.lua": self.LUA_V1.replace("-- bottom", "-- bottom v2").replace(
                '    hl.exec_cmd("qs -c ii")\n', '    hl.exec_cmd("qs -c ii")\n    hl.exec_cmd("hypridle")\n'),
            "dots/.config/hypr/old.lua": None,
            "dots/.config/hypr/new.lua": "-- new\n",
            "dots/.config/hypr/scripts/run.sh": "#!/bin/sh\necho v2\n",
            "dots/.local/state/x/a.json": '{"v": 2}\n',
            "dots/.config/fastfetch/config.jsonc": "{}\n",
        })
        return repo

    def test_update_keeps_your_edits_and_takes_upstreams(self):
        self.setup_repo()
        before = snapshot(self.store.get("dots").root)
        r = self.cli("update", "dots", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(snapshot(self.store.get("dots").root), before, "dry run changed the profile")
        self.assertIn("would be updated", r.stdout)

        r = self.cli("update", "dots")
        self.assertEqual(r.returncode, 0, r.stderr)
        out, cfg = r.stdout, self.config
        self.assertIn("merged   hypr/hyprland.lua", out)
        self.assertIn("CONFLICT @home/.local/state/x/a.json", out)
        lua = (cfg / "hypr/hyprland.lua").read_text()
        self.assertIn("-- top (mine)", lua)       # yours
        self.assertIn("-- bottom v2", lua)        # upstream's, in the same file
        self.assertEqual((cfg / "kitty/kitty.conf").read_text(), "font_size 14\n")  # only you changed it
        self.assertEqual((cfg / "hypr/new.lua").read_text(), "-- new\n")
        self.assertFalse((cfg / "hypr/old.lua").exists())
        self.assertIn("echo v2", (cfg / "hypr/scripts/run.sh").read_text())
        self.assertTrue(os.access(cfg / "hypr/scripts/run.sh", os.X_OK), "lost the executable bit")
        self.assertEqual((self.home / ".local/state/x/a.json").read_text(), '{"v": "mine"}\n')  # conflict: yours
        saved = list(self.store.backups_dir.rglob("a.json.upstream"))
        self.assertEqual([p.read_text() for p in saved], ['{"v": 2}\n'])
        prof = self.store.get("dots")
        self.assertEqual(prof.autostart, ["qs -c ii", "hypridle"])  # you never edited it: follows upstream
        self.assertEqual(set(self.store.status().values()), {"ok"})  # still linked while active
        self.assertIn("--add fastfetch", out)
        self.assertEqual(len(list(self.store.backups_dir.glob("*-update-dots/profile/files"))), 1)

        # Take the new folder; then there's nothing left to do.
        r = self.cli("update", "dots", "--add", "fastfetch")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("fastfetch", self.store.get("dots").paths)
        self.store.use("dots", run_hooks=False)
        self.assertEqual((cfg / "fastfetch/config.jsonc").read_text(), "{}\n")
        n_backups = len(self.store.backups())
        r = self.cli("update", "dots")
        self.assertIn("is up to date", r.stdout)
        self.assertNotIn("previous version", r.stdout)
        self.assertEqual(len(self.store.backups()), n_backups, "an update with nothing new made a backup")

        # Next upstream change applies on top of the merged state (the clean copy moved forward).
        (self.home / ".local/state/x/a.json").write_text('{"v": 2}\n')  # you resolve the conflict
        r = self.cli("update", "dots")
        self.assertIn("is up to date", r.stdout)

    def test_update_with_shared_settings_on(self):
        self.setup_repo()
        self.store.set_shared(True, run_hooks=False)
        r = self.cli("update", "dots")
        self.assertEqual(r.returncode, 0, r.stderr)
        # Upstream changed the last line; the loader at the end must not turn that into a conflict.
        self.assertIn("merged   hypr/hyprland.lua", r.stdout)
        lua = (self.config / "hypr/hyprland.lua").read_text()
        self.assertIn("-- bottom v2", lua)
        self.assertIn("-- top (mine)", lua)
        self.assertIn(f'dofile("{self.store.shared_path}")', lua.splitlines()[-2])
        self.assertNotIn("dotswitch", (self.store.get("dots").upstream_dir / "hypr/hyprland.lua").read_text())
        r = self.cli("update", "dots")
        self.assertIn("is up to date", r.stdout)

    def test_update_from_a_folder_and_old_profiles(self):
        src = self.home / "mydots" / ".config"
        write(src / "hypr" / "hyprland.lua", "-- v1\n")
        r = self.cli("import", "local", str(src), "hypr")
        self.assertEqual(r.returncode, 0, r.stderr)
        write(src / "hypr" / "hyprland.lua", "-- v2\n")
        r = self.cli("update", "local")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.store.get("local").stored("hypr") / "hyprland.lua").read_text(), "-- v2\n")

        # A profile imported before the clean copy was kept: falls back to its git clone.
        repo = self.make_repo("old", {"dots/.config/hypr/hyprland.lua": "-- v1\n"})
        self.cli("import", "old", f"file://{repo}")
        shutil.rmtree(self.store.get("old").upstream_dir)
        self.commit(repo, {"dots/.config/hypr/hyprland.lua": "-- v2\n"})
        r = self.cli("update", "old")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.store.get("old").stored("hypr") / "hyprland.lua").read_text(), "-- v2\n")

        self.store.adopt("caelestia", ["foot"])
        r = self.cli("update", "caelestia")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("adopted", r.stderr)

    def test_crash_during_update_is_recoverable(self):
        self.setup_repo()
        for at, finish in (("0:before", False), ("0:after", False), ("1:before", False), ("0:after", True)):
            with self.subTest(at=at, finish=finish):
                before = snapshot(self.store.get("dots").root)
                env = {**os.environ, "DOTSWITCH_TEST_CRASH": at}
                subprocess.run([sys.executable, "-m", "dotswitch", "update", "dots", "--no-hooks"], cwd=REPO,
                               env=env, capture_output=True)
                self.assertIsNotNone(self.store.journal())
                self.assertIn("updat", self.store.recover(finish=finish, run_hooks=False))
                self.assertEqual(self.store.list_profiles(), ["caelestia", "dots"])
                self.assertEqual(set(self.store.status().values()), {"ok"})
                lua = (self.config / "hypr/hyprland.lua").read_text()
                if finish:
                    self.assertIn("-- bottom v2", lua)
                    return
                self.assertEqual(snapshot(self.store.get("dots").root), before)


class TestClosedPipe(FakeHome):
    def test_reader_going_away_doesnt_break_a_switch(self):
        self.setup_two()
        r, w = os.pipe()
        os.close(r)  # like `dotswitch use other | head -0`
        p = subprocess.run([sys.executable, "-m", "dotswitch", "use", "other"], cwd=REPO, stdout=w,
                           stderr=w, env=os.environ.copy(), timeout=60)
        os.close(w)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(self.store.active(), "other")
        self.assertIsNone(self.store.journal())


class TestPackaging(unittest.TestCase):
    def test_versions_match(self):
        import re
        import tomllib
        from dotswitch import __version__
        py = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
        pkg = re.search(r"^pkgver=(\S+)$", (REPO / "packaging/aur/PKGBUILD").read_text(), re.M).group(1)
        self.assertEqual({__version__, py, pkg}, {__version__}, "bump the version in all three places")
