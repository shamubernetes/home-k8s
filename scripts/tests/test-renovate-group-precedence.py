#!/usr/bin/env python3
from __future__ import annotations

import unittest

from lib.test_helpers import REPO_ROOT, load_json5

COMMIT_MESSAGES_PRESET = (
    "github>shamubernetes/home-k8s//.github/renovate/commitmessages.json5"
)
PACKAGE_RULES_PRESET = (
    "github>shamubernetes/home-k8s//.github/renovate/packageRules.json5"
)


class RenovateGroupPrecedenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.repo_root = REPO_ROOT
        cls.config = load_json5(cls.repo_root / ".github" / "renovate.json5")
        cls.rules = load_json5(
            cls.repo_root / ".github" / "renovate" / "packageRules.json5"
        )["packageRules"]

    def test_groups_load_after_generic_commit_message_rules(self) -> None:
        extends = self.config["extends"]
        self.assertLess(
            extends.index(COMMIT_MESSAGES_PRESET),
            extends.index(PACKAGE_RULES_PRESET),
            "generic manager scopes must not override grouped PR scopes",
        )

    def test_every_explicit_group_uses_group_scope(self) -> None:
        grouped_rules = [rule for rule in self.rules if "groupName" in rule]
        self.assertTrue(grouped_rules, "expected explicit Renovate groups")
        for rule in grouped_rules:
            with self.subTest(group=rule["groupName"]):
                self.assertEqual(rule.get("semanticCommitScope"), "group")


if __name__ == "__main__":
    unittest.main()
