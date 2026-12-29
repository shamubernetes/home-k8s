#!/usr/bin/env python3
"""Offline unit tests for scripts/verify-firecrawl-live."""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from lib.test_helpers import REPO_ROOT, clean_subprocess_env, write_executable

SCRIPT = REPO_ROOT / "scripts/verify-firecrawl-live"
MANIFEST = REPO_ROOT / "kubernetes/apps/tools/firecrawl/app/ocirepository.yaml"

FAKE_KUBECTL = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
stdin_data = sys.stdin.read() if "exec" in args else ""
with Path(os.environ["FAKE_KUBECTL_LOG"]).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"argv": args, "stdin": stdin_data}) + "\\n")

if args[:4] == ["-n", "flux-system", "get", "gitrepository"]:
    print(os.environ["FAKE_GIT_REV"])
    raise SystemExit(0)

if args[:4] == ["-n", "tools", "get", "ocirepository"]:
    print(os.environ["FAKE_OCI_REV"])
    raise SystemExit(0)

if args[:4] == ["-n", "tools", "get", "helmrelease"]:
    print(os.environ["FAKE_CHART_VERSION"])
    raise SystemExit(0)

if args[:3] == ["-n", "tools", "get"] and len(args) == 4:
    present = os.environ.get("FAKE_BUNDLED_PRESENT", "")
    if present and args[3] == present:
        print(args[3])
        raise SystemExit(0)
    raise SystemExit(1)

if "exec" in args:
    raise SystemExit(int(os.environ.get("FAKE_EXEC_EXIT", "0")))

raise SystemExit(0)
"""

FAKE_CURL = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

with Path(os.environ["FAKE_CURL_LOG"]).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")

sys.stdout.write(os.environ.get("FAKE_HTTP_STATUS", "200"))
"""


def load_expected_firecrawl_pin() -> tuple[str, str]:
    text = MANIFEST.read_text(encoding="utf-8")
    version_match = re.search(r"^\s*tag:\s*(\S+)\s*$", text, flags=re.MULTILINE)
    digest_match = re.search(
        r"^\s*digest:\s*(sha256:[0-9a-f]{64})\s*$",
        text,
        flags=re.MULTILINE,
    )
    if not version_match or not digest_match:
        raise AssertionError(f"Could not parse version/digest from {MANIFEST}")
    return version_match.group(1), digest_match.group(1)


class VerifyFirecrawlLiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.version, cls.digest = load_expected_firecrawl_pin()

    def run_script(
        self,
        args: list[str],
        *,
        git_rev: str = "main@sha1:" + "a" * 40,
        oci_rev: str | None = None,
        chart_version: str | None = None,
        bundled_present: str = "",
        http_status: str = "200",
    ) -> tuple[subprocess.CompletedProcess[str], list[dict[str, object]], list[list[str]]]:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            kubectl_log = temp / "kubectl.jsonl"
            curl_log = temp / "curl.jsonl"
            write_executable(bin_dir / "kubectl", FAKE_KUBECTL)
            write_executable(bin_dir / "curl", FAKE_CURL)

            env = clean_subprocess_env(
                bin_dir,
                {
                    "FAKE_KUBECTL_LOG": str(kubectl_log),
                    "FAKE_CURL_LOG": str(curl_log),
                    "FAKE_GIT_REV": git_rev,
                    "FAKE_OCI_REV": oci_rev if oci_rev is not None else self.digest,
                    "FAKE_CHART_VERSION": chart_version if chart_version is not None else self.version,
                    "FAKE_BUNDLED_PRESENT": bundled_present,
                    "FAKE_HTTP_STATUS": http_status,
                },
            )
            res = subprocess.run(
                [str(SCRIPT), *args],
                cwd=REPO_ROOT,
                env=env,
                text=True,
                capture_output=True,
            )
            kubectl_calls = (
                [json.loads(line) for line in kubectl_log.read_text(encoding="utf-8").splitlines()]
                if kubectl_log.exists()
                else []
            )
            curl_calls = (
                [json.loads(line) for line in curl_log.read_text(encoding="utf-8").splitlines()]
                if curl_log.exists()
                else []
            )
            return res, kubectl_calls, curl_calls

    def test_rejects_invalid_expected_git_revision(self) -> None:
        res, kubectl_calls, curl_calls = self.run_script(["not-a-sha"])
        self.assertEqual(res.returncode, 2)
        self.assertIn("invalid expected Git revision", res.stderr)
        self.assertEqual(kubectl_calls, [])
        self.assertEqual(curl_calls, [])

    def test_passes_with_expected_revision_digest_and_http_200(self) -> None:
        expected_sha = "a" * 40
        res, kubectl_calls, curl_calls = self.run_script(
            [expected_sha],
            chart_version=f"{self.version}+deadbeef",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(f"Firecrawl {self.version} verified live at {self.digest}", res.stdout)

        exec_calls = [c for c in kubectl_calls if "exec" in c["argv"]]
        self.assertEqual(len(exec_calls), 1)
        self.assertIn("dragonfly.database.svc.cluster.local", exec_calls[0]["stdin"])
        self.assertIn("postgres17-pooler.database.svc.cluster.local", exec_calls[0]["stdin"])
        self.assertIn("rabbitmq.database.svc.cluster.local", exec_calls[0]["stdin"])
        self.assertEqual(len(curl_calls), 1)
        self.assertEqual(curl_calls[0][-1], "https://firecrawl.thezoo.house")

    def test_passes_with_tag_and_digest_oci_revision(self) -> None:
        res, _, _ = self.run_script([], oci_rev=f"{self.version}@{self.digest}")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(f"Firecrawl {self.version} verified live at {self.digest}", res.stdout)

    def test_rejects_mismatched_oci_digest(self) -> None:
        wrong_digest = "sha256:" + "0" * 64
        res, _, curl_calls = self.run_script([], oci_rev=f"{self.version}@{wrong_digest}")
        self.assertEqual(res.returncode, 1)
        self.assertIn("unexpected Firecrawl source revision", res.stderr)
        self.assertEqual(curl_calls, [])

    def test_rejects_mismatched_chart_version(self) -> None:
        res, _, curl_calls = self.run_script([], chart_version="0.0.1-wrong")
        self.assertEqual(res.returncode, 1)
        self.assertIn("unexpected live Firecrawl chart version", res.stderr)
        self.assertEqual(curl_calls, [])

    def test_rejects_bundled_dependency_resource(self) -> None:
        res, _, curl_calls = self.run_script([], bundled_present="service/firecrawl-redis")
        self.assertEqual(res.returncode, 1)
        self.assertIn("bundled dependency unexpectedly exists: service/firecrawl-redis", res.stderr)
        self.assertEqual(curl_calls, [])

    def test_rejects_non_200_http_response(self) -> None:
        res, _, curl_calls = self.run_script([], http_status="503")
        self.assertEqual(res.returncode, 1)
        self.assertIn("Firecrawl route returned HTTP 503", res.stderr)
        self.assertEqual(len(curl_calls), 1)


if __name__ == "__main__":
    unittest.main()
