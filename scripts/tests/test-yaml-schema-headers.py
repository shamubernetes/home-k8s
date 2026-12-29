#!/usr/bin/env python3
"""Verify YAML $schema headers across kubernetes/, talos/, and .github/."""
from __future__ import annotations

import json
from pathlib import Path
import re
import unittest

from lib.test_helpers import REPO_ROOT

SCAN_ROOTS: tuple[str, ...] = ("kubernetes", "talos", ".github")
YAML_SUFFIXES: frozenset[str] = frozenset({".yaml", ".yml"})
REQUIRED_K8S_CORE_FILENAMES: frozenset[str] = frozenset(
    {
        "helmrelease.yaml",
        "ks.yaml",
        "kustomization.yaml",
        "ocirepository.yaml",
        "externalsecret.yaml",
    }
)

FORBIDDEN_URL_SUBSTRINGS: tuple[tuple[str, str], ...] = (
    (
        "kubernetes-schemas.pages.dev",
        "use this repository's k8s-schemas.pages.dev host instead of kubernetes-schemas.pages.dev",
    ),
    (
        "github.com/fluxcd-community/flux2-schemas/raw/",
        "use k8s-schemas.pages.dev instead of github.com/fluxcd-community/flux2-schemas/raw/",
    ),
    (
        "raw.githubusercontent.com/fluxcd-community/flux2-schemas/",
        "use k8s-schemas.pages.dev instead of raw.githubusercontent.com/fluxcd-community/flux2-schemas/",
    ),
    (
        "raw.githubusercontent.com/shamubernetes/json-schemas/",
        "shamubernetes/json-schemas URL is dead (404); use a live schema URL",
    ),
    (
        "raw.githubusercontent.com/grafana/grafana-operator/",
        "use k8s-schemas.pages.dev/grafana.integreatly.org/ instead of raw grafana-operator CRD URL",
    ),
)

# Built-in Kubernetes API groups served under k8s-schemas.pages.dev/kubernetes/master/
# rather than k8s-schemas.pages.dev/<group>/<kind>_<version>.json.
BUILTIN_K8S_GROUPS: frozenset[str] = frozenset(
    {
        "v1",
        "admissionregistration.k8s.io",
        "apiextensions.k8s.io",
        "apps",
        "autoscaling",
        "batch",
        "certificates.k8s.io",
        "coordination.k8s.io",
        "discovery.k8s.io",
        "events.k8s.io",
        "flowcontrol.apiserver.k8s.io",
        "networking.k8s.io",
        "node.k8s.io",
        "policy",
        "rbac.authorization.k8s.io",
        "scheduling.k8s.io",
        "storage.k8s.io",
    }
)

_SCHEMA_LINE_RE = re.compile(r"^\s*#\s*yaml-language-server:\s*\$schema=(\S+)\s*$")
_ANY_SCHEMA_MARKER_RE = re.compile(r"^\s*#.*\$schema=")
_K8S_SCHEMAS_PREFIX = "https://k8s-schemas.pages.dev/"
_CRD_SCHEMA_RE = re.compile(r"^([^/]+)/([^/_]+)_([^/.]+)\.json$")
_BUILTIN_SCHEMA_RE = re.compile(r"^kubernetes/master/([a-z0-9-]+)\.json$")
_TOP_LEVEL_KEY_RE = re.compile(r"^(apiVersion|kind):\s*(.+?)\s*$")


