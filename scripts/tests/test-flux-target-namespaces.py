#!/usr/bin/env python3
"""Fail when a Flux Kustomization targets a namespace that no applied manifest creates."""
from __future__ import annotations

from pathlib import Path
import unittest

from lib.test_helpers import REPO_ROOT, load_yaml_docs

SUMMARY = (
    'select(tag == "!!map") | select(.kind == "Namespace" or .kind == "Kustomization") | explode(.) | '
    '{"file": filename, "api": .apiVersion, "kind": .kind, "name": .metadata.name, '
    '"target": .spec.targetNamespace, "resources": .resources}'
)


class FluxTargetNamespaceTests(unittest.TestCase):
    def test_every_target_namespace_is_created_by_an_applied_manifest(self) -> None:
        rows = load_yaml_docs(
            *sorted((REPO_ROOT / "kubernetes").rglob("*.yaml")), expression=SUMMARY
        )
        listed = {
            (Path(row["file"]).parent / resource).resolve()
            for row in rows
            for resource in row["resources"] or []
            if "://" not in resource
        }
        created = {
            row["name"]
            for row in rows
            if row["kind"] == "Namespace" and Path(row["file"]).resolve() in listed
        }
        targeted = {
            row["target"]
            for row in rows
            if row["api"].startswith("kustomize.toolkit.fluxcd.io/") and row["target"]
        }
        self.assertIn("services", targeted)
        self.assertEqual(targeted - created, set())


if __name__ == "__main__":
    unittest.main()
