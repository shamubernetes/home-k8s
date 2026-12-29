"""Standard-library-only shared helpers for repository Python tests."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import types
from typing import Any

REPO_ROOT: Path = Path(__file__).resolve().parents[3]


def write_executable(path: Path, content: str) -> Path:
    """Write a script file and mark it executable by the current user."""
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def clean_subprocess_env(
    bin_dir: Path | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a host-isolated environment for offline script and Taskfile tests."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"BASH_ENV", "ENV"}
    }
    env["KUBECONFIG"] = "/dev/null"
    if bin_dir is not None:
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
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
    spec.loader.exec_module(module)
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
