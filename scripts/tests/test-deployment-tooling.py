#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from lib.test_helpers import REPO_ROOT, clean_subprocess_env, isolated_bin_dir, load_yaml, write_executable


class DeploymentToolingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.repo = REPO_ROOT

    def executable(self, path: Path, content: str) -> Path:
        return write_executable(path, content)

    def test_validate_yaml_routes_app_roots_to_validate_app(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            called = temp / "called"
            validate = self.executable(
                temp / "validate-app",
                f"#!/bin/sh\nprintf '%s' \"$*\" > {called}\n",
            )
            result = subprocess.run(
                [str(self.repo / "scripts/validate-yaml"), "kubernetes/apps/arrs/chaptarr"],
                cwd=self.repo,
                env={
                    **os.environ,
                    "VALIDATE_APP_BIN": str(validate),
                    "VALIDATE_YAML_APP_MODE": "online",
                },
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(called.read_text(), "arrs/chaptarr")
            self.assertIn("detected GitOps app", result.stderr)

    def test_validate_yaml_defaults_offline_without_probing_the_cluster(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            called = temp / "called"
            validate = self.executable(
                temp / "validate-app",
                f"#!/bin/sh\nprintf '%s' \"$*\" > {called}\n",
            )
            probed = temp / "kubectl-probed"
            self.executable(
                temp / "kubectl",
                f"#!/bin/sh\ntouch {probed}\nexit 0\n",
            )
            result = subprocess.run(
                [str(self.repo / "scripts/validate-yaml"), "kubernetes/apps/arrs/chaptarr"],
                cwd=self.repo,
                env={
                    **os.environ,
                    "PATH": f"{temp}:{os.environ['PATH']}",
                    "VALIDATE_APP_BIN": str(validate),
                },
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(called.read_text(), "--offline arrs/chaptarr")
            self.assertIn("using scripts/validate-app --offline", result.stderr)
            self.assertFalse(probed.exists())

    def test_validate_yaml_auto_mode_probes_and_uses_online_validation(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            called = temp / "called"
            validate = self.executable(
                temp / "validate-app",
                f"#!/bin/sh\nprintf '%s' \"$*\" > {called}\n",
            )
            self.executable(temp / "kubectl", "#!/bin/sh\nexit 0\n")
            result = subprocess.run(
                [str(self.repo / "scripts/validate-yaml"), "kubernetes/apps/arrs/chaptarr"],
                cwd=self.repo,
                env={
                    **os.environ,
                    "PATH": f"{temp}:{os.environ['PATH']}",
                    "VALIDATE_APP_BIN": str(validate),
                    "VALIDATE_YAML_APP_MODE": "auto",
                },
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(called.read_text(), "arrs/chaptarr")

    def test_validate_yaml_explains_yayamlls_201(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            fake = self.executable(Path(raw) / "yayamlls", "#!/bin/sh\nexit 201\n")
            result = subprocess.run(
                [
                    str(self.repo / "scripts/validate-yaml"),
                    "kubernetes/flux/vars/volsync-schedules.yaml",
                ],
                cwd=self.repo,
                env={**os.environ, "YAYAMLLS_BIN": str(fake)},
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 201)
            self.assertIn("schema validation failed or the resource schema is unsupported", result.stderr)

    def test_new_app_preflight_resolves_image_and_records_source_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            source = temp / "source"
            source.mkdir()
            (source / "compose.yaml").write_text(
                "services:\n  app:\n    ports: ['8789:8789']\n    volumes: ['/config:/config']\n"
                "    environment: ['POSTGRES_HOST=db', 'HEALTH_PATH=/ping']\n"
            )
            pin = self.executable(
                temp / "pin-image",
                "#!/bin/sh\nprintf '%s\\n' 'ghcr.io/example/app:1.0.0@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'\n",
            )
            crane = self.executable(
                temp / "crane",
                """#!/bin/sh
if [ "$1" = manifest ]; then
  printf '%s\n' '{"manifests":[{"platform":{"os":"linux","architecture":"amd64"}},{"platform":{"os":"linux","architecture":"arm64"}}]}'
else
  printf '%s\n' '{"config":{"Entrypoint":["/entrypoint"],"Cmd":["serve"],"ExposedPorts":{"8789/tcp":{}},"Volumes":{"/config":{}},"Env":["POSTGRES_HOST=db"]}}'
fi
""",
            )
            result = subprocess.run(
                [
                    str(self.repo / "scripts/preflight-new-app"),
                    "arrs/example",
                    "--image",
                    "ghcr.io/example/app:1.0.0",
                    "--port",
                    "8789",
                    "--health-path",
                    "/ping",
                    "--persistence",
                    "/config",
                    "--database",
                    "postgres",
                    "--auth",
                    "split-api",
                    "--source",
                    str(source),
                    "--strict-evidence",
                    "--json",
                ],
                cwd=self.repo,
                env={**os.environ, "PIN_IMAGE_BIN": str(pin), "CRANE_BIN": str(crane)},
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            document = json.loads(result.stdout)
            self.assertIn(":1.0.0@sha256:", document["image"])
            self.assertEqual(document["imageMetadata"]["platforms"], ["linux/amd64", "linux/arm64"])
            self.assertEqual(document["runtime"]["persistence"], ["/config"])
            self.assertFalse(document["warnings"])
            self.assertIn("--health-path /ping", document["scaffoldCommand"])

    def test_new_app_preflight_strict_mode_rejects_missing_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            source = temp / "source"
            source.mkdir()
            (source / "README.md").write_text("no runtime contract here\n")
            crane = self.executable(
                temp / "crane",
                "#!/bin/sh\nprintf '%s\\n' '{\"config\":{}}'\n",
            )
            image = "ghcr.io/example/app:1.0.0@sha256:" + "b" * 64
            result = subprocess.run(
                [
                    str(self.repo / "scripts/preflight-new-app"),
                    "tools/example",
                    "--image",
                    image,
                    "--port",
                    "8080",
                    "--health-path",
                    "/health",
                    "--persistence",
                    "none",
                    "--database",
                    "none",
                    "--auth",
                    "internal",
                    "--source",
                    str(source),
                    "--strict-evidence",
                    "--json",
                ],
                cwd=self.repo,
                env={**os.environ, "CRANE_BIN": str(crane)},
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 2)
            document = json.loads(result.stdout)
            self.assertTrue(any("port 8080" in warning for warning in document["warnings"]))

    def test_new_app_preflight_records_rust_source_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw)
            (source / "web.rs").write_text(
                'let address = "0.0.0.0:8080";\n.route("/health/ready", get(ready));\n'
            )
            image = "ghcr.io/example/app:1.0.0@sha256:" + "e" * 64
            result = subprocess.run(
                [
                    str(self.repo / "scripts/preflight-new-app"),
                    "tools/example",
                    "--image",
                    image,
                    "--port",
                    "8080",
                    "--health-path",
                    "/health/ready",
                    "--persistence",
                    "none",
                    "--database",
                    "none",
                    "--auth",
                    "internal",
                    "--source",
                    str(source),
                    "--strict-evidence",
                    "--json",
                ],
                cwd=self.repo,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            document = json.loads(result.stdout)
            self.assertEqual(document["sourceEvidence"]["health"], ["web.rs"])
            self.assertEqual(document["sourceEvidence"]["port"], ["web.rs"])

    def test_preflight_strict_evidence_rejects_incidental_substrings(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw)
            (source / "compose.yaml").write_text(
                "PORT=18789\nHEALTH=/pingable\nVOLUME=/configuration\nDB=postgrestate\n"
            )
            image = "ghcr.io/example/app:1.0.0@sha256:" + "c" * 64
            result = subprocess.run(
                [
                    str(self.repo / "scripts/preflight-new-app"),
                    "tools/example",
                    "--image",
                    image,
                    "--port",
                    "8789",
                    "--health-path",
                    "/ping",
                    "--persistence",
                    "/config",
                    "--database",
                    "postgres",
                    "--auth",
                    "internal",
                    "--source",
                    str(source),
                    "--strict-evidence",
                ],
                cwd=self.repo,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("port 8789", result.stderr)
            self.assertIn("health path /ping", result.stderr)
            self.assertIn("persistence path /config", result.stderr)
            self.assertIn("database postgres", result.stderr)

    def test_preflight_strict_evidence_requires_source(self) -> None:
        image = "ghcr.io/example/app:1.0.0@sha256:" + "d" * 64
        result = subprocess.run(
            [
                str(self.repo / "scripts/preflight-new-app"),
                "tools/example",
                "--image",
                image,
                "--port",
                "8080",
                "--health-path",
                "/health",
                "--persistence",
                "none",
                "--database",
                "none",
                "--auth",
                "internal",
                "--strict-evidence",
            ],
            cwd=self.repo,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("requires --source", result.stderr)

    def test_new_app_scaffold_uses_current_oci_chart_and_envoy_route(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            category = root / "kubernetes/apps/tools"
            category.mkdir(parents=True)
            (category / "kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n"
            )
            digest = "a" * 64
            undecided = subprocess.run(
                [
                    str(self.repo / "scripts/new-app"),
                    "tools",
                    "legacy",
                    "--image",
                    f"ghcr.io/example/app:1.0.0@sha256:{digest}",
                    "--port",
                    "8789",
                ],
                cwd=root,
                text=True,
                capture_output=True,
            )
            self.assertEqual(undecided.returncode, 0, undecided.stderr)
            self.assertIn("defaulting to --health-path /", undecided.stderr)
            legacy_helmrelease = (category / "legacy/app/helmrelease.yaml").read_text()
            self.assertIn("path: /", legacy_helmrelease)
            mutable = subprocess.run(
                [
                    str(self.repo / "scripts/new-app"),
                    "tools",
                    "example",
                    "--image",
                    "ghcr.io/example/app:1.0.0",
                    "--port",
                    "8789",
                    "--health-path",
                    "/ping",
                ],
                cwd=root,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(mutable.returncode, 0)
            self.assertIn("immutable image:tag@sha256", mutable.stderr)
            untagged = subprocess.run(
                [
                    str(self.repo / "scripts/new-app"),
                    "tools",
                    "example",
                    "--image",
                    f"ghcr.io/example/app@sha256:{digest}",
                    "--port",
                    "8789",
                    "--health-path",
                    "/ping",
                ],
                cwd=root,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(untagged.returncode, 0)
            self.assertIn("must preserve its tag", untagged.stderr)
            self.assertFalse((category / "example").exists())
            result = subprocess.run(
                [
                    str(self.repo / "scripts/new-app"),
                    "tools",
                    "example",
                    "--image",
                    f"ghcr.io/example/app:1.0.0@sha256:{digest}",
                    "--port",
                    "8789",
                    "--health-path",
                    "/ping",
                    "--internal",
                ],
                cwd=root,
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            app = category / "example/app"
            ks = (category / "example/ks.yaml").read_text()
            kustomization = (app / "kustomization.yaml").read_text()
            oci = (app / "ocirepository.yaml").read_text()
            helmrelease = (app / "helmrelease.yaml").read_text()
            route = (app / "httproute-envoy.yaml").read_text()
            self.assertIn("kind: ExternalArtifact", ks)
            self.assertIn("name: tools-example", ks)
            self.assertIn("./ocirepository.yaml", kustomization)
            self.assertIn("./httproute-envoy.yaml", kustomization)
            self.assertIn("tag: 5.5.1", oci)
            self.assertIn("chartRef:", helmrelease)
            self.assertNotIn("kind: HelmRepository", helmrelease)
            self.assertIn("path: /ping", helmrelease)
            self.assertIn("tag: 1.0.0@sha256:" + digest, helmrelease)
            self.assertIn("name: envoy-internal", route)
            self.assertIn("name: example", route)
            self.assertIn("port: 8789", route)

    def test_new_app_registers_parent_kustomization_with_exact_line_match(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            subprocess.run(
                ["git", "init", "-q"],
                cwd=root,
                check=True,
                env={**clean_subprocess_env(), "GIT_CONFIG_PARAMETERS": "'maintenance.auto=false'"},
            )
            category = root / "kubernetes/apps/tools"
            category.mkdir(parents=True)
            parent = category / "kustomization.yaml"
            parent.write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "# - ./example/ks.yaml\n"
                "- ./example/ks.yaml-backup\n",
                encoding="utf-8",
            )
            digest = "a" * 64
            result = subprocess.run(
                [
                    str(self.repo / "scripts/new-app"),
                    "tools",
                    "example",
                    "--image",
                    f"ghcr.io/example/app:1.0.0@sha256:{digest}",
                    "--port",
                    "8080",
                    "--no-health-endpoint",
                    "--no-ingress",
                ],
                cwd=root,
                env=clean_subprocess_env(),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = parent.read_text(encoding="utf-8").splitlines()
            self.assertIn("- ./example/ks.yaml", lines)

    def test_kubernetes_delete_failed_pods_skips_invalid_evicted_phase(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            kubectl_log = temp / "kubectl.jsonl"
            write_executable(
                bin_dir / "kubectl",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with Path(os.environ["FAKE_KUBECTL_LOG"]).open("a") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")
""",
            )
            result = subprocess.run(
                [
                    "task",
                    "-d",
                    str(self.repo),
                    "kubernetes:delete-failed-pods",
                    "cluster=testctx",
                ],
                cwd=self.repo,
                env=clean_subprocess_env(bin_dir, {"FAKE_KUBECTL_LOG": str(kubectl_log)}),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = [json.loads(line) for line in kubectl_log.read_text().splitlines()]
            self.assertEqual(
                calls,
                [
                    [
                        "--context",
                        "testctx",
                        "delete",
                        "pods",
                        "--field-selector",
                        "status.phase=Failed",
                        "-A",
                        "--ignore-not-found=true",
                    ],
                    [
                        "--context",
                        "testctx",
                        "delete",
                        "pods",
                        "--field-selector",
                        "status.phase=Succeeded",
                        "-A",
                        "--ignore-not-found=true",
                    ],
                ],
            )

    def test_kubernetes_sync_secrets_handles_all_and_single_modes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            write_executable(
                bin_dir / "kubectl",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with Path(os.environ["FAKE_KUBECTL_LOG"]).open("a") as stream:
    stream.write(json.dumps(args) + "\\n")
if "get" in args and "externalsecret" in args:
    if "--all-namespaces" in args and "-A" in args:
        print("duplicate all-namespaces flag", file=sys.stderr)
        raise SystemExit(2)
    if "--all-namespaces" in args:
        print("media plex-secret 1h")
        print("tools demo-secret 2h")
        raise SystemExit(0)
    if os.environ.get("FAKE_ALLOW_DEFAULT_GET") == "1":
        print("NAME")
        raise SystemExit(0)
    print("No resources found in default namespace.", file=sys.stderr)
    raise SystemExit(1)
if "annotate" in args:
    raise SystemExit(0)
raise SystemExit(2)
""",
            )

            all_log = temp / "all.jsonl"
            all_res = subprocess.run(
                [
                    "task",
                    "-d",
                    str(self.repo),
                    "kubernetes:sync-secrets",
                    "cluster=testctx",
                ],
                cwd=self.repo,
                env=clean_subprocess_env(bin_dir, {"FAKE_KUBECTL_LOG": str(all_log)}),
                text=True,
                capture_output=True,
            )
            self.assertEqual(
                all_res.returncode,
                0,
                f"stdout:\n{all_res.stdout}\nstderr:\n{all_res.stderr}",
            )
            all_calls = [json.loads(line) for line in all_log.read_text().splitlines()]
            self.assertEqual(
                all_calls[0],
                [
                    "--context",
                    "testctx",
                    "get",
                    "externalsecret",
                    "--all-namespaces",
                    "--no-headers",
                ],
            )
            annotated = sorted(
                (call[1], call[3], call[6])
                for call in all_calls[1:]
                if call[:5] == ["--context", "testctx", "-n", call[3], "annotate"]
                and call[5] == "externalsecret"
                and call[7].startswith("force-sync=")
                and call[8] == "--overwrite"
            )
            self.assertEqual(
                annotated,
                [
                    ("testctx", "media", "plex-secret"),
                    ("testctx", "tools", "demo-secret"),
                ],
                all_calls,
            )

            single_log = temp / "single.jsonl"
            single_res = subprocess.run(
                [
                    "task",
                    "-d",
                    str(self.repo),
                    "kubernetes:sync-secrets",
                    "cluster=testctx",
                    "ns=media",
                    "secret=plex-secret",
                ],
                cwd=self.repo,
                env=clean_subprocess_env(
                    bin_dir,
                    {"FAKE_KUBECTL_LOG": str(single_log), "FAKE_ALLOW_DEFAULT_GET": "1"},
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(single_res.returncode, 0, single_res.stderr)
            single_calls = [json.loads(line) for line in single_log.read_text().splitlines()]
            self.assertEqual(
                single_calls[0],
                ["--context", "testctx", "--namespace", "media", "get", "externalsecret", "plex-secret"],
            )
            self.assertEqual(
                single_calls[1][:6],
                ["--context", "testctx", "--namespace", "media", "annotate", "externalsecret"],
            )
            self.assertEqual(single_calls[1][6], "plex-secret")
            self.assertTrue(single_calls[1][7].startswith("force-sync="))
            self.assertEqual(single_calls[1][8], "--overwrite")

    def test_github_publish_schemas_invokes_workflow_filename(self) -> None:
        self.assertTrue((self.repo / ".github/workflows/publish-schemas.yaml").is_file())
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            gh_log = temp / "gh.jsonl"
            write_executable(
                bin_dir / "gh",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with Path(os.environ["FAKE_GH_LOG"]).open("a") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")
""",
            )
            result = subprocess.run(
                ["task", "-d", str(self.repo), "github:publish-schemas"],
                cwd=self.repo,
                env=clean_subprocess_env(bin_dir, {"FAKE_GH_LOG": str(gh_log)}),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = [json.loads(line) for line in gh_log.read_text().splitlines()]
            self.assertEqual(calls, [["workflow", "run", "publish-schemas.yaml"]])

    def test_github_update_kubeconfig_uses_kubernetes_dir_and_guards_empty_file(self) -> None:
        import base64

        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            gh_log = temp / "gh.jsonl"
            write_executable(
                bin_dir / "gh",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with Path(os.environ["FAKE_GH_LOG"]).open("a") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")
""",
            )
            k8s_dir = temp / "kubernetes"
            k8s_dir.mkdir()
            env = clean_subprocess_env(bin_dir, {"FAKE_GH_LOG": str(gh_log)})

            missing_res = subprocess.run(
                [
                    "task",
                    "-d",
                    str(self.repo),
                    "github:update-kubeconfig",
                    f"KUBERNETES_DIR={k8s_dir}",
                ],
                cwd=self.repo,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(missing_res.returncode, 0)
            self.assertFalse(gh_log.exists(), "gh should not run when kubeconfig is missing")

            kubeconfig = k8s_dir / "kubeconfig"
            kubeconfig.write_text("", encoding="utf-8")
            empty_res = subprocess.run(
                [
                    "task",
                    "-d",
                    str(self.repo),
                    "github:update-kubeconfig",
                    f"KUBERNETES_DIR={k8s_dir}",
                ],
                cwd=self.repo,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(empty_res.returncode, 0)
            self.assertFalse(gh_log.exists(), "gh should not run when kubeconfig is empty")

            payload = "apiVersion: v1\nkind: Config\nclusters: []\n"
            kubeconfig.write_text(payload, encoding="utf-8")
            ok_res = subprocess.run(
                [
                    "task",
                    "-d",
                    str(self.repo),
                    "github:update-kubeconfig",
                    f"KUBERNETES_DIR={k8s_dir}",
                ],
                cwd=self.repo,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(ok_res.returncode, 0, ok_res.stderr)
            calls = [json.loads(line) for line in gh_log.read_text().splitlines()]
            expected_b64 = base64.b64encode(payload.encode("utf-8")).decode("ascii")
            self.assertEqual(calls, [["secret", "set", "KUBECONFIG", "--body", expected_b64]])

    def test_pr_delivery_follows_superseded_head_and_uses_explicit_repo(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            state = temp / "state"
            state.write_text("0")
            log = temp / "gh.log"
            gh = self.executable(
                temp / "gh",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state = Path(os.environ['FAKE_GH_STATE'])
log = Path(os.environ['FAKE_GH_LOG'])
args = sys.argv[1:]
with log.open('a') as stream:
    stream.write(' '.join(args) + '\\n')
if args[:2] == ['repo', 'view']:
    print('shamubernetes/home-k8s')
    raise SystemExit(0)
if args[:2] == ['pr', 'view']:
    if 'number,title,headRefOid,files' in args:
        print(json.dumps({
            'number': 123,
            'title': 'docs: update guide',
            'headRefOid': 'b' * 40,
            'files': [{'path': 'docs/agent-operations.md'}],
        }))
        raise SystemExit(0)
    if 'state,headRefOid,mergeCommit' in args:
        print(json.dumps({
            'state': 'MERGED',
            'headRefOid': 'b' * 40,
            'mergeCommit': {'oid': 'c' * 40},
        }))
        raise SystemExit(0)
    index = int(state.read_text())
    values = ['a' * 40, 'b' * 40, 'b' * 40, 'b' * 40]
    print(values[min(index, len(values) - 1)])
    state.write_text(str(index + 1))
    raise SystemExit(0)
if args[:2] == ['pr', 'checks']:
    raise SystemExit(1 if int(state.read_text()) == 1 else 0)
if args[:2] == ['pr', 'merge']:
    raise SystemExit(0)
raise SystemExit(2)
""",
            )
            result = subprocess.run(
                [str(self.repo / "scripts/pr-deliver"), "123", "--merge", "--interval", "1"],
                cwd=self.repo,
                env=clean_subprocess_env(
                    extra={
                        "GH_BIN": str(gh),
                        "FAKE_GH_STATE": str(state),
                        "FAKE_GH_LOG": str(log),
                        "TMPDIR": str(temp),
                    }
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("discarding stale check result", result.stderr)
            lines = log.read_text().splitlines()
            checks = [line for line in lines if line.startswith("pr checks")]
            self.assertEqual(len(checks), 2)
            merge = next(line for line in lines if line.startswith("pr merge"))
            self.assertIn("--repo shamubernetes/home-k8s", merge)
            self.assertIn("--match-head-commit " + "b" * 40, merge)
            self.assertNotIn("--auto", merge)
            self.assertIn("--delete-branch", merge)
            self.assertIn("merged shamubernetes/home-k8s#123 at " + "c" * 12, result.stdout)

    def test_pr_deliver_blocks_destructive_and_auto_on_live_prs(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            events = temp / "events.log"
            gh = self.executable(
                temp / "gh",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with Path(os.environ['FAKE_EVENTS']).open('a') as stream:
    stream.write('gh:' + ' '.join(args[:2]) + '\\n')
if args[:2] == ['repo', 'view']:
    print('shamubernetes/home-k8s')
    raise SystemExit(0)
if args[:2] == ['pr', 'view']:
    if 'number,title,headRefOid,files' in args:
        print(json.dumps({
            'number': 456,
            'title': 'chore: update',
            'headRefOid': 'a' * 40,
            'files': [{'path': os.environ['FAKE_FILE']}],
        }))
        raise SystemExit(0)
    print('a' * 40)
    raise SystemExit(0)
if args[:2] == ['pr', 'diff']:
    print(os.environ.get('FAKE_DIFF', ''))
    raise SystemExit(0)
if args[:2] == ['pr', 'checks']:
    raise SystemExit(0)
if args[:2] == ['pr', 'merge']:
    print('forbidden merge called', file=sys.stderr)
    raise SystemExit(99)
raise SystemExit(2)
""",
            )
            maint = self.executable(temp / "maint", "#!/bin/sh\necho forbidden maint >&2\nexit 99\n")

            # Destructive removal without --approve-destructive exits 3 before maintenance or merge
            destructive = subprocess.run(
                [str(self.repo / "scripts/pr-deliver"), "456", "--merge", "--interval", "1"],
                cwd=self.repo,
                env=clean_subprocess_env(
                    extra={
                        "GH_BIN": str(gh),
                        "CLUSTER_MAINTENANCE_BIN": str(maint),
                        "FAKE_EVENTS": str(events),
                        "FAKE_FILE": "kubernetes/apps/tools/demo/app/pvc.yaml",
                        "FAKE_DIFF": (
                            "diff --git a/kubernetes/apps/tools/demo/app/pvc.yaml b/kubernetes/apps/tools/demo/app/pvc.yaml\n"
                            "-kind: PersistentVolumeClaim\n"
                        ),
                        "TMPDIR": str(temp),
                    }
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(destructive.returncode, 3)
            self.assertIn("--approve-destructive", destructive.stderr)
            self.assertNotIn("gh:pr merge", events.read_text())

            # Live change with --auto exits 2 before merge
            auto_live = subprocess.run(
                [str(self.repo / "scripts/pr-deliver"), "456", "--auto", "--interval", "1"],
                cwd=self.repo,
                env=clean_subprocess_env(
                    extra={
                        "GH_BIN": str(gh),
                        "CLUSTER_MAINTENANCE_BIN": str(maint),
                        "FAKE_EVENTS": str(events),
                        "FAKE_FILE": "kubernetes/apps/tools/demo/app/helmrelease.yaml",
                        "TMPDIR": str(temp),
                    }
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(auto_live.returncode, 2)
            self.assertIn("refusing --auto for live-affecting PR", auto_live.stderr)
            self.assertNotIn("gh:pr merge", events.read_text())

    def test_pr_deliver_platform_pr_runs_unattended_with_cluster_wide_maintenance(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            order_log = temp / "order.jsonl"
            kubeconfig = temp / "kubeconfig"
            kubeconfig.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
            gh = self.executable(
                temp / "gh",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ['repo', 'view']:
    print('shamubernetes/home-k8s')
    raise SystemExit(0)
if args[:2] == ['pr', 'view']:
    if 'number,title,headRefOid,files' in args:
        print(json.dumps({
            'number': 790,
            'title': 'fix(observability): tune alerts',
            'headRefOid': 'a' * 40,
            'files': [{'path': 'kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml'}],
        }))
        raise SystemExit(0)
    if 'state,headRefOid,mergeCommit' in args:
        print(json.dumps({
            'state': 'MERGED',
            'headRefOid': 'a' * 40,
            'mergeCommit': {'oid': 'e' * 40},
        }))
        raise SystemExit(0)
    print('a' * 40)
    raise SystemExit(0)
if args[:2] == ['pr', 'diff']:
    print('diff --git a/kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml b/kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml\\n+tag: 2.0.0\\n')
    raise SystemExit(0)
if args[:2] == ['pr', 'checks']:
    raise SystemExit(0)
if args[:2] == ['pr', 'merge']:
    with Path(os.environ['ORDER_LOG']).open('a') as stream:
        stream.write(json.dumps({'step': 'merge'}) + '\\n')
    raise SystemExit(0)
raise SystemExit(2)
""",
            )
            maint = self.executable(
                temp / "cluster-maintenance",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with Path(os.environ['ORDER_LOG']).open('a') as stream:
    stream.write(json.dumps({'step': 'maint-' + args[0], 'args': args}) + '\\n')
if args[0] == 'begin':
    print(json.dumps({'silenceId': 'sil-790', 'state': 'active', 'endsAt': '2026-12-29T16:00:00Z'}))
elif args[0] == 'end':
    print(json.dumps({'silenceId': 'sil-790', 'state': 'expired'}))
""",
            )
            verify = self.executable(
                temp / "verify-rollout",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with Path(os.environ['ORDER_LOG']).open('a') as stream:
    stream.write(json.dumps({'step': 'verify', 'args': sys.argv[1:]}) + '\\n')
""",
            )
            result = subprocess.run(
                [
                    str(self.repo / "scripts/pr-deliver"),
                    "790",
                    "--merge",
                    "--interval",
                    "1",
                    "--maintenance-state-file",
                    str(temp / "pr-790-state.json"),
                ],
                cwd=temp,
                env=clean_subprocess_env(
                    extra={
                        "GH_BIN": str(gh),
                        "CLUSTER_MAINTENANCE_BIN": str(maint),
                        "VERIFY_ROLLOUT_BIN": str(verify),
                        "MAINTENANCE_KUBECONFIG": str(kubeconfig),
                        "HOME_K8S_DELIVERY_QUEUE_DIR": str(temp / "queue"),
                        "ORDER_LOG": str(order_log),
                        "TMPDIR": str(temp),
                    }
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            events = [json.loads(line) for line in order_log.read_text().splitlines()]
            self.assertEqual([e["step"] for e in events], ["maint-begin", "merge", "verify", "maint-end"])
            self.assertNotIn("--scope-file", events[0]["args"])
            self.assertIn("--kustomization", events[0]["args"])
            self.assertIn("kuberhealthy", events[0]["args"])

    def test_pr_deliver_live_merge_wraps_scoped_maintenance_verify_and_end(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            app_dir = temp / "kubernetes/apps/tools/demo/app"
            app_dir.mkdir(parents=True)
            (temp / "kubernetes/apps/tools/demo/ks.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: demo\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/tools/demo/app\n"
                "  targetNamespace: tools\n",
                encoding="utf-8",
            )
            order_log = temp / "order.jsonl"
            scope_capture = temp / "captured-scope.json"
            kubeconfig = temp / "kubeconfig"
            kubeconfig.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")

            gh = self.executable(
                temp / "gh",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ['repo', 'view']:
    print('shamubernetes/home-k8s')
    raise SystemExit(0)
if args[:2] == ['pr', 'view']:
    if 'number,title,headRefOid,files' in args:
        print(json.dumps({
            'number': 789,
            'title': 'feat(tools): update demo',
            'headRefOid': 'a' * 40,
            'files': [{'path': 'kubernetes/apps/tools/demo/app/helmrelease.yaml'}],
        }))
        raise SystemExit(0)
    if 'state,headRefOid,mergeCommit' in args:
        print(json.dumps({
            'state': 'MERGED',
            'headRefOid': 'a' * 40,
            'mergeCommit': {'oid': 'd' * 40},
        }))
        raise SystemExit(0)
    print('a' * 40)
    raise SystemExit(0)
if args[:2] == ['pr', 'diff']:
    print('diff --git a/kubernetes/apps/tools/demo/app/helmrelease.yaml b/kubernetes/apps/tools/demo/app/helmrelease.yaml\\n+tag: 1.0.1\\n')
    raise SystemExit(0)
if args[:2] == ['pr', 'checks']:
    raise SystemExit(0)
if args[:2] == ['pr', 'merge']:
    with Path(os.environ['ORDER_LOG']).open('a') as stream:
        stream.write(json.dumps({'step': 'merge', 'args': args}) + '\\n')
    raise SystemExit(int(os.environ.get('MERGE_EXIT', '0')))
raise SystemExit(2)
""",
            )
            kubectl = self.executable(
                temp / "kubectl",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with Path(os.environ['ORDER_LOG']).open('a') as stream:
    stream.write(json.dumps({'step': 'kubectl', 'args': sys.argv[1:]}) + '\\n')
print(json.dumps({
    'items': [
        {
            'metadata': {'name': 'demo', 'namespace': 'flux-system'},
            'spec': {'path': './kubernetes/apps/tools/demo/app', 'targetNamespace': 'tools'},
        },
        {
            'metadata': {'name': 'plex', 'namespace': 'flux-system'},
            'spec': {'path': './kubernetes/apps/media/plex/app', 'targetNamespace': 'media'},
        },
    ]
}))
""",
            )
            maint = self.executable(
                temp / "cluster-maintenance",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
record = {'step': 'maint-' + args[0], 'args': args, 'stateFile': os.environ.get('MAINTENANCE_STATE_FILE')}
if '--scope-file' in args:
    scope_path = Path(args[args.index('--scope-file') + 1])
    Path(os.environ['SCOPE_CAPTURE']).write_text(scope_path.read_text(), encoding='utf-8')
with Path(os.environ['ORDER_LOG']).open('a') as stream:
    stream.write(json.dumps(record) + '\\n')
if args[0] == 'begin':
    print(json.dumps({'silenceId': 'sil-789', 'state': 'active', 'endsAt': '2026-12-29T13:00:00Z'}))
elif args[0] == 'end':
    print(json.dumps({'silenceId': 'sil-789', 'state': 'expired'}))
""",
            )
            verify = self.executable(
                temp / "verify-rollout",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with Path(os.environ['ORDER_LOG']).open('a') as stream:
    stream.write(json.dumps({'step': 'verify', 'args': sys.argv[1:]}) + '\\n')
raise SystemExit(int(os.environ.get('VERIFY_EXIT', '0')))
""",
            )
            state_file = temp / "pr-789-state.json"
            base_env = clean_subprocess_env(
                extra={
                    "GH_BIN": str(gh),
                    "KUBECTL_BIN": str(kubectl),
                    "CLUSTER_MAINTENANCE_BIN": str(maint),
                    "VERIFY_ROLLOUT_BIN": str(verify),
                    "HOME_K8S_REPO_ROOT": str(temp),
                    "MAINTENANCE_KUBECONFIG": str(kubeconfig),
                    "HOME_K8S_DELIVERY_QUEUE_DIR": str(temp / "queue"),
                    "ORDER_LOG": str(order_log),
                    "SCOPE_CAPTURE": str(scope_capture),
                    "TMPDIR": str(temp),
                }
            )

            # Happy path: begin -> merge -> verify -> end
            ok = subprocess.run(
                [
                    str(self.repo / "scripts/pr-deliver"),
                    "789",
                    "--merge",
                    "--interval",
                    "1",
                    "--maintenance-state-file",
                    str(state_file),
                ],
                cwd=temp,
                env=base_env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            events = [json.loads(line) for line in order_log.read_text().splitlines()]
            self.assertEqual([e["step"] for e in events], ["kubectl", "maint-begin", "merge", "verify", "maint-end"])
            self.assertEqual(events[0]["args"][:2], ["--kubeconfig", str(kubeconfig)])
            self.assertEqual(events[1]["stateFile"], str(state_file))
            self.assertIn("--duration", events[1]["args"])
            self.assertIn("30m", events[1]["args"])
            self.assertIn("--kustomization", events[1]["args"])
            self.assertIn("demo", events[1]["args"])
            self.assertIn("d" * 40, events[3]["args"])
            self.assertIn("sil-789", events[3]["args"])
            scope = json.loads(scope_capture.read_text())
            self.assertEqual(scope["namespaces"], ["default", "flux-system", "kube-system", "tools"])
            self.assertEqual(scope["unrelatedNamespaces"], ["media"])

            # Merge failure: releases unused silence
            order_log.unlink()
            merge_fail = subprocess.run(
                [
                    str(self.repo / "scripts/pr-deliver"),
                    "789",
                    "--merge",
                    "--interval",
                    "1",
                    "--maintenance-state-file",
                    str(state_file),
                ],
                cwd=temp,
                env={**base_env, "MERGE_EXIT": "1"},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(merge_fail.returncode, 0)
            events = [json.loads(line) for line in order_log.read_text().splitlines()]
            self.assertEqual([e["step"] for e in events], ["kubectl", "maint-begin", "merge", "maint-end"])

            # Post-merge verify failure: keeps bounded silence active for rollback/expiry
            order_log.unlink()
            verify_fail = subprocess.run(
                [
                    str(self.repo / "scripts/pr-deliver"),
                    "789",
                    "--merge",
                    "--interval",
                    "1",
                    "--maintenance-state-file",
                    str(state_file),
                ],
                cwd=temp,
                env={**base_env, "VERIFY_EXIT": "1"},
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(verify_fail.returncode, 0)
            events = [json.loads(line) for line in order_log.read_text().splitlines()]
            self.assertEqual([e["step"] for e in events], ["kubectl", "maint-begin", "merge", "verify"])
            self.assertIn("left bounded", verify_fail.stderr)

    def test_pr_deliver_disjoint_platform_prs_hold_concurrent_windows(self) -> None:
        from lib.test_helpers import load_script_module

        maint_test = load_script_module(
            "cluster_maintenance_test_helper",
            self.repo / "scripts/tests/test-cluster-maintenance.py",
        )
        am = maint_test.FakeAlertmanager()
        try:
            with tempfile.TemporaryDirectory() as raw:
                temp = Path(raw)
                kubeconfig = temp / "kubeconfig"
                kubeconfig.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
                pr1_entered = temp / "pr1-entered"
                pr1_release = temp / "pr1-release"
                pr2_entered = temp / "pr2-entered"
                pr2_release = temp / "pr2-release"

                gh = self.executable(
                    temp / "gh",
                    """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ['repo', 'view']:
    print('shamubernetes/home-k8s')
    raise SystemExit(0)
pr_num = args[2] if len(args) > 2 else '0'
files = {
    '801': 'kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml',
    '802': 'kubernetes/apps/observability/gatus/app/helmrelease.yaml',
}
heads = {'801': '1' * 40, '802': '2' * 40}
merges = {'801': 'a' * 40, '802': 'b' * 40}
if args[:2] == ['pr', 'view']:
    if 'number,title,headRefOid,files' in args:
        print(json.dumps({
            'number': int(pr_num),
            'title': f'chore: update pr {pr_num}',
            'headRefOid': heads[pr_num],
            'files': [{'path': files[pr_num]}],
        }))
        raise SystemExit(0)
    if 'state,headRefOid,mergeCommit' in args:
        print(json.dumps({
            'state': 'MERGED',
            'headRefOid': heads[pr_num],
            'mergeCommit': {'oid': merges[pr_num]},
        }))
        raise SystemExit(0)
    print(heads[pr_num])
    raise SystemExit(0)
if args[:2] == ['pr', 'diff']:
    print(f'diff --git a/{files[pr_num]} b/{files[pr_num]}\\n+tag: 2.0.0\\n')
    raise SystemExit(0)
if args[:2] in (['pr', 'checks'], ['pr', 'merge']):
    raise SystemExit(0)
raise SystemExit(2)
""",
                )
                verify = self.executable(
                    temp / "verify-rollout",
                    """#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
entered = Path(os.environ['VERIFY_ENTERED'])
release = Path(os.environ['VERIFY_RELEASE'])
entered.write_text('ready', encoding='utf-8')
deadline = time.monotonic() + 15
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.05)
if not release.exists():
    print('timed out waiting for release gate', file=sys.stderr)
    raise SystemExit(1)
""",
                )
                shared_env = {
                    "GH_BIN": str(gh),
                    "VERIFY_ROLLOUT_BIN": str(verify),
                    "HOME_K8S_REPO_ROOT": str(self.repo),
                    "MAINTENANCE_KUBECONFIG": str(kubeconfig),
                    "ALERTMANAGER_URLS": f"{am.url},{am.url}",
                    "MAINTENANCE_ALLOW_DUPLICATE_MEMBERS": "1",
                    "MAINTENANCE_LOCK_FILE": str(temp / "begin.lock"),
                    "MAINTENANCE_VERIFY_TIMEOUT_SECONDS": "2",
                    "HOME_K8S_DELIVERY_QUEUE_DIR": str(temp / "queue"),
                    "TMPDIR": str(temp),
                }
                p1 = subprocess.Popen(
                    [
                        str(self.repo / "scripts/pr-deliver"),
                        "801",
                        "--merge",
                        "--interval",
                        "1",
                        "--maintenance-state-file",
                        str(temp / "pr-801.json"),
                    ],
                    cwd=self.repo,
                    env=clean_subprocess_env(
                        extra={
                            **shared_env,
                            "VERIFY_ENTERED": str(pr1_entered),
                            "VERIFY_RELEASE": str(pr1_release),
                        }
                    ),
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                p2 = None
                try:
                    import time

                    deadline = time.monotonic() + 10
                    while not pr1_entered.exists() and p1.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(pr1_entered.exists(), f"PR 1 never entered verify: {p1.poll()}")

                    p2 = subprocess.Popen(
                        [
                            str(self.repo / "scripts/pr-deliver"),
                            "802",
                            "--merge",
                            "--interval",
                            "1",
                            "--maintenance-state-file",
                            str(temp / "pr-802.json"),
                        ],
                        cwd=self.repo,
                        env=clean_subprocess_env(
                            extra={
                                **shared_env,
                                "VERIFY_ENTERED": str(pr2_entered),
                                "VERIFY_RELEASE": str(pr2_release),
                            }
                        ),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    deadline = time.monotonic() + 10
                    while not pr2_entered.exists() and p2.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    if not pr2_entered.exists():
                        pr1_release.write_text("go", encoding="utf-8")
                        pr2_release.write_text("go", encoding="utf-8")
                        out2, err2 = p2.communicate(timeout=10)
                        self.fail(
                            f"PR 2 did not hold a concurrent window while PR 1 was active "
                            f"(exit={p2.returncode}):\nstdout:\n{out2}\nstderr:\n{err2}"
                        )
                    active_silences = [
                        s for s in am.silences.values() if s.get("status", {}).get("state") == "active"
                    ]
                    self.assertEqual(len(active_silences), 2, active_silences)
                    pr1_release.write_text("go", encoding="utf-8")
                    pr2_release.write_text("go", encoding="utf-8")
                    self._finish_delivery(p1, "801")
                    self._finish_delivery(p2, "802")
                finally:
                    pr1_release.write_text("go", encoding="utf-8")
                    pr2_release.write_text("go", encoding="utf-8")
                    for proc in (p1, p2):
                        if proc is not None:
                            if proc.poll() is None:
                                proc.kill()
                            proc.communicate(timeout=5)
        finally:
            am.close()

    def _start_fake_alertmanager(self):
        from lib.test_helpers import load_script_module

        maint_test = load_script_module(
            "cluster_maintenance_test_helper",
            self.repo / "scripts/tests/test-cluster-maintenance.py",
        )
        return maint_test.FakeAlertmanager()

    def _wait_until(self, predicate, *, timeout: float = 10.0, message: str = "condition timed out") -> None:
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail(message)

    def _finish_delivery(self, proc: subprocess.Popen[str], label: str, *, expected: int = 0) -> tuple[str, str]:
        """Wait for a pr-deliver process and fail with its output if it hangs or exits otherwise."""
        try:
            out, err = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired as exc:
            # The exception carries what was read so far, as bytes even in text mode.
            out, err = ((part or b"").decode(errors="replace") for part in (exc.stdout, exc.stderr))
            self.fail(f"PR {label} never finished:\nstdout:\n{out}\nstderr:\n{err}")
        self.assertEqual(proc.returncode, expected, f"PR {label}:\nstdout:\n{out}\nstderr:\n{err}")
        return out, err

    def _make_queue_gh_and_verify(
        self,
        temp: Path,
        pr_configs: dict[str, dict[str, object]],
        merge_log: Path,
    ) -> tuple[Path, Path]:
        config_path = temp / "gh-config.json"
        config_path.write_text(json.dumps(pr_configs), encoding="utf-8")
        gh = self.executable(
            temp / "gh",
            f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
if args[:2] == ['repo', 'view']:
    print('shamubernetes/home-k8s')
    raise SystemExit(0)

config = json.loads(Path({str(config_path)!r}).read_text(encoding='utf-8'))
pr_num = args[2]
entry = config[pr_num]

if args[:2] == ['pr', 'view']:
    if 'number,title,headRefOid,files' in args:
        print(json.dumps({{
            'number': int(pr_num),
            'title': entry.get('title', f'chore: pr {{pr_num}}'),
            'headRefOid': entry['head'],
            'files': [{{'path': path}} for path in entry['files']],
        }}))
        raise SystemExit(0)
    if 'state,headRefOid,mergeable,mergeStateStatus,isDraft' in args:
        delay = float(entry.get('recheckDelay', 0))
        if delay > 0:
            import time
            time.sleep(delay)
        seq = entry.get('recheckSequence')
        if seq:
            counter_path = Path({str(temp)!r}) / f'recheck-{{pr_num}}.count'
            idx = int(counter_path.read_text()) if counter_path.exists() else 0
            counter_path.write_text(str(idx + 1))
            item = seq[min(idx, len(seq) - 1)]
        else:
            item = entry
        print(json.dumps({{
            'state': item.get('state', 'OPEN'),
            'headRefOid': item.get('recheckHead', item.get('head', entry['head'])),
            'mergeable': item.get('mergeable', 'MERGEABLE'),
            'mergeStateStatus': item.get('mergeStateStatus', 'CLEAN'),
            'isDraft': item.get('isDraft', False),
        }}))
        raise SystemExit(0)
    if 'mergeStateStatus' in args:
        blocked = Path({str(temp)!r}) / f'blocked-{{pr_num}}.count'
        left = int(blocked.read_text()) if blocked.exists() else entry.get('blockedPolls', 0)
        blocked.write_text(str(max(left - 1, 0)))
        print('BLOCKED' if left else 'CLEAN')
        raise SystemExit(0)
    if 'state,headRefOid,mergeCommit' in args:
        print(json.dumps({{
            'state': 'MERGED',
            'headRefOid': entry['head'],
            'mergeCommit': {{'oid': entry['mergeSha']}},
        }}))
        raise SystemExit(0)
    print(entry.get('recheckHead', entry['head']) if (Path({str(temp)!r}) / f'recheck-{{pr_num}}.count').exists() else entry['head'])
    raise SystemExit(0)

if args[:2] == ['pr', 'diff']:
    first = entry['files'][0]
    print(f'diff --git a/{{first}} b/{{first}}\\n+tag: 2.0.0\\n')
    raise SystemExit(0)

if args[:2] == ['pr', 'checks']:
    if '--watch' not in args:
        raise SystemExit(int(entry.get('recheckChecksExit', 0)))
    raise SystemExit(0)

if args[:2] == ['pr', 'merge']:
    blocked = Path({str(temp)!r}) / f'blocked-{{pr_num}}.count'
    if int(blocked.read_text()) if blocked.exists() else entry.get('blockedPolls', 0):
        print('the base branch policy prohibits the merge', file=sys.stderr)
        raise SystemExit(1)
    with Path({str(merge_log)!r}).open('a', encoding='utf-8') as stream:
        stream.write(f'{{pr_num}}\\n')
    raise SystemExit(0)

raise SystemExit(2)
""",
        )
        verify = self.executable(
            temp / "verify-rollout",
            """#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
entered = os.environ.get('VERIFY_ENTERED')
release = os.environ.get('VERIFY_RELEASE')
if entered:
    Path(entered).write_text('ready', encoding='utf-8')
if release:
    release_path = Path(release)
    deadline = time.monotonic() + 20
    while not release_path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    if not release_path.exists():
        print('timed out waiting for verify release gate', file=sys.stderr)
        raise SystemExit(1)
""",
        )
        return gh, verify

    def test_pr_deliver_waits_for_a_required_check_that_does_not_exist_yet(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            merge_log = temp / "merges.log"
            gh, _ = self._make_queue_gh_and_verify(
                temp,
                {
                    "805": {
                        "head": "1" * 40,
                        "mergeSha": "a" * 40,
                        "files": ["docs/agent-operations.md"],
                        "blockedPolls": 2,
                    }
                },
                merge_log,
            )
            result = subprocess.run(
                [str(self.repo / "scripts/pr-deliver"), "805", "--merge", "--interval", "1"],
                cwd=self.repo,
                env=clean_subprocess_env(extra={"GH_BIN": str(gh), "TMPDIR": str(temp)}),
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(merge_log.read_text().splitlines(), ["805"])

    def test_pr_deliver_shared_kustomization_queues_in_fifo_order(self) -> None:
        am = self._start_fake_alertmanager()
        try:
            with tempfile.TemporaryDirectory() as raw:
                temp = Path(raw)
                queue_dir = temp / "queue"
                merge_log = temp / "merges.log"
                kubeconfig = temp / "kubeconfig"
                kubeconfig.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
                pr_configs = {
                    "811": {
                        "head": "1" * 40,
                        "mergeSha": "a" * 40,
                        "files": ["kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml"],
                    },
                    "812": {
                        "head": "2" * 40,
                        "mergeSha": "b" * 40,
                        "files": ["kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml"],
                    },
                    "813": {
                        "head": "3" * 40,
                        "mergeSha": "c" * 40,
                        "files": ["kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml"],
                    },
                }
                gh, verify = self._make_queue_gh_and_verify(temp, pr_configs, merge_log)
                shared_env = {
                    "GH_BIN": str(gh),
                    "VERIFY_ROLLOUT_BIN": str(verify),
                    "HOME_K8S_REPO_ROOT": str(self.repo),
                    "MAINTENANCE_KUBECONFIG": str(kubeconfig),
                    "ALERTMANAGER_URLS": f"{am.url},{am.url}",
                    "MAINTENANCE_ALLOW_DUPLICATE_MEMBERS": "1",
                    "MAINTENANCE_LOCK_FILE": str(temp / "begin.lock"),
                    "MAINTENANCE_VERIFY_TIMEOUT_SECONDS": "2",
                    "HOME_K8S_DELIVERY_QUEUE_DIR": str(queue_dir),
                    "TMPDIR": str(temp),
                }
                p1_entered = temp / "p1-entered"
                p1_release = temp / "p1-release"
                procs: list[subprocess.Popen[str]] = []
                try:
                    p1 = subprocess.Popen(
                        [
                            str(self.repo / "scripts/pr-deliver"),
                            "811",
                            "--merge",
                            "--interval",
                            "1",
                            "--queue-timeout",
                            "30",
                            "--maintenance-state-file",
                            str(temp / "pr-811.json"),
                        ],
                        cwd=self.repo,
                        env=clean_subprocess_env(
                            extra={
                                **shared_env,
                                "VERIFY_ENTERED": str(p1_entered),
                                "VERIFY_RELEASE": str(p1_release),
                            }
                        ),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    procs.append(p1)
                    self._wait_until(lambda: p1_entered.exists(), message="PR 811 never entered verify")

                    p2 = subprocess.Popen(
                        [
                            str(self.repo / "scripts/pr-deliver"),
                            "812",
                            "--merge",
                            "--interval",
                            "1",
                            "--queue-timeout",
                            "30",
                            "--maintenance-state-file",
                            str(temp / "pr-812.json"),
                        ],
                        cwd=self.repo,
                        env=clean_subprocess_env(extra=shared_env),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    procs.append(p2)
                    self._wait_until(
                        lambda: any("pr-812-" in p.name for p in queue_dir.glob("*.json")),
                        message="PR 812 never registered in queue",
                    )

                    p3 = subprocess.Popen(
                        [
                            str(self.repo / "scripts/pr-deliver"),
                            "813",
                            "--merge",
                            "--interval",
                            "1",
                            "--queue-timeout",
                            "30",
                            "--maintenance-state-file",
                            str(temp / "pr-813.json"),
                        ],
                        cwd=self.repo,
                        env=clean_subprocess_env(extra=shared_env),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    procs.append(p3)
                    self._wait_until(
                        lambda: any("pr-813-" in p.name for p in queue_dir.glob("*.json")),
                        message="PR 813 never registered in queue",
                    )

                    p1_release.write_text("go", encoding="utf-8")
                    for proc, label in ((p1, "811"), (p2, "812"), (p3, "813")):
                        self._finish_delivery(proc, label)

                    self.assertEqual(merge_log.read_text().splitlines(), ["811", "812", "813"])
                finally:
                    p1_release.write_text("go", encoding="utf-8")
                    for proc in procs:
                        if proc.poll() is None:
                            proc.kill()
                        proc.communicate(timeout=5)
        finally:
            am.close()

    def test_pr_deliver_exclusive_target_waits_for_open_window_and_blocks_later_prs(self) -> None:
        am = self._start_fake_alertmanager()
        try:
            with tempfile.TemporaryDirectory() as raw:
                temp = Path(raw)
                queue_dir = temp / "queue"
                merge_log = temp / "merges.log"
                kubeconfig = temp / "kubeconfig"
                kubeconfig.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
                pr_configs = {
                    "821": {
                        "head": "1" * 40,
                        "mergeSha": "a" * 40,
                        "files": ["kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml"],
                    },
                    "822": {
                        "head": "2" * 40,
                        "mergeSha": "b" * 40,
                        "files": ["kubernetes/apps/rook-ceph/rook-ceph/cluster/helmrelease.yaml"],
                    },
                    "823": {
                        "head": "3" * 40,
                        "mergeSha": "c" * 40,
                        "files": ["kubernetes/apps/observability/gatus/app/helmrelease.yaml"],
                    },
                }
                gh, verify = self._make_queue_gh_and_verify(temp, pr_configs, merge_log)
                shared_env = {
                    "GH_BIN": str(gh),
                    "VERIFY_ROLLOUT_BIN": str(verify),
                    "HOME_K8S_REPO_ROOT": str(self.repo),
                    "MAINTENANCE_KUBECONFIG": str(kubeconfig),
                    "ALERTMANAGER_URLS": f"{am.url},{am.url}",
                    "MAINTENANCE_ALLOW_DUPLICATE_MEMBERS": "1",
                    "MAINTENANCE_LOCK_FILE": str(temp / "begin.lock"),
                    "MAINTENANCE_VERIFY_TIMEOUT_SECONDS": "2",
                    "HOME_K8S_DELIVERY_QUEUE_DIR": str(queue_dir),
                    "TMPDIR": str(temp),
                }
                p1_entered, p1_release = temp / "p1-entered", temp / "p1-release"
                p2_entered, p2_release = temp / "p2-entered", temp / "p2-release"
                procs: list[subprocess.Popen[str]] = []
                try:
                    p1 = subprocess.Popen(
                        [
                            str(self.repo / "scripts/pr-deliver"),
                            "821",
                            "--merge",
                            "--interval",
                            "1",
                            "--queue-timeout",
                            "30",
                            "--maintenance-state-file",
                            str(temp / "pr-821.json"),
                        ],
                        cwd=self.repo,
                        env=clean_subprocess_env(
                            extra={
                                **shared_env,
                                "VERIFY_ENTERED": str(p1_entered),
                                "VERIFY_RELEASE": str(p1_release),
                            }
                        ),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    procs.append(p1)
                    self._wait_until(lambda: p1_entered.exists(), message="PR 821 never entered verify")

                    p2 = subprocess.Popen(
                        [
                            str(self.repo / "scripts/pr-deliver"),
                            "822",
                            "--merge",
                            "--interval",
                            "1",
                            "--queue-timeout",
                            "30",
                            "--maintenance-state-file",
                            str(temp / "pr-822.json"),
                        ],
                        cwd=self.repo,
                        env=clean_subprocess_env(
                            extra={
                                **shared_env,
                                "VERIFY_ENTERED": str(p2_entered),
                                "VERIFY_RELEASE": str(p2_release),
                            }
                        ),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    procs.append(p2)
                    self._wait_until(
                        lambda: any("pr-822-" in p.name for p in queue_dir.glob("*.json")),
                        message="Exclusive PR 822 never entered queue",
                    )

                    p3 = subprocess.Popen(
                        [
                            str(self.repo / "scripts/pr-deliver"),
                            "823",
                            "--merge",
                            "--interval",
                            "1",
                            "--queue-timeout",
                            "30",
                            "--maintenance-state-file",
                            str(temp / "pr-823.json"),
                        ],
                        cwd=self.repo,
                        env=clean_subprocess_env(extra=shared_env),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    procs.append(p3)
                    self._wait_until(
                        lambda: any("pr-823-" in p.name for p in queue_dir.glob("*.json")),
                        message="Later PR 823 never entered queue behind exclusive PR 822",
                    )
                    self.assertFalse(p2_entered.exists(), "Exclusive PR 822 merged while PR 821 was active")

                    p1_release.write_text("go", encoding="utf-8")
                    self._wait_until(lambda: p2_entered.exists(), message="Exclusive PR 822 never started after PR 821 ended")
                    # While exclusive PR 822 holds the window, PR 823 must still wait.
                    self.assertEqual(merge_log.read_text().splitlines(), ["821", "822"])

                    p2_release.write_text("go", encoding="utf-8")
                    for proc, label in ((p1, "821"), (p2, "822"), (p3, "823")):
                        self._finish_delivery(proc, label)
                    self.assertEqual(merge_log.read_text().splitlines(), ["821", "822", "823"])
                finally:
                    p1_release.write_text("go", encoding="utf-8")
                    p2_release.write_text("go", encoding="utf-8")
                    for proc in procs:
                        if proc.poll() is None:
                            proc.kill()
                        proc.communicate(timeout=5)
        finally:
            am.close()

    def test_pr_deliver_dead_queued_process_does_not_block_queue(self) -> None:
        am = self._start_fake_alertmanager()
        try:
            with tempfile.TemporaryDirectory() as raw:
                temp = Path(raw)
                queue_dir = temp / "queue"
                merge_log = temp / "merges.log"
                kubeconfig = temp / "kubeconfig"
                kubeconfig.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
                pr_configs = {
                    "831": {
                        "head": "1" * 40,
                        "mergeSha": "a" * 40,
                        "files": ["kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml"],
                    },
                    "832": {
                        "head": "2" * 40,
                        "mergeSha": "b" * 40,
                        "files": ["kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml"],
                    },
                    "833": {
                        "head": "3" * 40,
                        "mergeSha": "c" * 40,
                        "files": ["kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml"],
                    },
                }
                gh, verify = self._make_queue_gh_and_verify(temp, pr_configs, merge_log)
                shared_env = {
                    "GH_BIN": str(gh),
                    "VERIFY_ROLLOUT_BIN": str(verify),
                    "HOME_K8S_REPO_ROOT": str(self.repo),
                    "MAINTENANCE_KUBECONFIG": str(kubeconfig),
                    "ALERTMANAGER_URLS": f"{am.url},{am.url}",
                    "MAINTENANCE_ALLOW_DUPLICATE_MEMBERS": "1",
                    "MAINTENANCE_LOCK_FILE": str(temp / "begin.lock"),
                    "MAINTENANCE_VERIFY_TIMEOUT_SECONDS": "2",
                    "HOME_K8S_DELIVERY_QUEUE_DIR": str(queue_dir),
                    "TMPDIR": str(temp),
                }
                p1_entered, p1_release = temp / "p1-entered", temp / "p1-release"
                # PR 832's `cluster-maintenance begin` waits at this gate, so it outlives PR 832 and
                # runs once PR 831's window is gone. The lock is held until that command exits.
                begin_entered, begin_release = temp / "begin-entered", temp / "begin-release"
                begin_running = temp / "begin-running.lock"
                gated_begin = self.executable(
                    temp / "gated-cluster-maintenance",
                    f"""#!/usr/bin/env python3
import fcntl, os, sys, time
from pathlib import Path
fd = os.open({str(begin_running)!r}, os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
os.set_inheritable(fd, True)
Path({str(begin_entered)!r}).write_text('ready', encoding='utf-8')
deadline = time.monotonic() + 20
while not Path({str(begin_release)!r}).exists():
    if time.monotonic() > deadline or not Path({str(temp)!r}).exists():
        raise SystemExit(1)
    time.sleep(0.05)
real = {str(self.repo / "scripts/cluster-maintenance")!r}
os.execv(real, [real, *sys.argv[1:]])
""",
                )

                def begin_exited() -> bool:
                    with begin_running.open("r+") as stream:
                        try:
                            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            return False
                    return True

                procs: list[subprocess.Popen[str]] = []
                try:
                    p1 = subprocess.Popen(
                        [
                            str(self.repo / "scripts/pr-deliver"),
                            "831",
                            "--merge",
                            "--interval",
                            "1",
                            "--queue-timeout",
                            "30",
                            "--maintenance-state-file",
                            str(temp / "pr-831.json"),
                        ],
                        cwd=self.repo,
                        env=clean_subprocess_env(
                            extra={
                                **shared_env,
                                "VERIFY_ENTERED": str(p1_entered),
                                "VERIFY_RELEASE": str(p1_release),
                            }
                        ),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    procs.append(p1)
                    self._wait_until(lambda: p1_entered.exists(), message="PR 831 never entered verify")

                    p2 = subprocess.Popen(
                        [
                            str(self.repo / "scripts/pr-deliver"),
                            "832",
                            "--merge",
                            "--interval",
                            "1",
                            "--queue-timeout",
                            "30",
                            "--maintenance-state-file",
                            str(temp / "pr-832.json"),
                        ],
                        cwd=self.repo,
                        env=clean_subprocess_env(
                            extra={**shared_env, "CLUSTER_MAINTENANCE_BIN": str(gated_begin)}
                        ),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    procs.append(p2)
                    self._wait_until(lambda: begin_entered.exists(), message="PR 832 never asked for a window")
                    # Hard-kill PR 832 while its queue file remains on disk.
                    p2.kill()
                    p2.communicate(timeout=5)
                    self.assertTrue(
                        any("pr-832-" in p.name for p in queue_dir.glob("*.json")),
                        "expected stale queue file to remain after SIGKILL",
                    )

                    p1_release.write_text("go", encoding="utf-8")
                    self._finish_delivery(p1, "831")
                    begin_release.write_text("go", encoding="utf-8")
                    self._wait_until(begin_exited, message="PR 832's orphaned begin never exited")

                    p3 = subprocess.Popen(
                        [
                            str(self.repo / "scripts/pr-deliver"),
                            "833",
                            "--merge",
                            "--interval",
                            "1",
                            "--queue-timeout",
                            "30",
                            "--maintenance-state-file",
                            str(temp / "pr-833.json"),
                        ],
                        cwd=self.repo,
                        env=clean_subprocess_env(extra=shared_env),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    procs.append(p3)
                    self._finish_delivery(p3, "833")
                    self.assertEqual(merge_log.read_text().splitlines(), ["831", "833"])
                    self.assertFalse(any("pr-832-" in p.name for p in queue_dir.glob("*.json")))
                finally:
                    p1_release.write_text("go", encoding="utf-8")
                    begin_release.write_text("go", encoding="utf-8")
                    for proc in procs:
                        if proc.poll() is None:
                            proc.kill()
                        proc.communicate(timeout=5)
        finally:
            am.close()

    def test_pr_deliver_post_wait_recheck_stops_on_changed_head_failed_check_or_conflict(self) -> None:
        cases = (
            ("changed_head", {"recheckHead": "f" * 40}, "PR head changed while waiting"),
            ("failed_check", {"recheckChecksExit": 1}, "required checks are no longer passing"),
            (
                "merge_conflict",
                {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"},
                "merge conflict after waiting",
            ),
        )
        for case_name, override, expected_err in cases:
            with self.subTest(case=case_name):
                am = self._start_fake_alertmanager()
                try:
                    with tempfile.TemporaryDirectory() as raw:
                        temp = Path(raw)
                        queue_dir = temp / "queue"
                        merge_log = temp / "merges.log"
                        kubeconfig = temp / "kubeconfig"
                        kubeconfig.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
                        # Seed an active conflicting silence so PR 841 waits, then expire it once queued.
                        other = am.add_managed_silence("active-other", "PR #800")
                        am.silences[other]["comment"] += '\nmaintenance-kustomizations: ["kuberhealthy"]'
                        pr_configs = {
                            "841": {
                                "head": "1" * 40,
                                "mergeSha": "a" * 40,
                                "files": ["kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml"],
                                **override,
                            }
                        }
                        gh, verify = self._make_queue_gh_and_verify(temp, pr_configs, merge_log)
                        env = clean_subprocess_env(
                            extra={
                                "GH_BIN": str(gh),
                                "VERIFY_ROLLOUT_BIN": str(verify),
                                "HOME_K8S_REPO_ROOT": str(self.repo),
                                "MAINTENANCE_KUBECONFIG": str(kubeconfig),
                                "ALERTMANAGER_URLS": f"{am.url},{am.url}",
                                "MAINTENANCE_ALLOW_DUPLICATE_MEMBERS": "1",
                                "MAINTENANCE_LOCK_FILE": str(temp / "begin.lock"),
                                "MAINTENANCE_VERIFY_TIMEOUT_SECONDS": "2",
                                "HOME_K8S_DELIVERY_QUEUE_DIR": str(queue_dir),
                                "TMPDIR": str(temp),
                            }
                        )
                        proc = subprocess.Popen(
                            [
                                str(self.repo / "scripts/pr-deliver"),
                                "841",
                                "--merge",
                                "--interval",
                                "1",
                                "--queue-timeout",
                                "15",
                                "--maintenance-state-file",
                                str(temp / "pr-841.json"),
                            ],
                            cwd=self.repo,
                            env=env,
                            text=True,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                        )
                        try:
                            assert proc.stdout is not None
                            seen_wait = False
                            for line in proc.stdout:
                                if "waiting for conflicting window" in line:
                                    seen_wait = True
                                    break
                            self.assertTrue(seen_wait, "PR 841 never entered conflict wait")
                            am.silences[other]["status"]["state"] = "expired"
                            _, err = self._finish_delivery(proc, "841", expected=1)
                        finally:
                            if proc.poll() is None:
                                proc.kill()
                                proc.communicate(timeout=5)
                        self.assertIn(expected_err, err)
                        self.assertFalse(merge_log.exists(), "merge must not run after failed recheck")
                        self.assertEqual(am.posts, [], "no maintenance window may open on failed recheck")
                finally:
                    am.close()

        # Transient mergeable=UNKNOWN after waiting retries cleanly once GitHub computes MERGEABLE.
        am = self._start_fake_alertmanager()
        try:
            with tempfile.TemporaryDirectory() as raw:
                temp = Path(raw)
                queue_dir = temp / "queue"
                merge_log = temp / "merges.log"
                kubeconfig = temp / "kubeconfig"
                kubeconfig.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
                other = am.add_managed_silence("active-other", "PR #800")
                am.silences[other]["comment"] += '\nmaintenance-kustomizations: ["kuberhealthy"]'
                pr_configs = {
                    "842": {
                        "head": "1" * 40,
                        "mergeSha": "a" * 40,
                        "files": ["kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml"],
                        "recheckSequence": [
                            {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"},
                            {"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"},
                        ],
                    }
                }
                gh, verify = self._make_queue_gh_and_verify(temp, pr_configs, merge_log)
                env = clean_subprocess_env(
                    extra={
                        "GH_BIN": str(gh),
                        "VERIFY_ROLLOUT_BIN": str(verify),
                        "HOME_K8S_REPO_ROOT": str(self.repo),
                        "MAINTENANCE_KUBECONFIG": str(kubeconfig),
                        "ALERTMANAGER_URLS": f"{am.url},{am.url}",
                        "MAINTENANCE_ALLOW_DUPLICATE_MEMBERS": "1",
                        "MAINTENANCE_LOCK_FILE": str(temp / "begin.lock"),
                        "MAINTENANCE_VERIFY_TIMEOUT_SECONDS": "2",
                        "HOME_K8S_DELIVERY_QUEUE_DIR": str(queue_dir),
                        "TMPDIR": str(temp),
                    }
                )
                proc = subprocess.Popen(
                    [
                        str(self.repo / "scripts/pr-deliver"),
                        "842",
                        "--merge",
                        "--interval",
                        "1",
                        "--queue-timeout",
                        "15",
                        "--maintenance-state-file",
                        str(temp / "pr-842.json"),
                    ],
                    cwd=self.repo,
                    env=env,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                try:
                    assert proc.stdout is not None
                    seen_wait = False
                    for line in proc.stdout:
                        if "waiting for conflicting window" in line:
                            seen_wait = True
                            break
                    self.assertTrue(seen_wait, "PR 842 never entered conflict wait")
                    am.silences[other]["status"]["state"] = "expired"
                    self._finish_delivery(proc, "842")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate(timeout=5)
                self.assertEqual(merge_log.read_text().splitlines(), ["842"])
        finally:
            am.close()

    def test_pr_deliver_queue_timeout_and_unhealthy_alertmanager_exit_codes(self) -> None:
        am = self._start_fake_alertmanager()
        try:
            with tempfile.TemporaryDirectory() as raw:
                temp = Path(raw)
                queue_dir = temp / "queue"
                merge_log = temp / "merges.log"
                kubeconfig = temp / "kubeconfig"
                kubeconfig.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
                pr_configs = {
                    "851": {
                        "head": "1" * 40,
                        "mergeSha": "a" * 40,
                        "files": ["kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml"],
                    },
                    "852": {
                        "head": "2" * 40,
                        "mergeSha": "b" * 40,
                        "files": ["kubernetes/apps/observability/kuberhealthy/app/helmrelease.yaml"],
                        "recheckDelay": 1.2,
                    },
                }
                gh, verify = self._make_queue_gh_and_verify(temp, pr_configs, merge_log)
                base_env = clean_subprocess_env(
                    extra={
                        "GH_BIN": str(gh),
                        "VERIFY_ROLLOUT_BIN": str(verify),
                        "HOME_K8S_REPO_ROOT": str(self.repo),
                        "MAINTENANCE_KUBECONFIG": str(kubeconfig),
                        "ALERTMANAGER_URLS": f"{am.url},{am.url}",
                        "MAINTENANCE_ALLOW_DUPLICATE_MEMBERS": "1",
                        "MAINTENANCE_LOCK_FILE": str(temp / "begin.lock"),
                        "MAINTENANCE_VERIFY_TIMEOUT_SECONDS": "2",
                        "HOME_K8S_DELIVERY_QUEUE_DIR": str(queue_dir),
                        "TMPDIR": str(temp),
                    }
                )

                # Reaching --queue-timeout exits 4 (distinct from 1) and merges nothing.
                other = am.add_managed_silence("active-other", "PR #800")
                am.silences[other]["comment"] += '\nmaintenance-kustomizations: ["kuberhealthy"]'
                timed_out = subprocess.run(
                    [
                        str(self.repo / "scripts/pr-deliver"),
                        "851",
                        "--merge",
                        "--interval",
                        "1",
                        "--queue-timeout",
                        "1",
                        "--maintenance-state-file",
                        str(temp / "pr-851-timeout.json"),
                    ],
                    cwd=self.repo,
                    env=base_env,
                    text=True,
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(timed_out.returncode, 4, timed_out.stderr)
                self.assertIn("timed out", timed_out.stderr)
                self.assertFalse(merge_log.exists())
                self.assertEqual(am.posts, [])

                # If the blocker clears just before a slow recheck runs past --queue-timeout,
                # pr-deliver still exits 4 without opening a maintenance window or merging.
                slow_proc = subprocess.Popen(
                    [
                        str(self.repo / "scripts/pr-deliver"),
                        "852",
                        "--merge",
                        "--interval",
                        "1",
                        "--queue-timeout",
                        "2",
                        "--maintenance-state-file",
                        str(temp / "pr-852-slow-recheck.json"),
                    ],
                    cwd=self.repo,
                    env=base_env,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                try:
                    assert slow_proc.stdout is not None
                    seen_wait = False
                    for line in slow_proc.stdout:
                        if "waiting for conflicting window" in line:
                            seen_wait = True
                            break
                    self.assertTrue(seen_wait, "PR 852 never entered conflict wait")
                    am.silences[other]["status"]["state"] = "expired"
                    _, slow_err = self._finish_delivery(slow_proc, "852", expected=4)
                finally:
                    if slow_proc.poll() is None:
                        slow_proc.kill()
                        slow_proc.communicate(timeout=5)
                self.assertIn("timed out", slow_err)
                self.assertFalse(merge_log.exists())
                self.assertEqual(am.posts, [])

                # Unhealthy Alertmanager fails immediately with exit 1 instead of waiting for --queue-timeout.
                am.peers = [{"name": "am-0"}]
                unhealthy = subprocess.run(
                    [
                        str(self.repo / "scripts/pr-deliver"),
                        "851",
                        "--merge",
                        "--interval",
                        "1",
                        "--queue-timeout",
                        "30",
                        "--maintenance-state-file",
                        str(temp / "pr-851-unhealthy.json"),
                    ],
                    cwd=self.repo,
                    env=base_env,
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                self.assertEqual(unhealthy.returncode, 1, unhealthy.stderr)
                self.assertIn("two ready peers", unhealthy.stderr)
                self.assertFalse(merge_log.exists())
                self.assertEqual(am.posts, [])
        finally:
            am.close()

    def test_kubernetes_apply_ks_resolves_single_cluster_path_and_dry_run_spacing(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            k8s_dir = temp / "kubernetes"
            app_dir = k8s_dir / "apps/tools/example"
            app_dir.mkdir(parents=True)
            ks_file = app_dir / "ks.yaml"
            ks_file.write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: example\n"
            )

            self.executable(
                bin_dir / "flux",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with Path(os.environ["FAKE_FLUX_LOG"]).open("a") as stream:
    stream.write(json.dumps(args) + "\\n")
if "get" in args:
    if os.environ.get("FAKE_FLUX_GET_MODE") == "not_found":
        print("✗ kustomization object 'example' not found in 'flux-system' namespace", file=sys.stderr)
        raise SystemExit(1)
    print("NAME\\tREADY\\nexample\\tTrue")
    raise SystemExit(0)
if "build" in args:
    print("apiVersion: v1\\nkind: ConfigMap\\nmetadata:\\n  name: built")
    raise SystemExit(0)
raise SystemExit(2)
""",
            )
            self.executable(
                bin_dir / "kubectl",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
record = {"argv": sys.argv[1:], "stdin": sys.stdin.read()}
with Path(os.environ["FAKE_KUBECTL_LOG"]).open("a") as stream:
    stream.write(json.dumps(record) + "\\n")
""",
            )

            base_env = {
                key: value
                for key, value in os.environ.items()
                if key not in {"BASH_ENV", "ENV"}
            }
            base_env["KUBECONFIG"] = "/dev/null"
            base_env["PATH"] = f"{bin_dir}:{base_env['PATH']}"

            cases = [
                ("not_found_default_cluster", "not_found", [], True),
                ("found_explicit_cluster", "found", ["cluster=main"], False),
            ]
            for case_id, mode, extra_args, expect_dry_run in cases:
                with self.subTest(case=case_id):
                    flux_log = temp / f"flux-{case_id}.jsonl"
                    kubectl_log = temp / f"kubectl-{case_id}.jsonl"
                    env = {
                        **base_env,
                        "FAKE_FLUX_GET_MODE": mode,
                        "FAKE_FLUX_LOG": str(flux_log),
                        "FAKE_KUBECTL_LOG": str(kubectl_log),
                    }
                    result = subprocess.run(
                        [
                            "task",
                            "-d",
                            str(self.repo),
                            "kubernetes:apply-ks",
                            f"KUBERNETES_DIR={k8s_dir}",
                            "path=tools/example",
                            *extra_args,
                        ],
                        cwd=self.repo,
                        env=env,
                        text=True,
                        capture_output=True,
                    )
                    self.assertEqual(
                        result.returncode,
                        0,
                        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
                    )
                    flux_calls = [
                        json.loads(line) for line in flux_log.read_text().splitlines()
                    ]
                    expected_build = [
                        "--context",
                        "main",
                        "build",
                        "ks",
                        "example",
                        "--namespace",
                        "flux-system",
                        "--kustomization-file",
                        str(ks_file),
                        "--path",
                        str(app_dir),
                    ]
                    if expect_dry_run:
                        expected_build.append("--dry-run")
                    self.assertEqual(len(flux_calls), 2, flux_calls)
                    self.assertEqual(flux_calls[1], expected_build)

                    kubectl_calls = [
                        json.loads(line)
                        for line in kubectl_log.read_text().splitlines()
                    ]
                    self.assertEqual(len(kubectl_calls), 1, kubectl_calls)
                    self.assertEqual(
                        kubectl_calls[0]["argv"],
                        [
                            "--context",
                            "main",
                            "apply",
                            "--server-side",
                            "--field-manager=kustomize-controller",
                            "-f",
                            "-",
                        ],
                    )
                    self.assertIn("name: built", kubectl_calls[0]["stdin"])

    def test_recovery_verify_workflow_references_existing_scripts_and_wired_suites(self) -> None:
        workflow = self.repo / ".github/workflows/recovery-verify.yaml"
        text = workflow.read_text()

        referenced = sorted(set(re.findall(r"scripts/[A-Za-z0-9._/-]+", text)))
        referenced.extend(
            f"scripts/tests/{name}"
            for name in sorted(set(re.findall(r"-p\s+(test_[A-Za-z0-9_]+\.py)", text)))
        )
        missing = sorted({ref for ref in referenced if not (self.repo / ref).exists()})
        self.assertEqual(missing, [], f"missing recovery-verify script targets: {missing}")

        options_result = subprocess.run(
            ["yq", "-o=json", ".on.workflow_dispatch.inputs.suite.options", str(workflow)],
            cwd=self.repo,
            text=True,
            capture_output=True,
            check=True,
        )
        options = json.loads(options_result.stdout)
        self.assertTrue(options, "expected at least one recovery-verify suite option")

        case_blocks = re.findall(r'case "\$SUITE" in\n(.*?)\n\s*esac', text, flags=re.S)
        allowlist_blocks = [b for b in case_blocks if "Unknown recovery suite" in b]
        package_blocks = [b for b in case_blocks if "suite_packages=(" in b]
        toolchain_blocks = [b for b in case_blocks if "tools=(" in b]
        self.assertEqual(len(allowlist_blocks), 1, "expected one suite allowlist case block")
        self.assertEqual(len(package_blocks), 1, "expected one suite package selection case block")
        self.assertEqual(len(toolchain_blocks), 1, "expected one suite toolchain case block")
        allowlist_script = f'set -euo pipefail\ncase "$SUITE" in\n{allowlist_blocks[0]}\nesac\n'
        package_script = (
            f'set -euo pipefail\ncase "$SUITE" in\n{package_blocks[0]}\nesac\n'
            'printf "%s\\n" "${suite_packages[@]}"\n'
        )
        toolchain_script = f'set -euo pipefail\ncase "$SUITE" in\n{toolchain_blocks[0]}\nesac\n'
        import tomllib

        mise_tools = tomllib.loads((self.repo / ".mise.toml").read_text(encoding="utf-8"))["tools"]
        lock_tools = tomllib.loads((self.repo / "mise.lock").read_text(encoding="utf-8"))["tools"]
        for suite in options:
            for block_name, check_script in (
                ("allowlist", allowlist_script),
                ("packages", package_script),
                ("toolchain", toolchain_script),
            ):
                with self.subTest(block=block_name, suite=suite):
                    res = subprocess.run(
                        ["bash", "-c", check_script],
                        env={**os.environ, "SUITE": suite},
                        text=True,
                        capture_output=True,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
                    if block_name == "packages":
                        selected = [line.strip() for line in res.stdout.splitlines() if line.strip()]
                        self.assertTrue(selected, f"no mise packages selected for {suite}")
                        for tool in selected:
                            self.assertIn(tool, mise_tools)
                            self.assertIn(tool, lock_tools)

    def test_filter_mise_config_filters_tools_lockfile_and_strips_credential_env(self) -> None:
        import tomllib

        source_mise = tomllib.loads((self.repo / ".mise.toml").read_text(encoding="utf-8"))
        requested = ["python", "yq", "kustomize", "kubectl", "helm", "jq", "flux2"]

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir) / "recovery-tools"
            out_config = out_dir / "mise.toml"
            out_lock = out_dir / "mise.lock"
            res = subprocess.run(
                [
                    str(self.repo / "scripts/filter-mise-config"),
                    "--input",
                    str(self.repo / ".mise.toml"),
                    "--output",
                    str(out_config),
                    "--lock-input",
                    str(self.repo / "mise.lock"),
                    "--lock-output",
                    str(out_lock),
                    *requested,
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)

            rendered = tomllib.loads(out_config.read_text(encoding="utf-8"))
            self.assertEqual(set(rendered["tools"].keys()), set(requested))
            for tool in requested:
                self.assertEqual(rendered["tools"][tool], source_mise["tools"][tool])
            self.assertEqual(rendered.get("env"), {"MISE_LOCKED": "1"})
            self.assertEqual(rendered.get("settings"), source_mise.get("settings"))

            locked = tomllib.loads(out_lock.read_text(encoding="utf-8"))
            self.assertEqual(set(locked["tools"].keys()), set(requested))
            for tool in requested:
                entry = locked["tools"][tool][0]
                self.assertIn("platforms.linux-x64", entry)
                self.assertIn("platforms.macos-arm64", entry)

            missing_out = Path(tmpdir) / "missing.toml"
            missing = subprocess.run(
                [
                    str(self.repo / "scripts/filter-mise-config"),
                    "--input",
                    str(self.repo / ".mise.toml"),
                    "--output",
                    str(missing_out),
                    "python",
                    "nonexistent-tool",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(missing.returncode, 0)
            self.assertFalse(missing_out.exists())

            dup_req = subprocess.run(
                [
                    str(self.repo / "scripts/filter-mise-config"),
                    "--input",
                    str(self.repo / ".mise.toml"),
                    "--output",
                    str(missing_out),
                    "python",
                    "python",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(dup_req.returncode, 0)
            self.assertFalse(missing_out.exists())

    def test_setup_flate_action_resolves_mise_pin_and_rejects_invalid_config(self) -> None:
        import tomllib

        action_path = self.repo / ".github/actions/setup-flate/action.yml"
        action_json = subprocess.run(
            ["yq", "-o=json", ".", str(action_path)],
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        action = json.loads(action_json)
        resolve_step = next(s for s in action["runs"]["steps"] if s.get("id") == "flate-version")
        expected = tomllib.loads((self.repo / ".mise.toml").read_text(encoding="utf-8"))["tools"][
            "github:home-operations/flate"
        ].removeprefix("v")

        with tempfile.TemporaryDirectory() as tmpdir:
            github_output = Path(tmpdir) / "github-output"
            res = subprocess.run(
                ["bash", "-c", resolve_step["run"]],
                env={
                    **os.environ,
                    "MISE_CONFIG": str(self.repo / ".mise.toml"),
                    "GITHUB_OUTPUT": str(github_output),
                },
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(github_output.read_text(encoding="utf-8").strip(), f"version={expected}")

            bad_config = Path(tmpdir) / "bad.toml"
            bad_config.write_text('[tools]\n"github:home-operations/flate" = "not-a-version"\n', encoding="utf-8")
            bad = subprocess.run(
                ["bash", "-c", resolve_step["run"]],
                env={
                    **os.environ,
                    "MISE_CONFIG": str(bad_config),
                    "GITHUB_OUTPUT": str(github_output),
                },
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(bad.returncode, 0)

    def test_schema_generator_action_uses_hash_locked_requirements(self) -> None:
        action_path = self.repo / ".github/actions/setup-schema-generator/action.yml"
        req_rel = ".github/actions/setup-schema-generator/requirements.txt"
        req_path = self.repo / req_rel
        action_text = action_path.read_text(encoding="utf-8")
        req_text = req_path.read_text(encoding="utf-8")

        self.assertIn("--require-hashes", action_text)
        self.assertIn("requirements.txt", action_text)
        self.assertRegex(req_text, r"(?m)^openapi2jsonschema2==\d+\.\d+\.\d+")
        self.assertIn("--hash=sha256:", req_text)

        # Every pinned requirement line must carry at least one sha256 hash.
        blocks = re.split(r"(?m)^(?=[A-Za-z0-9._-]+==)", req_text)
        pinned_blocks = [b for b in blocks if re.match(r"^[A-Za-z0-9._-]+==", b)]
        self.assertGreaterEqual(len(pinned_blocks), 2)
        for block in pinned_blocks:
            self.assertIn("--hash=sha256:", block, block)

        # Renovate's pip_requirements manager must match the lockfile.
        probe = subprocess.run(
            [
                "node",
                "-e",
                """
                const fs = require("fs");
                const vm = require("vm");
                const cfg = vm.runInNewContext("(" + fs.readFileSync(process.argv[1], "utf8") + ")");
                const mgr = cfg.pip_requirements;
                if (!mgr) throw new Error("missing pip_requirements fileMatch");
                const filePath = process.argv[2];
                const fileMatched = mgr.managerFilePatterns.some((pat) => {
                  const m = pat.match(/^\\/(.+)\\/([a-z]*)$/);
                  return new RegExp(m[1], m[2]).test(filePath);
                });
                if (!fileMatched) throw new Error("pip_requirements did not match " + filePath);
                """,
                str(self.repo / ".github/renovate/fileMatch.json5"),
                req_rel,
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)

    def test_pin_image_rejects_non_https_bearer_realm(self) -> None:
        import http.server
        import shutil
        import ssl
        import threading

        digest = "sha256:" + "a" * 64
        http_token_requests: list[str] = []
        realm_holder = {"realm": ""}

        class HttpTokenHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                http_token_requests.append(self.path)
                payload = json.dumps({"token": "leaked-http-token"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        class RegistryHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/token"):
                    payload = json.dumps({"token": "valid-https-token"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                auth = self.headers.get("Authorization", "")
                if auth in {"Bearer valid-https-token", "Bearer leaked-http-token"}:
                    self.send_response(200)
                    self.send_header("Docker-Content-Digest", digest)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                self.send_response(401)
                self.send_header(
                    "WWW-Authenticate",
                    f'Bearer realm="{realm_holder["realm"]}",service="registry",scope="repository:demo/app:pull"',
                )
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            cert = temp / "cert.pem"
            key = temp / "key.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    "-days",
                    "1",
                    "-nodes",
                    "-subj",
                    "/CN=127.0.0.1",
                    "-addext",
                    "subjectAltName=IP:127.0.0.1",
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            bin_dir = isolated_bin_dir(temp / "bin", ("bash", "python3"))
            fallback_path = str(bin_dir)
            self.assertIsNone(shutil.which("crane", path=fallback_path))
            self.assertIsNone(shutil.which("skopeo", path=fallback_path))

            token_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HttpTokenHandler)
            registry_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RegistryHandler)
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
            registry_server.socket = ssl_ctx.wrap_socket(registry_server.socket, server_side=True)

            token_thread = threading.Thread(target=token_server.serve_forever, daemon=True)
            registry_thread = threading.Thread(target=registry_server.serve_forever, daemon=True)
            token_thread.start()
            registry_thread.start()
            try:
                env = clean_subprocess_env(
                    bin_dir,
                    {"SSL_CERT_FILE": str(cert)},
                    isolate_path=True,
                )
                image_ref = f"127.0.0.1:{registry_server.server_port}/demo/app:1.0"

                realm_holder["realm"] = f"http://127.0.0.1:{token_server.server_port}/token"
                rejected = subprocess.run(
                    [str(self.repo / "scripts/pin-image"), image_ref],
                    cwd=self.repo,
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(rejected.returncode, 0, rejected.stdout)
                self.assertEqual(http_token_requests, [])

                realm_holder["realm"] = f"https://127.0.0.1:{registry_server.server_port}/token"
                accepted = subprocess.run(
                    [str(self.repo / "scripts/pin-image"), image_ref],
                    cwd=self.repo,
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(accepted.returncode, 0, accepted.stderr)
                self.assertEqual(
                    accepted.stdout.strip(),
                    f"{image_ref}@{digest}",
                )
            finally:
                token_server.shutdown()
                registry_server.shutdown()
                token_server.server_close()
                registry_server.server_close()
                token_thread.join(timeout=5)
                registry_thread.join(timeout=5)

    def _run_plex_check(
        self,
        *,
        hour: str = "12",
        tautulli_stdout: str = '{"response":{"result":"success","data":{"stream_count":"0"}}}',
        tautulli_exit: int = 0,
        api_key: str | None = "super-secret-tautulli-key",
    ) -> tuple[subprocess.CompletedProcess[str], list[dict[str, object]]]:
        script_path = self.repo / "kubernetes/apps/observability/kuberhealthy/checks/scripts/plex-check.sh"
        rendered = script_path.read_text(encoding="utf-8").replace("$$", "$")

        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            rendered_script = temp / "plex-check.sh"
            rendered_script.write_text(rendered, encoding="utf-8")
            bin_dir = isolated_bin_dir(temp / "bin", ["awk", "grep"])
            curl_log = temp / "curl.jsonl"
            write_executable(bin_dir / "date", f"#!/bin/sh\nprintf '{hour}\\n'\n")
            write_executable(
                bin_dir / "curl",
                f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
stdin_data = sys.stdin.read() if "-K" in args else ""
with Path(os.environ["FAKE_CURL_LOG"]).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({{"argv": args, "stdin": stdin_data}}) + "\\n")
if "-X" in args and "POST" in args:
    print("ok")
    sys.exit(0)
sys.stdout.write(os.environ["FAKE_TAUTULLI_STDOUT"])
sys.exit(int(os.environ["FAKE_TAUTULLI_EXIT"]))
""",
            )
            extra_env = {
                "FAKE_CURL_LOG": str(curl_log),
                "FAKE_TAUTULLI_STDOUT": tautulli_stdout,
                "FAKE_TAUTULLI_EXIT": str(tautulli_exit),
                "KH_REPORTING_URL": "http://kh.local/report",
            }
            if api_key is not None:
                extra_env["TAUTULLI_API_KEY"] = api_key
            result = subprocess.run(
                ["/bin/sh", str(rendered_script)],
                cwd=temp,
                env=clean_subprocess_env(bin_dir, extra_env, isolate_path=True),
                text=True,
                capture_output=True,
            )
            calls = (
                [json.loads(line) for line in curl_log.read_text(encoding="utf-8").splitlines()]
                if curl_log.exists()
                else []
            )
            return result, calls

    @staticmethod
    def _parse_kuberhealthy_report(call: dict[str, object]) -> dict[str, object]:
        argv = call["argv"]
        assert isinstance(argv, list)
        idx = argv.index("-d")
        return json.loads(str(argv[idx + 1]))

    def test_plex_check_passes_tautulli_api_key_via_curl_stdin(self) -> None:
        secret_key = "super-secret-tautulli-key"
        result, calls = self._run_plex_check(
            tautulli_stdout='{"response":{"data":{"stream_count": "0"}}}',
            api_key=secret_key,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 2, calls)
        tautulli_call, report_call = calls
        self.assertIn("-K", tautulli_call["argv"])
        self.assertIn("-", tautulli_call["argv"])
        self.assertNotIn(secret_key, " ".join(tautulli_call["argv"]))
        self.assertIn(secret_key, tautulli_call["stdin"])
        self.assertIn("http://tautulli.observability.svc.cluster.local/api/v2", tautulli_call["stdin"])
        self.assertIn("cmd=get_activity", tautulli_call["stdin"])
        self.assertEqual(self._parse_kuberhealthy_report(report_call), {"Errors": [], "OK": True})

    def test_plex_check_fails_closed_on_tautulli_errors_and_active_streams(self) -> None:
        ok_cases = [
            ("string-zero", '{"response":{"result":"success","data":{"stream_count":"0","sessions":[]}}}'),
            ("int-zero", '{"response":{"result":"success","data":{"stream_count":0,"sessions":[]}}}'),
            (
                "nested-session-noise-with-zero",
                '{"response":{"result":"success","data":{"sessions":[{"title":"Caf\\u00e9","note":"\\"stream_count\\": \\"9\\""}],"stream_count":"0"}}}',
            ),
        ]
        for label, body in ok_cases:
            with self.subTest(case=label):
                result, calls = self._run_plex_check(tautulli_stdout=body)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls), 2, calls)
                self.assertEqual(self._parse_kuberhealthy_report(calls[1]), {"Errors": [], "OK": True})

        fail_cases = [
            ("active-stream-string", '{"response":{"result":"success","data":{"stream_count":"2"}}}', 0),
            ("active-stream-int", '{"response":{"result":"success","data":{"stream_count":1}}}', 0),
            ("http-500-curl-22", "", 22),
            ("network-timeout-curl-28", "", 28),
            ("empty-body", "", 0),
            ("html-error-page", "<html><body>502 Bad Gateway</body></html>", 0),
            ("truncated-json", '{"response":{"result":"success","data":{"stream_count":"0"}', 0),
            ("trailing-garbage", '{"response":{"result":"success","data":{"stream_count":"0"}}}junk', 0),
            ("tautulli-api-error", '{"response":{"result":"error","message":"Invalid apikey","data":{}}}', 0),
            ("missing-stream-count", '{"response":{"result":"success","data":{"sessions":[]}}}', 0),
            (
                "nested-fake-zero-without-real-stream-count",
                '{"response":{"result":"success","data":{"sessions":[{"note":"\\"stream_count\\": \\"0\\""}]}}}',
                0,
            ),
            ("top-level-stream-count-only", '{"stream_count":"0"}', 0),
            ("non-numeric-stream-count", '{"response":{"result":"success","data":{"stream_count":"abc"}}}', 0),
            ("null-stream-count", '{"response":{"result":"success","data":{"stream_count":null}}}', 0),
        ]
        for label, body, exit_code in fail_cases:
            with self.subTest(case=label):
                result, calls = self._run_plex_check(tautulli_stdout=body, tautulli_exit=exit_code)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls), 2, calls)
                report = self._parse_kuberhealthy_report(calls[1])
                self.assertFalse(report["OK"], f"{label} must fail closed, got {report}")
                self.assertTrue(report["Errors"], f"{label} must report a non-empty error list")

        with self.subTest(case="missing-api-key"):
            result, calls = self._run_plex_check(api_key="")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(calls), 1, calls)
            report = self._parse_kuberhealthy_report(calls[0])
            self.assertFalse(report["OK"])
            self.assertTrue(report["Errors"])

        with self.subTest(case="maintenance-window-bypasses-tautulli"):
            result, calls = self._run_plex_check(hour="05", tautulli_exit=22)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(calls), 1, calls)
            self.assertEqual(self._parse_kuberhealthy_report(calls[0]), {"Errors": [], "OK": True})

    def test_renovate_helmrelease_enables_all_container_probes(self) -> None:
        hr = load_yaml(self.repo / "kubernetes/apps/renovate/renovate/app/helmrelease.yaml")
        probes = hr["spec"]["values"]["controllers"]["renovate"]["containers"]["app"]["probes"]
        for name in ("liveness", "readiness", "startup"):
            with self.subTest(probe=name):
                self.assertIs(probes[name].get("enabled"), True, f"renovate {name} probe must set enabled: true")
                self.assertEqual(probes[name].get("type"), "HTTP")
                self.assertEqual(probes[name].get("path"), "/health")

    def test_tuppr_upgrade_healthchecks_guard_volumes_and_align_gates(self) -> None:
        for filename in ("talosupgrade.yaml", "kubernetesupgrade.yaml"):
            doc = load_yaml(self.repo / "kubernetes/apps/system-upgrade/tuppr/upgrades" / filename)
            checks = doc["spec"]["healthChecks"]

            job_checks = [c for c in checks if c.get("kind") == "Job"]
            self.assertEqual(len(job_checks), 1, f"{filename} must define one Kopiur Job healthCheck")
            job_expr = " ".join(str(job_checks[0]["expr"]).split())
            with self.subTest(file=filename, check="job-cel"):
                self.assertIn("!has(status.active) || status.active == 0", job_expr)
                self.assertIn("has(object.spec.suspend) && object.spec.suspend", job_expr)
                self.assertIn("object.metadata.ownerReferences.exists(", job_expr)
                self.assertIn("!has(object.spec.template.spec.volumes) || object.spec.template.spec.volumes.all(", job_expr)
                self.assertIn("!has(v.persistentVolumeClaim) && !has(v.hostPath)", job_expr)

            sts_checks = [
                c for c in checks
                if c.get("kind") == "StatefulSet"
                and c.get("name") == "alertmanager-kube-prometheus-stack"
                and c.get("namespace") == "observability"
            ]
            with self.subTest(file=filename, check="alertmanager-ha"):
                self.assertEqual(len(sts_checks), 1, f"{filename} must check alertmanager-kube-prometheus-stack HA")
                sts_expr = " ".join(str(sts_checks[0]["expr"]).split())
                self.assertIn("status.readyReplicas >= 2", sts_expr)
                self.assertIn("status.observedGeneration == object.metadata.generation", sts_expr)
                self.assertIn("status.currentRevision == status.updateRevision", sts_expr)

            cnpg_checks = [
                c for c in checks
                if c.get("apiVersion") == "postgresql.cnpg.io/v1"
                and c.get("kind") == "Cluster"
            ]
            with self.subTest(file=filename, check="cnpg-cluster"):
                self.assertEqual(len(cnpg_checks), 1, f"{filename} must check postgresql.cnpg.io/v1 Cluster readiness")
                cnpg_expr = " ".join(str(cnpg_checks[0]["expr"]).split())
                self.assertIn(
                    "has(status.readyInstances) && status.readyInstances == object.spec.instances",
                    cnpg_expr,
                )
                self.assertIn(
                    "has(status.conditions) && status.conditions.exists(e, e.type == 'Ready' && e.status == 'True')",
                    cnpg_expr,
                )

            restore_checks = [
                c for c in checks
                if c.get("apiVersion") == "kopiur.home-operations.com/v1alpha1"
                and c.get("kind") == "Restore"
            ]
            with self.subTest(file=filename, check="kopiur-restore"):
                self.assertEqual(len(restore_checks), 1, f"{filename} must check kopiur.home-operations.com/v1alpha1 Restore")
                restore_expr = " ".join(str(restore_checks[0]["expr"]).split())
                self.assertIn("has(status.phase)", restore_expr)
                self.assertIn("!(status.phase in ['Resolving', 'Restoring'])", restore_expr)

    def test_tuppr_observability_and_native_silences_contract(self) -> None:
        hr = load_yaml(self.repo / "kubernetes/apps/system-upgrade/tuppr/app/helmrelease.yaml")
        values = hr["spec"]["values"]
        monitoring = values.get("monitoring") or {}
        prom_rule = monitoring.get("prometheusRule") or {}
        dashboards = monitoring.get("dashboards") or {}
        silences_cfg = values.get("silences") or {}

        self.assertIs(prom_rule.get("enabled"), True, "tuppr PrometheusRule must be enabled")
        self.assertEqual(
            (prom_rule.get("additionalRuleLabels") or {}).get("alertgroup"),
            "tuppr",
            "tuppr PrometheusRule alerts must carry alertgroup=tuppr so native silences exclude them",
        )
        self.assertIs(dashboards.get("enabled"), True, "tuppr Grafana dashboard must be enabled")
        self.assertIs(silences_cfg.get("enabled"), True, "tuppr native Alertmanager silences must be enabled")
        self.assertEqual(
            (silences_cfg.get("alertmanager") or {}).get("address"),
            "http://alertmanager-operated.observability.svc.cluster.local.:9093",
            "tuppr Alertmanager address must target alertmanager-operated in observability",
        )

        talos_upgrade = load_yaml(self.repo / "kubernetes/apps/system-upgrade/tuppr/upgrades/talosupgrade.yaml")
        k8s_upgrade = load_yaml(self.repo / "kubernetes/apps/system-upgrade/tuppr/upgrades/kubernetesupgrade.yaml")
        self.assertNotIn("silences", k8s_upgrade["spec"], "KubernetesUpgrade CRD does not define spec.silences")

        silences = talos_upgrade["spec"].get("silences") or []
        self.assertGreaterEqual(len(silences), 1, "TalosUpgrade must define spec.silences")

        def alert_silenced(labels: dict[str, str]) -> bool:
            for silence in silences:
                matchers = silence.get("matchers") or []
                if not matchers:
                    continue
                matched = True
                for matcher in matchers:
                    actual = labels.get(matcher["name"], "")
                    op = matcher.get("matchType", "=")
                    pattern = matcher["value"]
                    if op == "=":
                        ok = actual == pattern
                    elif op == "!=":
                        ok = actual != pattern
                    elif op == "=~":
                        ok = re.fullmatch(pattern, actual) is not None
                    elif op == "!~":
                        ok = re.fullmatch(pattern, actual) is None
                    else:
                        self.fail(f"unsupported matchType {op!r}")
                    if not ok:
                        matched = False
                        break
                if matched:
                    return True
            return False

        for labels in (
            {"alertname": "KubeNodeUnreachable", "severity": "warning"},
            {"alertname": "CephMonDown", "severity": "critical"},
        ):
            with self.subTest(silenced=labels["alertname"]):
                self.assertTrue(alert_silenced(labels), f"{labels} must be silenced during Talos upgrades")

        for labels in (
            {"alertname": "Watchdog", "severity": "none"},
            {"alertname": "InfoInhibitor", "severity": "info"},
            {"alertname": "TalosUpgradeFailed", "alertgroup": "tuppr", "severity": "critical"},
            {"alertname": "TupprUpgradeBlocked", "alertgroup": "tuppr.blocked", "severity": "warning"},
            {"alertname": "KopiurSnapshotFailed", "severity": "warning"},
            {"alertname": "KopiurRestoreFailed", "severity": "critical"},
            {"alertname": "KubeJobFailed", "severity": "warning"},
            {"alertname": "KubeJobNotCompleted", "severity": "warning"},
            {"alertname": "LongRunningTransaction", "application_name": "barman_cloud_backup", "severity": "warning"},
        ):
            with self.subTest(preserved=labels["alertname"]):
                self.assertFalse(alert_silenced(labels), f"{labels} must remain unsilenced during Talos upgrades")

    def test_meta_flux_diff_uses_random_github_output_delimiter(self) -> None:
        workflow_path = self.repo / ".github/workflows/meta-flux-diff.yaml"
        workflow = json.loads(
            subprocess.run(
                ["yq", "-o=json", ".", str(workflow_path)],
                text=True,
                capture_output=True,
                check=True,
            ).stdout
        )
        report_step = next(s for s in workflow["jobs"]["diff"]["steps"] if s.get("id") == "report")

        def run_step(work_dir: Path) -> tuple[str, dict[str, str]]:
            (work_dir / "rendered.diff").write_text(
                "--- a/foo\n+++ b/foo\nFLATE_REPORT_EOF\ninjected=evil\n",
                encoding="utf-8",
            )
            (work_dir / "images.json").write_text("[]\n", encoding="utf-8")
            gh_output = work_dir / "github-output"
            gh_summary = work_dir / "github-summary"
            res = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", report_step["run"]],
                cwd=work_dir,
                env={
                    **clean_subprocess_env(),
                    "GITHUB_OUTPUT": str(gh_output),
                    "GITHUB_STEP_SUMMARY": str(gh_summary),
                },
                text=True,
                capture_output=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = gh_output.read_text(encoding="utf-8").splitlines()
            self.assertTrue(lines and lines[0].startswith("body<<"), lines)
            delimiter = lines[0].split("<<", 1)[1]
            outputs: dict[str, str] = {}
            idx = 0
            while idx < len(lines):
                line = lines[idx]
                if "<<" in line:
                    key, end_marker = line.split("<<", 1)
                    idx += 1
                    buf: list[str] = []
                    while idx < len(lines) and lines[idx] != end_marker:
                        buf.append(lines[idx])
                        idx += 1
                    self.assertLess(idx, len(lines), f"unterminated delimiter {end_marker}")
                    outputs[key] = "\n".join(buf)
                    idx += 1
                elif "=" in line:
                    key, value = line.split("=", 1)
                    outputs[key] = value
                    idx += 1
                else:
                    idx += 1
            return delimiter, outputs

        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            run1 = temp / "run1"
            run2 = temp / "run2"
            run1.mkdir()
            run2.mkdir()
            d1, out1 = run_step(run1)
            d2, out2 = run_step(run2)
            self.assertNotEqual(d1, "FLATE_REPORT_EOF")
            self.assertNotEqual(d1, d2)
            self.assertEqual(set(out1.keys()), {"body"})
            self.assertIn("\nFLATE_REPORT_EOF\n", out1["body"])
            self.assertIn("\ninjected=evil\n", out1["body"])
            self.assertEqual(set(out2.keys()), {"body"})

    def test_pr_deliver_normalizes_url_lock_and_preserves_lock_file(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            gh = self.executable(
                temp / "gh",
                """#!/usr/bin/env python3
import sys
args = sys.argv[1:]
if args[:2] == ['repo', 'view']:
    print('shamubernetes/home-k8s')
    raise SystemExit(0)
if args[:2] == ['pr', 'view']:
    print('a' * 40)
    raise SystemExit(0)
if args[:2] == ['pr', 'checks']:
    raise SystemExit(0)
raise SystemExit(2)
""",
            )
            env = clean_subprocess_env(extra={"GH_BIN": str(gh), "TMPDIR": str(temp)})
            canonical_lock = temp / "home-k8s-pr-deliver-shamubernetes-home-k8s-123.lock"
            with canonical_lock.open("a+") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    blocked = subprocess.run(
                        [
                            str(self.repo / "scripts/pr-deliver"),
                            "https://github.com/shamubernetes/home-k8s/pull/123/files",
                            "--repo",
                            "shamubernetes/home-k8s",
                            "--interval",
                            "1",
                        ],
                        cwd=self.repo,
                        env=env,
                        text=True,
                        capture_output=True,
                    )
                finally:
                    fcntl.flock(held, fcntl.LOCK_UN)

            self.assertEqual(blocked.returncode, 2, blocked.stdout + blocked.stderr)
            self.assertIn("another watcher already owns shamubernetes/home-k8s#123", blocked.stderr)

            orig_ino = canonical_lock.stat().st_ino
            ok = subprocess.run(
                [
                    str(self.repo / "scripts/pr-deliver"),
                    "https://github.com/shamubernetes/home-k8s/pull/123",
                    "--repo",
                    "shamubernetes/home-k8s",
                    "--interval",
                    "1",
                ],
                cwd=self.repo,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertTrue(canonical_lock.exists(), "pr-deliver must not unlink its flock lock file")
            self.assertEqual(canonical_lock.stat().st_ino, orig_ino)

            mismatch = subprocess.run(
                [
                    str(self.repo / "scripts/pr-deliver"),
                    "https://github.com/other/repo/pull/123",
                    "--repo",
                    "shamubernetes/home-k8s",
                    "--interval",
                    "1",
                ],
                cwd=self.repo,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(mismatch.returncode, 2)
            self.assertIn("does not match --repo", mismatch.stderr)

    def test_pr_deliver_bounds_hung_checks_and_confirms_a_timed_out_merge(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            gh = self.executable(
                temp / "gh",
                "#!/bin/sh\n"
                'case "$1 $2 $*" in\n'
                f'  *number,title,headRefOid,files*) echo \'{{"number": 123, "title": "docs: x", "headRefOid": "{"a" * 40}", "files": [{{"path": "docs/x.md"}}]}}\' ;;\n'
                f'  *state,headRefOid,mergeCommit*) echo \'{{"state": "MERGED", "headRefOid": "{"a" * 40}", "mergeCommit": {{"oid": "{"c" * 40}"}}}}\' ;;\n'
                f'  "pr view "*) echo {"a" * 40} ;;\n'
                '  "pr $FAKE_GH_HANG "*) exec sleep 60 ;;\n'
                "esac\n",
            )

            def deliver(hang: str, *options: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [str(self.repo / "scripts/pr-deliver"), "123", "--repo", "shamubernetes/home-k8s", *options],
                    cwd=self.repo,
                    env=clean_subprocess_env(
                        extra={
                            "GH_BIN": str(gh),
                            "GH_TIMEOUT": "5",
                            "FAKE_GH_HANG": hang,
                            "TMPDIR": str(temp),
                        }
                    ),
                    text=True,
                    capture_output=True,
                )

            hung_checks = deliver("checks", "--watch-timeout", "1")
            self.assertEqual(hung_checks.returncode, 124, hung_checks.stderr)
            self.assertIn("did not finish within 1s", hung_checks.stderr)

            hung_merge = deliver("merge", "--merge")
            self.assertEqual(hung_merge.returncode, 0, hung_merge.stderr)
            self.assertIn("merge request timed out", hung_merge.stderr)
            self.assertIn("merged shamubernetes/home-k8s#123 at " + "c" * 12, hung_merge.stdout)

    def test_pin_image_port_tag_validation_digest_check_and_python_fallback(self) -> None:
        import http.server
        import ssl
        import threading

        digest = "sha256:" + "b" * 64

        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            crane_dir = temp / "crane-bin"
            crane_dir.mkdir()
            write_executable(
                crane_dir / "crane",
                "#!/bin/sh\nprintf '%s\\n' \"$FAKE_CRANE_OUT\"\n",
            )

            # Registry port without image tag must be rejected
            no_tag = subprocess.run(
                [str(self.repo / "scripts/pin-image"), "localhost:5000/app"],
                cwd=self.repo,
                env=clean_subprocess_env(crane_dir, {"FAKE_CRANE_OUT": digest}),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(no_tag.returncode, 0, no_tag.stdout)
            self.assertIn("expected image:tag without digest", no_tag.stderr)

            # Invalid digest format must be rejected
            bad_digest = subprocess.run(
                [str(self.repo / "scripts/pin-image"), "localhost:5000/app:1.0"],
                cwd=self.repo,
                env=clean_subprocess_env(crane_dir, {"FAKE_CRANE_OUT": "not-a-digest"}),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(bad_digest.returncode, 0, bad_digest.stdout)
            self.assertIn("unexpected digest", bad_digest.stderr)

            # Tag must be preserved in output (matching scripts/new-app)
            preserved = subprocess.run(
                [str(self.repo / "scripts/pin-image"), "localhost:5000/app:1.0"],
                cwd=self.repo,
                env=clean_subprocess_env(crane_dir, {"FAKE_CRANE_OUT": digest}),
                text=True,
                capture_output=True,
            )
            self.assertEqual(preserved.returncode, 0, preserved.stderr)
            self.assertEqual(preserved.stdout.strip(), f"localhost:5000/app:1.0@{digest}")

            # Python fallback: OAuth2 access_token, no library/ prefix for non-Docker-Hub,
            # and missing Docker-Content-Digest guard
            cert = temp / "cert.pem"
            key = temp / "key.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    "-days",
                    "1",
                    "-nodes",
                    "-subj",
                    "/CN=127.0.0.1",
                    "-addext",
                    "subjectAltName=IP:127.0.0.1",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            mode = {"send_digest": True, "paths": []}

            class AccessTokenRegistryHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self) -> None:  # noqa: N802
                    mode["paths"].append(self.path)
                    if self.path.startswith("/token"):
                        payload = json.dumps({"access_token": "oauth2-access-token"}).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    if self.headers.get("Authorization") == "Bearer oauth2-access-token":
                        self.send_response(200)
                        if mode["send_digest"]:
                            self.send_header("Docker-Content-Digest", digest)
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(b"{}")
                        return
                    self.send_response(401)
                    self.send_header(
                        "WWW-Authenticate",
                        f'Bearer realm="https://127.0.0.1:{self.server.server_port}/token",service="reg"',
                    )
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                def log_message(self, format: str, *args: object) -> None:
                    return

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), AccessTokenRegistryHandler)
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
            server.socket = ssl_ctx.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                bin_dir = isolated_bin_dir(temp / "py-bin", ("bash", "python3"))
                env = clean_subprocess_env(bin_dir, {"SSL_CERT_FILE": str(cert)}, isolate_path=True)
                image_ref = f"127.0.0.1:{server.server_port}/app:2.0"

                ok = subprocess.run(
                    [str(self.repo / "scripts/pin-image"), image_ref],
                    cwd=self.repo,
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(ok.returncode, 0, ok.stderr)
                self.assertEqual(ok.stdout.strip(), f"{image_ref}@{digest}")
                self.assertIn("/v2/app/manifests/2.0", mode["paths"])
                self.assertNotIn("/v2/library/app/manifests/2.0", mode["paths"])

                mode["send_digest"] = False
                missing_header = subprocess.run(
                    [str(self.repo / "scripts/pin-image"), image_ref],
                    cwd=self.repo,
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertNotEqual(missing_header.returncode, 0, missing_header.stdout)
                self.assertIn("Docker-Content-Digest", missing_header.stderr)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_preflight_new_app_auth_quoting_single_arch_and_missing_crane(self) -> None:
        digest = "c" * 64
        image = f"ghcr.io/example/app:1.0.0@sha256:{digest}"
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            single_arch_crane = self.executable(
                temp / "crane",
                """#!/bin/sh
if [ "$1" = manifest ]; then
  printf '%s\n' '{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json","config":{"digest":"sha256:0"}}'
else
  printf '%s\n' '{"os":"linux","architecture":"arm64","variant":"v8","config":{"ExposedPorts":{"8080/tcp":{}}}}'
fi
""",
            )

            # Single-arch manifest derives platform from config, external auth maps to --external,
            # and shell metacharacters in --health-path are safely shell-quoted.
            for auth_mode, expected_flag in (
                ("internal", "--internal"),
                ("browser-oidc", "--external"),
                ("split-api", "--external"),
                ("public", "--external"),
            ):
                with self.subTest(auth=auth_mode):
                    res = subprocess.run(
                        [
                            str(self.repo / "scripts/preflight-new-app"),
                            "tools/example",
                            "--image",
                            image,
                            "--port",
                            "8080",
                            "--health-path",
                            "/health?a=1&b=2",
                            "--persistence",
                            "none",
                            "--database",
                            "none",
                            "--auth",
                            auth_mode,
                            "--json",
                        ],
                        cwd=self.repo,
                        env=clean_subprocess_env(extra={"CRANE_BIN": str(single_arch_crane)}),
                        text=True,
                        capture_output=True,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
                    doc = json.loads(res.stdout)
                    self.assertEqual(doc["imageMetadata"]["platforms"], ["linux/arm64/v8"])
                    cmd = doc["scaffoldCommand"]
                    tokens = shlex.split(cmd)
                    self.assertEqual(tokens[-1], expected_flag)
                    self.assertIn("'/health?a=1&b=2'", cmd)
                    self.assertIn("/health?a=1&b=2", tokens)

            # Missing CRANE_BIN raises OSError inside crane_metadata and must degrade to a warning
            missing_crane = subprocess.run(
                [
                    str(self.repo / "scripts/preflight-new-app"),
                    "tools/example",
                    "--image",
                    image,
                    "--port",
                    "8080",
                    "--no-health-endpoint",
                    "--persistence",
                    "none",
                    "--database",
                    "none",
                    "--auth",
                    "internal",
                    "--json",
                ],
                cwd=self.repo,
                env=clean_subprocess_env(extra={"CRANE_BIN": str(temp / "nonexistent-crane")}),
                text=True,
                capture_output=True,
            )
            self.assertEqual(missing_crane.returncode, 0, missing_crane.stderr)
            doc = json.loads(missing_crane.stdout)
            self.assertTrue(
                any("crane" in warning.lower() for warning in doc["warnings"]),
                doc["warnings"],
            )

    def _create_validate_app_fixture_repo(
        self,
        root: Path,
        *,
        cluster_settings_data: str = "  KS_GIT_REPO_NAME: home-kubernetes\n  KS_NAMESPACE: flux-system\n",
        ks_yaml: str | None = None,
        app_resources: dict[str, str] | None = None,
    ) -> None:
        subprocess.run(
            ["git", "init", "-q"],
            cwd=root,
            check=True,
            env={**clean_subprocess_env(), "GIT_CONFIG_PARAMETERS": "'maintenance.auto=false'"},
        )
        subprocess.run(
            ["git", "remote", "add", "origin", "https://github.com/shamubernetes/home-k8s.git"],
            cwd=root,
            check=True,
            env=clean_subprocess_env(),
        )
        (root / "scripts").symlink_to(self.repo / "scripts")

        vars_dir = root / "kubernetes/flux/vars"
        vars_dir.mkdir(parents=True)
        (vars_dir / "cluster-settings.yaml").write_text(
            "apiVersion: v1\n"
            "kind: ConfigMap\n"
            "metadata:\n"
            "  name: cluster-settings\n"
            "  namespace: flux-system\n"
            "data:\n"
            f"{cluster_settings_data}",
            encoding="utf-8",
        )

        config_dir = root / "kubernetes/flux/config"
        config_dir.mkdir(parents=True)
        (config_dir / "cluster.yaml").write_text(
            "apiVersion: source.toolkit.fluxcd.io/v1\n"
            "kind: GitRepository\n"
            "metadata:\n"
            "  name: home-kubernetes\n"
            "  namespace: flux-system\n"
            "spec:\n"
            "  url: https://github.com/shamubernetes/home-k8s.git\n"
            "  ref:\n"
            "    branch: main\n",
            encoding="utf-8",
        )

        helm_repos_dir = root / "kubernetes/flux/repositories/helm"
        helm_repos_dir.mkdir(parents=True)
        (helm_repos_dir / "kustomization.yaml").write_text(
            "apiVersion: kustomize.config.k8s.io/v1beta1\n"
            "kind: Kustomization\n"
            "resources:\n"
            "- ./example.yaml\n",
            encoding="utf-8",
        )
        (helm_repos_dir / "example.yaml").write_text(
            "apiVersion: source.toolkit.fluxcd.io/v1\n"
            "kind: HelmRepository\n"
            "metadata:\n"
            "  name: example-http\n"
            "  namespace: flux-system\n"
            "spec:\n"
            "  url: https://charts.example.test\n",
            encoding="utf-8",
        )

        app_root = root / "kubernetes/apps/tools/demo"
        app_dir = app_root / "app"
        app_dir.mkdir(parents=True)
        if ks_yaml is None:
            ks_yaml = (
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: demo\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/tools/demo/app\n"
                "  targetNamespace: tools\n"
            )
        (app_root / "ks.yaml").write_text(ks_yaml, encoding="utf-8")

        resources = app_resources or {
            "helmrelease.yaml": (
                "apiVersion: helm.toolkit.fluxcd.io/v2\n"
                "kind: HelmRelease\n"
                "metadata:\n"
                "  name: demo\n"
                "spec:\n"
                "  chart:\n"
                "    spec:\n"
                "      chart: demo-chart\n"
                "      sourceRef:\n"
                "        kind: HelmRepository\n"
                "        name: example-http\n"
                "        namespace: flux-system\n"
                "  values:\n"
                "    enabled: true\n"
            ),
        }
        for name, content in resources.items():
            (app_dir / name).write_text(content, encoding="utf-8")
        resource_lines = "".join(f"- ./{name}\n" for name in sorted(resources))
        (app_dir / "kustomization.yaml").write_text(
            "apiVersion: kustomize.config.k8s.io/v1beta1\n"
            "kind: Kustomization\n"
            "resources:\n"
            f"{resource_lines}",
            encoding="utf-8",
        )

    def _write_fake_helm(self, bin_dir: Path, log_path: Path, values_copy: Path | None = None) -> Path:
        copy_snippet = ""
        if values_copy is not None:
            copy_snippet = (
                f"if '-f' in args:\n"
                f"    Path({str(values_copy)!r}).write_text(Path(args[args.index('-f') + 1]).read_text(encoding='utf-8'), encoding='utf-8')\n"
            )
        return write_executable(
            bin_dir / "helm",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            f"Path({str(log_path)!r}).write_text(json.dumps(args), encoding='utf-8')\n"
            f"{copy_snippet}"
            "print('''apiVersion: apps/v1\n"
            "kind: Deployment\n"
            "metadata:\n"
            "  name: demo\n"
            "spec:\n"
            "  template:\n"
            "    spec:\n"
            "      containers:\n"
            "      - name: app\n"
            "        image: ghcr.io/example/demo:1.0.0@sha256:" + "a" * 64 + "\n"
            "''')\n",
        )

    def test_validate_app_unversioned_http_helm_repo_preserves_repo_url(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            repo = temp / "repo"
            repo.mkdir()
            self._create_validate_app_fixture_repo(repo)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            helm_log = temp / "helm-args.json"
            self._write_fake_helm(bin_dir, helm_log)

            result = subprocess.run(
                [str(repo / "scripts/validate-app"), "--offline", "tools/demo"],
                cwd=repo,
                env=clean_subprocess_env(bin_dir),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            helm_args = json.loads(helm_log.read_text(encoding="utf-8"))
            self.assertIn("--repo", helm_args, f"expected --repo in {helm_args}")
            self.assertEqual(helm_args[helm_args.index("--repo") + 1], "https://charts.example.test")
            self.assertNotIn("--version", helm_args, f"unexpected --version in {helm_args}")

    def test_validate_app_keeps_own_charts_out_of_the_shared_helm_cache(self) -> None:
        for owner, shared in (("thezoo-house", False), ("example", True)):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as raw:
                temp = Path(raw)
                repo = temp / "repo"
                repo.mkdir()
                self._create_validate_app_fixture_repo(
                    repo,
                    app_resources={
                        "helmrelease.yaml": (
                            "apiVersion: helm.toolkit.fluxcd.io/v2\n"
                            "kind: HelmRelease\n"
                            "metadata:\n"
                            "  name: demo\n"
                            "spec:\n"
                            "  chartRef:\n"
                            "    kind: OCIRepository\n"
                            "    name: demo\n"
                        ),
                        "ocirepository.yaml": (
                            "apiVersion: source.toolkit.fluxcd.io/v1\n"
                            "kind: OCIRepository\n"
                            "metadata:\n"
                            "  name: demo\n"
                            "spec:\n"
                            f"  url: oci://ghcr.io/{owner}/charts/demo\n"
                            "  ref:\n"
                            "    tag: 1.0.0\n"
                        ),
                    },
                )
                bin_dir = temp / "bin"
                bin_dir.mkdir()
                self._write_fake_helm(bin_dir, temp / "helm-args.json")
                (bin_dir / "helm").rename(bin_dir / "render")
                write_executable(
                    bin_dir / "helm",
                    "#!/usr/bin/env bash\n"
                    'mkdir -p "$HELM_CONTENT_CACHE" && touch "$HELM_CONTENT_CACHE/demo.chart"\n'
                    f'exec "{bin_dir}/render" "$@"\n',
                )
                cache = temp / "cache"
                result = subprocess.run(
                    [str(repo / "scripts/validate-app"), "--offline", "tools/demo"],
                    cwd=repo,
                    env=clean_subprocess_env(bin_dir, {"HELM_CONTENT_CACHE": str(cache)}),
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((cache / "demo.chart").exists(), shared)

    def test_validate_app_isolates_flux_envsubst_preserves_multiline_and_surfaces_kubectl_stderr(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            repo = temp / "repo"
            repo.mkdir()
            self._create_validate_app_fixture_repo(
                repo,
                cluster_settings_data=(
                    "  KS_GIT_REPO_NAME: home-kubernetes\n"
                    "  KS_NAMESPACE: flux-system\n"
                    "  MULTILINE_CFG: |-\n"
                    "    first-line\n"
                    "          second-line\n"
                    "          third-line\n"
                    "  KEY_IN_CONTINUATION: |-\n"
                    "    prefix\n"
                    "    INJECTED_KEY=from-multiline\n"
                ),
                app_resources={
                    "helmrelease.yaml": (
                        "apiVersion: helm.toolkit.fluxcd.io/v2\n"
                        "kind: HelmRelease\n"
                        "metadata:\n"
                        "  name: demo\n"
                        "spec:\n"
                        "  chart:\n"
                        "    spec:\n"
                        "      chart: demo-chart\n"
                        "      version: 1.0.0\n"
                        "      sourceRef:\n"
                        "        kind: HelmRepository\n"
                        "        name: example-http\n"
                        "        namespace: flux-system\n"
                        "  values:\n"
                        "    hostLeak: \"${HOST_LEAK_VAR}\"\n"
                        "    hostFallback: \"${HOST_FALLBACK_VAR:-fallback}\"\n"
                        "    injected: \"${INJECTED_KEY}\"\n"
                        "    multiline: |-\n"
                        "      header\n"
                        "      ${MULTILINE_CFG}\n"
                    ),
                },
            )
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            helm_log = temp / "helm-args.json"
            captured_values = temp / "values.yaml"
            self._write_fake_helm(bin_dir, helm_log, captured_values)

            offline_res = subprocess.run(
                [str(repo / "scripts/validate-app"), "--offline", "tools/demo"],
                cwd=repo,
                env=clean_subprocess_env(
                    bin_dir,
                    {
                        "HOST_LEAK_VAR": "leaked-from-host",
                        "HOST_FALLBACK_VAR": "leaked-fallback",
                    },
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(offline_res.returncode, 0, offline_res.stderr)
            values_doc = json.loads(
                subprocess.run(
                    ["yq", "-o=json", ".", str(captured_values)],
                    text=True,
                    capture_output=True,
                    check=True,
                ).stdout
            )
            self.assertEqual(values_doc["hostLeak"], "${HOST_LEAK_VAR}")
            self.assertEqual(values_doc["hostFallback"], "fallback")
            self.assertEqual(values_doc["injected"], "${INJECTED_KEY}")
            self.assertEqual(
                values_doc["multiline"],
                "header\nfirst-line\nsecond-line\nthird-line",
            )

            real_kubectl = shutil.which("kubectl")
            assert real_kubectl is not None
            write_executable(
                bin_dir / "kubectl",
                f"#!/usr/bin/env python3\n"
                f"import os, sys\n"
                f"if sys.argv[1:2] == ['kustomize']:\n"
                f"    os.execv({real_kubectl!r}, [{real_kubectl!r}] + sys.argv[1:])\n"
                f"print('boom: cluster-settings unreachable', file=sys.stderr)\n"
                f"raise SystemExit(1)\n",
            )
            online_res = subprocess.run(
                [str(repo / "scripts/validate-app"), "tools/demo"],
                cwd=repo,
                env=clean_subprocess_env(bin_dir),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(online_res.returncode, 0)
            self.assertIn("boom: cluster-settings unreachable", online_res.stderr)

    def test_validate_app_rejects_pods_that_the_cluster_or_image_gate_would_reject(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            repo = temp / "repo"
            repo.mkdir()
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            self._create_validate_app_fixture_repo(repo)
            self._write_fake_helm(bin_dir, temp / "helm-args.json")
            real_kubectl = shutil.which("kubectl")
            assert real_kubectl is not None
            write_executable(
                bin_dir / "kubectl",
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "args = sys.argv[1:]\n"
                "if args[0] == 'kustomize':\n"
                f"    os.execv({real_kubectl!r}, [{real_kubectl!r}] + args)\n"
                "if 'get' in args:\n"
                "    print('{\"data\": {}}')\n"
                "if 'create' in args:\n"
                "    assert '--dry-run=server' in args\n"
                "    for line in open(args[args.index('-f') + 1]):\n"
                "        pod = json.loads(line)\n"
                "        assert pod['kind'] == 'Pod' and pod['metadata']['namespace'] == 'tools'\n"
                "        if pod['spec']['containers'][0].get('stdin'):\n"
                "            sys.exit('denied by the cluster')\n",
            )

            def validate(*flags: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [str(repo / "scripts/validate-app"), *flags, "tools/demo"],
                    cwd=repo,
                    env=clean_subprocess_env(bin_dir),
                    text=True,
                    capture_output=True,
                )

            accepted = validate()
            self.assertEqual(accepted.returncode, 0, accepted.stderr)

            helm = (bin_dir / "helm").read_text(encoding="utf-8")
            write_executable(bin_dir / "helm", helm.replace("- name: app\n", "- name: app\n        stdin: true\n"))
            denied = validate()
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("denied by the cluster", denied.stderr)

            write_executable(bin_dir / "helm", helm.replace("ghcr.io/", "registry.example.test/"))
            unlisted = validate("--offline")
            self.assertNotEqual(unlisted.returncode, 0)
            self.assertIn("registry is not approved for registry.example.test/example/demo", unlisted.stderr)

    def test_validate_app_batches_envsubst_without_sharing_unset_names_between_documents(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            repo = temp / "repo"
            repo.mkdir()
            nested = "".join(f"      LEVEL_{n}: ${{LEVEL_{n + 1}}}\n" for n in range(4))
            self._create_validate_app_fixture_repo(
                repo,
                ks_yaml=(
                    "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                    "kind: Kustomization\n"
                    "metadata:\n"
                    "  name: demo\n"
                    "  namespace: flux-system\n"
                    "spec:\n"
                    "  path: ./kubernetes/apps/tools/demo/app\n"
                    "  targetNamespace: tools\n"
                    "  postBuild:\n"
                    "    substitute:\n"
                    f"{nested}"
                    "      LEVEL_4: resolved\n"
                ),
                app_resources={
                    "configmap.yaml": (
                        "apiVersion: v1\n"
                        "kind: ConfigMap\n"
                        "metadata:\n"
                        "  name: demo-values\n"
                        "data:\n"
                        "  values.yaml: |\n"
                        "    defaulted: ${UNSET_NAME:-fallback}\n"
                    ),
                    **{
                        f"extra-{n}.yaml": (
                            "apiVersion: v1\n"
                            "kind: ConfigMap\n"
                            "metadata:\n"
                            f"  name: extra-{n}\n"
                            "data:\n"
                            "  level: ${LEVEL_0}\n"
                        )
                        for n in range(6)
                    },
                    "helmrelease.yaml": (
                        "apiVersion: helm.toolkit.fluxcd.io/v2\n"
                        "kind: HelmRelease\n"
                        "metadata:\n"
                        "  name: demo\n"
                        "spec:\n"
                        "  chart:\n"
                        "    spec:\n"
                        "      chart: demo-chart\n"
                        "      sourceRef:\n"
                        "        kind: HelmRepository\n"
                        "        name: example-http\n"
                        "        namespace: flux-system\n"
                        "  valuesFrom:\n"
                        "  - kind: ConfigMap\n"
                        "    name: demo-values\n"
                        "  values:\n"
                        "    level: ${LEVEL_0}\n"
                        "    literal: ${UNSET_NAME}\n"
                    ),
                },
            )
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            captured_values = temp / "values.yaml"
            self._write_fake_helm(bin_dir, temp / "helm-args.json", captured_values)
            real_flux = shutil.which("flux")
            assert real_flux is not None
            flux_calls = temp / "flux-calls"
            write_executable(
                bin_dir / "flux",
                f"#!/bin/sh\necho call >> '{flux_calls}'\nexec '{real_flux}' \"$@\"\n",
            )

            result = subprocess.run(
                [str(repo / "scripts/validate-app"), "--offline", "tools/demo"],
                cwd=repo,
                env=clean_subprocess_env(bin_dir),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                load_yaml(captured_values),
                {"defaulted": "fallback", "level": "resolved", "literal": "${UNSET_NAME}"},
            )
            # Three passes resolve the nesting, the conflicting UNSET_NAME uses need
            # two batches and the values file one, however many keys and documents.
            self.assertLessEqual(len(flux_calls.read_text(encoding="utf-8").splitlines()), 6)

    def test_validate_app_uses_prerendered_helm_sources(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            repo = temp / "repo"
            repo.mkdir()
            self._create_validate_app_fixture_repo(repo)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            helm_log = temp / "helm-args.json"
            self._write_fake_helm(bin_dir, helm_log)
            sources = temp / "helm-sources.yaml"
            sources.write_text(
                "apiVersion: source.toolkit.fluxcd.io/v1\n"
                "kind: HelmRepository\n"
                "metadata:\n"
                "  name: example-http\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  url: https://prerendered.example.test\n",
                encoding="utf-8",
            )

            def validate(sources_file: Path) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [str(repo / "scripts/validate-app"), "--offline", "tools/demo"],
                    cwd=repo,
                    env=clean_subprocess_env(bin_dir, {"HELM_SOURCES_FILE": str(sources_file)}),
                    text=True,
                    capture_output=True,
                )

            result = validate(sources)
            self.assertEqual(result.returncode, 0, result.stderr)
            helm_args = json.loads(helm_log.read_text(encoding="utf-8"))
            self.assertEqual(helm_args[helm_args.index("--repo") + 1], "https://prerendered.example.test")

            missing = validate(temp / "absent.yaml")
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("HELM_SOURCES_FILE is missing or empty", missing.stderr)

    def test_validate_app_scopes_externalsecret_dependson_warning_to_matching_kustomization(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            repo = temp / "repo"
            repo.mkdir()
            ks_sibling_only = (
                "---\n"
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: demo-prereqs\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/tools/demo/prereqs\n"
                "  targetNamespace: tools\n"
                "  dependsOn:\n"
                "  - name: external-secrets-secret-store\n"
                "---\n"
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: demo\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/tools/demo/app\n"
                "  targetNamespace: tools\n"
            )
            self._create_validate_app_fixture_repo(
                repo,
                ks_yaml=ks_sibling_only,
                app_resources={
                    "externalsecret.yaml": (
                        "apiVersion: external-secrets.io/v1\n"
                        "kind: ExternalSecret\n"
                        "metadata:\n"
                        "  name: demo-secret\n"
                        "spec:\n"
                        "  secretStoreRef:\n"
                        "    kind: ClusterSecretStore\n"
                        "    name: op-secret-store\n"
                    ),
                },
            )
            missing_dep = subprocess.run(
                [str(repo / "scripts/validate-app"), "--offline", "tools/demo"],
                cwd=repo,
                env=clean_subprocess_env(),
                text=True,
                capture_output=True,
            )
            self.assertEqual(missing_dep.returncode, 0, missing_dep.stderr)
            self.assertIn(
                "warning: app contains ExternalSecret but ks.yaml does not depend on external-secrets-secret-store",
                missing_dep.stderr,
            )

            ks_matching = (
                "---\n"
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: demo-prereqs\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/tools/demo/prereqs\n"
                "  targetNamespace: tools\n"
                "---\n"
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: demo\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/tools/demo/app\n"
                "  targetNamespace: tools\n"
                "  dependsOn:\n"
                "  - name: external-secrets-secret-store\n"
            )
            (repo / "kubernetes/apps/tools/demo/ks.yaml").write_text(ks_matching, encoding="utf-8")
            with_dep = subprocess.run(
                [str(repo / "scripts/validate-app"), "--offline", "tools/demo"],
                cwd=repo,
                env=clean_subprocess_env(),
                text=True,
                capture_output=True,
            )
            self.assertEqual(with_dep.returncode, 0, with_dep.stderr)
            self.assertNotIn("warning: app contains ExternalSecret", with_dep.stderr)

    def test_validate_yaml_and_validate_app_bash32_empty_array_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            called = temp / "called"
            stub_validate = write_executable(
                temp / "validate-app",
                f"#!/bin/sh\nprintf '%s' \"$*\" > {called}\n",
            )
            yaml_res = subprocess.run(
                ["/bin/bash", str(self.repo / "scripts/validate-yaml"), "kubernetes/apps/arrs/chaptarr"],
                cwd=self.repo,
                env=clean_subprocess_env(
                    extra={
                        "VALIDATE_APP_BIN": str(stub_validate),
                        "VALIDATE_YAML_APP_MODE": "online",
                    }
                ),
                text=True,
                capture_output=True,
            )
            self.assertEqual(yaml_res.returncode, 0, yaml_res.stderr)
            self.assertEqual(called.read_text(encoding="utf-8"), "arrs/chaptarr")

            repo = temp / "repo"
            repo.mkdir()
            self._create_validate_app_fixture_repo(repo)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            helm_log = temp / "helm-args.json"
            self._write_fake_helm(bin_dir, helm_log)
            real_kubectl = shutil.which("kubectl")
            assert real_kubectl is not None
            write_executable(
                bin_dir / "kubectl",
                f"#!/usr/bin/env python3\n"
                f"import json, os, sys\n"
                f"args = sys.argv[1:]\n"
                f"if args[:1] == ['kustomize']:\n"
                f"    os.execv({real_kubectl!r}, [{real_kubectl!r}] + args)\n"
                f"if 'apply' in args:\n"
                f"    raise SystemExit(0)\n"
                f"if 'gitrepository' in args:\n"
                f"    print('''apiVersion: source.toolkit.fluxcd.io/v1\n"
                f"kind: GitRepository\n"
                f"metadata:\n"
                f"  name: home-kubernetes\n"
                f"  namespace: flux-system\n"
                f"spec:\n"
                f"  url: https://github.com/shamubernetes/home-k8s.git\n"
                f"  ref:\n"
                f"    branch: main\n''')\n"
                f"    raise SystemExit(0)\n"
                f"print(json.dumps({{'data': {{}}}}))\n",
            )
            app_res = subprocess.run(
                ["/bin/bash", str(repo / "scripts/validate-app"), "tools/demo"],
                cwd=repo,
                env=clean_subprocess_env(bin_dir),
                text=True,
                capture_output=True,
            )
            self.assertEqual(app_res.returncode, 0, app_res.stderr)

    def test_validate_app_checks_external_artifact_source_ref_name(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            repo = temp / "repo"
            repo.mkdir()
            self._create_validate_app_fixture_repo(
                repo,
                ks_yaml=(
                    "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                    "kind: Kustomization\n"
                    "metadata:\n"
                    "  name: demo\n"
                    "  namespace: flux-system\n"
                    "spec:\n"
                    "  path: ./kubernetes/apps/tools/demo/app\n"
                    "  targetNamespace: tools\n"
                    "  sourceRef:\n"
                    "    kind: ExternalArtifact\n"
                    "    name: tools-wrong\n"
                ),
            )
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            helm_log = temp / "helm-args.json"
            self._write_fake_helm(bin_dir, helm_log)

            bad = subprocess.run(
                [str(repo / "scripts/validate-app"), "--offline", "tools/demo"],
                cwd=repo,
                env=clean_subprocess_env(bin_dir),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("expected flux-system/tools-demo", bad.stderr)

            (repo / "kubernetes/apps/tools/demo/ks.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: demo\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/tools/demo/app\n"
                "  targetNamespace: tools\n"
                "  sourceRef:\n"
                "    kind: ExternalArtifact\n"
                "    name: tools-demo\n",
                encoding="utf-8",
            )
            good = subprocess.run(
                [str(repo / "scripts/validate-app"), "--offline", "tools/demo"],
                cwd=repo,
                env=clean_subprocess_env(bin_dir),
                text=True,
                capture_output=True,
            )
            self.assertEqual(good.returncode, 0, good.stderr)


if __name__ == "__main__":
    unittest.main()
