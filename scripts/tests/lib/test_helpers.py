"""Standard-library-only shared helpers for repository Python tests."""
from __future__ import annotations

import copy
import functools
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import types
from typing import Any, Iterable

REPO_ROOT: Path = Path(__file__).resolve().parents[3]


def write_executable(path: Path, content: str) -> Path:
    """Write a script file and mark it executable by the current user."""
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def isolated_bin_dir(target_dir: Path, tools: Iterable[str]) -> Path:
    """Populate a PATH directory with symlinks to only the requested host tools."""
    target_dir.mkdir(parents=True, exist_ok=True)
    for name in tools:
        resolved = sys.executable if name == "python3" else shutil.which(name)
        if resolved is None:
            raise FileNotFoundError(f"Required tool {name!r} not found on PATH")
        link = target_dir / name
        if not link.exists():
            link.symlink_to(resolved)
    return target_dir


def clean_subprocess_env(
    bin_dir: Path | None = None,
    extra: dict[str, str] | None = None,
    *,
    isolate_path: bool = False,
) -> dict[str, str]:
    """Return a host-isolated environment for offline script and Taskfile tests."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"BASH_ENV", "ENV"}
    }
    env["KUBECONFIG"] = "/dev/null"
    if bin_dir is not None:
        env["PATH"] = str(bin_dir) if isolate_path else f"{bin_dir}:{env.get('PATH', '')}"
    if extra:
        env.update(extra)
    return env

_JSON5_COMMENT_RE = re.compile(
    r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/',
    re.DOTALL,
)
_JSON5_KEY_RE = re.compile(
    r'("(?:\\.|[^"\\])*")|([,{]\s*)([A-Za-z_$][A-Za-z0-9_$]*)(\s*:)',
)
_JSON5_TRAILING_COMMA_RE = re.compile(
    r'("(?:\\.|[^"\\])*")|,(\s*[}\]])',
)


def load_json5(path: Path | str) -> Any:
    """Parse the limited JSON5 syntax used by Renovate with stdlib only."""
    text = Path(path).read_text(encoding="utf-8")
    text = _JSON5_COMMENT_RE.sub(lambda m: m.group(1) or "", text)
    text = _JSON5_KEY_RE.sub(
        lambda m: m.group(1) or f'{m.group(2)}"{m.group(3)}"{m.group(4)}',
        text,
    )
    text = _JSON5_TRAILING_COMMA_RE.sub(
        lambda m: m.group(1) or m.group(2),
        text,
    )
    return json.loads(text)


def load_script_module(name: str, path: Path | str) -> types.ModuleType:
    """Load a standalone Python script file (with or without .py) as a module."""
    script_path = Path(path)
    spec = importlib.util.spec_from_file_location(name, script_path)
    if spec is None or spec.loader is None:
        loader = importlib.machinery.SourceFileLoader(name, str(script_path))
        spec = importlib.util.spec_from_loader(name, loader)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load Python module {name!r} from {script_path}")
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(name)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
        raise
    return module


def load_yaml_docs(
    *paths: Path | str,
    text: str | bytes | None = None,
    expression: str = ".",
    eval_all: bool = False,
    timeout: float | None = None,
    cwd: Path | str | None = None,
) -> list[Any]:
    """Parse one or more YAML files or YAML text into JSON-decoded objects via yq."""
    if text is not None and paths:
        raise ValueError("Pass either paths or text to load_yaml_docs, not both")
    if text is None and not paths:
        raise ValueError("load_yaml_docs requires at least one path or text")

    cmd = ["yq"]
    if eval_all:
        cmd.append("ea")
    cmd.extend(["-o=json", "-I=0", expression])
    if text is not None:
        cmd.append("-")
        stdin_text = text.decode("utf-8") if isinstance(text, bytes) else text
    else:
        cmd.extend(str(path) for path in paths)
        stdin_text = None

    result = subprocess.run(
        cmd,
        input=stdin_text,
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def load_yaml(
    path: Path | str | None = None,
    *,
    text: str | bytes | None = None,
    expression: str = ".",
    eval_all: bool = False,
    timeout: float | None = None,
    cwd: Path | str | None = None,
) -> Any:
    """Parse a single YAML document (or single yq expression result) via yq."""
    paths = () if path is None else (path,)
    docs = load_yaml_docs(
        *paths,
        text=text,
        expression=expression,
        eval_all=eval_all,
        timeout=timeout,
        cwd=cwd,
    )
    if len(docs) != 1:
        raise ValueError(f"Expected 1 YAML document, got {len(docs)}")
    return docs[0]


_INNER_FLUX_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^{}]*))?\}")


@functools.lru_cache(maxsize=1)
def _common_flux_vars() -> dict[str, str]:
    variables: dict[str, str] = {}
    for rel in (
        "kubernetes/flux/vars/cluster-settings.yaml",
        "kubernetes/flux/vars/volsync-schedules.yaml",
    ):
        for doc in load_yaml_docs(REPO_ROOT / rel):
            if isinstance(doc, dict):
                for key, value in (doc.get("data") or {}).items():
                    variables[str(key)] = str(value)
    return variables


def _owner_ks_vars(kustomize_dir: Path, ks_path: Path | None) -> dict[str, str]:
    rel_dir = kustomize_dir.relative_to(REPO_ROOT).as_posix()
    candidates = [ks_path] if ks_path is not None else sorted(kustomize_dir.parent.glob("*ks.yaml"))
    for candidate in candidates:
        if not candidate.exists():
            continue
        for doc in load_yaml_docs(candidate):
            if not isinstance(doc, dict) or doc.get("kind") != "Kustomization":
                continue
            spec = doc.get("spec") or {}
            path = str(spec.get("path") or "").lstrip("./").rstrip("/")
            if path == rel_dir:
                return {
                    str(k): str(v)
                    for k, v in ((spec.get("postBuild") or {}).get("substitute") or {}).items()
                }
    return {}


def _substitute_flux_vars(text: str, variables: dict[str, str]) -> str:
    for _ in range(6):
        def _replace(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            value = variables.get(name)
            if value is not None and value != "":
                return value
            if default is not None:
                return default
            return match.group(0)

        updated = _INNER_FLUX_VAR_RE.sub(_replace, text)
        if updated == text:
            break
        text = updated
    return text


@functools.lru_cache(maxsize=64)
def _render_kustomize_cached(resolved_dir: str, resolved_ks: str | None) -> tuple[Any, ...]:
    target_dir = Path(resolved_dir)
    ks_path = Path(resolved_ks) if resolved_ks is not None else None
    result = subprocess.run(
        ["kubectl", "kustomize", str(target_dir)],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    variables = dict(_common_flux_vars())
    variables.update(_owner_ks_vars(target_dir, ks_path))
    rendered = _substitute_flux_vars(result.stdout, variables)
    return tuple(load_yaml_docs(text=rendered, timeout=30))


def render_kustomize_docs(
    kustomize_dir: Path | str,
    *,
    ks_path: Path | str | None = None,
) -> list[Any]:
    """Render a Kustomize directory and apply offline Flux postBuild substitutions."""
    resolved_dir = str(Path(kustomize_dir).resolve())
    resolved_ks = str(Path(ks_path).resolve()) if ks_path is not None else None
    return [copy.deepcopy(doc) for doc in _render_kustomize_cached(resolved_dir, resolved_ks)]
