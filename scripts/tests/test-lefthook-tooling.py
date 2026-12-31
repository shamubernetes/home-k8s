#!/usr/bin/env python3
"""Deterministic tests for Lefthook pre-commit wiring, Mise postinstall safety, and ShellCheck helper."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib
import unittest

from lib.test_helpers import REPO_ROOT, clean_subprocess_env, write_executable

MISE_CONFIG = REPO_ROOT / ".mise.toml"
MISE_LOCK = REPO_ROOT / "mise.lock"
LEFTHOOK_CONFIG = REPO_ROOT / ".lefthook.toml"
LINT_SHELLCHECK = REPO_ROOT / "scripts" / "lint-shellcheck"


class LefthookToolingTests(unittest.TestCase):
    def test_mise_pins_and_locks_lefthook_for_linux_and_macos(self) -> None:
        config = tomllib.loads(MISE_CONFIG.read_text(encoding="utf-8"))
        tools = config.get("tools") or {}
        self.assertIn("lefthook", tools, ".mise.toml must pin lefthook")
        version = tools["lefthook"]
        self.assertRegex(str(version), r"^\d+\.\d+\.\d+$")

        lock = tomllib.loads(MISE_LOCK.read_text(encoding="utf-8"))
        lock_tools = lock.get("tools") or {}
        self.assertIn("lefthook", lock_tools, "mise.lock must lock lefthook")
        entry = lock_tools["lefthook"][0]
        self.assertEqual(entry["version"], str(version))
        for platform in ("platforms.linux-x64", "platforms.macos-arm64"):
            with self.subTest(platform=platform):
                self.assertIn(platform, entry)
                self.assertRegex(entry[platform]["checksum"], r"^sha256:[0-9a-f]{64}$")

    def test_mise_reads_main_checkout_credentials_in_a_worktree_and_keeps_caller_values(self) -> None:
        paths = {
            "KUBECONFIG": "kubernetes/kubeconfig",
            "K8S_AUTH_KUBECONFIG": "kubernetes/kubeconfig",
            "SOPS_AGE_KEY_FILE": "age.key",
            "TALOSCONFIG": "talos/clusterconfig/talosconfig",
        }
        mise = shutil.which("mise")
        self.assertIsNotNone(mise, "mise must be on PATH")

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            main, worktree = tmp / "main", tmp / "worktree"
            main.mkdir()
            shutil.copy(MISE_CONFIG, main / ".mise.toml")
            base = {
                "PATH": os.environ["PATH"],
                "HOME": str(tmp),
                "MISE_TRUSTED_CONFIG_PATHS": str(tmp),
                "MISE_OFFLINE": "1",
            }
            for args in (
                ["init", "--quiet"],
                ["add", ".mise.toml"],
                ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "--quiet", "-m", "fixture"],
                ["worktree", "add", "--quiet", str(worktree)],
            ):
                subprocess.run(["git", *args], cwd=main, env=base, check=True, capture_output=True, timeout=30)

            def mise_env(extra: dict[str, str]) -> dict[str, str]:
                result = subprocess.run(
                    [mise, "env", "--json"],
                    cwd=worktree,
                    env={**base, **extra},
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                values = json.loads(result.stdout)
                return {name: values[name] for name in paths}

            self.assertEqual(mise_env({}), {name: str(main / path) for name, path in paths.items()})
            caller = {name: f"/caller/{name}" for name in paths}
            self.assertEqual(mise_env(caller), caller)

    def test_mise_postinstall_hook_installs_locally_and_skips_ci_or_missing_binary(self) -> None:
        config = tomllib.loads(MISE_CONFIG.read_text(encoding="utf-8"))
        hooks = config.get("hooks") or {}
        postinstall = hooks.get("postinstall")
        self.assertIsInstance(postinstall, str, ".mise.toml must define [hooks].postinstall")
        self.assertIn("lefthook install", postinstall)

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            marker = tmp / "invoked"
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            write_executable(
                bin_dir / "lefthook",
                f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(marker)!r}\n",
            )

            # 1. Under CI=true, postinstall must exit 0 without calling lefthook.
            ci_env = clean_subprocess_env(bin_dir, {"CI": "true"})
            res_ci = subprocess.run(
                ["sh", "-c", postinstall],
                cwd=REPO_ROOT,
                env=ci_env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res_ci.returncode, 0, res_ci.stderr)
            self.assertFalse(marker.exists(), "postinstall must not run lefthook in CI")

            # 2. Outside CI with lefthook absent from PATH (e.g. partial mise install), exit 0 cleanly.
            minimal_bin = tmp / "minimal-bin"
            minimal_bin.mkdir()
            for tool in ("git", "sh"):
                resolved = shutil.which(tool)
                self.assertIsNotNone(resolved)
                (minimal_bin / tool).symlink_to(resolved)
            no_lh_env = clean_subprocess_env(minimal_bin, isolate_path=True)
            no_lh_env.pop("CI", None)
            res_missing = subprocess.run(
                ["sh", "-c", postinstall],
                cwd=REPO_ROOT,
                env=no_lh_env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res_missing.returncode, 0, res_missing.stderr)

            # 3. Locally in a git checkout with lefthook available, runs `lefthook install`.
            local_env = clean_subprocess_env(bin_dir)
            local_env.pop("CI", None)
            res_local = subprocess.run(
                ["sh", "-c", postinstall],
                cwd=REPO_ROOT,
                env=local_env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res_local.returncode, 0, res_local.stderr)
            self.assertEqual(marker.read_text(encoding="utf-8").strip(), "install")

    def test_lefthook_config_declares_required_pre_commit_validators(self) -> None:
        self.assertTrue(LEFTHOOK_CONFIG.is_file(), ".lefthook.toml must exist")
        config = tomllib.loads(LEFTHOOK_CONFIG.read_text(encoding="utf-8"))
        pre_commit = config.get("pre-commit") or {}
        jobs = pre_commit.get("jobs") or []
        commands = pre_commit.get("commands") or {}

        runs: dict[str, str] = {}
        if isinstance(jobs, list):
            for job in jobs:
                if isinstance(job, dict) and job.get("name") and job.get("run"):
                    runs[str(job["name"])] = str(job["run"])
        if isinstance(commands, dict):
            for name, spec in commands.items():
                if isinstance(spec, dict) and spec.get("run"):
                    runs[str(name)] = str(spec["run"])

        combined = "\n".join(runs.values())
        for expected in (
            "scripts/tests/test-generated-secrets.sh",
            "scripts/tests/test-yaml-schema-headers.py",
            "scripts/lint-shellcheck",
            "actionlint",
            "zizmor",
            "scripts/validate-yaml",
        ):
            with self.subTest(validator=expected):
                self.assertIn(expected, combined)

    def test_lint_shellcheck_filters_by_shebang_and_fails_closed(self) -> None:
        self.assertTrue(LINT_SHELLCHECK.is_file(), "scripts/lint-shellcheck must exist")
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            calls_log = tmp / "shellcheck-calls.log"
            write_executable(
                bin_dir / "shellcheck",
                "#!/usr/bin/env python3\n"
                "import os, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "with pathlib.Path(os.environ['FAKE_SC_LOG']).open('a', encoding='utf-8') as fh:\n"
                "    fh.write(' '.join(args) + '\\n')\n"
                "if any(a.endswith('bad-script') for a in args):\n"
                "    sys.stderr.write('SC2034: unused variable\\n')\n"
                "    raise SystemExit(1)\n",
            )
            env = clean_subprocess_env(bin_dir, {"FAKE_SC_LOG": str(calls_log)})

            py_file = tmp / "helper"
            py_file.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
            good_sh = tmp / "good-script"
            good_sh.write_text("#!/usr/bin/env bash\nset -euo pipefail\necho ok\n", encoding="utf-8")
            bad_sh = tmp / "bad-script"
            bad_sh.write_text("#!/usr/bin/env bash\nfoo=$bar\n", encoding="utf-8")
            plex_rel = "kubernetes/apps/observability/kuberhealthy/checks/scripts/plex-check.sh"

            # Passing Python + clean extensionless bash + Flux plex-check template routes each properly.
            ok = subprocess.run(
                [str(LINT_SHELLCHECK), str(py_file), str(good_sh), plex_rel],
                cwd=REPO_ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            logged = calls_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(logged), 2)
            self.assertEqual(logged[0], str(good_sh))
            self.assertEqual(logged[1], f"--exclude=SC2034,SC2157,SC2193 {plex_rel}")

            # Passing only non-shell files succeeds without invoking shellcheck.
            calls_log.unlink()
            noop = subprocess.run(
                [str(LINT_SHELLCHECK), str(py_file)],
                cwd=REPO_ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(noop.returncode, 0, noop.stderr)
            self.assertFalse(calls_log.exists())

            # Passing a failing shell script fails closed.
            bad = subprocess.run(
                [str(LINT_SHELLCHECK), str(py_file), str(bad_sh)],
                cwd=REPO_ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("SC2034", bad.stdout + bad.stderr)

    def test_generated_secrets_test_does_not_mutate_inherited_git_index(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            index_copy = tmp / "copied-index"
            git_index = subprocess.run(
                ["git", "rev-parse", "--git-path", "index"],
                cwd=REPO_ROOT,
                check=True,
                text=True,
                capture_output=True,
            ).stdout.strip()
            shutil.copy((REPO_ROOT / git_index).resolve(), index_copy)

            env = clean_subprocess_env(extra={"GIT_INDEX_FILE": str(index_copy)})
            res = subprocess.run(
                [str(REPO_ROOT / "scripts/tests/test-generated-secrets.sh")],
                cwd=REPO_ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)

            tracked = subprocess.run(
                ["git", "ls-files"],
                cwd=REPO_ROOT,
                env=env,
                check=True,
                text=True,
                capture_output=True,
            ).stdout.splitlines()
            self.assertNotIn("talos/clusterconfig/fake-node.yaml", tracked)


if __name__ == "__main__":
    unittest.main()
