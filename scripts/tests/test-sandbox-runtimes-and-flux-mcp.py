#!/usr/bin/env python3
"""Verify sandbox RuntimeClasses, Talos extension/sysctl config, non-DinD ARC sandbox render, and Flux MCP RBAC/VAP."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from lib.test_helpers import REPO_ROOT, load_yaml, load_yaml_docs, render_kustomize_docs

EXPECTED_SCHEMATIC_ID = "78b7c26f8b6144065d77e1f6eac22094a41d5bf4d3d2358550334cb1a1509fca"
FLUX_MCP_SA_USERNAME = "system:serviceaccount:flux-system:flux-operator-mcp"


class SandboxRuntimeClassTests(unittest.TestCase):
    def test_talos_schematic_and_sysctl_enable_gvisor_and_kata(self) -> None:
        schematic = load_yaml(REPO_ROOT / "talos/schematic.yaml")
        extensions = (
            ((schematic.get("customization") or {}).get("systemExtensions") or {}).get(
                "officialExtensions"
            )
            or []
        )
        self.assertIn("siderolabs/gvisor", extensions)
        self.assertIn("siderolabs/kata-containers", extensions)
        for hardware_ext in (
            "siderolabs/i915-ucode",
            "siderolabs/intel-ice-firmware",
            "siderolabs/intel-ucode",
        ):
            self.assertIn(hardware_ext, extensions)

        derived = subprocess.run(
            [str(REPO_ROOT / "scripts/talos-schematic-id"), str(REPO_ROOT / "talos/schematic.yaml")],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(derived, EXPECTED_SCHEMATIC_ID)

    def test_kube_system_runtimes_manifest_and_registration(self) -> None:
        kube_system_ks = load_yaml(REPO_ROOT / "kubernetes/apps/kube-system/kustomization.yaml")
        self.assertIn("./runtimes/ks.yaml", kube_system_ks.get("resources") or [])

        ks_docs = load_yaml_docs(REPO_ROOT / "kubernetes/apps/kube-system/runtimes/ks.yaml")
        self.assertEqual(len(ks_docs), 1)
        ks_spec = ks_docs[0].get("spec") or {}
        self.assertEqual(ks_spec.get("targetNamespace"), "kube-system")
        self.assertEqual(ks_spec.get("path"), "./kubernetes/apps/kube-system/runtimes/app")
        self.assertEqual(
            ks_spec.get("sourceRef"),
            {"kind": "ExternalArtifact", "name": "kube-system-runtimes"},
        )

        docs = render_kustomize_docs(REPO_ROOT / "kubernetes/apps/kube-system/runtimes/app")
        by_name = {
            (doc.get("metadata") or {}).get("name"): doc
            for doc in docs
            if isinstance(doc, dict)
            and doc.get("apiVersion") == "node.k8s.io/v1"
            and doc.get("kind") == "RuntimeClass"
        }
        self.assertEqual(set(by_name), {"gvisor", "gvisor-kvm", "kata", "kata-qemu"})
        self.assertEqual(by_name["gvisor"].get("handler"), "runsc")
        self.assertEqual(by_name["gvisor-kvm"].get("handler"), "runsc-kvm")
        self.assertEqual(by_name["kata"].get("handler"), "kata")
        self.assertEqual(
            (by_name["kata"].get("overhead") or {}).get("podFixed"),
            {"cpu": "250m", "memory": "130Mi"},
        )
        self.assertEqual(by_name["kata-qemu"].get("handler"), "kata-qemu")
        self.assertEqual(
            (by_name["kata-qemu"].get("overhead") or {}).get("podFixed"),
            {"cpu": "250m", "memory": "160Mi"},
        )

    def test_arc_sandboxed_non_dind_profile_renders_preserving_capacity_floor(self) -> None:
        profile_path = REPO_ROOT / "docs/runbooks/arc-sandboxed-non-dind-values.yaml"
        self.assertTrue(profile_path.is_file(), f"Missing {profile_path}")

        oci = load_yaml(
            REPO_ROOT / "kubernetes/apps/actions-runner-system/ghar-scale-set/arc-zoo/ocirepository.yaml"
        )
        chart_url = (oci.get("spec") or {}).get("url")
        chart_version = ((oci.get("spec") or {}).get("ref") or {}).get("tag")
        self.assertTrue(chart_url and chart_version)

        with tempfile.TemporaryDirectory() as raw:
            rendered_path = Path(raw) / "rendered.yaml"
            subprocess.run(
                [
                    str(REPO_ROOT / "scripts/helm-template-retry"),
                    "--output",
                    str(rendered_path),
                    "--",
                    "template",
                    "ghar-set-sandbox-test",
                    str(chart_url),
                    "--version",
                    str(chart_version),
                    "--namespace",
                    "actions-runner-system",
                    "-f",
                    str(profile_path),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            docs = load_yaml_docs(rendered_path)

        runner_sets = [
            doc
            for doc in docs
            if isinstance(doc, dict) and doc.get("kind") == "AutoscalingRunnerSet"
        ]
        self.assertEqual(len(runner_sets), 1)
        spec = runner_sets[0].get("spec") or {}
        self.assertGreaterEqual(spec.get("maxRunners", 0), 8)
        self.assertEqual(spec.get("minRunners"), 0)

        pod_spec = ((spec.get("template") or {}).get("spec")) or {}
        self.assertEqual(pod_spec.get("runtimeClassName"), "gvisor")
        self.assertIs(pod_spec.get("automountServiceAccountToken"), False)

        init_containers = pod_spec.get("initContainers") or []
        containers = pod_spec.get("containers") or []
        self.assertEqual(init_containers, [])
        self.assertEqual(len(containers), 1)
        runner = containers[0]
        self.assertEqual(runner.get("name"), "runner")
        self.assertRegex(str(runner.get("image") or ""), r"@sha256:[0-9a-f]{64}$")
        sec_ctx = runner.get("securityContext") or {}
        self.assertIsNot(sec_ctx.get("privileged"), True)
        self.assertIs(sec_ctx.get("allowPrivilegeEscalation"), False)
        self.assertEqual((sec_ctx.get("capabilities") or {}).get("drop"), ["ALL"])

    def test_renovate_workloads_use_gvisor_runtimeclass(self) -> None:
        docs = render_kustomize_docs(REPO_ROOT / "kubernetes/apps/renovate/renovate/app")
        helm_releases = [
            doc
            for doc in docs
            if isinstance(doc, dict)
            and doc.get("kind") == "HelmRelease"
            and (doc.get("metadata") or {}).get("name") == "renovate"
        ]
        self.assertEqual(len(helm_releases), 1)
        default_pod_options = (
            ((helm_releases[0].get("spec") or {}).get("values") or {}).get("defaultPodOptions")
            or {}
        )
        self.assertEqual(default_pod_options.get("runtimeClassName"), "gvisor")

        cronjobs = [
            doc
            for doc in docs
            if isinstance(doc, dict)
            and doc.get("kind") == "CronJob"
            and (doc.get("metadata") or {}).get("name") == "renovate-fast"
        ]
        self.assertEqual(len(cronjobs), 1)
        cronjob_pod_spec = (
            (((cronjobs[0].get("spec") or {}).get("jobTemplate") or {}).get("spec") or {})
            .get("template", {})
            .get("spec")
            or {}
        )
        self.assertEqual(cronjob_pod_spec.get("runtimeClassName"), "gvisor")

    def test_cilium_socket_lb_host_namespace_only_for_sandbox_runtimes(self) -> None:
        cilium_values = load_yaml(REPO_ROOT / "kubernetes/apps/kube-system/cilium/app/helm-values.yaml")
        self.assertIs(
            (cilium_values.get("socketLB") or {}).get("hostNamespaceOnly"),
            True,
            "Cilium must set socketLB.hostNamespaceOnly=true so gVisor/Kata pods receive ClusterIP Service DNAT",
        )


class FluxMcpRbacAndAdmissionPolicyTests(unittest.TestCase):
    def test_flux_operator_mcp_registration_and_least_privilege_rbac(self) -> None:
        flux_ks = load_yaml(REPO_ROOT / "kubernetes/apps/flux-system/kustomization.yaml")
        self.assertIn("./flux-operator-mcp/ks.yaml", flux_ks.get("resources") or [])

        ks_docs = load_yaml_docs(REPO_ROOT / "kubernetes/apps/flux-system/flux-operator-mcp/ks.yaml")
        self.assertEqual(len(ks_docs), 1)
        ks_spec = ks_docs[0].get("spec") or {}
        self.assertEqual(ks_spec.get("targetNamespace"), "flux-system")
        self.assertEqual(ks_spec.get("path"), "./kubernetes/apps/flux-system/flux-operator-mcp/app")

        docs = render_kustomize_docs(
            REPO_ROOT / "kubernetes/apps/flux-system/flux-operator-mcp/app"
        )
        by_kind: dict[str, list[dict]] = {}
        for doc in docs:
            if isinstance(doc, dict) and doc.get("kind"):
                by_kind.setdefault(str(doc["kind"]), []).append(doc)

        # ServiceAccount
        sas = by_kind.get("ServiceAccount") or []
        self.assertEqual(len(sas), 1)
        self.assertEqual((sas[0].get("metadata") or {}).get("name"), "flux-operator-mcp")
        self.assertIs(sas[0].get("automountServiceAccountToken"), False)

        # ClusterRole: read-only core/CRD/FluxInstance + patch-only on Flux CRDs, never secrets or create/update/delete.
        roles = by_kind.get("ClusterRole") or []
        self.assertEqual(len(roles), 1)
        role = roles[0]
        self.assertEqual((role.get("metadata") or {}).get("name"), "flux-operator-mcp")
        rules = role.get("rules") or []
        self.assertGreater(len(rules), 0)

        forbidden_verbs = {"create", "update", "delete", "deletecollection", "impersonate", "escalate", "bind", "*"}
        patched_groups: set[str] = set()
        for rule in rules:
            verbs = set(rule.get("verbs") or [])
            resources = set(rule.get("resources") or [])
            groups = set(rule.get("apiGroups") or [])
            self.assertEqual(verbs & forbidden_verbs, set(), f"Disallowed verb in rule {rule!r}")
            self.assertNotIn("secrets", resources, f"Secrets access must not be granted: {rule!r}")
            self.assertNotIn("*", resources, f"Wildcard resource must not be granted: {rule!r}")
            if "patch" in verbs:
                patched_groups.update(groups)

        expected_patch_groups = {
            "fluxcd.controlplane.io",
            "helm.toolkit.fluxcd.io",
            "kustomize.toolkit.fluxcd.io",
            "notification.toolkit.fluxcd.io",
            "source.extensions.fluxcd.io",
            "source.toolkit.fluxcd.io",
        }
        self.assertEqual(patched_groups, expected_patch_groups)

        # ClusterRoleBindings: bind flux-operator-mcp and built-in view only to the dedicated SA.
        bindings = {
            (doc.get("metadata") or {}).get("name"): doc
            for doc in (by_kind.get("ClusterRoleBinding") or [])
        }
        self.assertEqual(set(bindings), {"flux-operator-mcp", "flux-operator-mcp-view"})
        self.assertEqual((bindings["flux-operator-mcp"].get("roleRef") or {}).get("name"), "flux-operator-mcp")
        self.assertEqual((bindings["flux-operator-mcp-view"].get("roleRef") or {}).get("name"), "view")
        for binding in bindings.values():
            self.assertEqual(
                binding.get("subjects"),
                [{"kind": "ServiceAccount", "name": "flux-operator-mcp", "namespace": "flux-system"}],
            )

        # ValidatingAdmissionPolicy + Binding
        vaps = by_kind.get("ValidatingAdmissionPolicy") or []
        vapbs = by_kind.get("ValidatingAdmissionPolicyBinding") or []
        self.assertEqual(len(vaps), 1)
        self.assertEqual(len(vapbs), 1)
        vap_spec = vaps[0].get("spec") or {}
        self.assertEqual(vap_spec.get("failurePolicy"), "Fail")

        resource_rules = (vap_spec.get("matchConstraints") or {}).get("resourceRules") or []
        self.assertEqual(len(resource_rules), 1)
        self.assertEqual(set(resource_rules[0].get("apiGroups") or []), expected_patch_groups)
        self.assertEqual(resource_rules[0].get("operations"), ["UPDATE"])

        match_exprs = [str(c.get("expression") or "") for c in (vap_spec.get("matchConditions") or [])]
        self.assertTrue(
            any(FLUX_MCP_SA_USERNAME in expr for expr in match_exprs),
            f"Expected VAP matchCondition targeting {FLUX_MCP_SA_USERNAME}, got {match_exprs!r}",
        )

        validation_exprs = [str(v.get("expression") or "") for v in (vap_spec.get("validations") or [])]
        self.assertTrue(any("suspend" in expr and "oldObject.spec" in expr for expr in validation_exprs))
        self.assertTrue(any("ownerReferences" in expr for expr in validation_exprs))
        self.assertTrue(any("finalizers" in expr for expr in validation_exprs))
        self.assertTrue(any("labels" in expr for expr in validation_exprs))
        self.assertTrue(any("reconcile.fluxcd.io/" in expr for expr in validation_exprs))

        vapb_spec = vapbs[0].get("spec") or {}
        self.assertEqual(vapb_spec.get("policyName"), (vaps[0].get("metadata") or {}).get("name"))
        self.assertEqual(vapb_spec.get("validationActions"), ["Deny"])

    def test_mcp_json_impersonates_flux_operator_mcp_service_account(self) -> None:
        mcp_config = json.loads((REPO_ROOT / ".mcp.json").read_text(encoding="utf-8"))
        server = (mcp_config.get("mcpServers") or {}).get("flux-operator-mcp") or {}
        args = server.get("args") or []
        self.assertIn(f"--kube-as={FLUX_MCP_SA_USERNAME}", args)


if __name__ == "__main__":
    unittest.main()
