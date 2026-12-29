#!/usr/bin/env python3
"""Fail closed if any test file under scripts/tests/ is neither run in PR CI nor allowlisted."""
from __future__ import annotations

from pathlib import Path
import re
import shlex
import unittest

from lib.test_helpers import REPO_ROOT, load_yaml

TESTS_DIR = REPO_ROOT / "scripts" / "tests"

# Always-on pull-request jobs whose unconditional steps execute offline tests.
ALWAYS_ON_PR_JOBS: dict[str, tuple[str, ...]] = {
    ".github/workflows/meta-static-analysis.yaml": (
        "generated-files",
        "validation-fixtures",
    ),
    ".github/workflows/talos-validate.yaml": (
        "validate",
    ),
}

# Explicit Docker/container-only fixtures that cannot execute in the offline PR job.
CONTAINER_ONLY_ALLOWLIST: dict[str, str] = {
    "openviking-native-upgrade.py": (
        "Docker-only native backup fixture executed inside the OpenViking image "
        "by the conditional openviking-native-upgrade job."
    ),
    "test_kopiur_media_sqlite.py": (
        "Docker-only SQLite hook fixture requiring pulled Kometa and "
        "Audiobookshelf container images."
    ),
    "test_kopiur_private_file_access.py": (
        "Docker-only Linux DAC_READ_SEARCH permission regression requiring "
        "disposable Docker volumes and container capabilities."
    ),
}

_TEST_PATH_RE = re.compile(r"^(?:\./)?scripts/tests/([A-Za-z0-9_.-]+)$")
_UNITTEST_TARGET_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\.[A-Za-z_][A-Za-z0-9_.]*)?$")
_SHELL_SPLIT_TOKENS = {"&&", "||", ";", "|"}
_TEST_RUNNERS = {"bash", "node", "python", "python3", "sh"}


def discover_test_files(tests_dir: Path = TESTS_DIR) -> set[str]:
    return {
        entry.name
        for entry in tests_dir.iterdir()
        if entry.is_file() and entry.name != "__init__.py"
    }


def _split_shell_commands(script: str) -> list[list[str]]:
    """Split a shell script into command token lists, ignoring comments."""
    logical_lines: list[str] = []
    pending = ""
    for raw_line in script.splitlines():
        stripped = raw_line.strip()
        if not pending and (not stripped or stripped.startswith("#")):
            continue
        if raw_line.rstrip().endswith("\\"):
            pending += raw_line.rstrip()[:-1] + " "
        else:
            logical_lines.append(pending + raw_line)
            pending = ""
    if pending:
        logical_lines.append(pending)

    commands: list[list[str]] = []
    for line in logical_lines:
        lexer = shlex.shlex(line, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = "#"
        tokens = list(lexer)
        current: list[str] = []
        for token in tokens:
            if token in _SHELL_SPLIT_TOKENS:
                if current:
                    commands.append(current)
                    current = []
            else:
                current.append(token)
        if current:
            commands.append(current)
    return commands


def extract_executed_tests(script: str, step_env: dict[str, object] | None = None) -> set[str]:
    """Extract scripts/tests/ filenames executed by a workflow step's run script."""
    found: set[str] = set()
    step_pythonpath = str((step_env or {}).get("PYTHONPATH", ""))

    for tokens in _split_shell_commands(script):
        cmd_env: dict[str, str] = {}
        idx = 0
        while idx < len(tokens) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[idx]):
            key, value = tokens[idx].split("=", 1)
            cmd_env[key] = value
            idx += 1
        argv = tokens[idx:]
        if not argv:
            continue

        direct = _TEST_PATH_RE.fullmatch(argv[0])
        if direct:
            found.add(direct.group(1))
            continue

        runner = Path(argv[0]).name
        if runner not in _TEST_RUNNERS:
            continue

        for token in argv[1:]:
            match = _TEST_PATH_RE.fullmatch(token)
            if match:
                found.add(match.group(1))

        if (
            len(argv) >= 3
            and runner in {"python", "python3"}
            and argv[1] == "-m"
            and argv[2] == "unittest"
        ):
            rest = argv[3:]
            if rest and rest[0] == "discover":
                start_dir = ""
                pattern = ""
                i = 1
                while i < len(rest):
                    if rest[i] == "-s" and i + 1 < len(rest):
                        start_dir = rest[i + 1]
                        i += 2
                    elif rest[i] == "-p" and i + 1 < len(rest):
                        pattern = rest[i + 1]
                        i += 2
                    else:
                        i += 1
                if start_dir.rstrip("/") in {"scripts/tests", "./scripts/tests"} and pattern:
                    if not any(ch in pattern for ch in "*?[]"):
                        found.add(pattern)
                continue

            pythonpath = cmd_env.get("PYTHONPATH", step_pythonpath)
            path_entries = {p.rstrip("/") for p in pythonpath.split(":") if p}
            if path_entries & {"scripts/tests", "./scripts/tests"}:
                for arg in rest:
                    if arg.startswith("-"):
                        continue
                    match = _UNITTEST_TARGET_RE.fullmatch(arg)
                    if match:
                        found.add(f"{match.group(1)}.py")

    return found


