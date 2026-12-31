"""Flux Kustomization inventory discovery and alert ownership matching."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any, Iterable

from ..rollout_scope import is_exclusive_kustomizations, parse_inventory_id
from .alertmanager import run_kubectl
from .state import MaintenanceError

_UMBRELLA_KUSTOMIZATIONS = frozenset({"cluster", "cluster-apps"})
_WORKLOAD_KINDS_ARG = (
    "deployments,statefulsets,daemonsets,replicasets,jobs,cronjobs,"
    "persistentvolumeclaims,pods"
)

_POD_SUFFIX_RE = re.compile(r"^[a-z0-9]{5}$")
_ORDINAL_RE = re.compile(r"^\d+$")
_DEP_POD_SUFFIX_RE = re.compile(r"^(?=[a-z0-9]*[0-9])[a-z0-9]{5,10}-[a-z0-9]{5}$")
_DEP_RS_SUFFIX_RE = re.compile(r"^(?=[a-z0-9]*[0-9])[a-z0-9]{5,10}$")
_CRONJOB_POD_SUFFIX_RE = re.compile(r"^\d+-[a-z0-9]{5}$")
_CNPG_PVC_SUFFIX_RE = re.compile(r"^\d+(?:-wal|-tablespace-.+)?$")

# Labels that definitively identify a Kubernetes workload, Pod, claim, or object
# (as opposed to Prometheus scrape metadata like job, service, endpoint, instance).
_EXACT_OBJECT_LABELS = (
    "horizontalpodautoscaler",
    "hpa",
    "poddisruptionbudget",
    "ingress",
    "httproute",
    "helmrelease",
)


def uses_kustomization_alert_ownership(kustomizations: Iterable[str] | None) -> bool:
    """Return True when alert admission/closure uses target Kustomization ownership."""
    items = list(kustomizations or ())
    if not items or is_exclusive_kustomizations(items):
        return False
    return any(name not in _UMBRELLA_KUSTOMIZATIONS for name in items)


def _match_suffix(name: str, prefix: str, pattern: re.Pattern[str]) -> bool:
    if not name.startswith(prefix + "-"):
        return False
    return bool(pattern.fullmatch(name[len(prefix) + 1 :]))


@dataclass
class OwnershipIndex:
    """Resolved Kubernetes namespaces, objects, workloads, claims, and Pods for a PR."""

    target_namespaces: set[str] = field(default_factory=set)
    objects: set[tuple[str, str]] = field(default_factory=set)
    cluster_objects: set[str] = field(default_factory=set)
    inventory_objects: set[tuple[str, str, str]] = field(default_factory=set)
    cluster_inventory_objects: set[tuple[str, str]] = field(default_factory=set)
    deployments: set[tuple[str, str]] = field(default_factory=set)
    statefulsets: set[tuple[str, str]] = field(default_factory=set)
    daemonsets: set[tuple[str, str]] = field(default_factory=set)
    replicasets: set[tuple[str, str]] = field(default_factory=set)
    jobs: set[tuple[str, str]] = field(default_factory=set)
    cronjobs: set[tuple[str, str]] = field(default_factory=set)
    pvcs: set[tuple[str, str]] = field(default_factory=set)
    pods: set[tuple[str, str]] = field(default_factory=set)
    cnpg_clusters: set[tuple[str, str]] = field(default_factory=set)
    sts_claim_templates: set[tuple[str, str, str]] = field(default_factory=set)

    def matches_pod(self, namespace: str, pod_name: str) -> bool:
        if (namespace, pod_name) in self.pods or (namespace, pod_name) in self.objects:
            return True
        for rs_ns, rs_name in self.replicasets:
            if rs_ns == namespace and _match_suffix(pod_name, rs_name, _POD_SUFFIX_RE):
                return True
        for sts_ns, sts_name in self.statefulsets:
            if sts_ns == namespace and _match_suffix(pod_name, sts_name, _ORDINAL_RE):
                return True
        for ds_ns, ds_name in self.daemonsets:
            if ds_ns == namespace and _match_suffix(pod_name, ds_name, _POD_SUFFIX_RE):
                return True
        for job_ns, job_name in self.jobs:
            if job_ns == namespace and _match_suffix(pod_name, job_name, _POD_SUFFIX_RE):
                return True
        for cj_ns, cj_name in self.cronjobs:
            if cj_ns == namespace and _match_suffix(pod_name, cj_name, _CRONJOB_POD_SUFFIX_RE):
                return True
        for dep_ns, dep_name in self.deployments:
            if dep_ns == namespace and _match_suffix(pod_name, dep_name, _DEP_POD_SUFFIX_RE):
                return True
        for cluster_ns, cluster_name in self.cnpg_clusters:
            if cluster_ns == namespace and _match_suffix(pod_name, cluster_name, _ORDINAL_RE):
                return True
        return False

    def matches_replicaset(self, namespace: str, rs_name: str) -> bool:
        if (namespace, rs_name) in self.replicasets or (namespace, rs_name) in self.objects:
            return True
        for dep_ns, dep_name in self.deployments:
            if dep_ns == namespace and _match_suffix(rs_name, dep_name, _DEP_RS_SUFFIX_RE):
                return True
        return False

    def matches_job(self, namespace: str, job_name: str) -> bool:
        if (namespace, job_name) in self.jobs or (namespace, job_name) in self.objects:
            return True
        for cj_ns, cj_name in self.cronjobs:
            if cj_ns == namespace and _match_suffix(job_name, cj_name, _ORDINAL_RE):
                return True
        return False

    def matches_pvc(self, namespace: str, pvc_name: str) -> bool:
        if (namespace, pvc_name) in self.pvcs or (namespace, pvc_name) in self.objects:
            return True
        for sts_ns, sts_name, claim_prefix in self.sts_claim_templates:
            if sts_ns == namespace and _match_suffix(
                pvc_name, f"{claim_prefix}-{sts_name}", _ORDINAL_RE
            ):
                return True
        for cluster_ns, cluster_name in self.cnpg_clusters:
            if cluster_ns == namespace and _match_suffix(
                pvc_name, cluster_name, _CNPG_PVC_SUFFIX_RE
            ):
                return True
        return False

    def matches_workload(
        self, namespace: str, workload_name: str, workload_type: str | None = None
    ) -> bool:
        kind = (workload_type or "").lower()
        if kind == "deployment":
            return (namespace, workload_name) in self.deployments or (
                namespace,
                workload_name,
            ) in self.objects
        if kind == "statefulset":
            return (namespace, workload_name) in self.statefulsets or (
                namespace,
                workload_name,
            ) in self.objects
        if kind == "daemonset":
            return (namespace, workload_name) in self.daemonsets or (
                namespace,
                workload_name,
            ) in self.objects
        if kind == "replicaset":
            return self.matches_replicaset(namespace, workload_name)
        if kind == "job":
            return self.matches_job(namespace, workload_name)
        if kind == "cronjob":
            return (namespace, workload_name) in self.cronjobs or (
                namespace,
                workload_name,
            ) in self.objects
        return (
            (namespace, workload_name) in self.objects
            or (namespace, workload_name) in self.deployments
            or (namespace, workload_name) in self.statefulsets
            or (namespace, workload_name) in self.daemonsets
            or self.matches_replicaset(namespace, workload_name)
            or self.matches_job(namespace, workload_name)
            or (namespace, workload_name) in self.cronjobs
        )

    def owns_alert(self, alert: dict[str, Any]) -> bool:
        """Return True when alert belongs to this PR's target Kustomizations."""
        labels = alert.get("labels") or {}
        effective_ns = str(labels.get("exported_namespace") or labels.get("namespace") or "")
        named_any_object = False

        pod_name = labels.get("exported_pod") or labels.get("pod")
        if pod_name:
            named_any_object = True
            if self.matches_pod(effective_ns, str(pod_name)):
                return True

        deployment = labels.get("deployment")
        if deployment:
            named_any_object = True
            if (effective_ns, str(deployment)) in self.deployments or (
                effective_ns,
                str(deployment),
            ) in self.objects:
                return True

        statefulset = labels.get("statefulset")
        if statefulset:
            named_any_object = True
            if (effective_ns, str(statefulset)) in self.statefulsets or (
                effective_ns,
                str(statefulset),
            ) in self.objects:
                return True

        daemonset = labels.get("daemonset")
        if daemonset:
            named_any_object = True
            if (effective_ns, str(daemonset)) in self.daemonsets or (
                effective_ns,
                str(daemonset),
            ) in self.objects:
                return True

        replicaset = labels.get("replicaset")
        if replicaset:
            named_any_object = True
            if self.matches_replicaset(effective_ns, str(replicaset)):
                return True

        job_name = labels.get("job_name")
        if job_name:
            named_any_object = True
            if self.matches_job(effective_ns, str(job_name)):
                return True

        cronjob = labels.get("cronjob")
        if cronjob:
            named_any_object = True
            if (effective_ns, str(cronjob)) in self.cronjobs or (
                effective_ns,
                str(cronjob),
            ) in self.objects:
                return True

        pvc = labels.get("persistentvolumeclaim")
        if pvc:
            named_any_object = True
            if self.matches_pvc(effective_ns, str(pvc)):
                return True

        workload = labels.get("workload")
        if workload:
            named_any_object = True
            if self.matches_workload(effective_ns, str(workload), labels.get("workload_type")):
                return True

        kustomization = labels.get("kustomization")
        if kustomization:
            named_any_object = True
            ks_ns = effective_ns or "flux-system"
            if (ks_ns, str(kustomization)) in self.objects:
                return True

        for label_name in _EXACT_OBJECT_LABELS:
            value = labels.get(label_name)
            if value:
                named_any_object = True
                if (effective_ns, str(value)) in self.objects:
                    return True

        obj_name = labels.get("name")
        if obj_name:
            named_any_object = True
            name_str = str(obj_name)
            if effective_ns:
                if (
                    (effective_ns, name_str) in self.objects
                    or self.matches_pod(effective_ns, name_str)
                    or self.matches_pvc(effective_ns, name_str)
                    or self.matches_job(effective_ns, name_str)
                ):
                    return True
            elif name_str in self.cluster_objects:
                return True

        if named_any_object:
            return False

        # An alert in a target namespace that names no workload cannot be ruled out.
        return bool(effective_ns and effective_ns in self.target_namespaces)


