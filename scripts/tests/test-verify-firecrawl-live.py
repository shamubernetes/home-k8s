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
    print(f"1|1|True|{os.environ['FAKE_GIT_REV']}")
    raise SystemExit(0)

if args[:4] == ["-n", "flux-system", "get", "kustomization"]:
    print(f"1|1|True|{os.environ['FAKE_GIT_REV']}")
    raise SystemExit(0)

if args[:4] == ["-n", "tools", "get", "ocirepository"]:
    print(f"1|1|True|{os.environ['FAKE_OCI_REV']}")
    raise SystemExit(0)

if args[:4] == ["-n", "tools", "get", "helmrelease"]:
    print(f"1|1|True|{os.environ['FAKE_CHART_VERSION']}")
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
                    "FIRECRAWL_POLL_INTERVAL": "0",
                    "FIRECRAWL_GIT_TIMEOUT": "0",
                    "FIRECRAWL_KS_TIMEOUT": "0",
                    "FIRECRAWL_OCI_TIMEOUT": "0",
                    "FIRECRAWL_HELM_TIMEOUT": "0",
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

    def test_polls_past_stale_ready_revisions_and_sets_curl_timeouts(self) -> None:
        expected_sha = "f" * 40
        stale_sha = "0" * 40
        stale_digest = "sha256:" + "0" * 64

        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            state_path = temp / "state.json"
            state_path.write_text(
                json.dumps({"git": 0, "ks": 0, "oci": 0, "hr": 0}),
                encoding="utf-8",
            )
            curl_log = temp / "curl.jsonl"
            write_executable(
                bin_dir / "kubectl",
                f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
state_file = Path(os.environ["FAKE_STATE"])
state = json.loads(state_file.read_text(encoding="utf-8"))

def bump(key):
    state[key] += 1
    state_file.write_text(json.dumps(state), encoding="utf-8")
    return state[key]

def emit_obj(obj):
    if "-o" in args:
        fmt = args[args.index("-o") + 1]
        if fmt == "json":
            print(json.dumps(obj))
            raise SystemExit(0)
        if fmt.startswith("jsonpath="):
            expr = fmt[len("jsonpath="):]
            if "lastAppliedRevision" in expr:
                ready = obj["status"]["conditions"][0]["status"]
                rev = obj["status"]["lastAppliedRevision"]
                if "|" in expr:
                    print(f"{{obj['metadata']['generation']}}|{{obj['status']['observedGeneration']}}|{{ready}}|{{rev}}")
                else:
                    print(rev)
                raise SystemExit(0)
            if "artifact.revision" in expr:
                ready = obj["status"]["conditions"][0]["status"]
                rev = obj["status"]["artifact"]["revision"]
                if "|" in expr:
                    print(f"{{obj['metadata']['generation']}}|{{obj['status']['observedGeneration']}}|{{ready}}|{{rev}}")
                else:
                    print(rev)
                raise SystemExit(0)
            if "chartVersion" in expr:
                ready = obj["status"]["conditions"][0]["status"]
                cv = obj["status"]["history"][0]["chartVersion"]
                if "|" in expr:
                    print(f"{{obj['metadata']['generation']}}|{{obj['status']['observedGeneration']}}|{{ready}}|{{cv}}")
                else:
                    print(cv)
                raise SystemExit(0)
    raise SystemExit(0)

if args[:4] == ["-n", "flux-system", "get", "gitrepository"]:
    n = bump("git")
    rev = "main@sha1:{stale_sha}" if n == 1 else "main@sha1:{expected_sha}"
    emit_obj({{
        "metadata": {{"generation": 1}},
        "status": {{"observedGeneration": 1, "conditions": [{{"type": "Ready", "status": "True"}}], "artifact": {{"revision": rev}}}},
    }})

if args[:4] == ["-n", "flux-system", "get", "kustomization"]:
    n = bump("ks")
    rev = "main@sha1:{stale_sha}" if n == 1 else "main@sha1:{expected_sha}"
    emit_obj({{
        "metadata": {{"generation": 2}},
        "status": {{"observedGeneration": 2, "conditions": [{{"type": "Ready", "status": "True"}}], "lastAppliedRevision": rev}},
    }})

if args[:4] == ["-n", "tools", "get", "ocirepository"]:
    n = bump("oci")
    rev = "0.0.1-old@{stale_digest}" if n == 1 else "{self.version}@{self.digest}"
    emit_obj({{
        "metadata": {{"generation": 3}},
        "status": {{"observedGeneration": 3, "conditions": [{{"type": "Ready", "status": "True"}}], "artifact": {{"revision": rev}}}},
    }})

if args[:4] == ["-n", "tools", "get", "helmrelease"]:
    n = bump("hr")
    cv = "0.0.1-old" if n == 1 else "{self.version}+deadbeef"
    emit_obj({{
        "metadata": {{"generation": 4}},
        "status": {{"observedGeneration": 4, "conditions": [{{"type": "Ready", "status": "True"}}], "history": [{{"chartVersion": cv}}]}},
    }})

if args[:3] == ["-n", "tools", "get"] and len(args) == 4:
    raise SystemExit(1)

if "exec" in args:
    sys.stdin.read()
    raise SystemExit(0)

raise SystemExit(0)
""",
            )
            write_executable(bin_dir / "curl", FAKE_CURL)
            bash_bin = "/bin/bash" if Path("/bin/bash").is_file() else "bash"
            env = clean_subprocess_env(
                bin_dir,
                {
                    "FAKE_STATE": str(state_path),
                    "FAKE_CURL_LOG": str(curl_log),
                    "FAKE_HTTP_STATUS": "200",
                    "FIRECRAWL_POLL_INTERVAL": "0",
                    "FIRECRAWL_GIT_TIMEOUT": "10",
                    "FIRECRAWL_KS_TIMEOUT": "10",
                    "FIRECRAWL_OCI_TIMEOUT": "10",
                    "FIRECRAWL_HELM_TIMEOUT": "10",
                },
            )
            res = subprocess.run(
                [bash_bin, str(SCRIPT), expected_sha],
                cwd=REPO_ROOT,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertGreaterEqual(state["git"], 2)
            self.assertGreaterEqual(state["ks"], 2)
            self.assertGreaterEqual(state["oci"], 2)
            self.assertGreaterEqual(state["hr"], 2)
            curl_calls = [json.loads(line) for line in curl_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(curl_calls), 1)
            self.assertIn("--connect-timeout", curl_calls[0])
            self.assertEqual(curl_calls[0][curl_calls[0].index("--connect-timeout") + 1], "10")
            self.assertIn("--max-time", curl_calls[0])
            self.assertEqual(curl_calls[0][curl_calls[0].index("--max-time") + 1], "30")

    def test_verifies_external_artifact_firecrawl_kustomization_and_rejects_stale_origin(self) -> None:
        expected_sha = "e" * 40
        stale_sha = "1" * 40
        ea_rev = "latest@sha256:" + "c" * 64
        stale_art = "latest@sha256:" + "d" * 64

        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            curl_log = temp / "curl.jsonl"
            write_executable(
                bin_dir / "kubectl",
                f"""#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
if args[:4] == ["-n", "flux-system", "get", "gitrepository"]:
    print("1|1|True|main@sha1:{expected_sha}")
    raise SystemExit(0)

if args[:4] == ["-n", "flux-system", "get", "kustomization"]:
    print(f"2|2|True|{{os.environ['FAKE_KS_REV']}}|ExternalArtifact|tools-firecrawl|")
    raise SystemExit(0)

if args[:4] == ["-n", "flux-system", "get", "externalartifact"]:
    print(f"1|1|True|{{os.environ['FAKE_EA_REV']}}|{{os.environ['FAKE_EA_ORIGIN']}}")
    raise SystemExit(0)

if args[:4] == ["-n", "tools", "get", "ocirepository"]:
    print("1|1|True|{self.version}@{self.digest}")
    raise SystemExit(0)

if args[:4] == ["-n", "tools", "get", "helmrelease"]:
    print("1|1|True|{self.version}+deadbeef")
    raise SystemExit(0)

if args[:3] == ["-n", "tools", "get"] and len(args) == 4:
    raise SystemExit(1)

if "exec" in args:
    sys.stdin.read()
    raise SystemExit(0)

raise SystemExit(0)
""",
            )
            write_executable(bin_dir / "curl", FAKE_CURL)
            base_env = {
                "FAKE_CURL_LOG": str(curl_log),
                "FAKE_HTTP_STATUS": "200",
                "FIRECRAWL_POLL_INTERVAL": "0",
                "FIRECRAWL_GIT_TIMEOUT": "0",
                "FIRECRAWL_KS_TIMEOUT": "0",
                "FIRECRAWL_OCI_TIMEOUT": "0",
                "FIRECRAWL_HELM_TIMEOUT": "0",
            }
            ok = subprocess.run(
                [str(SCRIPT), expected_sha],
                cwd=REPO_ROOT,
                env=clean_subprocess_env(
                    bin_dir,
                    {
                        **base_env,
                        "FAKE_KS_REV": ea_rev,
                        "FAKE_EA_REV": ea_rev,
                        "FAKE_EA_ORIGIN": f"main@sha1:{expected_sha}",
                    },
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)

            stale_origin = subprocess.run(
                [str(SCRIPT), expected_sha],
                cwd=REPO_ROOT,
                env=clean_subprocess_env(
                    bin_dir,
                    {
                        **base_env,
                        "FAKE_KS_REV": ea_rev,
                        "FAKE_EA_REV": ea_rev,
                        "FAKE_EA_ORIGIN": f"main@sha1:{stale_sha}",
                    },
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(stale_origin.returncode, 1)

            stale_ks = subprocess.run(
                [str(SCRIPT), expected_sha],
                cwd=REPO_ROOT,
                env=clean_subprocess_env(
                    bin_dir,
                    {
                        **base_env,
                        "FAKE_KS_REV": stale_art,
                        "FAKE_EA_REV": ea_rev,
                        "FAKE_EA_ORIGIN": f"main@sha1:{expected_sha}",
                    },
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(stale_ks.returncode, 1)


if __name__ == "__main__":
    unittest.main()
