"""Static guard for conflicting HelmRelease image digest/sha overrides and digest-only postRenderers."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

DIGEST_PINNED_TAG_RE = re.compile(r"@sha256:", re.IGNORECASE)
_YQ_CHUNK_SIZE = 50


def _non_empty_scalar(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return str(value).strip()


def check_values_mapping(node: Any, label: str, path: str = "spec.values") -> list[str]:
    errors: list[str] = []
    if isinstance(node, dict):
        tag = _non_empty_scalar(node.get("tag"))
        if tag and DIGEST_PINNED_TAG_RE.search(tag):
            for field in ("digest", "sha"):
                override = _non_empty_scalar(node.get(field))
                if override:
                    errors.append(
                        f"{label}: {path} sets both digest-pinned tag ({tag!r}) and "
                        f"separate {field} ({override!r}); remove {field} or use an undigested tag"
                    )
        for key, value in node.items():
            errors.extend(check_values_mapping(value, label, f"{path}.{key}"))
    elif isinstance(node, list):
        for idx, value in enumerate(node):
            errors.extend(check_values_mapping(value, label, f"{path}[{idx}]"))
    return errors


def check_post_renderers(spec: Any, label: str) -> list[str]:
    if not isinstance(spec, dict):
        return []
    post_renderers = spec.get("postRenderers")
    if post_renderers is None:
        return []
    if not isinstance(post_renderers, list):
        return [f"{label}: spec.postRenderers must be a list"]

    errors: list[str] = []
    for pr_idx, renderer in enumerate(post_renderers):
        if not isinstance(renderer, dict):
            continue
        kustomize = renderer.get("kustomize")
        if not isinstance(kustomize, dict):
            continue
        images = kustomize.get("images")
        if images is None:
            continue
        if not isinstance(images, list):
            errors.append(f"{label}: spec.postRenderers[{pr_idx}].kustomize.images must be a list")
            continue
        for img_idx, entry in enumerate(images):
            if not isinstance(entry, dict):
                errors.append(
                    f"{label}: spec.postRenderers[{pr_idx}].kustomize.images[{img_idx}] must be a mapping"
                )
                continue
            name = _non_empty_scalar(entry.get("name")) or _non_empty_scalar(entry.get("newName"))
            name_suffix = f" ({name})" if name else ""
            new_tag = _non_empty_scalar(entry.get("newTag"))
            digest = _non_empty_scalar(entry.get("digest"))
            if digest and not new_tag:
                errors.append(
                    f"{label}: spec.postRenderers[{pr_idx}].kustomize.images[{img_idx}]{name_suffix} "
                    f"sets digest ({digest!r}) without newTag; set newTag alongside digest or use a "
                    "digest-pinned newTag"
                )
            elif digest and DIGEST_PINNED_TAG_RE.search(new_tag):
                errors.append(
                    f"{label}: spec.postRenderers[{pr_idx}].kustomize.images[{img_idx}]{name_suffix} "
                    f"sets both digest-pinned newTag ({new_tag!r}) and separate digest ({digest!r}); "
                    "remove digest or use an undigested newTag"
                )
    return errors


def check_helmrelease_doc(doc: Any, label: str, *, include_values: bool = True) -> list[str]:
    if not isinstance(doc, dict) or doc.get("kind") != "HelmRelease":
        return []
    spec = doc.get("spec")
    if not isinstance(spec, dict):
        return []
    errors: list[str] = []
    if include_values:
        errors.extend(check_values_mapping(spec.get("values"), label, "spec.values"))
    errors.extend(check_post_renderers(spec, label))
    return errors


def _run_yq_json(expression: str, files: list[str], cwd: Path | None = None) -> list[Any]:
    proc = subprocess.run(
        ["yq", "--yaml-fix-merge-anchor-to-spec=true", "-o=json", "-I=0", expression, *files],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"failed to parse YAML with yq: {detail}")
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


def check_repo_apps(repo_root: Path, apps_file: Path) -> list[str]:
    selected_apps = {
        line.strip()
        for line in apps_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    if not selected_apps:
        return []

    grep_proc = subprocess.run(
        [
            "git",
            "grep",
            "-l",
            "-E",
            r"^[[:space:]]*kind:[[:space:]]*HelmRelease[[:space:]]*(#.*)?$",
            "--",
            "kubernetes/apps/**/*.yaml",
            "kubernetes/apps/**/*.yml",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if grep_proc.returncode not in (0, 1):
        detail = grep_proc.stderr.strip() or grep_proc.stdout.strip() or f"exit {grep_proc.returncode}"
        raise RuntimeError(f"failed to discover tracked HelmRelease files: {detail}")

    apps_prefix = Path("kubernetes/apps")
    candidate_files: list[str] = []
    for rel_path in sorted(line.strip() for line in grep_proc.stdout.splitlines() if line.strip()):
        try:
            app_dir = Path(rel_path).parent.relative_to(apps_prefix).as_posix()
        except ValueError:
            continue
        if app_dir in selected_apps:
            candidate_files.append(rel_path)

    if not candidate_files:
        raise RuntimeError("no tracked HelmRelease files matched selected application directories")

    errors: list[str] = []
    expr = 'select(.kind == "HelmRelease") | {"file": filename, "doc": explode(.)}'
    for start in range(0, len(candidate_files), _YQ_CHUNK_SIZE):
        chunk = candidate_files[start : start + _YQ_CHUNK_SIZE]
        for item in _run_yq_json(expr, chunk, cwd=repo_root):
            if not isinstance(item, dict):
                continue
            file_label = str(item.get("file") or "<unknown>")
            errors.extend(check_helmrelease_doc(item.get("doc"), file_label, include_values=True))
    return errors


def check_single_helmrelease(
    helmrelease_path: Path,
    values_path: Path | None,
    label: str | None,
) -> list[str]:
    effective_label = label or str(helmrelease_path)
    errors: list[str] = []
    for doc in _run_yq_json("explode(.)", [str(helmrelease_path)]):
        errors.extend(
            check_helmrelease_doc(doc, effective_label, include_values=values_path is None)
        )
    if values_path is not None:
        for values_doc in _run_yq_json("explode(.)", [str(values_path)]):
            errors.extend(check_values_mapping(values_doc, effective_label, "values"))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Reject HelmRelease values that combine a digest-pinned tag with a separate "
            "digest/sha field, and postRenderers.kustomize.images entries with digest without newTag."
        )
    )
    parser.add_argument("--repo-root", type=Path)
    parser.add_argument("--apps-file", type=Path)
    parser.add_argument("--helmrelease", type=Path)
    parser.add_argument("--values", type=Path)
    parser.add_argument("--label")
    args = parser.parse_args(argv)

    try:
        if args.repo_root is not None and args.apps_file is not None:
            if args.helmrelease is not None or args.values is not None:
                parser.error("--repo-root/--apps-file cannot be combined with --helmrelease/--values")
            errors = check_repo_apps(args.repo_root, args.apps_file)
        elif args.helmrelease is not None:
            if args.repo_root is not None or args.apps_file is not None:
                parser.error("--helmrelease cannot be combined with --repo-root/--apps-file")
            errors = check_single_helmrelease(args.helmrelease, args.values, args.label)
        else:
            parser.error("provide either --repo-root and --apps-file, or --helmrelease")
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        print(f"check-helmrelease-image-overrides: {exc}", file=sys.stderr)
        return 1

    for error in errors:
        print(error, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
