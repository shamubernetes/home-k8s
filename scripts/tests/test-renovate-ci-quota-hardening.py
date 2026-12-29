#!/usr/bin/env python3

from __future__ import annotations

import pathlib
import re
import tomllib
import unittest

ROOT = pathlib.Path(__file__).parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


class RenovateCIQuotaHardeningTests(unittest.TestCase):
    def test_pr_workflows_cancel_superseded_runs(self) -> None:
        for workflow in sorted(WORKFLOWS.glob("*.yaml")):
            text = workflow.read_text()
            if not any(
                trigger in text
                for trigger in ("pull_request:", "pull_request_target:", "workflow_run:")
            ):
                continue
            with self.subTest(workflow=workflow.name):
                self.assertIn("concurrency:", text)
                self.assertIn("cancel-in-progress: true", text)

    def test_registry_gate_uses_pull_request_concurrency(self) -> None:
        text = (WORKFLOWS / "image-gate.yaml").read_text()
        self.assertIn("github.event.pull_request.number", text)
        self.assertNotIn("workflow_run:", text)
        self.assertFalse((WORKFLOWS / "image-pull.yaml").exists())

    def test_mise_installs_use_cache_and_avoid_github_bootstrap(self) -> None:
        blocks = []
        for workflow in sorted(WORKFLOWS.glob("*.yaml")):
            text = workflow.read_text()
            for block in re.findall(
                r"uses: jdx/mise-action@[^\n]+\n(?P<block>(?:\s{6,}.*\n)*)",
                text,
            ):
                blocks.append((workflow.name, block))
        self.assertTrue(blocks)
        for workflow_name, block in blocks:
            with self.subTest(workflow=workflow_name, block=block):
                if workflow_name == "publish-schemas.yaml":
                    self.assertIn("cache: false", block)
                else:
                    self.assertIn("cache: true", block)
                self.assertIn("fetch_from_github: false", block)

    def test_mise_lock_is_enforced(self) -> None:
        config = (ROOT / ".mise.toml").read_text()
        lockfile = (ROOT / "mise.lock").read_text()
        self.assertIn('MISE_LOCKED = "1"', config)
        self.assertIn('"platforms.linux-x64"', lockfile)
        self.assertIn('"platforms.macos-arm64"', lockfile)

    def test_yq_has_locked_platform_artifacts(self) -> None:
        config = (ROOT / ".mise.toml").read_text()
        lockfile = (ROOT / "mise.lock").read_text()
        version = tomllib.loads(config)["tools"]["yq"]
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        self.assertNotIn("asdf-yq", config)
        entries = tomllib.loads(lockfile)["tools"]["yq"]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["version"], version)
        self.assertEqual(entry["backend"], "aqua:mikefarah/yq")
        for platform, artifact in (
            ("linux-x64", "yq_linux_amd64"),
            ("macos-arm64", "yq_darwin_arm64"),
        ):
            with self.subTest(platform=platform):
                locked = entry[f"platforms.{platform}"]
                self.assertRegex(locked["checksum"], r"^sha256:[0-9a-f]{64}$")
                self.assertEqual(
                    locked["url"],
                    f"https://github.com/mikefarah/yq/releases/download/v{version}/{artifact}",
                )
                self.assertEqual(locked["provenance"], "cosign")

if __name__ == "__main__":
    unittest.main()