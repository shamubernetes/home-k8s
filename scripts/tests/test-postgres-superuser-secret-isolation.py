#!/usr/bin/env python3
"""Verify PostgreSQL superuser credentials stay confined to the database namespace.

Guards the K8S-166 and K8S-266 security contracts:
1. No ExternalSecret outside the `database` namespace declares any
   *POSTGRES_SUPER_PASS* key or extracts superuser credentials from the
   `cloudnative-pg` 1Password item (including embedded zoo-operator ExternalSecrets).
2. No workload (HelmRelease, Deployment, StatefulSet, DaemonSet, Job, CronJob,
   Grafana, N8nInstance, or Zoo) outside `database` mounts or references
   *POSTGRES_SUPER_PASS* or `cloudnative-pg-secret` in any container or initContainer.
3. Runtime app Secrets (including third-party Helm charts like firecrawl and
   operator workloads like grafana) exclude cloudnative-pg superuser extraction.
4. Cowtail does not use unfiltered dataFrom.extract without an allowlist.
5. SecretKeyRefs targeting split ExternalSecrets resolve to declared keys.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import tempfile
import unittest
from typing import Any

from lib.test_helpers import REPO_ROOT, load_yaml_docs

APPS_ROOT = REPO_ROOT / "kubernetes" / "apps"
_ALLOWED_SUPERUSER_NAMESPACES = frozenset({"database"})
_SUPERUSER_SECRET_NAMES = frozenset({"cloudnative-pg-secret"})
_SUPER_KEY_RE = re.compile(r"POSTGRES_SUPER_PASS")
_FLUX_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^{}]*))?\}")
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
    references_superuser_remote: bool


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
    root = apps_root.parent.parent if apps_root == APPS_ROOT else apps_root
    for ks_file in sorted(apps_root.rglob("*ks.yaml")):
        for doc in load_yaml_docs(ks_file):
            if not isinstance(doc, dict) or doc.get("kind") != "Kustomization":
                continue
            spec = doc.get("spec") or {}
            rel_path = str(spec.get("path") or "").lstrip("./").rstrip("/")
            if not rel_path:
                continue
            target_dir = (root / rel_path).resolve()
            if not target_dir.exists() and apps_root != APPS_ROOT:
                target_dir = (ks_file.parent / rel_path).resolve()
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
    apps_root: Path,
    contexts: dict[Path, tuple[str, dict[str, str]]],
) -> tuple[str, dict[str, str]]:
    resolved = file_path.resolve()
    for parent in resolved.parents:
        if parent in contexts:
            return contexts[parent]
    rel = resolved.relative_to(apps_root.resolve()).parts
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

    data_items = [item for item in (spec.get("data") or []) if isinstance(item, dict)]
    data_keys = {str(item["secretKey"]) for item in data_items if item.get("secretKey")}
    extract_keys = {
        str(item["extract"]["key"])
        for item in (spec.get("dataFrom") or [])
        if isinstance(item, dict)
        and isinstance(item.get("extract"), dict)
        and item["extract"].get("key")
    }

    references_superuser_remote = "cloudnative-pg" in extract_keys or any(
        isinstance(item.get("remoteRef"), dict)
        and str(item["remoteRef"].get("key") or "") == "cloudnative-pg"
        and _SUPER_KEY_RE.search(str(item["remoteRef"].get("property") or "")) is not None
        for item in data_items
    )

    if isinstance(template_data, dict):
        declared_keys = frozenset(str(k) for k in template_data.keys())
        has_unfiltered_extract = False
    else:
        declared_keys = frozenset(data_keys)
        has_unfiltered_extract = bool(extract_keys)

    exposes_superuser = (
        any(_SUPER_KEY_RE.search(k) for k in declared_keys)
        or any(_SUPER_KEY_RE.search(k) for k in data_keys)
        or references_superuser_remote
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
        references_superuser_remote=references_superuser_remote,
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
    """Extract containers and initContainers from HelmReleases (app-template & raw initContainers)."""
    values = (hr_doc.get("spec") or {}).get("values") or {}
    entries: list[tuple[bool, str, str, list[str], list[tuple[str, str]]]] = []

    raw_init = values.get("initContainers")
    if isinstance(raw_init, list):
        entries.extend(_iter_pod_spec_containers({"initContainers": raw_init}))

    controllers = values.get("controllers")
    if not isinstance(controllers, dict):
        return entries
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


def _audit_zoo_operator_values(
    rel_path: str,
    ns: str,
    hr_doc: dict[str, Any],
) -> list[str]:
    """Audit embedded Zoo CR externalSecrets and databaseInitialization in zoo-operator HelmRelease."""
    violations: list[str] = []
    zoo_spec = ((((hr_doc.get("spec") or {}).get("values") or {}).get("zoo") or {}).get("spec") or {})
    if not isinstance(zoo_spec, dict) or ns in _ALLOWED_SUPERUSER_NAMESPACES:
        return violations

    for es in zoo_spec.get("externalSecrets") or []:
        if not isinstance(es, dict):
            continue
        es_name = str(es.get("name") or es.get("targetSecretName") or "<unnamed>")
        for item in es.get("data") or []:
            if not isinstance(item, dict):
                continue
            skey = str(item.get("secretKey") or "")
            rref = item.get("remoteRef") if isinstance(item.get("remoteRef"), dict) else {}
            rkey = str(rref.get("key") or "")
            rprop = str(rref.get("property") or "")
            if _SUPER_KEY_RE.search(skey) or (rkey == "cloudnative-pg" and _SUPER_KEY_RE.search(rprop)):
                violations.append(
                    f"{rel_path}: zoo-operator ExternalSecret {ns}/{es_name} references "
                    f"PostgreSQL superuser credential ({skey or rprop})"
                )

    for svc in zoo_spec.get("services") or []:
        if not isinstance(svc, dict):
            continue
        svc_name = str(svc.get("name") or "<unnamed>")
        db_init = svc.get("databaseInitialization")
        if isinstance(db_init, dict) and db_init.get("superuserPasswordSecretRef"):
            violations.append(
                f"{rel_path}: zoo-operator service {ns}/{svc_name} configures "
                "databaseInitialization.superuserPasswordSecretRef outside database namespace"
            )
    return violations


def audit_repository_secret_isolation(
    apps_root: Path = APPS_ROOT,
    *,
    enforce_repo_contracts: bool = True,
) -> list[str]:
    contexts = _discover_app_contexts(apps_root)
    secrets_by_target: dict[tuple[str, str], ExternalSecretSpec] = {}
    parsed_files: list[tuple[str, str, dict[str, Any]]] = []
    rel_base = REPO_ROOT if apps_root == APPS_ROOT else apps_root

    for yaml_path in sorted(apps_root.rglob("*.yaml")):
        if yaml_path.name.endswith(".sops.yaml"):
            continue
        ns, subs = _context_for_file(yaml_path, apps_root, contexts)
        rel_path = yaml_path.relative_to(rel_base).as_posix()
        for doc in _load_substituted_docs(yaml_path, subs):
            parsed_files.append((rel_path, ns, doc))
            if doc.get("kind") == "ExternalSecret":
                es = _parse_external_secret(rel_path, ns, doc)
                secrets_by_target[(es.namespace, es.target_secret)] = es

    violations: list[str] = []

    # 1. No ExternalSecret outside `database` may declare or extract PostgreSQL superuser credentials.
    for (_, _), es in sorted(secrets_by_target.items()):
        if es.namespace in _ALLOWED_SUPERUSER_NAMESPACES:
            continue
        if es.exposes_superuser or es.references_superuser_remote:
            violations.append(
                f"{es.path}: ExternalSecret {es.namespace}/{es.name} (target {es.target_secret}) "
                "exposes or extracts PostgreSQL superuser credentials outside database namespace"
            )

    if enforce_repo_contracts:
        # 2. Third-party chart / operator runtime secrets must exist and not carry superuser keys.
        for ns, secret_name in _RUNTIME_SECRET_CONSUMERS:
            es = secrets_by_target.get((ns, secret_name))
            if es is None:
                violations.append(f"missing expected ExternalSecret for {ns}/{secret_name}")
            elif es.exposes_superuser:
                violations.append(
                    f"{es.path}: runtime Secret {ns}/{secret_name} exposes POSTGRES_SUPER_PASS"
                )

        # 3. Cowtail must not use unfiltered dataFrom.extract on Cowtail APNs.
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

    # 5. Walk all workloads and check container mounts + secretKeyRef integrity.
    for rel_path, default_ns, doc in parsed_files:
        kind = str(doc.get("kind") or "")
        ns = str((doc.get("metadata") or {}).get("namespace") or default_ns)
        containers: list[tuple[bool, str, str, list[str], list[tuple[str, str]]]] = []

        if kind == "HelmRelease":
            containers = _iter_app_template_containers(doc)
            violations.extend(_audit_zoo_operator_values(rel_path, ns, doc))
        elif kind in {"Deployment", "StatefulSet", "DaemonSet", "Job"}:
            pod_spec = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
            containers = _iter_pod_spec_containers(pod_spec)
        elif kind == "CronJob":
            pod_spec = (
                ((((doc.get("spec") or {}).get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("spec")
                or {}
            )
            containers = _iter_pod_spec_containers(pod_spec)
        elif kind == "Grafana":
            pod_spec = (
                ((((doc.get("spec") or {}).get("deployment") or {}).get("spec") or {}).get("template") or {}).get("spec")
                or {}
            )
            containers = _iter_pod_spec_containers(pod_spec)
        elif kind == "N8nInstance":
            spec = doc.get("spec") or {}
            containers = _iter_pod_spec_containers({"initContainers": spec.get("initContainers") or []})
        else:
            continue

        allow_superuser = ns in _ALLOWED_SUPERUSER_NAMESPACES
        for is_init, cname, _image, env_from, key_refs in containers:
            role = "initContainer" if is_init else "container"
            for sname in env_from:
                es = secrets_by_target.get((ns, sname))
                if not allow_superuser and (
                    sname in _SUPERUSER_SECRET_NAMES
                    or (es is not None and es.exposes_superuser)
                ):
                    violations.append(
                        f"{rel_path}: {role} {cname} mounts superuser Secret {ns}/{sname} via envFrom"
                    )
            for sname, skey in key_refs:
                es = secrets_by_target.get((ns, sname))
                if es is not None and not es.has_unfiltered_extract and skey not in es.declared_keys:
                    violations.append(
                        f"{rel_path}: {role} {cname} references missing key "
                        f"{skey!r} on {ns}/{sname}"
                    )
                if not allow_superuser and (
                    sname in _SUPERUSER_SECRET_NAMES
                    or _SUPER_KEY_RE.search(skey) is not None
                ):
                    violations.append(
                        f"{rel_path}: {role} {cname} references superuser Secret/key "
                        f"{ns}/{sname}[{skey!r}] outside database namespace"
                    )

    return violations


class PostgresSuperuserSecretIsolationTests(unittest.TestCase):
    def test_runtime_containers_do_not_mount_postgres_superuser_secrets(self) -> None:
        violations = audit_repository_secret_isolation()
        self.assertEqual(violations, [], "\n".join(violations))

    def test_rejects_superuser_references_outside_database_namespace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Allowed in database namespace
            db_dir = root / "database" / "cloudnative-pg" / "app"
            db_dir.mkdir(parents=True)
            (db_dir / "externalsecret.yaml").write_text(
                "apiVersion: external-secrets.io/v1\n"
                "kind: ExternalSecret\n"
                "metadata:\n  name: cloudnative-pg\n"
                "spec:\n  target:\n    name: cloudnative-pg-secret\n"
                "  data:\n  - secretKey: password\n    remoteRef:\n"
                "      key: cloudnative-pg\n      property: POSTGRES_SUPER_PASS\n",
                encoding="utf-8",
            )
            (db_dir / "job.yaml").write_text(
                "apiVersion: batch/v1\n"
                "kind: Job\n"
                "metadata:\n  name: db-grant\n"
                "spec:\n  template:\n    spec:\n      containers:\n"
                "      - name: grants\n        image: postgres:17\n        env:\n"
                "        - name: PGPASSWORD\n          valueFrom:\n"
                "            secretKeyRef:\n              name: cloudnative-pg-secret\n"
                "              key: password\n",
                encoding="utf-8",
            )
            self.assertEqual(
                audit_repository_secret_isolation(root, enforce_repo_contracts=False),
                [],
            )

            # Disallowed outside database namespace
            app_dir = root / "tools" / "demo" / "app"
            app_dir.mkdir(parents=True)
            (app_dir / "externalsecret.yaml").write_text(
                "apiVersion: external-secrets.io/v1\n"
                "kind: ExternalSecret\n"
                "metadata:\n  name: demo-db-init\n"
                "spec:\n  target:\n    name: demo-db-init-secret\n"
                "    template:\n      data:\n"
                "        INIT_POSTGRES_SUPER_PASS: '{{ .superPass }}'\n"
                "  data:\n  - secretKey: superPass\n    remoteRef:\n"
                "      key: cloudnative-pg\n      property: POSTGRES_SUPER_PASS\n",
                encoding="utf-8",
            )
            (app_dir / "job.yaml").write_text(
                "apiVersion: batch/v1\n"
                "kind: Job\n"
                "metadata:\n  name: demo-bad\n"
                "spec:\n  template:\n    spec:\n      containers:\n"
                "      - name: bad\n        image: postgres:17\n        env:\n"
                "        - name: PGPASSWORD\n          valueFrom:\n"
                "            secretKeyRef:\n              name: cloudnative-pg-secret\n"
                "              key: password\n",
                encoding="utf-8",
            )
            (app_dir / "helmrelease.yaml").write_text(
                "apiVersion: helm.toolkit.fluxcd.io/v2\n"
                "kind: HelmRelease\n"
                "metadata:\n  name: zoo-operator\n"
                "spec:\n  values:\n    zoo:\n      spec:\n"
                "        externalSecrets:\n"
                "        - name: gate-postgres\n"
                "          data:\n"
                "          - secretKey: INIT_POSTGRES_SUPER_PASS\n"
                "            remoteRef:\n              key: cloudnative-pg\n"
                "              property: POSTGRES_SUPER_PASS\n"
                "        services:\n"
                "        - name: gate\n"
                "          databaseInitialization:\n"
                "            superuserPasswordSecretRef:\n"
                "              name: gate-postgres\n"
                "              key: INIT_POSTGRES_SUPER_PASS\n",
                encoding="utf-8",
            )
            violations = audit_repository_secret_isolation(root, enforce_repo_contracts=False)
            joined = "\n".join(violations)
            self.assertIn("tools/demo-db-init", joined)
            self.assertIn("tools/cloudnative-pg-secret['password']", joined)
            self.assertIn("zoo-operator ExternalSecret tools/gate-postgres", joined)
            self.assertIn("databaseInitialization.superuserPasswordSecretRef", joined)


if __name__ == "__main__":
    unittest.main()