def _kubectl_get_json(
    args: list[str],
    *,
    description: str,
    allow_not_found: bool = False,
) -> dict[str, Any] | None:
    result = run_kubectl([*args, "-o", "json"])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if allow_not_found and "NotFound" in detail:
            return None
        raise MaintenanceError(
            f"could not inspect {description}: {detail or f'exit {result.returncode}'}"
        )
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise MaintenanceError(
            f"kubectl returned invalid JSON while inspecting {description}: {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise MaintenanceError(f"kubectl returned unexpected payload for {description}")
    return parsed


def _collect_volume_claims(spec: dict[str, Any], namespace: str, index: OwnershipIndex) -> None:
    for volume in spec.get("volumes") or []:
        if not isinstance(volume, dict):
            continue
        claim = (volume.get("persistentVolumeClaim") or {}).get("claimName")
        if isinstance(claim, str) and claim:
            index.pvcs.add((namespace, claim))
            index.objects.add((namespace, claim))


def _owner_refs(meta: dict[str, Any]) -> list[tuple[str, str]]:
    refs: list[tuple[str, str]] = []
    for owner in meta.get("ownerReferences") or []:
        if isinstance(owner, dict) and owner.get("kind") and owner.get("name"):
            refs.append((str(owner["kind"]), str(owner["name"])))
    return refs


def _labels_match_selector(
    pod_labels: dict[str, Any], selector: dict[str, Any]
) -> bool:
    return bool(selector) and all(
        pod_labels.get(key) == expected for key, expected in selector.items()
    )


def build_kustomization_ownership(
    kustomizations: Iterable[str],
    *,
    allow_missing_kustomizations: bool = False,
) -> OwnershipIndex:
    """Resolve target namespaces, inventory objects, Helm workloads, claims, and Pods."""
    index = OwnershipIndex()
    helmreleases: list[tuple[str, str]] = []
    namespaces_to_inspect: set[str] = set()

    for ks_name in sorted(set(kustomizations)):
        index.objects.add(("flux-system", ks_name))
        if ks_name in _UMBRELLA_KUSTOMIZATIONS:
            continue
        ks = _kubectl_get_json(
            ["-n", "flux-system", "get", "kustomization.kustomize.toolkit.fluxcd.io", ks_name],
            description=f"Kustomization flux-system/{ks_name}",
            allow_not_found=allow_missing_kustomizations,
        )
        if ks is None:
            continue
        ks_target_ns = str((ks.get("spec") or {}).get("targetNamespace") or "").strip()
        if ks_target_ns:
            index.target_namespaces.add(ks_target_ns)
        entries = ((ks.get("status") or {}).get("inventory") or {}).get("entries") or []
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            parsed = parse_inventory_id(str(entry["id"]))
            if parsed is None:
                continue
            res_ns, res_name, res_group, res_kind = parsed
            if not res_ns:
                index.cluster_objects.add(res_name)
                index.cluster_inventory_objects.add((res_kind, res_name))
                if res_group == "" and res_kind == "Namespace":
                    index.target_namespaces.add(res_name)
            eff_ns = res_ns or ks_target_ns
            if not eff_ns:
                continue
            index.objects.add((eff_ns, res_name))
            index.inventory_objects.add((eff_ns, res_kind, res_name))
            if res_ns:
                index.target_namespaces.add(res_ns)
            namespaces_to_inspect.add(eff_ns)

            if res_group == "apps" and res_kind == "Deployment":
                index.deployments.add((eff_ns, res_name))
                namespaces_to_inspect.add(eff_ns)
            elif res_group == "apps" and res_kind == "StatefulSet":
                index.statefulsets.add((eff_ns, res_name))
                namespaces_to_inspect.add(eff_ns)
            elif res_group == "apps" and res_kind == "DaemonSet":
                index.daemonsets.add((eff_ns, res_name))
                namespaces_to_inspect.add(eff_ns)
            elif res_group == "batch" and res_kind == "Job":
                index.jobs.add((eff_ns, res_name))
                namespaces_to_inspect.add(eff_ns)
            elif res_group == "batch" and res_kind == "CronJob":
                index.cronjobs.add((eff_ns, res_name))
                namespaces_to_inspect.add(eff_ns)
            elif res_group == "" and res_kind == "PersistentVolumeClaim":
                index.pvcs.add((eff_ns, res_name))
            elif res_group == "" and res_kind == "Pod":
                index.pods.add((eff_ns, res_name))
            elif res_group == "helm.toolkit.fluxcd.io" and res_kind == "HelmRelease":
                helmreleases.append((eff_ns, res_name))
            elif res_group == "postgresql.cnpg.io" and res_kind == "Cluster":
                index.cnpg_clusters.add((eff_ns, res_name))
                namespaces_to_inspect.add(eff_ns)
            elif res_group == "postgresql.cnpg.io" and res_kind == "Pooler":
                index.deployments.add((eff_ns, res_name))
                namespaces_to_inspect.add(eff_ns)
            elif res_group == "dragonflydb.io" and res_kind == "Dragonfly":
                index.statefulsets.add((eff_ns, res_name))
                namespaces_to_inspect.add(eff_ns)
            elif res_group == "rabbitmq.com" and res_kind == "RabbitmqCluster":
                index.statefulsets.add((eff_ns, f"{res_name}-server"))
                namespaces_to_inspect.add(eff_ns)

    owned_helm_by_ns: dict[str, list[tuple[str, str, str]]] = {}
    for hr_ns, hr_name in helmreleases:
        hr = _kubectl_get_json(
            ["-n", hr_ns, "get", "helmrelease.helm.toolkit.fluxcd.io", hr_name],
            description=f"HelmRelease {hr_ns}/{hr_name}",
            allow_not_found=allow_missing_kustomizations,
        )
        if hr is not None:
            spec = hr.get("spec") or {}
            release_name = str(spec.get("releaseName") or hr_name)
            target_ns = str(spec.get("targetNamespace") or hr_ns)
        else:
            release_name = hr_name
            target_ns = hr_ns
        index.target_namespaces.add(target_ns)
        index.objects.add((target_ns, release_name))
        namespaces_to_inspect.add(target_ns)
        owned_helm_by_ns.setdefault(target_ns, []).append((hr_ns, hr_name, release_name))

    for ns in sorted(namespaces_to_inspect):
        listing = _kubectl_get_json(
            ["-n", ns, "get", _WORKLOAD_KINDS_ARG],
            description=f"workloads in namespace {ns}",
            allow_not_found=allow_missing_kustomizations,
        )
        if listing is None:
            continue
        items = [item for item in (listing.get("items") or []) if isinstance(item, dict)]
        helm_entries = owned_helm_by_ns.get(ns, [])

        def matches_helm(meta: dict[str, Any]) -> bool:
            annotations = meta.get("annotations") or {}
            labels = meta.get("labels") or {}
            for hr_ns, hr_name, release_name in helm_entries:
                if (
                    annotations.get("meta.helm.sh/release-name") == release_name
                    and annotations.get("meta.helm.sh/release-namespace") in {None, "", ns}
                ):
                    return True
                if (
                    labels.get("helm.toolkit.fluxcd.io/name") == hr_name
                    and labels.get("helm.toolkit.fluxcd.io/namespace") in {None, "", hr_ns}
                ):
                    return True
                if labels.get("app.kubernetes.io/instance") == release_name:
                    return True
            return False

        def owned_by_inventory(meta: dict[str, Any]) -> bool:
            return any(
                (ns, owner_kind, owner_name) in index.inventory_objects
                or (owner_kind, owner_name) in index.cluster_inventory_objects
                for owner_kind, owner_name in _owner_refs(meta)
            )

        by_kind: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            kind = str(item.get("kind") or "")
            if kind:
                by_kind.setdefault(kind, []).append(item)

        pod_selectors: list[dict[str, Any]] = []
        cnpg_names_in_ns = {name for c_ns, name in index.cnpg_clusters if c_ns == ns}

        # Pass 1: Top-level workloads and direct/Helm/CR-managed PVCs.
        for dep in by_kind.get("Deployment", []):
            meta = dep.get("metadata") or {}
            name = str(meta.get("name") or "")
            if not name:
                continue
            if (ns, name) in index.deployments or matches_helm(meta) or owned_by_inventory(meta):
                index.deployments.add((ns, name))
                index.objects.add((ns, name))
                spec = dep.get("spec") or {}
                selector = (spec.get("selector") or {}).get("matchLabels") or {}
                if isinstance(selector, dict) and selector:
                    pod_selectors.append(selector)
                _collect_volume_claims((spec.get("template") or {}).get("spec") or {}, ns, index)

        for sts in by_kind.get("StatefulSet", []):
            meta = sts.get("metadata") or {}
            name = str(meta.get("name") or "")
            if not name:
                continue
            if (ns, name) in index.statefulsets or matches_helm(meta) or owned_by_inventory(meta):
                index.statefulsets.add((ns, name))
                index.objects.add((ns, name))
                spec = sts.get("spec") or {}
                selector = (spec.get("selector") or {}).get("matchLabels") or {}
                if isinstance(selector, dict) and selector:
                    pod_selectors.append(selector)
                for vct in spec.get("volumeClaimTemplates") or []:
                    if isinstance(vct, dict):
                        vct_name = str((vct.get("metadata") or {}).get("name") or "")
                        if vct_name:
                            index.sts_claim_templates.add((ns, name, vct_name))
                _collect_volume_claims((spec.get("template") or {}).get("spec") or {}, ns, index)

        for ds in by_kind.get("DaemonSet", []):
            meta = ds.get("metadata") or {}
            name = str(meta.get("name") or "")
            if not name:
                continue
            if (ns, name) in index.daemonsets or matches_helm(meta) or owned_by_inventory(meta):
                index.daemonsets.add((ns, name))
                index.objects.add((ns, name))
                spec = ds.get("spec") or {}
                selector = (spec.get("selector") or {}).get("matchLabels") or {}
                if isinstance(selector, dict) and selector:
                    pod_selectors.append(selector)
                _collect_volume_claims((spec.get("template") or {}).get("spec") or {}, ns, index)

        for cj in by_kind.get("CronJob", []):
            meta = cj.get("metadata") or {}
            name = str(meta.get("name") or "")
            if not name:
                continue
            if (ns, name) in index.cronjobs or matches_helm(meta) or owned_by_inventory(meta):
                index.cronjobs.add((ns, name))
                index.objects.add((ns, name))

        for job in by_kind.get("Job", []):
            meta = job.get("metadata") or {}
            name = str(meta.get("name") or "")
            if not name:
                continue
            owned_by_cj = any(
                kind == "CronJob" and (ns, owner_name) in index.cronjobs
                for kind, owner_name in _owner_refs(meta)
            )
            if (
                (ns, name) in index.jobs
                or matches_helm(meta)
                or owned_by_inventory(meta)
                or owned_by_cj
            ):
                index.jobs.add((ns, name))
                index.objects.add((ns, name))
                spec = job.get("spec") or {}
                _collect_volume_claims((spec.get("template") or {}).get("spec") or {}, ns, index)

        for pvc in by_kind.get("PersistentVolumeClaim", []):
            meta = pvc.get("metadata") or {}
            name = str(meta.get("name") or "")
            if not name:
                continue
            labels = meta.get("labels") or {}
            owned_by_workload = any(
                (kind == "StatefulSet" and (ns, owner_name) in index.statefulsets)
                or (kind == "Cluster" and (ns, owner_name) in index.cnpg_clusters)
                for kind, owner_name in _owner_refs(meta)
            )
            if (
                (ns, name) in index.pvcs
                or matches_helm(meta)
                or owned_by_inventory(meta)
                or owned_by_workload
                or labels.get("cnpg.io/cluster") in cnpg_names_in_ns
            ):
                index.pvcs.add((ns, name))
                index.objects.add((ns, name))

        # Pass 2: ReplicaSets owned by owned Deployments, CRs, or HelmReleases.
        for rs in by_kind.get("ReplicaSet", []):
            meta = rs.get("metadata") or {}
            name = str(meta.get("name") or "")
            if not name:
                continue
            owned_by_dep = any(
                kind == "Deployment" and (ns, owner_name) in index.deployments
                for kind, owner_name in _owner_refs(meta)
            )
            if (
                (ns, name) in index.replicasets
                or matches_helm(meta)
                or owned_by_inventory(meta)
                or owned_by_dep
            ):
                index.replicasets.add((ns, name))
                index.objects.add((ns, name))

        # Pass 3: Pods owned by any owned workload, CR, ReplicaSet, Job, HelmRelease, or selector.
        job_names_in_ns = {name for j_ns, name in index.jobs if j_ns == ns}
        for pod in by_kind.get("Pod", []):
            meta = pod.get("metadata") or {}
            name = str(meta.get("name") or "")
            if not name:
                continue
            labels = meta.get("labels") or {}
            owned_by_ref = any(
                (kind == "ReplicaSet" and (ns, owner_name) in index.replicasets)
                or (kind == "StatefulSet" and (ns, owner_name) in index.statefulsets)
                or (kind == "DaemonSet" and (ns, owner_name) in index.daemonsets)
                or (kind == "Job" and (ns, owner_name) in index.jobs)
                or (kind == "Deployment" and (ns, owner_name) in index.deployments)
                or (kind == "Cluster" and (ns, owner_name) in index.cnpg_clusters)
                for kind, owner_name in _owner_refs(meta)
            )
            matched_selector = any(
                _labels_match_selector(labels, selector) for selector in pod_selectors
            )
            if (
                (ns, name) in index.pods
                or matches_helm(meta)
                or owned_by_inventory(meta)
                or owned_by_ref
                or matched_selector
                or labels.get("cnpg.io/cluster") in cnpg_names_in_ns
                or labels.get("job-name") in job_names_in_ns
            ):
                index.pods.add((ns, name))
                index.objects.add((ns, name))
                _collect_volume_claims(pod.get("spec") or {}, ns, index)

    return index
