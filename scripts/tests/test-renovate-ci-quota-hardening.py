#!/usr/bin/env python3

from __future__ import annotations

import re
import tomllib
import unittest

from lib.test_helpers import REPO_ROOT as ROOT, load_yaml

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

    def test_every_job_is_bounded(self) -> None:
        for workflow in sorted(WORKFLOWS.glob("*.yaml")):
            for name, job in load_yaml(workflow)["jobs"].items():
                with self.subTest(workflow=workflow.name, job=name):
                    self.assertIn("timeout-minutes", job)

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

    def test_scheduled_workflows_serialize_runs_and_publish_schemas_watches_recursive_paths(
        self,
    ) -> None:
        for workflow in sorted(WORKFLOWS.glob("*.yaml")):
            data = load_yaml(workflow)
            triggers = data.get("on") or {}
            if not isinstance(triggers, dict) or "schedule" not in triggers:
                continue
            with self.subTest(workflow=workflow.name):
                concurrency = data.get("concurrency")
                self.assertIsInstance(concurrency, dict)
                self.assertTrue(concurrency.get("group"))
                self.assertIs(concurrency.get("cancel-in-progress"), False)

        publish = load_yaml(WORKFLOWS / "publish-schemas.yaml")
        validate = load_yaml(WORKFLOWS / "schema-validate.yaml")
        self.assertEqual(
            publish.get("concurrency"),
            {"group": "publish-schemas", "cancel-in-progress": False},
        )
        publish_paths = publish["on"]["push"]["paths"]
        validate_paths = validate["on"]["pull_request"]["paths"]
        for expected_glob in (
            ".github/workflows/resources/schema-hacks/**",
            ".github/workflows/resources/schemas/**",
        ):
            self.assertIn(expected_glob, validate_paths)
            self.assertIn(expected_glob, publish_paths)
            self.assertNotIn(expected_glob.removesuffix("*"), publish_paths)

    def test_static_analysis_push_paths_cover_validated_configs(self) -> None:
        workflow = load_yaml(WORKFLOWS / "meta-static-analysis.yaml")
        push_paths = set(workflow["on"]["push"]["paths"])
        required_paths = {
            ".github/renovate.json5",
            ".github/renovate/**",
            "mise.lock",
            "kubernetes/flux/**",
            "kubernetes/templates/**",
            "talos/cluster.yaml",
            "talos/schematic.yaml",
            "talos/*.yaml.j2",
            "talos/nodes/**",
            "talos/patches/**",
        }
        self.assertEqual(required_paths - push_paths, set())


if __name__ == "__main__":
    unittest.main()