def collect_ci_executed_tests(
    repo_root: Path = REPO_ROOT,
    workflow_jobs: dict[str, tuple[str, ...]] = ALWAYS_ON_PR_JOBS,
) -> set[str]:
    executed: set[str] = set()
    for rel_path, expected_jobs in workflow_jobs.items():
        workflow = load_yaml(repo_root / rel_path)
        triggers = workflow.get("on") or {}
        if not isinstance(triggers, dict) or "pull_request" not in triggers:
            raise AssertionError(f"{rel_path} must trigger on pull_request")
        jobs = workflow.get("jobs") or {}
        for job_name in expected_jobs:
            if job_name not in jobs:
                raise AssertionError(f"{rel_path} is missing expected job {job_name!r}")
            for step in jobs[job_name].get("steps") or []:
                if step.get("if") is not None:
                    continue
                run_script = step.get("run")
                if isinstance(run_script, str):
                    executed.update(extract_executed_tests(run_script, step.get("env")))
    return executed


def audit_test_discovery(
    test_files: set[str],
    executed_files: set[str],
    allowlist: dict[str, str],
) -> list[str]:
    errors: list[str] = []
    allowlisted = set(allowlist)

    unwired = sorted(test_files - executed_files - allowlisted)
    if unwired:
        errors.append(
            "Test files neither executed in PR CI nor allowlisted: "
            + ", ".join(unwired)
        )

    stale = sorted(allowlisted - test_files)
    if stale:
        errors.append("Allowlist entries for non-existent test files: " + ", ".join(stale))

    redundant = sorted(allowlisted & executed_files)
    if redundant:
        errors.append(
            "Allowlist entries already executed in PR CI: " + ", ".join(redundant)
        )

    blank_reasons = sorted(
        name for name, reason in allowlist.items() if not isinstance(reason, str) or not reason.strip()
    )
    if blank_reasons:
        errors.append("Allowlist entries missing an explicit reason: " + ", ".join(blank_reasons))

    return errors


class CITestDiscoveryTests(unittest.TestCase):
    def test_all_scripts_tests_are_executed_in_ci_or_allowlisted(self) -> None:
        test_files = discover_test_files()
        self.assertIn(Path(__file__).name, test_files)
        executed = collect_ci_executed_tests()
        errors = audit_test_discovery(test_files, executed, CONTAINER_ONLY_ALLOWLIST)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_guard_fails_closed_on_unwired_test_and_comments(self) -> None:
        executed = extract_executed_tests(
            "\n".join(
                [
                    "# python scripts/tests/test-commented-out.py",
                    "git diff --name-only HEAD -- scripts/tests/test-not-executed.py",
                    "python scripts/tests/test-real.py",
                    "PYTHONPATH=scripts/tests python -m unittest \\",
                    "  test_mod_a \\",
                    "  test_mod_b.OfflineTests",
                ]
            )
        )
        self.assertEqual(executed, {"test-real.py", "test_mod_a.py", "test_mod_b.py"})

        errors = audit_test_discovery(
            {
                "test-real.py",
                "test_mod_a.py",
                "test_mod_b.py",
                "test-commented-out.py",
                "test-not-executed.py",
            },
            executed,
            {"stale-entry.py": "no longer exists", "test-real.py": "   "},
        )
        self.assertEqual(len(errors), 4)
        self.assertIn("test-commented-out.py", errors[0])
        self.assertIn("test-not-executed.py", errors[0])
        self.assertIn("stale-entry.py", errors[1])
        self.assertIn("test-real.py", errors[2])
        self.assertIn("test-real.py", errors[3])


if __name__ == "__main__":
    unittest.main()
