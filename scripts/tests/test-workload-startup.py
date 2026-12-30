#!/usr/bin/env python3
"""Verify workload startup survives slow or failing upstreams (K8S-187)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

from lib.test_helpers import REPO_ROOT, clean_subprocess_env, load_yaml, write_executable

APPS_ROOT = REPO_ROOT / "kubernetes" / "apps"
CONFIG_DIR = "/config/Library/Application Support/Plex Media Server"
OLD_COMMIT = "a" * 40
NEW_COMMIT = "b" * 40

# Serves $RESPONSES/commit and $RESPONSES/archive. A missing file is GitHub's rate limit:
# curl prints the error body and succeeds, unless -f makes it exit 22 with no output.
FAKE_CURL = """#!/bin/sh
fail= out=/dev/stdout
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift ;;
    -H|--connect-timeout|--max-time) shift ;;
    https://api.github.com/*) response=$RESPONSES/commit ;;
    https://github.com/*) response=$RESPONSES/archive ;;
    -*f*) fail=1 ;;
  esac
  shift
done
if [ -f "$response" ]; then cat "$response" > "$out"; exit; fi
[ -z "$fail" ] || exit 22
echo '{"message": "API rate limit exceeded"}' > "$out"
"""


def container(app: str, controller: str, kind: str, name: str) -> dict:
    release = load_yaml(APPS_ROOT / app / "app" / "helmrelease.yaml")
    return release["spec"]["values"]["controllers"][controller][kind][name]


class PlexPluginUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config = root / "config"
        self.responses = root / "responses"
        self.bin = root / "bin"
        for directory in (self.config, self.responses, self.bin):
            directory.mkdir()
        write_executable(self.bin / "curl", FAKE_CURL)
        self.plugins = [
            self.config / "Plug-ins" / "Hama.bundle",
            self.config / "Scanners" / "Series" / "Absolute Series Scanner",
        ]
        for plugin in self.plugins:
            plugin.mkdir(parents=True)
            (plugin / ".commit").write_text(OLD_COMMIT + "\n")
            (plugin / "old.py").write_text("installed")

    def run_init(self) -> subprocess.CompletedProcess[str]:
        script = container("media/plex", "plex", "initContainers", "hamass")["command"][-1]
        self.assertIn(CONFIG_DIR, script)
        return subprocess.run(
            ["sh", "-c", script.replace(CONFIG_DIR, str(self.config))],
            env=clean_subprocess_env(self.bin, {"RESPONSES": str(self.responses)}),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def files(self) -> list[dict[str, str]]:
        return [
            {str(f.relative_to(p)): f.read_text().strip() for f in p.rglob("*") if f.is_file()}
            for p in self.plugins
        ]

    def serve(self, commit: str) -> None:
        (self.responses / "commit").write_text(json.dumps({"sha": commit}, indent=2))

    def test_failed_update_keeps_installed_plugins(self) -> None:
        installed = self.files()
        for case, commit, archive in (
            ("rate-limited API", None, None),
            ("empty commit", "", None),
            ("failed download", NEW_COMMIT, None),
            ("corrupt archive", NEW_COMMIT, "not a zip"),
        ):
            with self.subTest(case):
                if commit is not None:
                    self.serve(commit)
                if archive is not None:
                    (self.responses / "archive").write_text(archive)
                result = self.run_init()
                self.assertEqual(self.files(), installed)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr.count("WARNING"), len(self.plugins))

    def test_new_commit_replaces_the_plugin(self) -> None:
        self.serve(NEW_COMMIT)
        with zipfile.ZipFile(self.responses / "archive", "w") as archive:
            archive.writestr("plugin-master/new.py", "updated")
        result = self.run_init()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.files(), [{".commit": NEW_COMMIT, "new.py": "updated"}] * 2)
        self.assertEqual(sorted(p.name for p in self.config.iterdir()), ["Plug-ins", "Scanners"])

    def test_interrupted_swap_is_recovered(self) -> None:
        installed = self.files()
        for plugin, name in zip(self.plugins, ("HAMA", "Absolute Series Scanner")):
            staging = self.config / f".staging-{name}"
            staging.mkdir()
            plugin.rename(staging / "previous")
        self.run_init()
        self.assertEqual(self.files(), installed)


class OpenVikingStartupTests(unittest.TestCase):
    def test_app_waits_as_long_as_the_model_pull_may_take(self) -> None:
        def startup_seconds(name: str) -> int:
            probe = container("tools/openviking", "openviking", "containers", name)["probes"]["startup"]["spec"]
            return probe["periodSeconds"] * probe["failureThreshold"]

        self.assertGreaterEqual(startup_seconds("app"), startup_seconds("ollama"))


if __name__ == "__main__":
    unittest.main()
