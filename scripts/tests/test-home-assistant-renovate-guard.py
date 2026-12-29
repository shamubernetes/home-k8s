#!/usr/bin/env python3
from __future__ import annotations

import ast
import unittest

from lib.test_helpers import REPO_ROOT, load_json5, load_yaml

RULE_DESCRIPTION = "Home Assistant core uses the rehearsed upgrade workflow"
TARGET_FILE = "kubernetes/apps/home-assistant/home-assistant/app/helmrelease.yaml"
BLOCKED_PACKAGES = {"ghcr.io/home-operations/home-assistant"}


class HomeAssistantRenovateGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.repo_root = REPO_ROOT
        cls.rules = load_json5(
            cls.repo_root / ".github" / "renovate" / "packageRules.json5"
        )["packageRules"]
        cls.manifest = (cls.repo_root / TARGET_FILE).read_text()
        cls.helmrelease = load_yaml(cls.repo_root / TARGET_FILE)

    def test_guard_is_exact_and_disabled(self) -> None:
        matching = [
            rule for rule in self.rules if rule.get("description") == RULE_DESCRIPTION
        ]
        self.assertEqual(len(matching), 1, "expected exactly one HA core guard")
        rule = matching[0]
        self.assertIs(rule.get("enabled"), False)
        self.assertEqual(rule.get("matchFileNames"), [TARGET_FILE])
        self.assertEqual(set(rule.get("matchPackageNames", [])), BLOCKED_PACKAGES)

    def test_guarded_dependencies_exist_in_target_manifest(self) -> None:
        for package in BLOCKED_PACKAGES:
            self.assertIn(package, self.manifest)
        self.assertIn(
            "# renovate: datasource=github-releases depName=hacs/integration",
            self.manifest,
        )
        self.assertRegex(
            self.manifest,
            r"(?m)^\s*HACS_VERSION:\s*\d+\.\d+\.\d+$",
        )

    def test_hacs_is_an_install_if_missing_bootstrap(self) -> None:
        values = self.helmrelease["spec"]["values"]
        init_containers = values["controllers"]["home-assistant"]["initContainers"]
        self.assertIn("bootstrap-hacs", init_containers)
        hacs = init_containers["bootstrap-hacs"]
        self.assertIs(hacs.get("enabled"), True)
        self.assertEqual(
            hacs["image"]["repository"],
            "ghcr.io/home-operations/home-assistant",
        )
        self.assertEqual(hacs.get("command"), ["python", "-c"])
        self.assertIsInstance(hacs.get("args"), list)
        self.assertEqual(len(hacs["args"]), 1)
        ast.parse(hacs["args"][0])
        self.assertRegex(str(hacs["env"]["HACS_VERSION"]), r"^\d+\.\d+\.\d+$")
        config_mounts = values["persistence"]["config"]["globalMounts"]
        self.assertIn({"path": "/config"}, config_mounts)

    def test_hacs_bootstrap_baseline_is_renovated_normally(self) -> None:
        matching = [
            rule for rule in self.rules if rule.get("description") == RULE_DESCRIPTION
        ]
        self.assertNotIn("hacs/integration", matching[0]["matchPackageNames"])

    def test_vscode_identity_is_generated_without_an_editor_sidecar(self) -> None:
        values = self.helmrelease["spec"]["values"]
        controller = values["controllers"]["home-assistant"]
        init_containers = controller["initContainers"]
        self.assertIn("init-vscode-identity", init_containers)
        identity_init = init_containers["init-vscode-identity"]
        self.assertIs(identity_init.get("enabled", True), True)
        self.assertEqual(
            identity_init["image"]["repository"],
            "ghcr.io/home-operations/home-assistant",
        )
        self.assertEqual(identity_init.get("command"), ["python", "-c"])
        self.assertIsInstance(identity_init.get("args"), list)
        self.assertEqual(len(identity_init["args"]), 1)
        ast.parse(identity_init["args"][0])

        pod_security = values["defaultPodOptions"]["securityContext"]
        self.assertEqual(pod_security["runAsUser"], 568)
        self.assertEqual(pod_security["runAsGroup"], 568)

        identity_volume = values["persistence"]["vscode-identity"]
        self.assertEqual(identity_volume["type"], "emptyDir")
        advanced_mounts = identity_volume["advancedMounts"]["home-assistant"]
        self.assertEqual(
            advanced_mounts["init-vscode-identity"],
            [{"path": "/identity"}],
        )
        self.assertEqual(
            advanced_mounts["app"],
            [
                {"path": "/etc/passwd", "subPath": "passwd", "readOnly": True},
                {"path": "/etc/group", "subPath": "group", "readOnly": True},
            ],
        )
        self.assertIs(controller["containers"]["code-server"].get("enabled"), False)

    def test_unrelated_dependencies_are_not_disabled(self) -> None:
        matching = [
            rule for rule in self.rules if rule.get("description") == RULE_DESCRIPTION
        ]
        self.assertEqual(len(matching), 1, "expected exactly one HA core guard")
        blocked = set(matching[0].get("matchPackageNames", []))
        for package in {
            "ghcr.io/home-operations/postgres-init",
            "ghcr.io/coder/code-server",
        }:
            self.assertNotIn(package, blocked)
            self.assertIn(package, self.manifest)


if __name__ == "__main__":
    unittest.main()
