#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from lib.test_helpers import REPO_ROOT


class DeploymentToolingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.repo = REPO_ROOT

    def executable(self, path: Path, content: str) -> Path:
        path.write_text(content)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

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
                "#!/bin/sh\nprintf '%s\\n' 'ghcr.io/example/app@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'\n",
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
            kustomization = (app / "kustomization.yaml").read_text()
            oci = (app / "ocirepository.yaml").read_text()
            helmrelease = (app / "helmrelease.yaml").read_text()
            route = (app / "httproute-envoy.yaml").read_text()
            self.assertIn("./ocirepository.yaml", kustomization)
            self.assertIn("./httproute-envoy.yaml", kustomization)
            self.assertIn("tag: 5.0.1", oci)
            self.assertIn("chartRef:", helmrelease)
            self.assertNotIn("kind: HelmRepository", helmrelease)
            self.assertIn("path: /ping", helmrelease)
            self.assertIn("tag: 1.0.0@sha256:" + digest, helmrelease)
            self.assertIn("name: envoy-internal", route)
            self.assertIn("name: example", route)
            self.assertIn("port: 8789", route)

    def test_pr_delivery_follows_superseded_head_and_uses_explicit_repo(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            state = temp / "state"
            state.write_text("0")
            log = temp / "gh.log"
            gh = self.executable(
                temp / "gh",
                """#!/usr/bin/env python3
import os, sys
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
    if 'state,headRefOid' in args:
        print('MERGED ' + 'b' * 40)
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
                env={
                    **os.environ,
                    "GH_BIN": str(gh),
                    "FAKE_GH_STATE": str(state),
                    "FAKE_GH_LOG": str(log),
                    "TMPDIR": str(temp),
                },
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
            self.assertIn("--auto", merge)
            self.assertIn("--delete-branch", merge)
            self.assertIn("merged shamubernetes/home-k8s#123", result.stdout)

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
        toolchain_blocks = [b for b in case_blocks if "tools=(" in b]
        self.assertEqual(len(allowlist_blocks), 1, "expected one suite allowlist case block")
        self.assertEqual(len(toolchain_blocks), 1, "expected one suite toolchain case block")
        allowlist_script = f'set -euo pipefail\ncase "$SUITE" in\n{allowlist_blocks[0]}\nesac\n'
        toolchain_script = f'set -euo pipefail\ncase "$SUITE" in\n{toolchain_blocks[0]}\nesac\n'
        for suite in options:
            for block_name, check_script in (
                ("allowlist", allowlist_script),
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


if __name__ == "__main__":
    unittest.main()
