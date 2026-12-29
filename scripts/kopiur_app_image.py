#!/usr/bin/env python3
"""Resolve pinned app-template container images from HelmRelease manifests.

Standard-library only so recovery suites that install only Python (without yq)
can resolve the exact live image reference without duplicating hardcoded digests.
"""
from __future__ import annotations

from pathlib import Path
import re

REPO = Path(__file__).resolve().parents[1]
PINNED_IMAGE_RE = re.compile(r"^[A-Za-z0-9./:_-]+@sha256:[0-9a-f]{64}$")
KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+):(?:\s*(.*))?$")


def _strip_yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if value[0] in ("'", '"'):
        quote = value[0]
        end = value.find(quote, 1)
        if end == -1:
            raise ValueError(f"unterminated YAML string: {raw!r}")
        return value[1:end]
    # Strip YAML anchor prefix (e.g. "&app value") if present.
    if value.startswith("&"):
        parts = value.split(None, 1)
        value = parts[1] if len(parts) > 1 else ""
    if " #" in value:
        value = value.split(" #", 1)[0].rstrip()
    return value


def parse_helmrelease_app_image(text: str, *, source: str = "<manifest>") -> str:
    """Return '<repository>:<tag>' for spec.values.controllers.<one>.containers.app.image."""
    stack: list[tuple[int, str]] = []
    matches: list[dict[str, str]] = []
    current_image: dict[str, str] | None = None
    image_indent: int | None = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped == "---":
            stack.clear()
            current_image = None
            image_indent = None
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if current_image is not None and indent <= image_indent:
            current_image = None
            image_indent = None
        if stripped.startswith("- "):
            while stack and stack[-1][0] >= indent:
                stack.pop()
            continue
        match = KEY_RE.match(stripped)
        if not match:
            continue
        key, rest = match.group(1), match.group(2) or ""
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = tuple(item[1] for item in stack) + (key,)
        if current_image is not None:
            if len(stack) == 7 and key in ("repository", "tag"):
                if key in current_image:
                    raise ValueError(f"duplicate {key} in {source}")
                current_image[key] = _strip_yaml_scalar(rest)
        elif (
            len(path) == 7
            and path[0] == "spec"
            and path[1] == "values"
            and path[2] == "controllers"
            and path[4] == "containers"
            and path[5] == "app"
            and path[6] == "image"
        ):
            current_image = {}
            image_indent = indent
            matches.append(current_image)
        stack.append((indent, key))

    if len(matches) != 1:
        raise ValueError(
            f"expected exactly one controllers.<name>.containers.app.image block in {source}, found {len(matches)}"
        )
    image_spec = matches[0]
    repository = image_spec.get("repository", "")
    tag = image_spec.get("tag", "")
    if not repository or not tag:
        raise ValueError(f"missing repository or tag in {source}")
    image = f"{repository}:{tag}"
    if not PINNED_IMAGE_RE.fullmatch(image):
        raise ValueError(f"unpinned or invalid app image in {source}: {image}")
    return image


def resolve_app_image(app: str, *, category: str = "arrs", repo_root: Path | None = None) -> str:
    root = repo_root if repo_root is not None else REPO
    manifest = root / "kubernetes/apps" / category / app / "app/helmrelease.yaml"
    return parse_helmrelease_app_image(manifest.read_text(), source=str(manifest))
