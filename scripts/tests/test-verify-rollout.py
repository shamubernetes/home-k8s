#!/usr/bin/env python3
"""Offline unit tests for scripts/lib/rollout_scope.py and scripts/verify-rollout."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from lib.test_helpers import REPO_ROOT, clean_subprocess_env, load_script_module, write_executable

rollout_scope = load_script_module("rollout_scope", REPO_ROOT / "scripts/lib/rollout_scope.py")
KustomizationTarget = rollout_scope.KustomizationTarget
ScopeError = rollout_scope.ScopeError
build_maintenance_scope = rollout_scope.build_maintenance_scope
classify_changed_files = rollout_scope.classify_changed_files
discover_kustomization_targets = rollout_scope.discover_kustomization_targets

VERIFY_SCRIPT = REPO_ROOT / "scripts/verify-rollout"


def _ready_ks(
    name: str,
    path: str,
    target_ns: str | None = None,
    depends_on: list[str] | None = None,
) -> dict:
    spec: dict = {"path": path}
    if target_ns:
        spec["targetNamespace"] = target_ns
    if depends_on:
        spec["dependsOn"] = [{"name": dep} for dep in depends_on]
    return {
        "metadata": {"name": name, "namespace": "flux-system", "generation": 1},
        "spec": spec,
    }


def _make_app_repo(temp: Path) -> Path:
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
        "  targetNamespace: tools\n"
        "  dependsOn:\n"
        "  - name: external-secrets-secret-store\n",
        encoding="utf-8",
    )
    return temp


class RolloutScopeTests(unittest.TestCase):
    def test_classify_non_live_workload_platform_and_destructive_diffs(self) -> None:
        non_live = classify_changed_files(["AGENTS.md", "docs/agent-operations.md", "scripts/pr-deliver"])
        self.assertFalse(non_live.is_live)
        self.assertFalse(non_live.requires_approval)

        workload = classify_changed_files([
            "kubernetes/apps/tools/demo/app/helmrelease.yaml",
            "kubernetes/apps/tools/kustomization.yaml",
        ])
        self.assertTrue(workload.is_live)
        self.assertFalse(workload.requires_approval)
        self.assertTrue(workload.is_namespace_scoped)
        self.assertEqual(workload.workload_apps, (("tools", "demo"),))

        platform = classify_changed_files(["kubernetes/apps/database/cloudnative-pg/app/helmrelease.yaml"])
        self.assertTrue(platform.is_live)
        self.assertFalse(platform.requires_approval)
        self.assertFalse(platform.is_namespace_scoped)

        talos_only = classify_changed_files(["talos/controlplane.yaml.j2"])
        self.assertFalse(talos_only.is_live)
        self.assertFalse(talos_only.requires_approval)
        self.assertEqual(talos_only.talos_files, ("talos/controlplane.yaml.j2",))

        destructive_diff = (
            "diff --git a/kubernetes/apps/tools/demo/app/pvc.yaml b/kubernetes/apps/tools/demo/app/pvc.yaml\n"
            "--- a/kubernetes/apps/tools/demo/app/pvc.yaml\n"
            "+++ /dev/null\n"
            "-kind: PersistentVolumeClaim\n"
            "-    kustomize.toolkit.fluxcd.io/prune: disabled\n"
        )
        destructive = classify_changed_files(
            ["kubernetes/apps/tools/demo/app/pvc.yaml"],
            diff_text=destructive_diff,
        )
        self.assertTrue(destructive.requires_approval)
        self.assertTrue(any("prune protection" in r for r in destructive.high_risk_reasons))
        self.assertTrue(any("PersistentVolumeClaim" in r for r in destructive.high_risk_reasons))

    def test_build_maintenance_scope_walks_dependencies_and_handles_new_apps(self) -> None:
        live = [
            _ready_ks("cluster-apps", "./kubernetes/apps"),
            _ready_ks("cloudnative-pg", "./kubernetes/apps/database/cloudnative-pg/app", "database"),
            _ready_ks("demo-prereqs", "./kubernetes/apps/services/demo/prereqs", "services", ["cloudnative-pg"]),
            _ready_ks("demo", "./kubernetes/apps/services/demo/app", "services", ["demo-prereqs"]),
            _ready_ks("unrelated-media", "./kubernetes/apps/media/plex/app", "media"),
            _ready_ks("unrelated-tools", "./kubernetes/apps/tools/searxng/app", "tools"),
        ]
        targets = [
            KustomizationTarget(name="cluster-apps", target_namespace="flux-system"),
            KustomizationTarget(
                name="brand-new",
                target_namespace="tools",
                depends_on=("demo",),
                category="tools",
            ),
        ]
        scope = build_maintenance_scope(targets, live)
        self.assertEqual(
            scope["namespaces"],
            ["database", "default", "flux-system", "kube-system", "services", "tools"],
        )
        self.assertEqual(scope["unrelatedNamespaces"], ["media"])

        with self.assertRaises(ScopeError):
            build_maintenance_scope([KustomizationTarget(name="missing-ks")], live)

    def test_discover_kustomization_targets_orders_umbrella_and_prereqs_first(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            app_dir = root / "kubernetes/apps/services/demo"
            (app_dir / "prereqs").mkdir(parents=True)
            (app_dir / "app").mkdir(parents=True)
            (app_dir / "ks.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: demo-prereqs\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/services/demo/prereqs\n"
                "  targetNamespace: services\n"
                "---\n"
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: demo\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/services/demo/app\n"
                "  targetNamespace: services\n"
                "  dependsOn:\n"
                "  - name: demo-prereqs\n",
                encoding="utf-8",
            )
            targets = discover_kustomization_targets(
                [
                    "kubernetes/apps/services/kustomization.yaml",
                    "kubernetes/apps/services/demo/app/helmrelease.yaml",
                    "kubernetes/apps/services/demo/prereqs/db.yaml",
                ],
                root,
            )
            self.assertEqual(
                [t.name for t in targets], ["cluster-apps", "demo-prereqs", "demo"]
            )

    def test_discover_kustomization_targets_resolves_ks_namespace_variable(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "kubernetes/flux/vars").mkdir(parents=True)
            (root / "kubernetes/flux/vars/cluster-settings.yaml").write_text(
                "apiVersion: v1\n"
                "kind: ConfigMap\n"
                "metadata:\n"
                "  name: cluster-settings\n"
                "  namespace: flux-system\n"
                "data:\n"
                "  KS_NAMESPACE: flux-system\n",
                encoding="utf-8",
            )
            app_dir = root / "kubernetes/apps/tools/demo/app"
            app_dir.mkdir(parents=True)
            (root / "kubernetes/apps/tools/demo/ks.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: &app demo\n"
                "  namespace: \"${KS_NAMESPACE}\"\n"
                "spec:\n"
                "  targetNamespace: &namespace tools\n"
                "  path: ./kubernetes/apps/tools/demo/app\n"
                "  postBuild:\n"
                "    substitute:\n"
                "      APP: *app\n"
                "      NAMESPACE: *namespace\n",
                encoding="utf-8",
            )
            targets = discover_kustomization_targets((), root, explicit_apps=["tools/demo"])
            self.assertEqual(len(targets), 1)
            self.assertEqual(targets[0].name, "demo")
            self.assertEqual(targets[0].namespace, "flux-system")
            self.assertEqual(targets[0].target_namespace, "tools")

    def test_discover_kustomization_targets_resolves_shared_component_and_template_consumers(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)

            # Shared components: direct target, nested wrapper, and sibling-prefix component.
            (root / "kubernetes/components/shared-base").mkdir(parents=True)
            (root / "kubernetes/components/shared-base/kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1alpha1\n"
                "kind: Component\n"
                "resources:\n"
                "- ./base.yaml\n",
                encoding="utf-8",
            )
            (root / "kubernetes/components/shared-base/base.yaml").write_text("", encoding="utf-8")

            (root / "kubernetes/components/shared-wrapper").mkdir(parents=True)
            (root / "kubernetes/components/shared-wrapper/kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1alpha1\n"
                "kind: Component\n"
                "components:\n"
                "- ../shared-base\n",
                encoding="utf-8",
            )

            (root / "kubernetes/components/shared-base-extra").mkdir(parents=True)
            (root / "kubernetes/components/shared-base-extra/kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1alpha1\n"
                "kind: Component\n",
                encoding="utf-8",
            )

            # Shared template referenced via resources.
            (root / "kubernetes/templates/common-template").mkdir(parents=True)
            (root / "kubernetes/templates/common-template/kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "- ./template.yaml\n",
                encoding="utf-8",
            )
            (root / "kubernetes/templates/common-template/template.yaml").write_text("", encoding="utf-8")

            # Multi-KS app: only direct-app-backends references shared-base; direct-app uses shared-base-extra.
            direct_root = root / "kubernetes/apps/media/direct-app"
            (direct_root / "app").mkdir(parents=True)
            (direct_root / "backends").mkdir(parents=True)
            (direct_root / "ks.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: direct-app\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/media/direct-app/app\n"
                "  targetNamespace: media\n"
                "---\n"
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: direct-app-backends\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/media/direct-app/backends\n"
                "  targetNamespace: media\n",
                encoding="utf-8",
            )
            (direct_root / "app/kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "components:\n"
                "- ../../../../components/shared-base-extra\n",
                encoding="utf-8",
            )
            (direct_root / "backends/kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "components:\n"
                "- ../../../../components/shared-base\n",
                encoding="utf-8",
            )

            # Nested consumer: references shared-base transitively via shared-wrapper.
            nested_root = root / "kubernetes/apps/services/nested-app"
            (nested_root / "app").mkdir(parents=True)
            (nested_root / "ks.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: nested-app\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/services/nested-app/app\n"
                "  targetNamespace: services\n",
                encoding="utf-8",
            )
            (nested_root / "app/kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "components:\n"
                "- ../../../../components/shared-wrapper\n",
                encoding="utf-8",
            )

            # Template consumer: references common-template via resources.
            template_root = root / "kubernetes/apps/tools/template-app"
            (template_root / "app").mkdir(parents=True)
            (template_root / "ks.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: template-app\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/tools/template-app/app\n"
                "  targetNamespace: tools\n",
                encoding="utf-8",
            )
            (template_root / "app/kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "- ../../../../templates/common-template\n",
                encoding="utf-8",
            )

            # Unrelated app: references no shared component or template.
            unrelated_root = root / "kubernetes/apps/tools/unrelated-app"
            (unrelated_root / "app").mkdir(parents=True)
            (unrelated_root / "ks.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: unrelated-app\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  path: ./kubernetes/apps/tools/unrelated-app/app\n"
                "  targetNamespace: tools\n",
                encoding="utf-8",
            )
            (unrelated_root / "app/kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "- ./helmrelease.yaml\n",
                encoding="utf-8",
            )

            component_targets = discover_kustomization_targets(
                ["kubernetes/components/shared-base/base.yaml"],
                root,
            )
            self.assertEqual(
                [t.name for t in component_targets],
                ["cluster-apps", "direct-app-backends", "nested-app"],
            )

            template_targets = discover_kustomization_targets(
                ["kubernetes/templates/common-template/template.yaml"],
                root,
            )
            self.assertEqual(
                [t.name for t in template_targets],
                ["cluster-apps", "template-app"],
            )


class VerifyRolloutTests(unittest.TestCase):
    def test_waits_past_stale_ready_revision_then_verifies_inventory_and_workloads(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = _make_app_repo(Path(raw))
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            state_file = temp / "poll-count"
            state_file.write_text("0", encoding="utf-8")
            old_sha = "1" * 40
            new_sha = "2" * 40

            write_executable(
                bin_dir / "kubectl",
                f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
state = Path(os.environ["FAKE_STATE"])
count = int(state.read_text())

def out(obj):
    print(json.dumps(obj))
    raise SystemExit(0)

if "gitrepository.source.toolkit.fluxcd.io" in args:
    count += 1
    state.write_text(str(count))
    rev = "main@sha1:{old_sha}" if count == 1 else "main@sha1:{new_sha}"
    out({{
        "metadata": {{"name": "home-kubernetes", "generation": 1}},
        "status": {{
            "observedGeneration": 1,
            "artifact": {{"revision": rev}},
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
        }},
    }})

if "kustomization.kustomize.toolkit.fluxcd.io" in args:
    rev = "main@sha1:{old_sha}" if count < 2 else "main@sha1:{new_sha}"
    out({{
        "metadata": {{"name": "demo", "generation": 2}},
        "spec": {{"targetNamespace": "tools"}},
        "status": {{
            "observedGeneration": 2,
            "lastAppliedRevision": rev,
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 2}}],
            "inventory": {{
                "entries": [
                    {{"id": "tools_demo-secret_external-secrets.io_ExternalSecret"}},
                    {{"id": "tools_demo_source.toolkit.fluxcd.io_OCIRepository"}},
                    {{"id": "tools_demo_helm.toolkit.fluxcd.io_HelmRelease"}},
                    {{"id": "tools_demo_gateway.networking.k8s.io_HTTPRoute"}},
                ]
            }},
        }},
    }})

if "externalsecret.external-secrets.io" in args:
    out({{
        "metadata": {{"name": "demo-secret", "generation": 1}},
        "status": {{"conditions": [{{"type": "Ready", "status": "True"}}]}},
    }})

if "ocirepository.source.toolkit.fluxcd.io" in args:
    out({{
        "metadata": {{"name": "demo", "generation": 1}},
        "status": {{
            "observedGeneration": 1,
            "artifact": {{"revision": "1.0.0@sha256:" + "a" * 64}},
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
        }},
    }})

if "helmrelease.helm.toolkit.fluxcd.io" in args:
    out({{
        "metadata": {{"name": "demo", "generation": 3}},
        "spec": {{"releaseName": "demo", "targetNamespace": "tools"}},
        "status": {{
            "observedGeneration": 3,
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 3}}],
        }},
    }})

if "httproute.gateway.networking.k8s.io" in args:
    out({{
        "metadata": {{"name": "demo"}},
        "status": {{
            "parents": [{{
                "parentRef": {{"name": "envoy-internal"}},
                "conditions": [
                    {{"type": "Accepted", "status": "True"}},
                    {{"type": "ResolvedRefs", "status": "True"}},
                ],
            }}]
        }},
    }})

if "deployments" in args:
    out({{
        "items": [{{
            "metadata": {{"name": "demo", "generation": 4}},
            "spec": {{"replicas": 1, "selector": {{"matchLabels": {{"app.kubernetes.io/name": "demo"}}}}}},
            "status": {{"observedGeneration": 4, "updatedReplicas": 1, "readyReplicas": 1, "availableReplicas": 1}},
        }}]
    }})

if "statefulsets" in args or "daemonsets" in args:
    out({{"items": []}})

if "pods" in args:
    out({{
        "items": [{{
            "metadata": {{"name": "demo-0"}},
            "status": {{
                "phase": "Running",
                "containerStatuses": [{{"name": "app", "ready": True, "state": {{"running": {{}}}}}}],
            }},
        }}]
    }})

raise SystemExit(2)
""",
            )

            result = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    new_sha,
                    "--changed-file",
                    "kubernetes/apps/tools/demo/app/helmrelease.yaml",
                    "--interval",
                    "1",
                    "--timeout",
                    "10",
                    "--json",
                ],
                cwd=temp,
                env=clean_subprocess_env(bin_dir, {"FAKE_STATE": str(state_file)}),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertGreaterEqual(int(state_file.read_text()), 2)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["commit"], new_sha)
            verified = payload["kustomizations"][0]["verifiedResources"]
            self.assertIn("ExternalSecret/tools/demo-secret", verified)
            self.assertIn("HelmRelease/tools/demo", verified)
            self.assertIn("Deployment/tools/demo (1/1)", verified)
            self.assertIn("HTTPRoute/tools/demo", verified)

    def test_accepts_git_descendant_and_rejects_divergent_commit(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = _make_app_repo(Path(raw))
            git_env = {**clean_subprocess_env(), "GIT_CONFIG_PARAMETERS": "'maintenance.auto=false'"}
            subprocess.run(["git", "init", "-q"], cwd=temp, env=git_env, check=True)
            commit_cmd = [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.com",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
            ]
            subprocess.run([*commit_cmd, "base"], cwd=temp, env=git_env, check=True)
            target_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=temp, text=True).strip()
            subprocess.run([*commit_cmd, "descendant"], cwd=temp, env=git_env, check=True)
            descendant_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=temp, text=True).strip()
            subprocess.run(["git", "checkout", "-q", "-b", "other", target_sha + "^0"], cwd=temp, env=git_env, check=True)
            subprocess.run([*commit_cmd, "divergent"], cwd=temp, env=git_env, check=True)
            divergent_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=temp, text=True).strip()

            bin_dir = temp / "bin"
            bin_dir.mkdir()
            write_executable(
                bin_dir / "kubectl",
                """#!/usr/bin/env python3
import json, os, sys
rev = "main@sha1:" + os.environ["FAKE_REV"]
args = sys.argv[1:]
if "gitrepository.source.toolkit.fluxcd.io" in args:
    print(json.dumps({
        "metadata": {"name": "home-kubernetes", "generation": 1},
        "status": {
            "observedGeneration": 1,
            "artifact": {"revision": rev},
            "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 1}],
        },
    }))
    raise SystemExit(0)
if "kustomization.kustomize.toolkit.fluxcd.io" in args:
    print(json.dumps({
        "metadata": {"name": "demo", "generation": 1},
        "spec": {"targetNamespace": "tools"},
        "status": {
            "observedGeneration": 1,
            "lastAppliedRevision": rev,
            "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 1}],
            "inventory": {"entries": []},
        },
    }))
    raise SystemExit(0)
raise SystemExit(2)
""",
            )

            # Descendant of target_sha succeeds
            ok = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    target_sha,
                    "--changed-file",
                    "kubernetes/apps/tools/demo/ks.yaml",
                    "--interval",
                    "1",
                    "--timeout",
                    "3",
                ],
                cwd=temp,
                env=clean_subprocess_env(bin_dir, {"FAKE_REV": descendant_sha}),
                text=True,
                capture_output=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)

            # Checking descendant_sha when live cluster is on divergent_sha fails closed
            bad = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    descendant_sha,
                    "--changed-file",
                    "kubernetes/apps/tools/demo/ks.yaml",
                    "--interval",
                    "1",
                    "--timeout",
                    "1",
                ],
                cwd=temp,
                env=clean_subprocess_env(bin_dir, {"FAKE_REV": divergent_sha}),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("does not include", bad.stderr)

    def test_fails_on_crashloop_pod_and_renews_expiring_maintenance(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = _make_app_repo(Path(raw))
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            sha = "3" * 40
            renew_log = temp / "renew.json"
            soon = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
            extended = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")

            write_executable(
                bin_dir / "cluster-maintenance",
                f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path(os.environ["FAKE_RENEW_LOG"]).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
print(json.dumps({{"silenceId": "sil-123", "state": "active", "endsAt": "{extended}"}}))
""",
            )
            write_executable(
                bin_dir / "kubectl",
                f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if "gitrepository.source.toolkit.fluxcd.io" in args:
    print(json.dumps({{
        "metadata": {{"name": "home-kubernetes", "generation": 1}},
        "status": {{"observedGeneration": 1, "artifact": {{"revision": "main@sha1:{sha}"}},
                   "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}]}},
    }}))
    raise SystemExit(0)
if "kustomization.kustomize.toolkit.fluxcd.io" in args:
    print(json.dumps({{
        "metadata": {{"name": "demo", "generation": 1}},
        "spec": {{"targetNamespace": "tools"}},
        "status": {{"observedGeneration": 1, "lastAppliedRevision": "main@sha1:{sha}",
                   "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
                   "inventory": {{"entries": [{{"id": "tools_demo_apps_Deployment"}}]}}}},
    }}))
    raise SystemExit(0)
if "deployment" in args:
    print(json.dumps({{
        "metadata": {{"name": "demo", "generation": 1}},
        "spec": {{"replicas": 1, "selector": {{"matchLabels": {{"app": "demo"}}}}}},
        "status": {{"observedGeneration": 1, "updatedReplicas": 1, "readyReplicas": 1, "availableReplicas": 1}},
    }}))
    raise SystemExit(0)
if "pods" in args:
    print(json.dumps({{
        "items": [{{
            "metadata": {{"name": "demo-abc"}},
            "status": {{"phase": "Running", "containerStatuses": [{{
                "name": "app", "ready": False,
                "state": {{"waiting": {{"reason": "CrashLoopBackOff", "message": "back-off 5m0s"}}}}
            }}]}}
        }}]
    }}))
    raise SystemExit(0)
raise SystemExit(2)
""",
            )

            result = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    sha,
                    "--changed-file",
                    "kubernetes/apps/tools/demo/ks.yaml",
                    "--interval",
                    "1",
                    "--timeout",
                    "1",
                    "--maintenance-id",
                    "sil-123",
                    "--maintenance-ends-at",
                    soon,
                    "--maintenance-duration",
                    "30m",
                    "--maintenance-state-file",
                    str(temp / "maint.json"),
                ],
                cwd=temp,
                env=clean_subprocess_env(
                    bin_dir,
                    {
                        "CLUSTER_MAINTENANCE_BIN": str(bin_dir / "cluster-maintenance"),
                        "FAKE_RENEW_LOG": str(renew_log),
                    },
                ),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("CrashLoopBackOff", result.stderr)
            self.assertEqual(
                json.loads(renew_log.read_text(encoding="utf-8")),
                ["renew", "--id", "sil-123", "--duration", "30m"],
            )

    def test_skips_non_live_commits_and_flags_talos_only_commits(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            write_executable(bin_dir / "kubectl", "#!/bin/sh\necho unexpected kubectl >&2\nexit 99\n")

            sha = "4" * 40
            non_live = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    sha,
                    "--changed-file",
                    "docs/agent-operations.md",
                    "--json",
                ],
                cwd=temp,
                env=clean_subprocess_env(bin_dir),
                text=True,
                capture_output=True,
            )
            self.assertEqual(non_live.returncode, 0, non_live.stderr)
            self.assertEqual(json.loads(non_live.stdout)["mode"], "no-live-changes")

            talos_only = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    sha,
                    "--changed-file",
                    "talos/cluster.yaml",
                    "--json",
                ],
                cwd=temp,
                env=clean_subprocess_env(bin_dir),
                text=True,
                capture_output=True,
            )
            self.assertEqual(talos_only.returncode, 0, talos_only.stderr)
            self.assertEqual(json.loads(talos_only.stdout)["mode"], "no-flux-changes")
            self.assertIn("task talos:apply", talos_only.stderr)

    def test_accepts_suspended_jobs_and_rejects_unsuspended_or_failed_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = _make_app_repo(Path(raw))
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            sha = "5" * 40
            jobs_file = temp / "jobs.json"

            write_executable(
                bin_dir / "kubectl",
                f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
jobs = json.loads(Path(os.environ["FAKE_JOBS"]).read_text(encoding="utf-8"))

if "gitrepository.source.toolkit.fluxcd.io" in args:
    print(json.dumps({{
        "metadata": {{"name": "home-kubernetes", "generation": 1}},
        "status": {{
            "observedGeneration": 1,
            "artifact": {{"revision": "main@sha1:{sha}"}},
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
        }},
    }}))
    raise SystemExit(0)

if "kustomization.kustomize.toolkit.fluxcd.io" in args:
    entries = [{{"id": f"tools_{{name}}_batch_Job"}} for name in jobs]
    print(json.dumps({{
        "metadata": {{"name": "demo", "generation": 1}},
        "spec": {{"targetNamespace": "tools"}},
        "status": {{
            "observedGeneration": 1,
            "lastAppliedRevision": "main@sha1:{sha}",
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
            "inventory": {{"entries": entries}},
        }},
    }}))
    raise SystemExit(0)

if "job" in args:
    name = args[args.index("job") + 1]
    print(json.dumps(jobs[name]))
    raise SystemExit(0)

raise SystemExit(2)
""",
            )

            # Suspended via spec.suspend: true, suspended via Suspended=True condition, and Complete=True all pass.
            jobs_file.write_text(
                json.dumps({
                    "spec-suspended": {
                        "metadata": {"name": "spec-suspended"},
                        "spec": {"suspend": True},
                        "status": {},
                    },
                    "cond-suspended": {
                        "metadata": {"name": "cond-suspended"},
                        "spec": {},
                        "status": {"conditions": [{"type": "Suspended", "status": "True"}]},
                    },
                    "done-job": {
                        "metadata": {"name": "done-job"},
                        "spec": {"suspend": False},
                        "status": {"conditions": [{"type": "Complete", "status": "True"}]},
                    },
                }),
                encoding="utf-8",
            )
            ok = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    sha,
                    "--changed-file",
                    "kubernetes/apps/tools/demo/ks.yaml",
                    "--interval",
                    "1",
                    "--timeout",
                    "3",
                    "--json",
                ],
                cwd=temp,
                env=clean_subprocess_env(bin_dir, {"FAKE_JOBS": str(jobs_file)}),
                text=True,
                capture_output=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            verified = json.loads(ok.stdout)["kustomizations"][0]["verifiedResources"]
            self.assertIn("Job/tools/spec-suspended (Suspended)", verified)
            self.assertIn("Job/tools/cond-suspended (Suspended)", verified)
            self.assertIn("Job/tools/done-job (Complete)", verified)

            # Unsuspended Job (even with a stale Suspended=True condition) still waits for Complete=True.
            jobs_file.write_text(
                json.dumps({
                    "resumed-job": {
                        "metadata": {"name": "resumed-job"},
                        "spec": {"suspend": False},
                        "status": {"conditions": [{"type": "Suspended", "status": "True"}]},
                    },
                }),
                encoding="utf-8",
            )
            unsuspended = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    sha,
                    "--changed-file",
                    "kubernetes/apps/tools/demo/ks.yaml",
                    "--interval",
                    "1",
                    "--timeout",
                    "1",
                ],
                cwd=temp,
                env=clean_subprocess_env(bin_dir, {"FAKE_JOBS": str(jobs_file)}),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(unsuspended.returncode, 0)
            self.assertIn("waiting for Job Complete=True", unsuspended.stderr)

            # Failed Job still fails even if spec.suspend is set.
            jobs_file.write_text(
                json.dumps({
                    "failed-job": {
                        "metadata": {"name": "failed-job"},
                        "spec": {"suspend": True},
                        "status": {"conditions": [{"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}]},
                    },
                }),
                encoding="utf-8",
            )
            failed = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    sha,
                    "--changed-file",
                    "kubernetes/apps/tools/demo/ks.yaml",
                    "--interval",
                    "1",
                    "--timeout",
                    "1",
                ],
                cwd=temp,
                env=clean_subprocess_env(bin_dir, {"FAKE_JOBS": str(jobs_file)}),
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("Job failed: BackoffLimitExceeded", failed.stderr)

    def test_forwards_explicit_kubeconfig_to_kubectl(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = _make_app_repo(Path(raw))
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            sha = "6" * 40
            argv_log = temp / "kubectl-argv.jsonl"
            maint_kc = temp / "maint.kubeconfig"
            maint_kc.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
            single_kc = temp / "single.kubeconfig"
            single_kc.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
            missing_worktree_kc = temp / "kubernetes/kubeconfig"

            write_executable(
                bin_dir / "kubectl",
                f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
with Path(os.environ["FAKE_ARGV_LOG"]).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\\n")

if "gitrepository.source.toolkit.fluxcd.io" in args:
    print(json.dumps({{
        "metadata": {{"name": "home-kubernetes", "generation": 1}},
        "status": {{
            "observedGeneration": 1,
            "artifact": {{"revision": "main@sha1:{sha}"}},
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
        }},
    }}))
    raise SystemExit(0)

if "kustomization.kustomize.toolkit.fluxcd.io" in args:
    print(json.dumps({{
        "metadata": {{"name": "demo", "generation": 1}},
        "spec": {{"targetNamespace": "tools"}},
        "status": {{
            "observedGeneration": 1,
            "lastAppliedRevision": "main@sha1:{sha}",
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
            "inventory": {{"entries": []}},
        }},
    }}))
    raise SystemExit(0)

raise SystemExit(2)
""",
            )

            def run_with_env(extra: dict[str, str]) -> list[list[str]]:
                argv_log.unlink(missing_ok=True)
                env = clean_subprocess_env(bin_dir, {"FAKE_ARGV_LOG": str(argv_log)})
                env.pop("MAINTENANCE_KUBECONFIG", None)
                env.update(extra)
                res = subprocess.run(
                    [
                        str(VERIFY_SCRIPT),
                        "--commit",
                        sha,
                        "--changed-file",
                        "kubernetes/apps/tools/demo/ks.yaml",
                        "--interval",
                        "1",
                        "--timeout",
                        "3",
                    ],
                    cwd=temp,
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                return [json.loads(line) for line in argv_log.read_text(encoding="utf-8").splitlines()]

            # MAINTENANCE_KUBECONFIG takes precedence over a missing worktree KUBECONFIG.
            maint_calls = run_with_env({
                "MAINTENANCE_KUBECONFIG": str(maint_kc),
                "KUBECONFIG": str(missing_worktree_kc),
            })
            self.assertGreaterEqual(len(maint_calls), 2)
            for call in maint_calls:
                self.assertEqual(call[:2], ["--kubeconfig", str(maint_kc)])

            # Single-file existing KUBECONFIG is forwarded when MAINTENANCE_KUBECONFIG is unset.
            single_calls = run_with_env({"KUBECONFIG": str(single_kc)})
            self.assertGreaterEqual(len(single_calls), 2)
            for call in single_calls:
                self.assertEqual(call[:2], ["--kubeconfig", str(single_kc)])

            # Multi-file KUBECONFIG and missing worktree KUBECONFIG do not inject --kubeconfig.
            for raw_kc in (f"{single_kc}:{maint_kc}", str(missing_worktree_kc)):
                calls = run_with_env({"KUBECONFIG": raw_kc})
                self.assertGreaterEqual(len(calls), 2)
                for call in calls:
                    self.assertNotIn("--kubeconfig", call)

    def _run_job_rollout_check(
        self,
        *,
        job_response: dict | None,
        job_stderr: str = 'Error from server (NotFound): jobs.batch "init-db" not found\n',
        events: list[dict] | None = None,
        json_output: bool = True,
        timeout: int = 1,
    ) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        with tempfile.TemporaryDirectory() as raw:
            temp = _make_app_repo(Path(raw))
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            sha = "5" * 40
            fixture_file = temp / "job-fixture.json"
            calls_log = temp / "kubectl-calls.jsonl"
            fixture_file.write_text(
                json.dumps({
                    "sha": sha,
                    "job": job_response,
                    "job_stderr": job_stderr,
                    "events": events or [],
                }),
                encoding="utf-8",
            )
            write_executable(
                bin_dir / "kubectl",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
with Path(os.environ["FAKE_CALLS"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

fixture = json.loads(Path(os.environ["FAKE_FIXTURE"]).read_text(encoding="utf-8"))
sha = fixture["sha"]

if "gitrepository.source.toolkit.fluxcd.io" in args:
    print(json.dumps({
        "metadata": {"name": "home-kubernetes", "generation": 1},
        "status": {
            "observedGeneration": 1,
            "artifact": {"revision": f"main@sha1:{sha}"},
            "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 1}],
        },
    }))
    raise SystemExit(0)

if "kustomization.kustomize.toolkit.fluxcd.io" in args:
    print(json.dumps({
        "metadata": {"name": "demo", "generation": 1},
        "spec": {"targetNamespace": "tools"},
        "status": {
            "observedGeneration": 1,
            "lastAppliedRevision": f"main@sha1:{sha}",
            "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 1}],
            "inventory": {"entries": [{"id": "tools_init-db_batch_Job"}]},
        },
    }))
    raise SystemExit(0)

if "job" in args:
    if fixture["job"] is not None:
        print(json.dumps(fixture["job"]))
        raise SystemExit(0)
    sys.stderr.write(fixture["job_stderr"])
    raise SystemExit(1)

if "events" in args:
    if "--field-selector" not in args:
        sys.stderr.write("missing --field-selector\\n")
        raise SystemExit(2)
    selector = args[args.index("--field-selector") + 1]
    filters = dict(part.split("=", 1) for part in selector.split(",") if "=" in part)
    matched = []
    for item in fixture["events"]:
        involved = item.get("involvedObject") or {}
        if filters.get("involvedObject.kind") and involved.get("kind") != filters["involvedObject.kind"]:
            continue
        if filters.get("involvedObject.name") and involved.get("name") != filters["involvedObject.name"]:
            continue
        matched.append(item)
    print(json.dumps({"apiVersion": "v1", "kind": "EventList", "items": matched}))
    raise SystemExit(0)

raise SystemExit(2)
""",
            )
            cmd = [
                str(VERIFY_SCRIPT),
                "--commit",
                sha,
                "--changed-file",
                "kubernetes/apps/tools/demo/ks.yaml",
                "--interval",
                "1",
                "--timeout",
                str(timeout),
            ]
            if json_output:
                cmd.append("--json")
            result = subprocess.run(
                cmd,
                cwd=temp,
                env=clean_subprocess_env(
                    bin_dir,
                    {
                        "FAKE_FIXTURE": str(fixture_file),
                        "FAKE_CALLS": str(calls_log),
                    },
                ),
                text=True,
                capture_output=True,
            )
            calls = (
                [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                if calls_log.exists()
                else []
            )
            return result, calls

    @staticmethod
    def _job_event(
        reason: str,
        *,
        event_type: str = "Normal",
        name: str = "init-db",
        namespace: str = "tools",
        kind: str = "Job",
        uid: str = "job-uid-1",
        last_timestamp: str | None = None,
        event_time: str | None = None,
    ) -> dict:
        event: dict = {
            "involvedObject": {
                "apiVersion": "batch/v1",
                "kind": kind,
                "name": name,
                "namespace": namespace,
                "uid": uid,
            },
            "reason": reason,
            "type": event_type,
        }
        if last_timestamp is not None:
            event["lastTimestamp"] = last_timestamp
        if event_time is not None:
            event["eventTime"] = event_time
        return event

    def test_accepts_ttl_removed_job_with_completed_event_newer_than_create(self) -> None:
        base = datetime(2026, 12, 30, 14, 0, 0, tzinfo=timezone.utc)

        def ts(secs: int) -> str:
            return (base + timedelta(seconds=secs)).isoformat().replace("+00:00", "Z")

        with self.subTest("legacy lastTimestamp and JSON output"):
            result, calls = self._run_job_rollout_check(
                job_response=None,
                events=[
                    self._job_event("SuccessfulCreate", last_timestamp=ts(0)),
                    self._job_event("Completed", last_timestamp=ts(15)),
                ],
                json_output=True,
                timeout=3,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(
                payload["kustomizations"][0]["verifiedResources"],
                ["Job/tools/init-db (Complete, removed by TTL)"],
            )
            self.assertTrue(any("events" in call for call in calls))

        with self.subTest("microsecond eventTime, SuccessfulDelete after Completed, and text output"):
            result, _ = self._run_job_rollout_check(
                job_response=None,
                events=[
                    self._job_event("SuccessfulCreate", event_time="2026-12-30T14:00:00.100000Z"),
                    self._job_event("Completed", event_time="2026-12-30T14:00:01.250000Z"),
                    self._job_event("SuccessfulDelete", event_time="2026-12-30T14:10:01.250000Z"),
                    self._job_event("BackoffLimitExceeded", event_type="Warning", name="other-job", event_time="2026-12-30T14:11:00.000000Z"),
                ],
                json_output=False,
                timeout=3,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Job/tools/init-db (Complete, removed by TTL)", result.stdout)

    def test_keeps_not_found_job_pending_without_newer_completed_event(self) -> None:
        base = datetime(2026, 12, 30, 14, 0, 0, tzinfo=timezone.utc)

        def ts(secs: int) -> str:
            return (base + timedelta(seconds=secs)).isoformat().replace("+00:00", "Z")

        cases = [
            ("no_events", [], "no Completed event found"),
            (
                "failed_job_only",
                [
                    self._job_event("SuccessfulCreate", last_timestamp=ts(0)),
                    self._job_event("BackoffLimitExceeded", event_type="Warning", last_timestamp=ts(30)),
                ],
                "BackoffLimitExceeded",
            ),
            (
                "stale_completed_older_than_recreate",
                [
                    self._job_event("SuccessfulCreate", uid="job-uid-1", last_timestamp=ts(0)),
                    self._job_event("Completed", uid="job-uid-1", last_timestamp=ts(10)),
                    self._job_event("SuccessfulCreate", uid="job-uid-2", last_timestamp=ts(60)),
                    self._job_event("BackoffLimitExceeded", event_type="Warning", uid="job-uid-2", last_timestamp=ts(90)),
                ],
                "not newer than latest SuccessfulCreate",
            ),
            (
                "failure_after_completed",
                [
                    self._job_event("SuccessfulCreate", uid="job-uid-1", last_timestamp=ts(0)),
                    self._job_event("Completed", uid="job-uid-1", last_timestamp=ts(10)),
                    self._job_event("FailedCreate", event_type="Warning", uid="job-uid-2", last_timestamp=ts(60)),
                ],
                "FailedCreate",
            ),
        ]
        for label, events, expected_detail in cases:
            with self.subTest(label):
                result, calls = self._run_job_rollout_check(
                    job_response=None,
                    events=events,
                    timeout=1,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("timed out", result.stderr)
                self.assertIn("waiting at job:tools/init-db", result.stderr)
                self.assertIn(expected_detail, result.stderr)
                self.assertTrue(any("events" in call for call in calls))

    def test_checks_existing_jobs_without_querying_events(self) -> None:
        with self.subTest("existing Complete Job"):
            result, calls = self._run_job_rollout_check(
                job_response={
                    "metadata": {"name": "init-db"},
                    "status": {"conditions": [{"type": "Complete", "status": "True"}]},
                },
                timeout=3,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(
                payload["kustomizations"][0]["verifiedResources"],
                ["Job/tools/init-db (Complete)"],
            )
            self.assertFalse(any("events" in call for call in calls))

        with self.subTest("existing Failed Job"):
            result, calls = self._run_job_rollout_check(
                job_response={
                    "metadata": {"name": "init-db"},
                    "status": {
                        "conditions": [
                            {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}
                        ]
                    },
                },
                timeout=1,
            )
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("Job failed: BackoffLimitExceeded", result.stderr)
            self.assertFalse(any("events" in call for call in calls))

    def _run_operator_fixture(
        self,
        *,
        inventory_entries: list[dict],
        resources: dict[tuple[str, str], dict],
        pods_by_selector: dict[str, list[dict]] | None = None,
        timeout: int = 1,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as raw:
            temp = _make_app_repo(Path(raw))
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            sha = "5" * 40
            fixture_path = temp / "fixture.json"
            fixture_path.write_text(
                json.dumps({
                    "sha": sha,
                    "entries": inventory_entries,
                    "resources": {f"{kind}:{name}": obj for (kind, name), obj in resources.items()},
                    "podsBySelector": pods_by_selector or {},
                }),
                encoding="utf-8",
            )
            write_executable(
                bin_dir / "kubectl",
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

fixture = json.loads(Path(os.environ["FAKE_FIXTURE"]).read_text(encoding="utf-8"))
args = sys.argv[1:]
sha = fixture["sha"]

def out(obj):
    print(json.dumps(obj))
    raise SystemExit(0)

if "gitrepository.source.toolkit.fluxcd.io" in args:
    out({
        "metadata": {"name": "home-kubernetes", "generation": 1},
        "status": {
            "observedGeneration": 1,
            "artifact": {"revision": f"main@sha1:{sha}"},
            "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 1}],
        },
    })

if "kustomization.kustomize.toolkit.fluxcd.io" in args:
    out({
        "metadata": {"name": "demo", "generation": 1},
        "spec": {"targetNamespace": "database"},
        "status": {
            "observedGeneration": 1,
            "lastAppliedRevision": f"main@sha1:{sha}",
            "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 1}],
            "inventory": {"entries": fixture["entries"]},
        },
    })

get_idx = args.index("get")
kind = args[get_idx + 1]
if kind == "pods":
    sel_idx = args.index("-l")
    selector = args[sel_idx + 1]
    out({"items": fixture["podsBySelector"].get(selector, [])})

name = args[get_idx + 2]
key = f"{kind}:{name}"
if key in fixture["resources"]:
    out(fixture["resources"][key])

print(f"not found: {key}", file=sys.stderr)
raise SystemExit(1)
""",
            )
            return subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    sha,
                    "--changed-file",
                    "kubernetes/apps/tools/demo/ks.yaml",
                    "--interval",
                    "1",
                    "--timeout",
                    str(timeout),
                    "--json",
                ],
                cwd=temp,
                env=clean_subprocess_env(bin_dir, {"FAKE_FIXTURE": str(fixture_path)}),
                text=True,
                capture_output=True,
            )

    @staticmethod
    def _ready_operator_resources() -> tuple[list[dict], dict[tuple[str, str], dict], dict[str, list[dict]]]:
        entries = [
            {"id": "database_postgres17_postgresql.cnpg.io_Cluster"},
            {"id": "database_postgres17-pooler_postgresql.cnpg.io_Pooler"},
            {"id": "database_dragonfly_dragonflydb.io_Dragonfly"},
            {"id": "database_rabbitmq_rabbitmq.com_RabbitmqCluster"},
        ]
        resources = {
            ("cluster.postgresql.cnpg.io", "postgres17"): {
                "metadata": {"name": "postgres17", "generation": 5},
                "spec": {"instances": 2},
                "status": {
                    "phase": "Cluster in healthy state",
                    "instances": 2,
                    "readyInstances": 2,
                    "currentPrimary": "postgres17-2",
                    "targetPrimary": "postgres17-2",
                    "selector": "cnpg.io/cluster=postgres17,cnpg.io/podRole=instance",
                    "conditions": [
                        {
                            "type": "Ready",
                            "status": "True",
                            "observedGeneration": 5,
                            "reason": "ClusterIsReady",
                            "message": "Cluster is Ready",
                        }
                    ],
                },
            },
            ("pooler.postgresql.cnpg.io", "postgres17-pooler"): {
                "metadata": {"name": "postgres17-pooler", "generation": 2},
                "spec": {
                    "instances": 2,
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": "pgbouncer",
                                    "resources": {
                                        "requests": {"cpu": "50m", "memory": "64Mi"},
                                        "limits": {"memory": "128Mi"},
                                    },
                                }
                            ]
                        }
                    },
                },
                "status": {
                    "phase": "active",
                    "instances": 2,
                    "image": "ghcr.io/cloudnative-pg/pgbouncer:1.26.1",
                },
            },
            ("deployment", "postgres17-pooler"): {
                "metadata": {"name": "postgres17-pooler", "generation": 7},
                "spec": {
                    "replicas": 2,
                    "selector": {"matchLabels": {"cnpg.io/poolerName": "postgres17-pooler"}},
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": "pgbouncer",
                                    "image": "ghcr.io/cloudnative-pg/pgbouncer:1.26.1",
                                    "resources": {
                                        "requests": {"cpu": "50m", "memory": "64Mi"},
                                        "limits": {"memory": "128Mi"},
                                    },
                                }
                            ]
                        }
                    },
                },
                "status": {
                    "observedGeneration": 7,
                    "updatedReplicas": 2,
                    "readyReplicas": 2,
                    "availableReplicas": 2,
                },
            },
            ("dragonfly.dragonflydb.io", "dragonfly"): {
                "metadata": {"name": "dragonfly", "generation": 22},
                "spec": {
                    "replicas": 3,
                    "image": "ghcr.io/dragonflydb/dragonfly:v2.2.1@sha256:aaa",
                    "args": ["--proactor_threads=2"],
                    "env": [{"name": "MAX_MEMORY", "value": "512"}],
                    "resources": {
                        "requests": {"cpu": "250m", "memory": "512Mi"},
                        "limits": {"memory": "1Gi"},
                    },
                },
                "status": {"phase": "Ready"},
            },
            ("statefulset", "dragonfly"): {
                "metadata": {"name": "dragonfly", "generation": 96},
                "spec": {
                    "replicas": 3,
                    "updateStrategy": {"type": "OnDelete"},
                    "selector": {"matchLabels": {"app": "dragonfly"}},
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": "dragonfly",
                                    "image": "ghcr.io/dragonflydb/dragonfly:v2.2.1@sha256:aaa",
                                    "args": ["--alsologtostderr", "--proactor_threads=2"],
                                    "env": [
                                        {"name": "MAX_MEMORY", "value": "512"},
                                        {"name": "HEALTHCHECK_PORT", "value": "9999"},
                                    ],
                                    "resources": {
                                        "requests": {"cpu": "250m", "memory": "512Mi"},
                                        "limits": {"memory": "1024Mi"},
                                    },
                                }
                            ]
                        }
                    },
                },
                "status": {
                    "observedGeneration": 96,
                    "readyReplicas": 3,
                    "updatedReplicas": 3,
                    "currentRevision": "dragonfly-rev1",
                    "updateRevision": "dragonfly-rev1",
                },
            },
            ("rabbitmqcluster.rabbitmq.com", "rabbitmq"): {
                "metadata": {"name": "rabbitmq", "generation": 5},
                "spec": {"replicas": 1},
                "status": {
                    "observedGeneration": 5,
                    "quorumStatus": "ok",
                    "conditions": [
                        {"type": "ReconcileSuccess", "status": "True", "reason": "Success"},
                        {"type": "ClusterAvailable", "status": "True", "reason": "AtLeastOneEndpointAvailable"},
                        {"type": "AllReplicasReady", "status": "True", "reason": "AllPodsAreReady"},
                    ],
                },
            },
            ("statefulset", "rabbitmq-server"): {
                "metadata": {"name": "rabbitmq-server", "generation": 8},
                "spec": {
                    "replicas": 1,
                    "updateStrategy": {"type": "RollingUpdate"},
                    "selector": {"matchLabels": {"app.kubernetes.io/name": "rabbitmq"}},
                },
                "status": {
                    "observedGeneration": 8,
                    "readyReplicas": 1,
                    "currentRevision": "rabbitmq-server-rev1",
                    "updateRevision": "rabbitmq-server-rev1",
                },
            },
        }
        healthy_pod = lambda name: {
            "metadata": {"name": name},
            "status": {
                "phase": "Running",
                "containerStatuses": [{"name": "main", "ready": True, "state": {"running": {}}}],
            },
        }
        pods = {
            "cnpg.io/cluster=postgres17,cnpg.io/podRole=instance": [
                healthy_pod("postgres17-1"),
                healthy_pod("postgres17-2"),
            ],
            "cnpg.io/poolerName=postgres17-pooler": [
                healthy_pod("postgres17-pooler-0"),
                healthy_pod("postgres17-pooler-1"),
            ],
            "app=dragonfly": [
                healthy_pod("dragonfly-0"),
                healthy_pod("dragonfly-1"),
                healthy_pod("dragonfly-2"),
            ],
            "app.kubernetes.io/name=rabbitmq": [healthy_pod("rabbitmq-server-0")],
        }
        return entries, resources, pods

    def test_verifies_ready_cnpg_dragonfly_and_rabbitmq_resources(self) -> None:
        entries, resources, pods = self._ready_operator_resources()
        result = self._run_operator_fixture(
            inventory_entries=entries,
            resources=resources,
            pods_by_selector=pods,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        verified = payload["kustomizations"][0]["verifiedResources"]
        self.assertIn("Cluster/database/postgres17 (2/2, primary=postgres17-2)", verified)
        self.assertIn("Pooler/database/postgres17-pooler (2/2)", verified)
        self.assertIn("Dragonfly/database/dragonfly (3/3)", verified)
        self.assertIn("RabbitmqCluster/database/rabbitmq (1/1)", verified)

    def test_fails_when_cnpg_dragonfly_or_rabbitmq_resources_are_not_ready(self) -> None:
        def mutate_cluster_restarting(res: dict) -> None:
            st = res[("cluster.postgresql.cnpg.io", "postgres17")]["status"]
            st["phase"] = "Setting up primary"
            st["conditions"][0].update({"status": "False", "reason": "ClusterIsNotReady", "message": "Restarting"})

        def mutate_cluster_short_instances(res: dict) -> None:
            res[("cluster.postgresql.cnpg.io", "postgres17")]["status"]["readyInstances"] = 1

        def mutate_cluster_mid_switchover(res: dict) -> None:
            st = res[("cluster.postgresql.cnpg.io", "postgres17")]["status"]
            st["currentPrimary"] = "postgres17-1"
            st["targetPrimary"] = "postgres17-2"

        def mutate_cluster_stale_gen(res: dict) -> None:
            res[("cluster.postgresql.cnpg.io", "postgres17")]["status"]["conditions"][0]["observedGeneration"] = 4

        def mutate_pooler_not_active(res: dict) -> None:
            res[("pooler.postgresql.cnpg.io", "postgres17-pooler")]["status"]["phase"] = "setting up"

        def mutate_pooler_deployment_rolling(res: dict) -> None:
            res[("deployment", "postgres17-pooler")]["status"]["readyReplicas"] = 1

        def mutate_pooler_spec_drift_resources(res: dict) -> None:
            res[("pooler.postgresql.cnpg.io", "postgres17-pooler")]["spec"]["template"]["spec"]["containers"][0][
                "resources"
            ]["limits"]["memory"] = "256Mi"

        def mutate_dragonfly_rolling(res: dict) -> None:
            st = res[("dragonfly.dragonflydb.io", "dragonfly")]["status"]
            st["isRollingUpdate"] = True
            st["phase"] = "configuring-replication"

        def mutate_dragonfly_sts_not_ready(res: dict) -> None:
            res[("statefulset", "dragonfly")]["status"]["readyReplicas"] = 2

        def mutate_dragonfly_spec_drift_image(res: dict) -> None:
            res[("dragonfly.dragonflydb.io", "dragonfly")]["spec"]["image"] = (
                "ghcr.io/dragonflydb/dragonfly:v2.2.2@sha256:bbb"
            )

        def mutate_dragonfly_spec_drift_resources(res: dict) -> None:
            res[("dragonfly.dragonflydb.io", "dragonfly")]["spec"]["resources"]["limits"]["memory"] = "2Gi"

        def mutate_rabbitmq_stale_gen(res: dict) -> None:
            res[("rabbitmqcluster.rabbitmq.com", "rabbitmq")]["status"]["observedGeneration"] = 4

        def mutate_rabbitmq_not_ready(res: dict) -> None:
            conds = res[("rabbitmqcluster.rabbitmq.com", "rabbitmq")]["status"]["conditions"]
            for cond in conds:
                if cond["type"] == "AllReplicasReady":
                    cond["status"] = "False"
                    cond["reason"] = "NotAllPodsReady"

        cases = [
            ("cnpg-cluster-restarting", "database_postgres17_postgresql.cnpg.io_Cluster", mutate_cluster_restarting, "postgres17", "Setting up primary"),
            ("cnpg-cluster-short-instances", "database_postgres17_postgresql.cnpg.io_Cluster", mutate_cluster_short_instances, "postgres17", "readyInstances 1 != desired 2"),
            ("cnpg-cluster-mid-switchover", "database_postgres17_postgresql.cnpg.io_Cluster", mutate_cluster_mid_switchover, "postgres17", "currentPrimary 'postgres17-1' != targetPrimary 'postgres17-2'"),
            ("cnpg-cluster-stale-generation", "database_postgres17_postgresql.cnpg.io_Cluster", mutate_cluster_stale_gen, "postgres17", "observedGeneration 4 != generation 5"),
            ("cnpg-pooler-not-active", "database_postgres17-pooler_postgresql.cnpg.io_Pooler", mutate_pooler_not_active, "postgres17-pooler", "setting up"),
            ("cnpg-pooler-deployment-rolling", "database_postgres17-pooler_postgresql.cnpg.io_Pooler", mutate_pooler_deployment_rolling, "postgres17-pooler", "ready=1"),
            ("cnpg-pooler-spec-drift-resources", "database_postgres17-pooler_postgresql.cnpg.io_Pooler", mutate_pooler_spec_drift_resources, "postgres17-pooler", "resources do not reflect desired spec"),
            ("dragonfly-rolling", "database_dragonfly_dragonflydb.io_Dragonfly", mutate_dragonfly_rolling, "dragonfly", "isRollingUpdate"),
            ("dragonfly-sts-not-ready", "database_dragonfly_dragonflydb.io_Dragonfly", mutate_dragonfly_sts_not_ready, "dragonfly", "readyReplicas 2 != desired 3"),
            ("dragonfly-spec-drift-image", "database_dragonfly_dragonflydb.io_Dragonfly", mutate_dragonfly_spec_drift_image, "dragonfly", "v2.2.2@sha256:bbb"),
            ("dragonfly-spec-drift-resources", "database_dragonfly_dragonflydb.io_Dragonfly", mutate_dragonfly_spec_drift_resources, "dragonfly", "resources do not reflect desired spec"),
            ("rabbitmq-stale-generation", "database_rabbitmq_rabbitmq.com_RabbitmqCluster", mutate_rabbitmq_stale_gen, "rabbitmq", "observedGeneration 4 != generation 5"),
            ("rabbitmq-not-ready", "database_rabbitmq_rabbitmq.com_RabbitmqCluster", mutate_rabbitmq_not_ready, "rabbitmq", "AllReplicasReady=False"),
        ]

        for case_id, entry_id, mutator, expected_name, expected_status in cases:
            with self.subTest(case=case_id):
                _, resources, pods = self._ready_operator_resources()
                mutator(resources)
                result = self._run_operator_fixture(
                    inventory_entries=[{"id": entry_id}],
                    resources=resources,
                    pods_by_selector=pods,
                    timeout=1,
                )
                self.assertNotEqual(result.returncode, 0, f"{case_id} unexpectedly succeeded: {result.stdout}")
                self.assertIn(expected_name, result.stderr)
                self.assertIn(expected_status, result.stderr)

    def test_verifies_external_artifact_kustomization_by_origin_revision_and_artifact_revision(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = _make_app_repo(Path(raw))
            (temp / "kubernetes/apps/tools/demo/ks.yaml").write_text(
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
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            state_file = temp / "poll-count"
            state_file.write_text("0", encoding="utf-8")
            old_sha = "1" * 40
            new_sha = "2" * 40
            old_art = "latest@sha256:" + "a" * 64
            new_art = "latest@sha256:" + "b" * 64

            write_executable(
                bin_dir / "kubectl",
                f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
state = Path(os.environ["FAKE_STATE"])
count = int(state.read_text())

def out(obj):
    print(json.dumps(obj))
    raise SystemExit(0)

if "gitrepository.source.toolkit.fluxcd.io" in args:
    count += 1
    state.write_text(str(count))
    out({{
        "metadata": {{"name": "home-kubernetes", "generation": 1}},
        "status": {{
            "observedGeneration": 1,
            "artifact": {{"revision": "main@sha1:{new_sha}"}},
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
        }},
    }})

if "kustomization.kustomize.toolkit.fluxcd.io" in args:
    # Poll 1: EA still on old_sha/old_art and KS matches old_art (must wait for originRevision).
    # Poll 2: EA updated to new_sha/new_art, KS still on old_art (must wait for KS artifact revision).
    # Poll 3: EA on new_sha/new_art and KS applied new_art (passes).
    ks_rev = "{old_art}" if count < 3 else "{new_art}"
    out({{
        "metadata": {{"name": "demo", "generation": 2}},
        "spec": {{
            "targetNamespace": "tools",
            "sourceRef": {{"kind": "ExternalArtifact", "name": "tools-demo"}},
        }},
        "status": {{
            "observedGeneration": 2,
            "lastAppliedRevision": ks_rev,
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 2}}],
            "inventory": {{"entries": [{{"id": "tools_demo_apps_Deployment"}}]}},
        }},
    }})

if "externalartifact.source.toolkit.fluxcd.io" in args:
    ea_rev = "{old_art}" if count == 1 else "{new_art}"
    origin_rev = "main@sha1:{old_sha}" if count == 1 else "main@sha1:{new_sha}"
    out({{
        "metadata": {{"name": "tools-demo", "namespace": "flux-system", "generation": 1}},
        "status": {{
            "artifact": {{
                "revision": ea_rev,
                "metadata": {{"org.opencontainers.image.revision": origin_rev}},
            }},
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
        }},
    }})

if "deployment" in args:
    out({{
        "metadata": {{"name": "demo", "generation": 1}},
        "spec": {{"replicas": 1, "selector": {{"matchLabels": {{"app": "demo"}}}}}},
        "status": {{"observedGeneration": 1, "updatedReplicas": 1, "readyReplicas": 1, "availableReplicas": 1}},
    }})

if "pods" in args:
    out({{
        "items": [{{
            "metadata": {{"name": "demo-0"}},
            "status": {{
                "phase": "Running",
                "containerStatuses": [{{"name": "app", "ready": True, "state": {{"running": {{}}}}}}],
            }},
        }}]
    }})

raise SystemExit(2)
""",
            )

            result = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    new_sha,
                    "--changed-file",
                    "kubernetes/apps/tools/demo/app/helmrelease.yaml",
                    "--interval",
                    "1",
                    "--timeout",
                    "10",
                    "--json",
                ],
                cwd=temp,
                env=clean_subprocess_env(bin_dir, {"FAKE_STATE": str(state_file)}),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertGreaterEqual(int(state_file.read_text()), 3)
            payload = json.loads(result.stdout)
            ks_out = payload["kustomizations"][0]
            self.assertEqual(ks_out["lastAppliedRevision"], new_art)
            self.assertEqual(ks_out["originRevision"], f"main@sha1:{new_sha}")
            self.assertIn("Deployment/tools/demo (1/1)", ks_out["verifiedResources"])

    def test_verifies_artifact_generator_when_manifest_changes(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            ag_dir = temp / "kubernetes/apps/flux-system"
            ag_dir.mkdir(parents=True)
            (ag_dir / "artifactgenerator.yaml").write_text(
                "apiVersion: source.extensions.fluxcd.io/v1beta1\n"
                "kind: ArtifactGenerator\n"
                "metadata:\n"
                "  name: cluster-apps\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  sources:\n"
                "  - alias: repo\n"
                "    kind: GitRepository\n"
                "    name: home-kubernetes\n"
                "  artifacts:\n"
                "  - name: tools-demo\n"
                "    copy:\n"
                "    - from: '@repo/kubernetes/apps/tools/demo/**'\n"
                "      to: '@artifact/kubernetes/apps/tools/demo/'\n",
                encoding="utf-8",
            )
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            state_file = temp / "poll-count"
            state_file.write_text("0", encoding="utf-8")
            sha = "7" * 40

            write_executable(
                bin_dir / "kubectl",
                f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
state = Path(os.environ["FAKE_STATE"])
count = int(state.read_text())

if "gitrepository.source.toolkit.fluxcd.io" in args:
    count += 1
    state.write_text(str(count))
    print(json.dumps({{
        "metadata": {{"name": "home-kubernetes", "generation": 1}},
        "status": {{
            "observedGeneration": 1,
            "artifact": {{"revision": "main@sha1:{sha}"}},
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
        }},
    }}))
    raise SystemExit(0)

if "kustomization.kustomize.toolkit.fluxcd.io" in args:
    print(json.dumps({{
        "metadata": {{"name": "cluster-apps", "generation": 1}},
        "spec": {{"targetNamespace": "flux-system"}},
        "status": {{
            "observedGeneration": 1,
            "lastAppliedRevision": "main@sha1:{sha}",
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
            "inventory": {{"entries": []}},
        }},
    }}))
    raise SystemExit(0)

if "artifactgenerator.source.extensions.fluxcd.io" in args:
    ready_status = "False" if count == 1 else "True"
    print(json.dumps({{
        "metadata": {{"name": "cluster-apps", "namespace": "flux-system", "generation": 2}},
        "status": {{
            "conditions": [{{
                "type": "Ready",
                "status": ready_status,
                "reason": "Reconciling" if ready_status == "False" else "Succeeded",
                "observedGeneration": 2,
            }}],
        }},
    }}))
    raise SystemExit(0)

raise SystemExit(2)
""",
            )

            result = subprocess.run(
                [
                    str(VERIFY_SCRIPT),
                    "--commit",
                    sha,
                    "--changed-file",
                    "kubernetes/apps/flux-system/artifactgenerator.yaml",
                    "--interval",
                    "1",
                    "--timeout",
                    "10",
                    "--json",
                ],
                cwd=temp,
                env=clean_subprocess_env(bin_dir, {"FAKE_STATE": str(state_file)}),
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertGreaterEqual(int(state_file.read_text()), 2)
            payload = json.loads(result.stdout)
            self.assertIn("ArtifactGenerator/flux-system/cluster-apps", payload["artifactGenerators"])

    def test_accepts_intermission_held_helmrelease_and_rejects_manual_suspend(self) -> None:
        for manager, expect_rc in (("intermission", 0), ("flux-client-side-apply", 1)):
            with self.subTest(manager=manager):
                with tempfile.TemporaryDirectory() as raw:
                    temp = Path(raw)
                    app_dir = temp / "kubernetes/apps/media/plex/app"
                    app_dir.mkdir(parents=True)
                    (temp / "kubernetes/apps/media/plex/ks.yaml").write_text(
                        "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                        "kind: Kustomization\n"
                        "metadata:\n"
                        "  name: plex\n"
                        "  namespace: flux-system\n"
                        "spec:\n"
                        "  path: ./kubernetes/apps/media/plex/app\n"
                        "  targetNamespace: media\n",
                        encoding="utf-8",
                    )
                    bin_dir = temp / "bin"
                    bin_dir.mkdir()
                    sha = "8" * 40

                    write_executable(
                        bin_dir / "kubectl",
                        f"""#!/usr/bin/env python3
import json, sys

args = sys.argv[1:]
if "gitrepository.source.toolkit.fluxcd.io" in args:
    print(json.dumps({{
        "metadata": {{"name": "home-kubernetes", "generation": 1}},
        "status": {{
            "observedGeneration": 1,
            "artifact": {{"revision": "main@sha1:{sha}"}},
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
        }},
    }}))
    raise SystemExit(0)

if "kustomization.kustomize.toolkit.fluxcd.io" in args:
    print(json.dumps({{
        "metadata": {{"name": "plex", "generation": 1}},
        "spec": {{"targetNamespace": "media"}},
        "status": {{
            "observedGeneration": 1,
            "lastAppliedRevision": "main@sha1:{sha}",
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 1}}],
            "inventory": {{
                "entries": [{{"id": "media_plex_helm.toolkit.fluxcd.io_HelmRelease", "v": "v2"}}],
            }},
        }},
    }}))
    raise SystemExit(0)

if "helmrelease.helm.toolkit.fluxcd.io" in args:
    meta = {{"name": "plex", "namespace": "media", "generation": 5}}
    if "--show-managed-fields" in args:
        meta["managedFields"] = [{{
            "manager": "{manager}",
            "operation": "Apply",
            "fieldsV1": {{"f:spec": {{"f:suspend": {{}}}}}},
        }}]
    print(json.dumps({{
        "metadata": meta,
        "spec": {{"suspend": True, "releaseName": "plex", "targetNamespace": "media"}},
        "status": {{
            "observedGeneration": 4,
            "conditions": [{{"type": "Ready", "status": "True", "observedGeneration": 4}}],
        }},
    }}))
    raise SystemExit(0)

if "deployments" in args:
    print(json.dumps({{"items": [{{
        "metadata": {{"name": "plex", "namespace": "media", "generation": 3}},
        "spec": {{"replicas": 1, "selector": {{"matchLabels": {{"app.kubernetes.io/name": "plex"}}}}}},
        "status": {{
            "observedGeneration": 3,
            "replicas": 1,
            "updatedReplicas": 1,
            "readyReplicas": 1,
            "availableReplicas": 1,
            "conditions": [{{"type": "Available", "status": "True"}}],
        }},
    }}]}}))
    raise SystemExit(0)

if "statefulsets" in args or "daemonsets" in args:
    print(json.dumps({{"items": []}}))
    raise SystemExit(0)

if "pods" in args:
    print(json.dumps({{"items": [{{
        "metadata": {{"name": "plex-0", "namespace": "media"}},
        "status": {{
            "phase": "Running",
            "conditions": [{{"type": "Ready", "status": "True"}}],
            "containerStatuses": [{{"name": "app", "ready": True, "state": {{"running": {{}}}}}}],
        }},
    }}]}}))
    raise SystemExit(0)

raise SystemExit(2)
""",
                    )

                    result = subprocess.run(
                        [
                            str(VERIFY_SCRIPT),
                            "--commit",
                            sha,
                            "--changed-file",
                            "kubernetes/apps/media/plex/app/helmrelease.yaml",
                            "--interval",
                            "1",
                            "--timeout",
                            "2",
                            "--json",
                        ],
                        cwd=temp,
                        env=clean_subprocess_env(bin_dir),
                        text=True,
                        capture_output=True,
                    )
                    self.assertEqual(result.returncode, expect_rc, result.stdout + result.stderr)
                    if expect_rc == 0:
                        payload = json.loads(result.stdout)
                        verified = payload["kustomizations"][0]["verifiedResources"]
                        self.assertIn("HelmRelease/media/plex (held by intermission)", verified)
                        self.assertIn("Deployment/media/plex (1/1)", verified)


if __name__ == "__main__":
    unittest.main()
