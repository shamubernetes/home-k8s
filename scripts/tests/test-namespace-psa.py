#!/usr/bin/env python3
"""Verify explicit namespace Pod Security Admission labels and default baseline policy."""
from __future__ import annotations

from pathlib import Path
import unittest

from lib.test_helpers import REPO_ROOT, load_yaml_docs, render_kustomize_docs

VALID_PSA_LEVELS: frozenset[str] = frozenset({"privileged", "baseline", "restricted"})
REQUIRED_PSA_LABELS: tuple[str, ...] = (
    "pod-security.kubernetes.io/enforce",
    "pod-security.kubernetes.io/warn",
    "pod-security.kubernetes.io/audit",
)


class NamespacePsaPolicyTests(unittest.TestCase):
    def test_every_namespace_manifest_declares_explicit_psa_labels(self) -> None:
        apps_root = REPO_ROOT / "kubernetes" / "apps"
        namespace_files = sorted(apps_root.rglob("namespace.yaml"))
        self.assertGreater(len(namespace_files), 0)

        errors: list[str] = []
        seen_top_level: set[str] = set()

        for ns_file in namespace_files:
            rel_path = ns_file.relative_to(REPO_ROOT).as_posix()
            docs = load_yaml_docs(ns_file)
            ns_docs = [doc for doc in docs if isinstance(doc, dict) and doc.get("kind") == "Namespace"]
            if not ns_docs:
                errors.append(f"{rel_path}: contains no Namespace document")
                continue

            for doc in ns_docs:
                metadata = doc.get("metadata") or {}
                name = str(metadata.get("name") or "<unnamed>")
                if ns_file.parent.parent == apps_root:
                    seen_top_level.add(name)
                labels = metadata.get("labels") or {}
                for label in REQUIRED_PSA_LABELS:
                    value = labels.get(label)
                    if value not in VALID_PSA_LEVELS:
                        errors.append(
                            f"{rel_path} ({name}): {label} must be one of "
                            f"{sorted(VALID_PSA_LEVELS)}, got {value!r}"
                        )

        self.assertEqual(errors, [], "\n".join(errors))
        self.assertIn("observability", seen_top_level)
        self.assertIn("observability-agents", seen_top_level)

    def test_observability_split_enforces_baseline_and_isolates_privileged_agents(self) -> None:
        obs_docs = load_yaml_docs(REPO_ROOT / "kubernetes/apps/observability/namespace.yaml")
        self.assertEqual(len(obs_docs), 1)
        obs_labels = (obs_docs[0].get("metadata") or {}).get("labels") or {}
        self.assertEqual(obs_labels.get("pod-security.kubernetes.io/enforce"), "baseline")
        self.assertEqual(obs_labels.get("pod-security.kubernetes.io/warn"), "restricted")
        self.assertEqual(obs_labels.get("pod-security.kubernetes.io/audit"), "restricted")

        agents_path = REPO_ROOT / "kubernetes/apps/observability-agents/namespace.yaml"
        self.assertTrue(agents_path.is_file(), f"Missing {agents_path}")
        agents_docs = load_yaml_docs(agents_path)
        self.assertEqual(len(agents_docs), 1)
        agents_meta = agents_docs[0].get("metadata") or {}
        self.assertEqual(agents_meta.get("name"), "observability-agents")
        agents_labels = agents_meta.get("labels") or {}
        self.assertEqual(agents_labels.get("pod-security.kubernetes.io/enforce"), "privileged")
        agents_annotations = agents_meta.get("annotations") or {}
        self.assertEqual(
            agents_annotations.get("kustomize.toolkit.fluxcd.io/prune"),
            "disabled",
        )

        store_docs = load_yaml_docs(
            REPO_ROOT / "kubernetes/apps/external-secrets/external-secrets/secretstore/clustersecretstore.yaml"
        )
        allowed_namespaces = (
            ((store_docs[0].get("spec") or {}).get("conditions") or [{}])[0].get("namespaces") or []
        )
        self.assertIn("observability-agents", allowed_namespaces)

    def test_default_baseline_mutating_admission_policy_contract(self) -> None:
        policy_dir = REPO_ROOT / "kubernetes/apps/security/pod-security-baseline/app"
        self.assertTrue(policy_dir.is_dir(), f"Missing {policy_dir}")
        docs = render_kustomize_docs(policy_dir)

        policies = [
            doc
            for doc in docs
            if isinstance(doc, dict)
            and doc.get("apiVersion") == "admissionregistration.k8s.io/v1"
            and doc.get("kind") == "MutatingAdmissionPolicy"
        ]
        bindings = [
            doc
            for doc in docs
            if isinstance(doc, dict)
            and doc.get("apiVersion") == "admissionregistration.k8s.io/v1"
            and doc.get("kind") == "MutatingAdmissionPolicyBinding"
        ]
        self.assertEqual(len(policies), 1)
        self.assertEqual(len(bindings), 1)

        policy = policies[0]
        binding = bindings[0]
        policy_name = (policy.get("metadata") or {}).get("name")
        self.assertEqual((binding.get("spec") or {}).get("policyName"), policy_name)

        spec = policy.get("spec") or {}
        rules = (spec.get("matchConstraints") or {}).get("resourceRules") or []
        self.assertTrue(
            any(
                "" in (rule.get("apiGroups") or [])
                and "v1" in (rule.get("apiVersions") or [])
                and "namespaces" in (rule.get("resources") or [])
                and "CREATE" in (rule.get("operations") or [])
                for rule in rules
            ),
            f"Expected namespace CREATE resourceRule, got {rules!r}",
        )

        match_exprs = " ".join(
            str(cond.get("expression") or "") for cond in (spec.get("matchConditions") or [])
        )
        for excluded in ("kube-system", "kube-public", "kube-node-lease"):
            self.assertIn(excluded, match_exprs)
        self.assertIn("pod-security.kubernetes.io/enforce", match_exprs)

        mutations = spec.get("mutations") or []
        mutation_exprs = " ".join(
            str(((m.get("applyConfiguration") or {}).get("expression")) or "")
            for m in mutations
            if m.get("patchType") == "ApplyConfiguration"
        )
        self.assertIn("pod-security.kubernetes.io/enforce", mutation_exprs)
        self.assertIn("baseline", mutation_exprs)


if __name__ == "__main__":
    unittest.main()
