#!/usr/bin/env python3
"""Offline unit tests for scripts/reconcile-app."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from lib.test_helpers import REPO_ROOT, clean_subprocess_env, write_executable

SCRIPT = REPO_ROOT / "scripts/reconcile-app"

FAKE_VERIFY = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path(os.environ["FAKE_VERIFY_LOG"]).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
"""


class ReconcileAppTests(unittest.TestCase):
    def _make_demo_root(self, temp: Path) -> Path:
        app_dir = temp / "kubernetes/apps/tools/demo/app"
        app_dir.mkdir(parents=True)
        (temp / "kubernetes/apps/tools/demo/ks.yaml").write_text(
            "apiVersion: kustomize.toolkit.fluxcd.io/v1\nkind: Kustomization\n",
            encoding="utf-8",
        )
        return temp

    def test_reconcile_app_delegates_commit_and_namespace_to_verify_rollout(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            write_executable(bin_dir / "kubectl", "#!/bin/sh\nexit 0\n")
            write_executable(bin_dir / "yq", "#!/bin/sh\nexit 0\n")
            fake_verify = write_executable(bin_dir / "verify-rollout", FAKE_VERIFY)
            log_path = temp / "verify-args.json"
            self._make_demo_root(temp)

            sha = "a" * 40
            result = subprocess.run(
                [str(SCRIPT), "--commit", sha, "kubernetes/apps/tools/demo/app", "custom-ns"],
                cwd=temp,
                env=clean_subprocess_env(
                    bin_dir,
                    {"VERIFY_ROLLOUT_BIN": str(fake_verify), "FAKE_VERIFY_LOG": str(log_path)},
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertEqual(
                json.loads(log_path.read_text(encoding="utf-8")),
                ["--app", "tools/demo", "--commit", sha, "--namespace", "custom-ns"],
            )

    def test_reconcile_app_warns_without_commit_and_uses_unpinned_mode(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            write_executable(bin_dir / "kubectl", "#!/bin/sh\nexit 0\n")
            write_executable(bin_dir / "yq", "#!/bin/sh\nexit 0\n")
            fake_verify = write_executable(bin_dir / "verify-rollout", FAKE_VERIFY)
            log_path = temp / "verify-args.json"
            self._make_demo_root(temp)

            result = subprocess.run(
                [str(SCRIPT), "tools/demo"],
                cwd=temp,
                env=clean_subprocess_env(
                    bin_dir,
                    {"VERIFY_ROLLOUT_BIN": str(fake_verify), "FAKE_VERIFY_LOG": str(log_path)},
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("no --commit provided", result.stderr)
            self.assertEqual(
                json.loads(log_path.read_text(encoding="utf-8")),
                ["--app", "tools/demo", "--allow-unpinned-revision"],
            )

    def test_reconcile_app_fails_when_ks_yaml_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            write_executable(bin_dir / "kubectl", "#!/bin/sh\nexit 0\n")
            write_executable(bin_dir / "yq", "#!/bin/sh\nexit 0\n")

            result = subprocess.run(
                [str(SCRIPT), "tools/missing"],
                cwd=temp,
                env=clean_subprocess_env(bin_dir),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("missing ks.yaml", result.stderr)

    def test_reconcile_app_resolves_repo_root_from_subdirectory_under_system_bash(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            git_env = {**clean_subprocess_env(), "GIT_CONFIG_PARAMETERS": "'maintenance.auto=false'"}
            subprocess.run(["git", "init", "-q"], cwd=temp, env=git_env, check=True)
            self._make_demo_root(temp)

            bin_dir = temp / "bin"
            bin_dir.mkdir()
            write_executable(bin_dir / "kubectl", "#!/bin/sh\nexit 0\n")
            write_executable(bin_dir / "yq", "#!/bin/sh\nexit 0\n")
            fake_verify = write_executable(
                bin_dir / "verify-rollout",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path(os.environ["FAKE_VERIFY_LOG"]).write_text(
    json.dumps({"argv": sys.argv[1:], "repo_root": os.environ.get("HOME_K8S_REPO_ROOT")}),
    encoding="utf-8",
)
""",
            )
            log_path = temp / "verify-args.json"
            subdir = temp / "kubernetes/apps/tools/demo/app"
            sha = "b" * 40
            bash_bin = "/bin/bash" if Path("/bin/bash").is_file() else "bash"

            result = subprocess.run(
                [bash_bin, str(SCRIPT), "--commit", sha, "tools/demo"],
                cwd=subdir,
                env=clean_subprocess_env(
                    bin_dir,
                    {"VERIFY_ROLLOUT_BIN": str(fake_verify), "FAKE_VERIFY_LOG": str(log_path)},
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            recorded = json.loads(log_path.read_text(encoding="utf-8"))
            self.assertEqual(recorded["argv"], ["--app", "tools/demo", "--commit", sha])
            self.assertEqual(Path(recorded["repo_root"]).resolve(), temp.resolve())


if __name__ == "__main__":
    unittest.main()