def _split_yaml_documents(lines: list[str]) -> list[list[tuple[int, str]]]:
    """Split a YAML file into logical documents of (1-based line_no, text) tuples.

    A leading comment-only prologue followed by `---` stays attached to document 0
    (matching `# yaml-language-server: $schema=...` on line 1 above `---`).
    """
    raw_chunks: list[tuple[bool, list[tuple[int, str]]]] = []
    current: list[tuple[int, str]] = []
    preceded_by_sep = False

    for line_no, line in enumerate(lines, start=1):
        if line.rstrip() == "---":
            if current or preceded_by_sep:
                raw_chunks.append((preceded_by_sep, current))
                current = []
            preceded_by_sep = True
        else:
            current.append((line_no, line))
    if current:
        raw_chunks.append((preceded_by_sep, current))

    if not raw_chunks:
        return []

    def _has_content(chunk: list[tuple[int, str]]) -> bool:
        return any(text.strip() and not text.lstrip().startswith("#") for _, text in chunk)

    # Merge a comment-only prologue before the first `---` into document 0.
    if len(raw_chunks) >= 2 and not raw_chunks[0][0] and not _has_content(raw_chunks[0][1]):
        merged_first = raw_chunks[0][1] + raw_chunks[1][1]
        docs = [merged_first] + [chunk for _, chunk in raw_chunks[2:]]
    else:
        docs = [chunk for _, chunk in raw_chunks]

    return [doc for doc in docs if doc]


