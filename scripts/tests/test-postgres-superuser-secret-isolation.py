#!/usr/bin/env python3
"""Verify PostgreSQL superuser credentials stay isolated from runtime containers.

Guards the K8S-166 security contract:
1. No long-running container (or non-postgres-init initContainer) mounts a Secret
   whose ExternalSecret populates any *POSTGRES_SUPER_PASS* key.
2. Runtime app Secrets (including third-party Helm charts like firecrawl and
   operator workloads like grafana) exclude cloudnative-pg superuser extraction.
3. Cowtail does not use unfiltered dataFrom.extract without an allowlist.
4. SecretKeyRefs targeting split ExternalSecrets resolve to declared keys.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import unittest
from typing import Any

from lib.test_helpers import REPO_ROOT, load_yaml_docs

APPS_ROOT = REPO_ROOT / "kubernetes" / "apps"
_SUPER_KEY_RE = re.compile(r"POSTGRES_SUPER_PASS")
_FLUX_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^{}]*))?\}")
_SUPERUSER_ALLOWED_IMAGES = (
    "ghcr.io/home-operations/postgres-init",
)
# ExternalSecrets whose generated Secrets are consumed whole by third-party
# charts or operators outside app-template controllers.
_RUNTIME_SECRET_CONSUMERS: tuple[tuple[str, str], ...] = (
    ("observability", "grafana-secret"),
    ("tools", "firecrawl-secret"),
)


@dataclass(frozen=True)
class ExternalSecretSpec:
    path: str
    namespace: str
    name: str
    target_secret: str
    declared_keys: frozenset[str]
    has_unfiltered_extract: bool
    extract_keys: frozenset[str]
    exposes_superuser: bool


def _substitute_vars(text: str, variables: dict[str, str]) -> str:
    def _replace(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        if name in variables:
            return variables[name]
        if default is not None:
            return default
        return match.group(0)

    return _FLUX_VAR_RE.sub(_replace, text)


def _discover_app_contexts(apps_root: Path) -> dict[Path, tuple[str, dict[str, str]]]:
    """Map each Kustomization spec.path directory to (targetNamespace, substitutions)."""
    contexts: dict[Path, tuple[str, dict[str, str]]] = {}
    for ks_file in sorted(apps_root.rglob("*ks.yaml")):
        for doc in load_yaml_docs(ks_file):
            if not isinstance(doc, dict) or doc.get("kind") != "Kustomization":
                continue
            spec = doc.get("spec") or {}
            rel_path = str(spec.get("path") or "").lstrip("./").rstrip("/")
            if not rel_path:
                continue
            target_dir = (REPO_ROOT / rel_path).resolve()
            ns = str(spec.get("targetNamespace") or "").strip()
            subs = {
                str(k): str(v)
                for k, v in ((spec.get("postBuild") or {}).get("substitute") or {}).items()
            }
            if ns:
                contexts[target_dir] = (ns, subs)
    return contexts


def _context_for_file(
    file_path: Path,
    contexts: dict[Path, tuple[str, dict[str, str]]],
) -> tuple[str, dict[str, str]]:
    resolved = file_path.resolve()
    for parent in resolved.parents:
        if parent in contexts:
            return contexts[parent]
    rel = resolved.relative_to(APPS_ROOT).parts
    return (rel[0] if rel else ""), {}


def _load_substituted_docs(file_path: Path, variables: dict[str, str]) -> list[dict[str, Any]]:
    raw = file_path.read_text(encoding="utf-8")
    substituted = _substitute_vars(raw, variables) if variables else raw
    return [doc for doc in load_yaml_docs(text=substituted) if isinstance(doc, dict)]


def _parse_external_secret(
    rel_path: str,
    namespace: str,
    doc: dict[str, Any],
) -> ExternalSecretSpec:
    metadata = doc.get("metadata") or {}
    spec = doc.get("spec") or {}
    ns = str(metadata.get("namespace") or namespace)
    name = str(metadata.get("name") or "")
    target = spec.get("target") or {}
    target_secret = str(target.get("name") or name)
    template_data = (target.get("template") or {}).get("data")

    data_keys = {
        str(item["secretKey"])
        for item in (spec.get("data") or [])
        if isinstance(item, dict) and item.get("secretKey")
    }
    extract_keys = {
        str(item["extract"]["key"])
        for item in (spec.get("dataFrom") or [])
        if isinstance(item, dict)
        and isinstance(item.get("extract"), dict)
        and item["extract"].get("key")
    }

    if isinstance(template_data, dict):
        declared_keys = frozenset(str(k) for k in template_data.keys())
        has_unfiltered_extract = False
    else:
        declared_keys = frozenset(data_keys)
        has_unfiltered_extract = bool(extract_keys)

    exposes_superuser = any(_SUPER_KEY_RE.search(k) for k in declared_keys) or (
        has_unfiltered_extract and "cloudnative-pg" in extract_keys
    )
    return ExternalSecretSpec(
        path=rel_path,
        namespace=ns,
        name=name,
        target_secret=target_secret,
        declared_keys=declared_keys,
        has_unfiltered_extract=has_unfiltered_extract,
        extract_keys=frozenset(extract_keys),
        exposes_superuser=exposes_superuser,
    )


def _iter_pod_spec_containers(
    pod_spec: dict[str, Any],
) -> list[tuple[bool, str, str, list[str], list[tuple[str, str]]]]:
    """Return (is_init, container_name, image, env_from_secrets, secret_key_refs)."""
    entries: list[tuple[bool, str, str, list[str], list[tuple[str, str]]]] = []
    for is_init, field_name in ((True, "initContainers"), (False, "containers")):
        for container in pod_spec.get(field_name) or []:
            if not isinstance(container, dict):
                continue
            cname = str(container.get("name") or "")
            image = str(container.get("image") or "")
            env_from = [
                str(ef["secretRef"]["name"])
                for ef in (container.get("envFrom") or [])
                if isinstance(ef, dict)
                and isinstance(ef.get("secretRef"), dict)
                and ef["secretRef"].get("name")
            ]
            key_refs: list[tuple[str, str]] = []
            for env_item in container.get("env") or []:
                if not isinstance(env_item, dict):
                    continue
                ref = (env_item.get("valueFrom") or {}).get("secretKeyRef")
                if isinstance(ref, dict) and ref.get("name") and ref.get("key"):
                    key_refs.append((str(ref["name"]), str(ref["key"])))
            entries.append((is_init, cname, image, env_from, key_refs))
    return entries


def _iter_app_template_containers(
    hr_doc: dict[str, Any],
) -> list[tuple[bool, str, str, list[str], list[tuple[str, str]]]]:
    """Extract containers and initContainers from bjw-s app-template HelmReleases."""
    controllers = ((hr_doc.get("spec") or {}).get("values") or {}).get("controllers")
    if not isinstance(controllers, dict):
        return []
    entries: list[tuple[bool, str, str, list[str], list[tuple[str, str]]]] = []
    for ctrl_name, ctrl in controllers.items():
        if not isinstance(ctrl, dict):
            continue
        for is_init, field_name in ((True, "initContainers"), (False, "containers")):
            container_map = ctrl.get(field_name)
            if not isinstance(container_map, dict):
                continue
            for cname, cspec in container_map.items():
                if not isinstance(cspec, dict) or cspec.get("enabled") is False:
                    continue
                img = cspec.get("image") or {}
                repo = str(img.get("repository") or "") if isinstance(img, dict) else ""
                env_from = [
                    str(ef["secretRef"]["name"])
                    for ef in (cspec.get("envFrom") or [])
                    if isinstance(ef, dict)
                    and isinstance(ef.get("secretRef"), dict)
                    and ef["secretRef"].get("name")
                ]
                key_refs: list[tuple[str, str]] = []
                env_map = cspec.get("env")
                if isinstance(env_map, dict):
                    for val in env_map.values():
                        if not isinstance(val, dict):
                            continue
                        ref = (val.get("valueFrom") or {}).get("secretKeyRef")
                        if isinstance(ref, dict) and ref.get("name") and ref.get("key"):
                            key_refs.append((str(ref["name"]), str(ref["key"])))
                entries.append((is_init, f"{ctrl_name}/{cname}", repo, env_from, key_refs))
    return entries


def _is_postgres_init_image(image: str) -> bool:
    return any(image.startswith(prefix) for prefix in _SUPERUSER_ALLOWED_IMAGES)


def audit_repository_secret_isolation(apps_root: Path = APPS_ROOT) -> list[str]:
    contexts = _discover_app_contexts(apps_root)
    secrets_by_target: dict[tuple[str, str], ExternalSecretSpec] = {}
    parsed_files: list[tuple[str, str, dict[str, Any]]] = []

    for yaml_path in sorted(apps_root.rglob("*.yaml")):
        if yaml_path.name.endswith(".sops.yaml"):
            continue
        ns, subs = _context_for_file(yaml_path, contexts)
        rel_path = yaml_path.relative_to(REPO_ROOT).as_posix()
        for doc in _load_substituted_docs(yaml_path, subs):
            parsed_files.append((rel_path, ns, doc))
            if doc.get("kind") == "ExternalSecret":
                es = _parse_external_secret(rel_path, ns, doc)
                secrets_by_target[(es.namespace, es.target_secret)] = es

    violations: list[str] = []

    # 1. Third-party chart / operator runtime secrets must not carry superuser keys.
    for ns, secret_name in _RUNTIME_SECRET_CONSUMERS:
        es = secrets_by_target.get((ns, secret_name))
        if es is None:
            violations.append(f"missing expected ExternalSecret for {ns}/{secret_name}")
        elif es.exposes_superuser:
            violations.append(
                f"{es.path}: runtime Secret {ns}/{secret_name} exposes POSTGRES_SUPER_PASS"
            )

    # 2. Cowtail must not use unfiltered dataFrom.extract on Cowtail APNs.
    cowtail_es = secrets_by_target.get(("services", "cowtail-secret"))
    if cowtail_es is None:
        violations.append("missing expected ExternalSecret for services/cowtail-secret")
    else:
        if cowtail_es.has_unfiltered_extract:
            violations.append(
                f"{cowtail_es.path}: cowtail-secret uses unfiltered dataFrom.extract "
                f"({sorted(cowtail_es.extract_keys)})"
            )
        if "UNIVERSAL_LINKS_APP_ID" not in cowtail_es.declared_keys:
            violations.append(
                f"{cowtail_es.path}: cowtail-secret must explicitly declare UNIVERSAL_LINKS_APP_ID"
            )

    # 3. Walk all workloads and check container mounts + secretKeyRef integrity.
    for rel_path, default_ns, doc in parsed_files:
        kind = str(doc.get("kind") or "")
        ns = str((doc.get("metadata") or {}).get("namespace") or default_ns)
        containers: list[tuple[bool, str, str, list[str], list[tuple[str, str]]]] = []

        if kind == "HelmRelease":
            containers = _iter_app_template_containers(doc)
        elif kind in {"Deployment", "StatefulSet", "DaemonSet"}:
            pod_spec = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
            containers = _iter_pod_spec_containers(pod_spec)
        elif kind == "Grafana":
            pod_spec = (
                ((((doc.get("spec") or {}).get("deployment") or {}).get("spec") or {}).get("template") or {}).get("spec")
                or {}
            )
            containers = _iter_pod_spec_containers(pod_spec)
        elif kind == "Job":
            pod_spec = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
            for _, cname, _, _, key_refs in _iter_pod_spec_containers(pod_spec):
                for sname, skey in key_refs:
                    es = secrets_by_target.get((ns, sname))
                    if es is not None and not es.has_unfiltered_extract and skey not in es.declared_keys:
                        violations.append(
                            f"{rel_path}: Job container {cname} references missing key "
                            f"{skey!r} on {ns}/{sname}"
                        )
            continue
        else:
            continue

        for is_init, cname, image, env_from, key_refs in containers:
            allow_superuser = is_init and _is_postgres_init_image(image)
            for sname in env_from:
                es = secrets_by_target.get((ns, sname))
                if es is not None and es.exposes_superuser and not allow_superuser:
                    role = "initContainer" if is_init else "container"
                    violations.append(
                        f"{rel_path}: {role} {cname} mounts superuser Secret {ns}/{sname} via envFrom"
                    )
            for sname, skey in key_refs:
                es = secrets_by_target.get((ns, sname))
                if es is not None:
                    if not es.has_unfiltered_extract and skey not in es.declared_keys:
                        violations.append(
                            f"{rel_path}: container {cname} references missing key "
                            f"{skey!r} on {ns}/{sname}"
                        )
                    if _SUPER_KEY_RE.search(skey) and not allow_superuser:
                        role = "initContainer" if is_init else "container"
                        violations.append(
                            f"{rel_path}: {role} {cname} mounts superuser key "
                            f"{skey!r} from {ns}/{sname}"
                        )

    # 4. Gatus runtime config.yaml reads INIT_POSTGRES_{USER,PASS,HOST,DBNAME} from gatus-secret.
    gatus_es = secrets_by_target.get(("observability", "gatus-secret"))
    if gatus_es is None:
        violations.append("missing expected ExternalSecret for observability/gatus-secret")
    else:
        for required_key in (
            "INIT_POSTGRES_USER",
            "INIT_POSTGRES_PASS",
            "INIT_POSTGRES_HOST",
            "INIT_POSTGRES_DBNAME",
        ):
            if required_key not in gatus_es.declared_keys:
                violations.append(
                    f"{gatus_es.path}: gatus-secret missing runtime key {required_key!r} "
                    "required by resources/config.yaml"
                )

    return violations


class PostgresSuperuserSecretIsolationTests(unittest.TestCase):
    def test_runtime_containers_do_not_mount_postgres_superuser_secrets(self) -> None:
        violations = audit_repository_secret_isolation()
        self.assertEqual(violations, [], "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
