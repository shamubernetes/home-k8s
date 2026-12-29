#!/usr/bin/env python3
"""Local fail-closed protocol tests. Native stop/resume runs in the existing ARC drill."""
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest

from lib.test_helpers import REPO_ROOT as ROOT

SCRIPT = ROOT / "kubernetes/apps/arrs/sonarr/app/recurring.sh"
DRIVER = ROOT / "kubernetes/apps/arrs/sonarr/app/recurring-capture.sh"


class RecurringTests(unittest.TestCase):
    def setUp(self):
        scratch = Path.home() / ".hermes/cache/scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch, prefix="radarr-recurring-test-")
        self.state = Path(self.temp.name)
        self.generation = "a" * 32
        self.token = "b" * 32
        self.deadline = int(time.time()) + 1800
        (self.state / "boot").write_text(self.generation)
        self.request = f"{self.generation} {self.token} {self.deadline}\n"
        for name in ("request", "active", "capture-owner"):
            (self.state / name).write_text(self.request)

    def tearDown(self):
        self.temp.cleanup()

    def call(self, *args):
        return subprocess.run(["sh", str(SCRIPT), *args], env={**os.environ, "QUIESCENCE_STATE_DIR": str(self.state)},
                              capture_output=True, timeout=3).returncode

    def test_runtime_shell_survives_flux_substitution(self):
        for script in (SCRIPT, DRIVER):
            data = script.read_bytes()
            result = subprocess.run(["flux", "envsubst", "--strict"], input=data, capture_output=True, check=True)
            self.assertEqual(result.stdout, data)
            subprocess.run(["sh", "-n"], input=data, check=True)

    def test_sonarr_uses_existing_bounded_capture_protocol(self):
        subprocess.run(["sh", "-n", str(DRIVER)], check=True)
        result = subprocess.run(["flux", "envsubst", "--strict"], input=DRIVER.read_bytes(),
                                capture_output=True, check=True)
        self.assertEqual(result.stdout, DRIVER.read_bytes())
        for database in ("radarr_main", "unrelated", "sonarr_main other"):
            rejected = subprocess.run(["sh", str(DRIVER)],
                                      env={**os.environ, "PGDATABASES": database,
                                           "CAPTURE_MODE": "single-db-stable-filetree"},
                                      capture_output=True, timeout=3)
            self.assertNotEqual(rejected.returncode, 0)

    def test_matching_current_hold(self):
        self.assertEqual(self.call("check", "720"), 0)

    def test_missing_and_stale_ack(self):
        (self.state / "active").unlink()
        self.assertNotEqual(self.call("check", "1"), 0)
        (self.state / "active").write_text("old generation\n")
        self.assertNotEqual(self.call("check", "1"), 0)

    def test_restart_generation_invalidates_ack(self):
        (self.state / "boot").write_text("c" * 32)
        self.assertNotEqual(self.call("check", "1"), 0)

    def test_expired_hold(self):
        for name in ("request", "active"):
            (self.state / name).write_text(f"{self.generation} {self.token} {int(time.time()) - 1}\n")
        self.assertNotEqual(self.call("check", "1"), 0)

    def test_guard_rejects_special_objects_without_blocking(self):
        for name in ("boot", "request", "active", "capture-owner"):
            original = (self.state / name).read_bytes() if (self.state / name).exists() else None
            (self.state / name).unlink(missing_ok=True)
            for kind in ("fifo", "directory", "symlink"):
                path = self.state / name
                if kind == "fifo":
                    os.mkfifo(path)
                elif kind == "directory":
                    path.mkdir()
                else:
                    path.symlink_to(self.state / "other")
                self.assertNotEqual(self.call("check", "1"), 0, (name, kind))
                path.rmdir() if path.is_dir() else path.unlink()
            if original is not None:
                (self.state / name).write_bytes(original)

    def test_foreign_release_token_preserves_owner(self):
        self.assertEqual(self.call("release", "c" * 32), 0)
        self.assertEqual((self.state / "request").read_text(), self.request)
        self.assertTrue((self.state / "capture-owner").exists())

    def test_lock_special_objects_are_rejected_before_open(self):
        for kind in ("fifo", "directory", "symlink"):
            path = self.state / "client-lock"
            if kind == "fifo":
                os.mkfifo(path)
            elif kind == "directory":
                path.mkdir()
            else:
                path.symlink_to(self.state / "other")
            result = subprocess.run(["sh", str(DRIVER)], env={**os.environ, "QUIESCENCE_STATE_DIR": str(self.state),
                                        "CAPTURE_MODE": "single-db-stable-filetree",
                                        "PGDATABASES": "radarr_main", "EXPECTED_PGDATABASES": "radarr_main"},
                                    capture_output=True, timeout=3)
            self.assertNotEqual(result.returncode, 0)
            path.rmdir() if path.is_dir() else path.unlink()

    def test_release_cannot_remove_another_request(self):
        (self.state / "capture-owner").write_text(f"{'d' * 32} {'c' * 32} {self.deadline}\n")
        self.assertEqual(self.call("release"), 0)
        self.assertEqual((self.state / "request").read_text(), self.request)

    def test_supervisor_cleanup_preserves_restart_generation(self):
        text = SCRIPT.read_text()
        cleanup = text.split("    cleanup() {", 1)[1].split("    }", 1)[0]
        result = subprocess.run(["sh", "-c", 'set -eu; state=$1; child=; ' + cleanup, "fixture", str(self.state)],
                                capture_output=True, timeout=3)
        self.assertEqual(result.returncode, 0)
        self.assertTrue((self.state / "boot").exists())
        self.assertTrue((self.state / "request").exists())
        self.assertFalse((self.state / "active").exists())

    def test_owned_failure_release(self):
        self.assertEqual(self.call("release"), 0)
        self.assertFalse((self.state / "request").exists())
        self.assertNotEqual(self.call("check", "1"), 0)

    def test_minimum_and_upper_bounds(self):
        for minimum in ("0", "-1", "01", "garbage", "1801"):
            self.assertNotEqual(self.call("check", minimum), 0)

    def test_missing_arguments_exit_cleanly_without_unbound_variable(self):
        for args in ((), ("check",)):
            with self.subTest(args=args):
                res = subprocess.run(
                    ["sh", str(SCRIPT), *args],
                    env={**os.environ, "QUIESCENCE_STATE_DIR": str(self.state)},
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                self.assertEqual(res.returncode, 2)
                self.assertEqual(res.stderr, "")

    def test_acquire_holds_nonblocking_flock_before_writing_state(self):
        for name in ("request", "active", "capture-owner"):
            (self.state / name).unlink()
        fakebin = self.state / "bin"
        fakebin.mkdir()
        flock_bin = fakebin / "flock"
        flock_bin.write_text(
            f"#!{sys.executable}\n"
            "import fcntl, sys\n"
            "args = sys.argv[1:]\n"
            "flags = fcntl.LOCK_EX\n"
            "if '-n' in args:\n"
            "    flags |= fcntl.LOCK_NB\n"
            "    args.remove('-n')\n"
            "try:\n"
            "    fcntl.flock(int(args[0]), flags)\n"
            "except BlockingIOError:\n"
            "    sys.exit(1)\n"
        )
        flock_bin.chmod(0o755)
        if sys.platform == "darwin":
            stat_bin = fakebin / "stat"
            stat_bin.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                "if sys.argv[1:3] == ['-c', '%h']:\n"
                "    print(os.lstat(sys.argv[3]).st_nlink)\n"
                "else:\n"
                "    os.execv('/usr/bin/stat', sys.argv)\n"
            )
            stat_bin.chmod(0o755)
        script_text = SCRIPT.read_text()
        if not Path("/proc/sys/kernel/random/uuid").exists():
            uuid_file = self.state / "uuid"
            uuid_file.write_text("11111111-2222-3333-4444-555555555555\n")
            script_text = script_text.replace("/proc/sys/kernel/random/uuid", str(uuid_file))
        # Shorten the acquire wait loop only if it bypasses the lock and writes state.
        script_text = script_text.replace('while [ "$ticks" -lt 120 ]; do', 'while [ "$ticks" -lt 1 ]; do')
        script_text = script_text.replace("sleep 1", ":")
        lock_path = self.state / "acquire-lock"
        env = {**os.environ, "PATH": f"{fakebin}:{os.environ['PATH']}", "QUIESCENCE_STATE_DIR": str(self.state)}
        with lock_path.open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                # Shadow mv to detect if acquire ever gets past flock to publish capture-owner/request.
                probe = 'mv() { touch "$state/wrote-under-lock"; command mv "$@"; }\n' + script_text
                res = subprocess.run(
                    ["sh", "-c", probe, str(SCRIPT), "acquire", self.token, "60", "1"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse((self.state / "wrote-under-lock").exists(), "acquire wrote state while acquire-lock was held")
        self.assertFalse((self.state / "capture-owner").exists())
        self.assertFalse((self.state / "request").exists())

    def test_stop_child_grace_polls_after_sigkill(self):
        text = SCRIPT.read_text()
        stop_fn = text.split("    stop_child() {", 1)[1].split("    start_child \"$@\"", 1)[0]
        # Scenario 1: grandchild exits after 2 zero-signal polls -> stop_child succeeds.
        harness_ok = (
            "set -eu\n"
            "child=9999\n"
            "polls=0\n"
            "kill() { return 1; }\n"
            "wait() { return 0; }\n"
            "sleep() { :; }\n"
            "kill_group() {\n"
            "  if [ \"$1\" = 0 ]; then\n"
            "    polls=$((polls + 1))\n"
            "    [ \"$polls\" -le 2 ] && return 0 || return 1\n"
            "  fi\n"
            "  return 0\n"
            "}\n"
            "stop_child() {" + stop_fn + "\n"
            "stop_child\n"
            "printf 'POLLS=%s CHILD=%s\\n' \"$polls\" \"$child\"\n"
        )
        ok = subprocess.run(["sh", "-c", harness_ok], capture_output=True, text=True, timeout=5)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("POLLS=4 CHILD=", ok.stdout)

        # Scenario 2: residual descendant never exits -> stop_child still fails closed.
        harness_stuck = (
            "set -eu\n"
            "child=9999\n"
            "polls=0\n"
            "kill() { return 1; }\n"
            "wait() { return 0; }\n"
            "sleep() { :; }\n"
            "kill_group() {\n"
            "  if [ \"$1\" = 0 ]; then polls=$((polls + 1)); return 0; fi\n"
            "  return 0\n"
            "}\n"
            "stop_child() {" + stop_fn + "\n"
            "stop_child\n"
        )
        stuck = subprocess.run(["sh", "-c", harness_stuck], capture_output=True, text=True, timeout=5)
        self.assertNotEqual(stuck.returncode, 0)


if __name__ == "__main__":
    unittest.main()