def _extract_api_version_and_kind(doc_lines: list[tuple[int, str]]) -> tuple[str | None, str | None]:
    """Extract top-level apiVersion and kind from a YAML or JSON-in-YAML document."""
    content_lines = [
        line for _, line in doc_lines if line.strip() and not line.lstrip().startswith("#")
    ]
    if not content_lines:
        return None, None

    if content_lines[0].lstrip().startswith("{"):
        try:
            parsed = json.loads("\n".join(content_lines))
        except json.JSONDecodeError:
            return None, None
        if isinstance(parsed, dict):
            api = parsed.get("apiVersion")
            kind = parsed.get("kind")
            return (
                api if isinstance(api, str) else None,
                kind if isinstance(kind, str) else None,
            )
        return None, None

    api_version: str | None = None
    kind: str | None = None
    for line in content_lines:
        match = _TOP_LEVEL_KEY_RE.match(line)
        if not match:
            continue
        key, raw_value = match.groups()
        # Strip inline trailing comments on unquoted scalars.
        value = raw_value.split(" #", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key == "apiVersion" and api_version is None:
            api_version = value
        elif key == "kind" and kind is None:
            kind = value
        if api_version is not None and kind is not None:
            break
    return api_version, kind


def _expected_builtin_schema_name(api_version: str, kind: str) -> str:
    kind_lower = kind.lower()
    if "/" not in api_version:
        return f"{kind_lower}-{api_version}"
    group, version = api_version.split("/", 1)
    short_group = group.split(".", 1)[0]
    return f"{kind_lower}-{short_group}-{version}"


def _check_k8s_schemas_url(
    rel_path: str,
    line_no: int,
    url: str,
    api_version: str | None,
    kind: str | None,
) -> list[str]:
    suffix = url[len(_K8S_SCHEMAS_PREFIX) :]
    if suffix == "hacks/schemahacks.json" and rel_path.startswith(
        ".github/workflows/resources/schema-hacks/"
    ):
        return []

    if api_version is None or kind is None:
        return [
            f"{rel_path}:{line_no}: k8s-schemas.pages.dev header {url} requires apiVersion and kind"
        ]

    builtin_match = _BUILTIN_SCHEMA_RE.fullmatch(suffix)
    if builtin_match:
        expected_name = _expected_builtin_schema_name(api_version, kind)
        actual_name = builtin_match.group(1)
        if actual_name != expected_name:
            expected_url = f"{_K8S_SCHEMAS_PREFIX}kubernetes/master/{expected_name}.json"
            return [
                f"{rel_path}:{line_no}: schema {url} does not match "
                f"{api_version} {kind} (expected {expected_url})"
            ]
        return []

    crd_match = _CRD_SCHEMA_RE.fullmatch(suffix)
    if crd_match:
        s_group, s_kind, s_version = crd_match.groups()
        if s_group in BUILTIN_K8S_GROUPS:
            expected_url = (
                f"{_K8S_SCHEMAS_PREFIX}kubernetes/master/"
                f"{_expected_builtin_schema_name(api_version, kind)}.json"
            )
            return [
                f"{rel_path}:{line_no}: built-in Kubernetes schema {url} is not served at "
                f"/{s_group}/... (expected {expected_url})"
            ]
        if "/" in api_version:
            a_group, a_version = api_version.split("/", 1)
        else:
            a_group, a_version = "v1", api_version
        if (s_group, s_kind, s_version) != (a_group, kind.lower(), a_version):
            expected_url = f"{_K8S_SCHEMAS_PREFIX}{a_group}/{kind.lower()}_{a_version}.json"
            return [
                f"{rel_path}:{line_no}: schema {url} does not match "
                f"{api_version} {kind} (expected {expected_url})"
            ]
        return []

    if "/" not in api_version or api_version.split("/", 1)[0] in BUILTIN_K8S_GROUPS:
        expected_url = (
            f"{_K8S_SCHEMAS_PREFIX}kubernetes/master/"
            f"{_expected_builtin_schema_name(api_version, kind)}.json"
        )
    else:
        a_group, a_version = api_version.split("/", 1)
        expected_url = f"{_K8S_SCHEMAS_PREFIX}{a_group}/{kind.lower()}_{a_version}.json"
    return [
        f"{rel_path}:{line_no}: unsupported k8s-schemas.pages.dev path {url} "
        f"(expected {expected_url})"
    ]


def audit_yaml_file(rel_path: str, text: str) -> list[str]:
    """Validate YAML $schema header placement, hosts, and resource matching for one file."""
    errors: list[str] = []
    lines = text.splitlines()
    name = Path(rel_path).name

    first_line_schema: str | None = None
    if lines:
        m = _SCHEMA_LINE_RE.match(lines[0])
        if m:
            first_line_schema = m.group(1)

    if rel_path.startswith("kubernetes/") and name in REQUIRED_K8S_CORE_FILENAMES:
        if first_line_schema is None:
            errors.append(
                f"{rel_path}:1: missing required line-1 `# yaml-language-server: $schema=...` header"
            )

    docs = _split_yaml_documents(lines)
    for doc_idx, doc_lines in enumerate(docs):
        api_version, kind = _extract_api_version_and_kind(doc_lines)
        schema_count = 0

        for pos, (line_no, line) in enumerate(doc_lines):
            match = _SCHEMA_LINE_RE.match(line)
            if match is None:
                if _ANY_SCHEMA_MARKER_RE.match(line):
                    errors.append(
                        f"{rel_path}:{line_no}: malformed $schema header comment: {line.strip()!r}"
                    )
                continue

            url = match.group(1)
            schema_count += 1

            if schema_count > 1:
                errors.append(
                    f"{rel_path}:{line_no}: duplicate $schema header in document {doc_idx + 1}"
                )

            if doc_idx == 0:
                if line_no != 1:
                    errors.append(
                        f"{rel_path}:{line_no}: first-document $schema header must be on line 1"
                    )
            elif pos != 0:
                errors.append(
                    f"{rel_path}:{line_no}: document {doc_idx + 1} $schema header must "
                    "immediately follow `---`"
                )

            if line != f"# yaml-language-server: $schema={url}":
                errors.append(
                    f"{rel_path}:{line_no}: normalize $schema header spacing to "
                    f"`# yaml-language-server: $schema={url}`"
                )

            for forbidden, reason in FORBIDDEN_URL_SUBSTRINGS:
                if forbidden in url:
                    errors.append(f"{rel_path}:{line_no}: {reason} (found {url})")

            if url.startswith(_K8S_SCHEMAS_PREFIX):
                errors.extend(_check_k8s_schemas_url(rel_path, line_no, url, api_version, kind))

    return errors


def audit_repository(repo_root: Path = REPO_ROOT) -> list[str]:
    errors: list[str] = []
    for scan_dir in SCAN_ROOTS:
        root_dir = repo_root / scan_dir
        if not root_dir.exists():
            continue
        for path in sorted(root_dir.rglob("*")):
            if not path.is_file() or path.suffix not in YAML_SUFFIXES:
                continue
            rel_path = path.relative_to(repo_root).as_posix()
            text = path.read_text(encoding="utf-8")
            errors.extend(audit_yaml_file(rel_path, text))
    return errors


class YamlSchemaHeadersTests(unittest.TestCase):
    def test_repository_yaml_schema_headers(self) -> None:
        errors = audit_repository()
        self.assertEqual(errors, [], "\n".join(errors))

    def test_guard_rejects_header_contract_violations(self) -> None:
        # (a) Missing required line-1 header on core Flux/ESO manifest.
        missing = audit_yaml_file(
            "kubernetes/apps/tools/demo/app/helmrelease.yaml",
            "apiVersion: helm.toolkit.fluxcd.io/v2\nkind: HelmRelease\n",
        )
        self.assertEqual(len(missing), 1)
        self.assertIn("missing required line-1", missing[0])

        # (b) First-document $schema placed on line 2 (after comment or leading ---).
        after_comment = audit_yaml_file(
            "kubernetes/apps/tools/demo/app/legacy-recovery-secrets.yaml",
            "# note\n"
            "# yaml-language-server: $schema=https://k8s-schemas.pages.dev/external-secrets.io/externalsecret_v1.json\n"
            "apiVersion: external-secrets.io/v1\nkind: ExternalSecret\n",
        )
        self.assertEqual(len(after_comment), 1)
        self.assertIn("must be on line 1", after_comment[0])

        after_sep = audit_yaml_file(
            "kubernetes/apps/tools/demo/ks.yaml",
            "---\n"
            "# yaml-language-server: $schema=https://k8s-schemas.pages.dev/kustomize.toolkit.fluxcd.io/kustomization_v1.json\n"
            "apiVersion: kustomize.toolkit.fluxcd.io/v1\nkind: Kustomization\n",
        )
        self.assertEqual(len(after_sep), 2)
        self.assertTrue(any("missing required line-1" in e for e in after_sep))
        self.assertTrue(any("must be on line 1" in e for e in after_sep))

        # (b) Subsequent document $schema placed after a comment instead of right after ---.
        subsequent_misplaced = audit_yaml_file(
            "kubernetes/apps/tools/demo/app/service.yaml",
            "# yaml-language-server: $schema=https://k8s-schemas.pages.dev/kubernetes/master/service-v1.json\n"
            "apiVersion: v1\nkind: Service\n---\n"
            "# comment before schema\n"
            "# yaml-language-server: $schema=https://k8s-schemas.pages.dev/kubernetes/master/service-v1.json\n"
            "apiVersion: v1\nkind: Service\n",
        )
        self.assertEqual(len(subsequent_misplaced), 1)
        self.assertIn("immediately follow `---`", subsequent_misplaced[0])

        # (c) Forbidden mirrors and dead URLs.
        mirror = audit_yaml_file(
            "kubernetes/apps/tools/demo/app/httproute-envoy.yaml",
            "# yaml-language-server: $schema=https://kubernetes-schemas.pages.dev/gateway.networking.k8s.io/httproute_v1.json\n"
            "apiVersion: gateway.networking.k8s.io/v1\nkind: HTTPRoute\n",
        )
        self.assertEqual(len(mirror), 1)
        self.assertIn("kubernetes-schemas.pages.dev", mirror[0])

        flux2_raw = audit_yaml_file(
            "kubernetes/apps/tools/demo/app/helmrelease.yaml",
            "# yaml-language-server: $schema=https://github.com/fluxcd-community/flux2-schemas/raw/main/helmrelease-helm-v2.json\n"
            "apiVersion: helm.toolkit.fluxcd.io/v2\nkind: HelmRelease\n",
        )
        self.assertEqual(len(flux2_raw), 1)
        self.assertIn("flux2-schemas/raw/", flux2_raw[0])

        dead_labeler = audit_yaml_file(
            ".github/labeler.yaml",
            "# yaml-language-server: $schema=https://raw.githubusercontent.com/shamubernetes/json-schemas/main/actions.labeler.schema.json\n"
            "area/ci: []\n",
        )
        self.assertEqual(len(dead_labeler), 1)
        self.assertIn("dead (404)", dead_labeler[0])

        # (d) apiVersion/kind mismatches on CRD and built-in k8s-schemas URLs.
        version_mismatch = audit_yaml_file(
            "kubernetes/apps/tools/demo/app/externalsecret.yaml",
            "# yaml-language-server: $schema=https://k8s-schemas.pages.dev/external-secrets.io/externalsecret_v1beta1.json\n"
            "apiVersion: external-secrets.io/v1\nkind: ExternalSecret\n",
        )
        self.assertEqual(len(version_mismatch), 1)
        self.assertIn("externalsecret_v1.json", version_mismatch[0])

        kind_mismatch = audit_yaml_file(
            "kubernetes/apps/tools/demo/app/policy.yaml",
            "# yaml-language-server: $schema=https://k8s-schemas.pages.dev/kopiur.home-operations.com/snapshot_v1alpha1.json\n"
            "apiVersion: kopiur.home-operations.com/v1alpha1\nkind: SnapshotPolicy\n",
        )
        self.assertEqual(len(kind_mismatch), 1)
        self.assertIn("snapshotpolicy_v1alpha1.json", kind_mismatch[0])

        builtin_wrong_path = audit_yaml_file(
            "kubernetes/apps/tools/demo/app/job.yaml",
            "# yaml-language-server: $schema=https://k8s-schemas.pages.dev/batch/job_v1.json\n"
            "apiVersion: batch/v1\nkind: Job\n",
        )
        self.assertEqual(len(builtin_wrong_path), 1)
        self.assertIn("kubernetes/master/job-batch-v1.json", builtin_wrong_path[0])

        builtin_missing_group = audit_yaml_file(
            "kubernetes/apps/tools/demo/app/job.yaml",
            "# yaml-language-server: $schema=https://k8s-schemas.pages.dev/kubernetes/master/job-v1.json\n"
            "apiVersion: batch/v1\nkind: Job\n",
        )
        self.assertEqual(len(builtin_missing_group), 1)
        self.assertIn("kubernetes/master/job-batch-v1.json", builtin_missing_group[0])

        # Valid multi-doc with leading --- after line-1 header and JSON-in-YAML document.
        valid_multidoc = audit_yaml_file(
            "kubernetes/apps/tools/demo/app/storage.yaml",
            "# yaml-language-server: $schema=https://k8s-schemas.pages.dev/kubernetes/master/persistentvolume-v1.json\n"
            "---\n"
            "apiVersion: v1\nkind: PersistentVolume\n"
            "---\n"
            "# yaml-language-server: $schema=https://k8s-schemas.pages.dev/kubernetes/master/persistentvolumeclaim-v1.json\n"
            "apiVersion: v1\nkind: PersistentVolumeClaim\n",
        )
        self.assertEqual(valid_multidoc, [])

        valid_json_in_yaml = audit_yaml_file(
            "kubernetes/apps/tools/demo/app/restores.yaml",
            "# yaml-language-server: $schema=https://k8s-schemas.pages.dev/kopiur.home-operations.com/restore_v1alpha1.json\n"
            '{"apiVersion": "kopiur.home-operations.com/v1alpha1", "kind": "Restore"}\n',
        )
        self.assertEqual(valid_json_in_yaml, [])


if __name__ == "__main__":
    unittest.main()
