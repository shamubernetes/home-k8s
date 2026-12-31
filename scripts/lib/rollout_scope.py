"""Shared change classification, Flux target discovery, and maintenance scoping.

Standard-library-only helper used by scripts/verify-rollout, scripts/reconcile-app,
and scripts/pr-deliver so classification and maintenance scope logic stay in one place.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Iterable, Mapping

# Ordinary workload categories whose updates are namespace-confined unless they
# touch destructive storage/backup/pruning contracts. Matches fast-update-runner.cjs.
WORKLOAD_CATEGORIES: frozenset[str] = frozenset({
    "arrs",
    "games",
    "home-assistant",
    "iot",
    "media",
    "services",
    "tools",
})

ALWAYS_PROTECTED_NAMESPACES: frozenset[str] = frozenset({
    "default",
    "flux-system",
    "kube-system",
})

# Flux Kustomizations whose rollouts can destabilize unrelated workloads across
# the cluster and therefore must never overlap with any other maintenance window.
EXCLUSIVE_KUSTOMIZATIONS: frozenset[str] = frozenset({
    "cilium",
    "cilium-config",
    "cloudnative-pg",
    "cloudnative-pg-cluster",
    "cloudnative-pg-plugin",
    "cluster",
    "flux-instance",
    "flux-operator",
    "rook-ceph",
    "rook-ceph-cluster",
    "rook-ceph-csi",
})


def is_exclusive_kustomizations(kustomizations: Iterable[str]) -> bool:
    """Return True when any target Kustomization requires an exclusive window."""
    return any(name in EXCLUSIVE_KUSTOMIZATIONS for name in kustomizations)


def kustomizations_conflict(
    left: Iterable[str] | None,
    right: Iterable[str] | None,
) -> bool:
    """Return True when two Kustomization target sets cannot hold concurrent windows."""
    if not left or not right:
        return True
    left_set = set(left)
    right_set = set(right)
    if is_exclusive_kustomizations(left_set) or is_exclusive_kustomizations(right_set):
        return True
    return bool(left_set & right_set)

CLUSTER_WIDE_LIVE_PREFIXES: tuple[str, ...] = (
    "kubernetes/bootstrap/",
    "kubernetes/components/",
    "kubernetes/flux/",
    "kubernetes/templates/",
)

_SHARED_KUSTOMIZE_PREFIXES: tuple[str, ...] = (
    "kubernetes/components/",
    "kubernetes/templates/",
)

_KUSTOMIZATION_FILENAMES: tuple[str, ...] = (
    "kustomization.yaml",
    "kustomization.yml",
    "Kustomization",
)

DESTRUCTIVE_KINDS: frozenset[str] = frozenset({
    "BackupPolicy",
    "Database",
    "MariaDB",
    "ObjectBucketClaim",
    "PersistentVolumeClaim",
    "ReplicationSource",
})

_APP_PATH_RE = re.compile(r"^kubernetes/apps/([a-z0-9-]+)/([a-z0-9-]+)(?:/|$)")
_CATEGORY_PATH_RE = re.compile(r"^kubernetes/apps/([a-z0-9-]+)/([^/]+)$")
_KS_PATH_CATEGORY_RE = re.compile(r"^\.?/?kubernetes/apps/([a-z0-9-]+)/")
_PRUNE_DISABLED_REMOVED_RE = re.compile(
    r"^-\s*kustomize\.toolkit\.fluxcd\.io/prune:\s*[\"']?disabled[\"']?\s*$"
)
_REMOVED_KIND_RE = re.compile(r"^-\s*kind:\s*([A-Za-z0-9]+)\s*$")
_GIT_SHA_RE = re.compile(r"(?:^|:)([0-9a-f]{40})$")


class ScopeError(RuntimeError):
    """Raised when a maintenance scope or Flux target cannot be resolved safely."""


@dataclass(frozen=True)
class ChangeClassification:
    live_files: tuple[str, ...]
    talos_files: tuple[str, ...]
    cluster_wide_files: tuple[str, ...]
    non_live_files: tuple[str, ...]
    workload_apps: tuple[tuple[str, str], ...]
    platform_apps: tuple[tuple[str, str], ...]
    high_risk_reasons: tuple[str, ...]

    @property
    def is_live(self) -> bool:
        return bool(self.live_files)

    @property
    def requires_approval(self) -> bool:
        return bool(self.high_risk_reasons)

    @property
    def is_namespace_scoped(self) -> bool:
        return (
            self.is_live
            and not self.cluster_wide_files
            and not self.platform_apps
            and bool(self.workload_apps)
        )


@dataclass(frozen=True)
class KustomizationTarget:
    name: str
    namespace: str = "flux-system"
    target_namespace: str = ""
    path: str = ""
    depends_on: tuple[str, ...] = field(default_factory=tuple)
    category: str = ""
    deleted: bool = False


@dataclass(frozen=True)
class ArtifactGeneratorTarget:
    name: str
    namespace: str = "flux-system"


def normalize_rel_path(path: str) -> str:
    value = path.strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value.rstrip("/")


def resolve_kubeconfig(env: Mapping[str, str] | None = None) -> str | None:
    """Resolve an explicit single-file kubeconfig path from the environment.

    Prefers MAINTENANCE_KUBECONFIG (which Mise does not overwrite in linked
    worktrees), then falls back to a single-file KUBECONFIG when it points to
    an existing regular file.
    """
    source = os.environ if env is None else env
    maint_kc = (source.get("MAINTENANCE_KUBECONFIG") or "").strip()
    if maint_kc and os.pathsep not in maint_kc:
        return str(Path(maint_kc).expanduser())
    raw_kc = (source.get("KUBECONFIG") or "").strip()
    if raw_kc and os.pathsep not in raw_kc:
        expanded = Path(raw_kc).expanduser()
        if expanded.is_file():
            return str(expanded)
    return None


def kubectl_kubeconfig_args(env: Mapping[str, str] | None = None) -> list[str]:
    """Return ['--kubeconfig', path] when an explicit single-file kubeconfig is available."""
    kubeconfig = resolve_kubeconfig(env)
    return ["--kubeconfig", kubeconfig] if kubeconfig else []


def extract_git_sha(revision: str | None) -> str | None:
    if not revision:
        return None
    match = _GIT_SHA_RE.search(revision.strip())
    return match.group(1) if match else None


def parse_inventory_id(entry_id: str) -> tuple[str, str, str, str] | None:
    """Parse Flux Kustomization inventory ID '<namespace>_<name>_<group>_<kind>'."""
    parts = entry_id.split("_")
    if len(parts) != 4:
        return None
    namespace, name, group, kind = parts
    if not name or not kind:
        return None
    return namespace, name, group, kind


def detect_destructive_diff_reasons(diff_text: str) -> list[str]:
    """Inspect unified diff lines for high-risk storage, backup, or pruning removals."""
    reasons: list[str] = []
    current_file = ""
    seen: set[str] = set()

    def add(reason: str) -> None:
        if reason not in seen:
            seen.add(reason)
            reasons.append(reason)

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            current_file = normalize_rel_path(parts[2][2:]) if len(parts) >= 3 and parts[2].startswith("a/") else ""
            continue
        if not current_file.startswith("kubernetes/"):
            continue
        if _PRUNE_DISABLED_REMOVED_RE.match(line):
            add(f"removes Flux prune protection in {current_file}")
            continue
        kind_match = _REMOVED_KIND_RE.match(line)
        if kind_match and kind_match.group(1) in DESTRUCTIVE_KINDS:
            add(f"removes stateful/backup resource kind {kind_match.group(1)} in {current_file}")
    return reasons


def classify_changed_files(
    files: Iterable[str],
    *,
    diff_text: str | None = None,
) -> ChangeClassification:
    """Classify changed paths for Flux rollout scope and destructive approval gates.

    Non-destructive GitOps changes across both workload and platform categories
    are pre-authorized for unattended delivery; only destructive storage, backup,
    or prune-protection removals populate high_risk_reasons / requires_approval.
    """
    normalized = sorted({normalize_rel_path(p) for p in files if normalize_rel_path(p)})
    live_files: list[str] = []
    talos_files: list[str] = []
    cluster_wide_files: list[str] = []
    non_live_files: list[str] = []
    workload_apps: set[tuple[str, str]] = set()
    platform_apps: set[tuple[str, str]] = set()
    high_risk_reasons: list[str] = []
    seen_reasons: set[str] = set()

    def add_reason(reason: str) -> None:
        if reason not in seen_reasons:
            seen_reasons.add(reason)
            high_risk_reasons.append(reason)

    for path in normalized:
        if path.startswith("talos/"):
            # Merging talos/ files updates Git desired state; Flux does not apply
            # Talos machine configs (live node applies happen separately via task talos:apply).
            talos_files.append(path)
            non_live_files.append(path)
            continue

        if not path.startswith("kubernetes/"):
            non_live_files.append(path)
            continue

        live_files.append(path)

        if any(path.startswith(prefix) for prefix in CLUSTER_WIDE_LIVE_PREFIXES):
            cluster_wide_files.append(path)
            continue

        if path == "kubernetes/apps/kustomization.yaml":
            cluster_wide_files.append(path)
            continue

        cat_match = _CATEGORY_PATH_RE.match(path)
        if cat_match and cat_match.group(2).endswith((".yaml", ".yml")):
            category, filename = cat_match.group(1), cat_match.group(2)
            if filename == "namespace.yaml" or category not in WORKLOAD_CATEGORIES:
                cluster_wide_files.append(path)
            continue

        app_match = _APP_PATH_RE.match(path)
        if app_match:
            category, app = app_match.group(1), app_match.group(2)
            if category in WORKLOAD_CATEGORIES:
                workload_apps.add((category, app))
            else:
                platform_apps.add((category, app))
            continue

        # Any unrecognized file under kubernetes/ runs under cluster-wide maintenance.
        cluster_wide_files.append(path)

    if diff_text:
        for reason in detect_destructive_diff_reasons(diff_text):
            add_reason(reason)

    return ChangeClassification(
        live_files=tuple(live_files),
        talos_files=tuple(talos_files),
        cluster_wide_files=tuple(cluster_wide_files),
        non_live_files=tuple(non_live_files),
        workload_apps=tuple(sorted(workload_apps)),
        platform_apps=tuple(sorted(platform_apps)),
        high_risk_reasons=tuple(high_risk_reasons),
    )


def load_yaml_documents(path: Path, *, yq_bin: str = "yq") -> list[dict[str, Any]]:
    result = subprocess.run(
        [yq_bin, "-o=json", "-I=0", ".", str(path)],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ScopeError(f"failed to parse YAML {path}: {result.stderr.strip()}")
    docs: list[dict[str, Any]] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            docs.append(parsed)
    return docs


def _default_ks_namespace(repo_root: Path | None, *, yq_bin: str = "yq") -> str:
    if repo_root is not None:
        settings = repo_root / "kubernetes" / "flux" / "vars" / "cluster-settings.yaml"
        if settings.is_file():
            for doc in load_yaml_documents(settings, yq_bin=yq_bin):
                value = str((doc.get("data") or {}).get("KS_NAMESPACE") or "").strip()
                if value:
                    return value
    return "flux-system"


def parse_ks_file(
    ks_file: Path,
    *,
    category: str = "",
    default_namespace: str = "flux-system",
    yq_bin: str = "yq",
) -> list[KustomizationTarget]:
    targets: list[KustomizationTarget] = []
    for doc in load_yaml_documents(ks_file, yq_bin=yq_bin):
        if doc.get("kind") != "Kustomization":
            continue
        api_version = str(doc.get("apiVersion") or "")
        if not api_version.startswith("kustomize.toolkit.fluxcd.io/"):
            continue
        metadata = doc.get("metadata") or {}
        spec = doc.get("spec") or {}
        name = str(metadata.get("name") or "").strip()
        if not name:
            continue
        raw_namespace = str(metadata.get("namespace") or "").strip()
        if not raw_namespace or raw_namespace == "${KS_NAMESPACE}":
            namespace = default_namespace
        else:
            namespace = raw_namespace
        target_namespace = str(spec.get("targetNamespace") or "").strip()
        spec_path = normalize_rel_path(str(spec.get("path") or ""))
        depends = tuple(
            str(dep.get("name")).strip()
            for dep in (spec.get("dependsOn") or [])
            if isinstance(dep, dict) and dep.get("name")
        )
        inferred_cat = category
        if not inferred_cat and spec_path:
            match = _KS_PATH_CATEGORY_RE.match(spec_path)
            if match:
                inferred_cat = match.group(1)
        targets.append(
            KustomizationTarget(
                name=name,
                namespace=namespace,
                target_namespace=target_namespace,
                path=spec_path,
                depends_on=depends,
                category=inferred_cat,
            )
        )
    return targets


def _find_kustomization_file(directory: Path) -> Path | None:
    for filename in _KUSTOMIZATION_FILENAMES:
        candidate = directory / filename
        if candidate.is_file():
            return candidate
    return None


def _direct_kustomization_refs(
    directory: Path,
    resolved_root: Path,
    *,
    yq_bin: str = "yq",
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    kustomization_file = _find_kustomization_file(directory)
    if kustomization_file is None:
        return (), ()

    dir_refs: set[str] = set()
    file_refs: set[str] = set()
    for doc in load_yaml_documents(kustomization_file, yq_bin=yq_bin):
        for field_name in ("resources", "components", "bases"):
            entries = doc.get(field_name)
            if not isinstance(entries, list):
                continue
            for raw_entry in entries:
                if not isinstance(raw_entry, str):
                    continue
                ref = raw_entry.strip()
                if not ref or "://" in ref or "?" in ref or Path(ref).is_absolute():
                    continue
                candidate = (directory / ref).resolve()
                try:
                    rel = normalize_rel_path(candidate.relative_to(resolved_root).as_posix())
                except ValueError:
                    continue
                if not rel:
                    continue
                if candidate.is_dir():
                    dir_refs.add(rel)
                else:
                    file_refs.add(rel)

    return tuple(sorted(dir_refs)), tuple(sorted(file_refs))


def _collect_transitive_refs(
    start_rel: str,
    resolved_root: Path,
    *,
    direct_cache: dict[str, tuple[tuple[str, ...], tuple[str, ...]]],
    yq_bin: str = "yq",
) -> tuple[set[str], set[str]]:
    start = normalize_rel_path(start_rel)
    if not start:
        return set(), set()

    visited_dirs: set[str] = set()
    ref_dirs: set[str] = set()
    ref_files: set[str] = set()
    stack: list[str] = [start]

    while stack:
        current = stack.pop()
        if current in visited_dirs:
            continue
        visited_dirs.add(current)
        current_dir = (resolved_root / current).resolve()
        try:
            resolved_rel = normalize_rel_path(current_dir.relative_to(resolved_root).as_posix())
        except ValueError:
            continue
        if not current_dir.is_dir():
            continue
        if resolved_rel:
            ref_dirs.add(resolved_rel)
        if resolved_rel not in direct_cache:
            direct_cache[resolved_rel] = _direct_kustomization_refs(
                current_dir,
                resolved_root,
                yq_bin=yq_bin,
            )
        dir_refs, file_refs = direct_cache[resolved_rel]
        ref_files.update(file_refs)
        for child_dir in dir_refs:
            ref_dirs.add(child_dir)
            if child_dir not in visited_dirs:
                stack.append(child_dir)

    return ref_dirs, ref_files


def _matches_shared_paths(
    shared_paths: Iterable[str],
    ref_dirs: set[str],
    ref_files: set[str],
) -> bool:
    for shared_path in shared_paths:
        if shared_path in ref_files:
            return True
        for ref_dir in ref_dirs:
            if shared_path == ref_dir or shared_path.startswith(ref_dir + "/"):
                return True
    return False


def _discover_shared_consumers(
    shared_paths: list[str],
    repo_root: Path,
    *,
    default_ks_namespace: str,
    yq_bin: str = "yq",
) -> list[KustomizationTarget]:
    apps_root = repo_root / "kubernetes" / "apps"
    if not apps_root.is_dir():
        return []

    resolved_root = repo_root.resolve()
    direct_cache: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    consumers: list[KustomizationTarget] = []

    for ks_file in sorted(apps_root.rglob("*ks.yaml")):
        if ks_file.name != "ks.yaml" and not ks_file.name.endswith("-ks.yaml"):
            continue
        rel_parts = ks_file.relative_to(apps_root).parts
        category = rel_parts[0] if len(rel_parts) >= 2 else ""
        for target in parse_ks_file(
            ks_file,
            category=category,
            default_namespace=default_ks_namespace,
            yq_bin=yq_bin,
        ):
            if not target.path:
                continue
            ref_dirs, ref_files = _collect_transitive_refs(
                target.path,
                resolved_root,
                direct_cache=direct_cache,
                yq_bin=yq_bin,
            )
            if _matches_shared_paths(shared_paths, ref_dirs, ref_files):
                consumers.append(target)

    return consumers


def discover_artifact_generator_targets(
    changed_files: Iterable[str],
    repo_root: Path,
    *,
    yq_bin: str = "yq",
) -> list[ArtifactGeneratorTarget]:
    """Return Flux ArtifactGenerator resources declared in changed manifests."""
    default_ks_namespace = _default_ks_namespace(repo_root, yq_bin=yq_bin)
    targets_by_key: dict[tuple[str, str], ArtifactGeneratorTarget] = {}
    for raw_path in sorted({normalize_rel_path(p) for p in changed_files if normalize_rel_path(p)}):
        if not raw_path.startswith("kubernetes/") or not raw_path.endswith((".yaml", ".yml")):
            continue
        candidate = repo_root / raw_path
        if not candidate.is_file():
            continue
        for doc in load_yaml_documents(candidate, yq_bin=yq_bin):
            if doc.get("kind") != "ArtifactGenerator":
                continue
            api_version = str(doc.get("apiVersion") or "")
            if not api_version.startswith("source.extensions.fluxcd.io/"):
                continue
            metadata = doc.get("metadata") or {}
            name = str(metadata.get("name") or "").strip()
            if not name:
                continue
            raw_namespace = str(metadata.get("namespace") or "").strip()
            namespace = (
                default_ks_namespace
                if not raw_namespace or raw_namespace == "${KS_NAMESPACE}"
                else raw_namespace
            )
            key = (namespace, name)
            targets_by_key[key] = ArtifactGeneratorTarget(name=name, namespace=namespace)
    return [targets_by_key[key] for key in sorted(targets_by_key)]


def discover_kustomization_targets(
    changed_files: Iterable[str],
    repo_root: Path,
    *,
    explicit_apps: Iterable[str] = (),
    yq_bin: str = "yq",
) -> list[KustomizationTarget]:
    """Map changed repo files and explicit <category>/<app> args to Flux Kustomizations."""
    targets_by_key: dict[tuple[str, str], KustomizationTarget] = {}
    normalized_files = sorted({normalize_rel_path(p) for p in changed_files if normalize_rel_path(p)})
    default_ks_namespace = _default_ks_namespace(repo_root, yq_bin=yq_bin)

    def add_target(target: KustomizationTarget) -> None:
        key = (target.namespace, target.name)
        if key not in targets_by_key:
            targets_by_key[key] = target

    # Explicit apps first (e.g., from scripts/reconcile-app or --app)
    for raw_app in explicit_apps:
        cleaned = normalize_rel_path(raw_app)
        if cleaned.startswith("kubernetes/apps/"):
            cleaned = cleaned[len("kubernetes/apps/"):]
        if cleaned.endswith("/app"):
            cleaned = cleaned[:-4]
        parts = cleaned.split("/")
        if len(parts) < 2:
            raise ScopeError(f"invalid app target {raw_app!r}; expected <category>/<app>")
        category, app = parts[0], parts[1]
        app_root = repo_root / "kubernetes" / "apps" / category / app
        ks_files = sorted(app_root.glob("*ks.yaml"))
        if not ks_files:
            raise ScopeError(f"missing ks.yaml for {category}/{app}")
        for ks_file in ks_files:
            for target in parse_ks_file(
                ks_file,
                category=category,
                default_namespace=default_ks_namespace,
                yq_bin=yq_bin,
            ):
                add_target(target)

    need_cluster_apps = False
    need_cluster = False
    shared_paths: list[str] = []

    for path in normalized_files:
        if not path.startswith("kubernetes/"):
            continue
        if path.startswith("kubernetes/flux/"):
            need_cluster = True
            need_cluster_apps = True
            continue
        if path.startswith(_SHARED_KUSTOMIZE_PREFIXES):
            need_cluster_apps = True
            shared_paths.append(path)
            continue
        if path.startswith("kubernetes/bootstrap/"):
            need_cluster_apps = True
            continue
        if path == "kubernetes/apps/kustomization.yaml":
            need_cluster_apps = True
            continue

        cat_file_match = _CATEGORY_PATH_RE.match(path)
        if cat_file_match and cat_file_match.group(2).endswith((".yaml", ".yml")):
            need_cluster_apps = True
            continue

        app_match = _APP_PATH_RE.match(path)
        if not app_match:
            need_cluster_apps = True
            continue

        category, app = app_match.group(1), app_match.group(2)
        app_root = repo_root / "kubernetes" / "apps" / category / app
        ks_files = sorted(app_root.glob("*ks.yaml")) if app_root.is_dir() else []
        if not ks_files:
            # App or ks.yaml was deleted; verify cluster-apps converges to prune it.
            need_cluster_apps = True
            continue

        matched_any = False
        for ks_file in ks_files:
            rel_ks = normalize_rel_path(ks_file.relative_to(repo_root).as_posix())
            ks_targets = parse_ks_file(
                ks_file,
                category=category,
                default_namespace=default_ks_namespace,
                yq_bin=yq_bin,
            )
            for target in ks_targets:
                if path == rel_ks:
                    add_target(target)
                    matched_any = True
                elif target.path and (path == target.path or path.startswith(target.path + "/")):
                    add_target(target)
                    matched_any = True
        if not matched_any:
            # Fallback: include all Kustomizations in that app directory if file sits alongside ks.yaml.
            for ks_file in ks_files:
                for target in parse_ks_file(
                    ks_file,
                    category=category,
                    default_namespace=default_ks_namespace,
                    yq_bin=yq_bin,
                ):
                    add_target(target)

    if shared_paths:
        for consumer in _discover_shared_consumers(
            shared_paths,
            repo_root,
            default_ks_namespace=default_ks_namespace,
            yq_bin=yq_bin,
        ):
            add_target(consumer)

    if need_cluster:
        add_target(KustomizationTarget(
            name="cluster",
            namespace="flux-system",
            target_namespace="flux-system",
            path="kubernetes/flux",
        ))
    if need_cluster_apps:
        add_target(KustomizationTarget(
            name="cluster-apps",
            namespace="flux-system",
            target_namespace="flux-system",
            path="kubernetes/apps",
        ))

    # Topologically order targets so umbrella/prereq Kustomizations come before dependents.
    ordered: list[KustomizationTarget] = []
    visited: set[tuple[str, str]] = set()
    by_name = {t.name: t for t in targets_by_key.values()}

    def visit(target: KustomizationTarget) -> None:
        key = (target.namespace, target.name)
        if key in visited:
            return
        visited.add(key)
        if target.name != "cluster" and "cluster" in by_name:
            visit(by_name["cluster"])
        if target.name not in {"cluster", "cluster-apps"} and "cluster-apps" in by_name:
            visit(by_name["cluster-apps"])
        for dep_name in target.depends_on:
            dep = by_name.get(dep_name)
            if dep is not None:
                visit(dep)
        ordered.append(target)

    for key in sorted(targets_by_key):
        visit(targets_by_key[key])

    return ordered


def _kustomization_namespaces(ks: dict[str, Any]) -> list[str]:
    spec = ks.get("spec") or {}
    found: list[str] = []
    target_ns = spec.get("targetNamespace")
    if isinstance(target_ns, str) and target_ns:
        found.append(target_ns)
    for check in spec.get("healthChecks") or []:
        if isinstance(check, dict):
            ns = check.get("namespace")
            if isinstance(ns, str) and ns and ns not in found:
                found.append(ns)
    return found


def build_maintenance_scope(
    targets: Iterable[KustomizationTarget],
    live_kustomizations: Iterable[dict[str, Any]],
) -> dict[str, list[str]]:
    """Derive a structured cluster-maintenance --scope-file dict from live Flux graph.

    Only call this for namespace-confined workload changes. Platform/cluster-wide
    changes must omit --scope-file and run under a cluster-wide maintenance window.
    """
    target_list = list(targets)
    if not target_list:
        raise ScopeError("cannot build maintenance scope without Flux Kustomization targets")

    protected: set[str] = set(ALWAYS_PROTECTED_NAMESPACES)
    workload_ns: set[str] = set()
    by_name: dict[str, dict[str, Any]] = {}

    for ks in live_kustomizations:
        metadata = ks.get("metadata") or {}
        ns = metadata.get("namespace")
        name = metadata.get("name")
        if ns != "flux-system" or not isinstance(name, str) or not name:
            raise ScopeError(f"unsupported Flux Kustomization identity: {ns}/{name}")
        if name in by_name:
            raise ScopeError(f"duplicate Flux Kustomization: {name}")
        by_name[name] = ks
        spec_path = str((ks.get("spec") or {}).get("path") or "")
        match = _KS_PATH_CATEGORY_RE.match(spec_path)
        category = match.group(1) if match else ""
        dest = workload_ns if category in WORKLOAD_CATEGORIES else protected
        for item_ns in _kustomization_namespaces(ks):
            dest.add(item_ns)

    # Also register any brand-new targets not yet reconciled in the cluster.
    repo_by_name = {t.name: t for t in target_list}
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        visited.add(name)
        live = by_name.get(name)
        if live is not None:
            namespaces = _kustomization_namespaces(live)
            if not namespaces and name in {"cluster", "cluster-apps"}:
                namespaces = ["flux-system"]
            if not namespaces:
                raise ScopeError(f"unresolved Flux dependency scope (no namespace): {name}")
            protected.update(namespaces)
            for dep in (live.get("spec") or {}).get("dependsOn") or []:
                if not isinstance(dep, dict) or not dep.get("name"):
                    continue
                dep_ns = dep.get("namespace")
                if dep_ns and dep_ns != "flux-system":
                    raise ScopeError(f"unsupported cross-namespace dependency: {dep_ns}/{dep['name']}")
                visit(str(dep["name"]))
            return

        repo_target = repo_by_name.get(name)
        if repo_target is not None and repo_target.target_namespace:
            protected.add(repo_target.target_namespace)
            for dep_name in repo_target.depends_on:
                visit(dep_name)
            return

        raise ScopeError(f"unresolved Flux dependency scope: {name}")

    for target in target_list:
        visit(target.name)

    return {
        "namespaces": sorted(protected),
        "unrelatedNamespaces": sorted(workload_ns - protected),
    }
