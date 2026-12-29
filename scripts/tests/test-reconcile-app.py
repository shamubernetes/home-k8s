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

FAKE_KUBECTL = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
with Path(os.environ["FAKE_KUBECTL_LOG"]).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\\n")

if args[:1] == ["kustomize"]:
    print(
        "apiVersion: external-secrets.io/v1\\n"
        "kind: ExternalSecret\\n"
        "metadata:\\n"
        "  name: demo-secret\\n"
        "---\\n"
        "apiVersion: helm.toolkit.fluxcd.io/v2\\n"
        "kind: HelmRelease\\n"
        "metadata:\\n"
        "  name: demo\\n"
    )
    raise SystemExit(0)

if "get" in args and "deployment" in args:
    if "--no-headers" in args:
        print("demo   1/1   1   1   10s")
    else:
        print("demo")
    raise SystemExit(0)

if "get" in args and any("ingress" in a for a in args):
    print("error: the server doesn't have a resource type \\"ingress\\"", file=sys.stderr)
    raise SystemExit(1)

raise SystemExit(0)
"""


class ReconcileAppTests(unittest.TestCase):
    def test_reconcile_app_waits_for_resources_and_queries_httproute(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            log_path = temp / "kubectl.jsonl"
            write_executable(bin_dir / "kubectl", FAKE_KUBECTL)

            app_dir = temp / "kubernetes/apps/tools/demo/app"
            app_dir.mkdir(parents=True)
            (temp / "kubernetes/apps/tools/demo/ks.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\nkind: Kustomization\n",
                encoding="utf-8",
            )

            result = subprocess.run(
                [str(SCRIPT), "kubernetes/apps/tools/demo/app"],
                cwd=temp,
                env=clean_subprocess_env(bin_dir, {"FAKE_KUBECTL_LOG": str(log_path)}),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            self.assertIn(
                ["wait", "--for=condition=Ready", "kustomization/demo", "-n", "flux-system", "--timeout=900s"],
                calls,
            )
            self.assertIn(
                ["wait", "--for=condition=Ready", "externalsecret/demo-secret", "-n", "tools", "--timeout=300s"],
                calls,
            )
            self.assertIn(
                ["wait", "--for=condition=Ready", "helmrelease/demo", "-n", "tools", "--timeout=600s"],
                calls,
            )
            self.assertIn(
                ["wait", "--for=condition=Available", "deployment/demo", "-n", "tools", "--timeout=600s"],
                calls,
            )
            self.assertEqual(
                calls[-1],
                [
                    "get",
                    "externalsecret,helmrelease,pod,svc,httproute",
                    "-n",
                    "tools",
                    "-l",
                    "app.kubernetes.io/name=demo",
                    "-o",
                    "wide",
                ],
            )
            self.assertFalse(
                any("ingress" in arg for call in calls for arg in call),
                f"unexpected retired ingress query: {calls}",
            )

    def test_reconcile_app_fails_when_ks_yaml_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            write_executable(bin_dir / "kubectl", "#!/bin/sh\nexit 0\n")

            result = subprocess.run(
                [str(SCRIPT), "tools/missing"],
                cwd=temp,
                env=clean_subprocess_env(bin_dir),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("missing ks.yaml", result.stderr)


if __name__ == "__main__":
    unittest.main()
