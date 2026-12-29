#!/usr/bin/env python3
"""Offline tests for GitHub label sync behavior and cross-file label consistency."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[2]
SYNC_SCRIPT = ROOT / "scripts" / "sync-github-labels"
LABELS_JSON = ROOT / ".github" / "labels.json"
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
RENOVATE_MAIN = ROOT / ".github" / "renovate.json5"
RENOVATE_DIR = ROOT / ".github" / "renovate"
LABELER_YAML = ROOT / ".github" / "labeler.yaml"
RELEASE_YAML = ROOT / ".github" / "release.yaml"
FAST_UPDATE_RUNNER = (
    ROOT / "kubernetes" / "apps" / "renovate" / "renovate" / "app" / "config" / "fast-update-runner.cjs"
)

FAKE_GH_SCRIPT = r"""#!/usr/bin/env python3
import json
import os
import pathlib
import subprocess
import sys
import urllib.parse

state_path = pathlib.Path(os.environ["FAKE_GH_STATE"])
log_path = pathlib.Path(os.environ["FAKE_GH_LOG"])
jq_bin = os.environ["FAKE_GH_JQ"]


def load_state():
    return json.loads(state_path.read_text())


def save_state(state):
    state_path.write_text(json.dumps(state))


def record(entry):
    with log_path.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")


def find_label_index(labels, target_name):
    lowered = target_name.lower()
    for idx, label in enumerate(labels):
        if label["name"].lower() == lowered:
            return idx
    return None


def main():
    args = sys.argv[1:]
    if not args or args[0] != "api":
        sys.stderr.write(f"unsupported gh command: {args}\n")
        return 2

    args = args[1:]
    method = "GET"
    paginate = False
    jq_filter = None
    fields = {}
    endpoint = None

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--method":
            method = args[i + 1].upper()
            i += 2
        elif arg == "--paginate":
            paginate = True
            i += 1
        elif arg == "--jq":
            jq_filter = args[i + 1]
            i += 2
        elif arg in ("-f", "--raw-field"):
            key, _, val = args[i + 1].partition("=")
            fields[key] = val
            i += 2
        elif arg.startswith("-"):
            sys.stderr.write(f"unsupported gh api flag: {arg}\n")
            return 2
        else:
            endpoint = arg
            i += 1

    if endpoint is None:
        sys.stderr.write("missing endpoint\n")
        return 2

    state = load_state()
    labels = state["labels"]
    path, _, _query = endpoint.partition("?")
    prefix = "repos/example/repo/labels"

    if path == prefix and method == "GET":
        fail_status = state.get("fail_list_status")
        if fail_status:
            record({"method": method, "path": endpoint, "status": fail_status})
            sys.stderr.write(f"gh: HTTP {fail_status}: API error\n")
            return 1

        page_size = state.get("page_size", 100)
        pages = [labels[idx : idx + page_size] for idx in range(0, len(labels), page_size)] or [[]]
        fail_page = state.get("fail_list_on_page")

        outputs = []
        for page_num, page in enumerate(pages, start=1):
            if fail_page == page_num:
                if outputs:
                    sys.stdout.write("\n".join(outputs) + "\n")
                    sys.stdout.flush()
                record({"method": method, "path": endpoint, "page": page_num, "status": 503})
                sys.stderr.write("gh: HTTP 503: Service Unavailable\n")
                return 1
            chunk = json.dumps(page)
            if jq_filter:
                proc = subprocess.run(
                    [jq_bin, "-r", jq_filter],
                    input=chunk,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                outputs.append(proc.stdout.rstrip("\n"))
            else:
                outputs.append(chunk)
            if not paginate:
                break

        record({"method": method, "path": endpoint, "pages": len(outputs), "status": 200})
        sys.stdout.write("\n".join(outputs) + "\n")
        return 0

    if path == prefix and method == "POST":
        name = fields.get("name", "")
        if find_label_index(labels, name) is not None:
            record({"method": method, "path": endpoint, "fields": fields, "status": 422})
            sys.stderr.write("gh: HTTP 422: Validation Failed (already_exists)\n")
            return 1
        created = {
            "name": name,
            "color": fields.get("color", ""),
            "description": fields.get("description", ""),
        }
        labels.append(created)
        save_state(state)
        record({"method": method, "path": endpoint, "fields": fields, "status": 201})
        sys.stdout.write(json.dumps(created) + "\n")
        return 0

    if path.startswith(prefix + "/"):
        encoded_name = path[len(prefix) + 1 :]
        target_name = urllib.parse.unquote(encoded_name)

        if method == "GET":
            fail_status = state.get("fail_get_status")
            if fail_status:
                record({"method": method, "path": endpoint, "status": fail_status})
                sys.stderr.write(f"gh: HTTP {fail_status}: API error\n")
                return 1
            idx = find_label_index(labels, target_name)
            if idx is None:
                record({"method": method, "path": endpoint, "status": 404})
                sys.stderr.write("gh: HTTP 404: Not Found\n")
                return 1
            record({"method": method, "path": endpoint, "status": 200})
            sys.stdout.write(json.dumps(labels[idx]) + "\n")
            return 0

        if method == "PATCH":
            idx = find_label_index(labels, target_name)
            if idx is None:
                record({"method": method, "path": endpoint, "fields": fields, "status": 404})
                sys.stderr.write("gh: HTTP 404: Not Found\n")
                return 1
            if "new_name" in fields:
                labels[idx]["name"] = fields["new_name"]
            if "color" in fields:
                labels[idx]["color"] = fields["color"]
            if "description" in fields:
                labels[idx]["description"] = fields["description"]
            save_state(state)
            record({"method": method, "path": endpoint, "fields": fields, "status": 200})
            sys.stdout.write(json.dumps(labels[idx]) + "\n")
            return 0

        if method == "DELETE":
            idx = find_label_index(labels, target_name)
            if idx is None:
                record({"method": method, "path": endpoint, "status": 404})
                sys.stderr.write("gh: HTTP 404: Not Found\n")
                return 1
            labels.pop(idx)
            save_state(state)
            record({"method": method, "path": endpoint, "status": 204})
            return 0

    sys.stderr.write(f"unsupported gh api call: {method} {endpoint}\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
"""


def load_yaml(path: pathlib.Path) -> Any:
    result = subprocess.run(
        ["yq", "-o=json", "-I=0", ".", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def load_json5(path: pathlib.Path) -> Any:
    text = path.read_text()
    # Strip /* ... */ and // comments outside double-quoted strings.
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
        else:
            if ch == '"':
                in_string = True
                out.append(ch)
                i += 1
            elif ch == "/" and i + 1 < n and text[i + 1] == "/":
                i += 2
                while i < n and text[i] != "\n":
                    i += 1
            elif ch == "/" and i + 1 < n and text[i + 1] == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    i += 1
                i += 2
            else:
                out.append(ch)
                i += 1
    cleaned = "".join(out)
    cleaned = re.sub(
        r'(?m)([,{]\s*)([A-Za-z_$][A-Za-z0-9_$]*)(\s*:)',
        r'\1"\2"\3',
        cleaned,
    )
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return json.loads(cleaned)


def collect_renovate_labels(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("labels", "addLabels") and isinstance(value, list):
                for item in value:
                    if isinstance(item, str):
                        found.add(item)
            else:
                found.update(collect_renovate_labels(value))
    elif isinstance(node, list):
        for item in node:
            found.update(collect_renovate_labels(item))
    return found


def extract_workflow_labels(workflow_path: pathlib.Path) -> tuple[set[str], dict[str, dict[str, str]]]:
    data = load_yaml(workflow_path)
    labels: set[str] = set()
    created_specs: dict[str, dict[str, str]] = {}

    for job in (data.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            uses = str(step.get("uses") or "")
            step_with = step.get("with") or {}

            if "create-pull-request" in uses and "labels" in step_with:
                raw_labels = str(step_with["labels"])
                for item in re.split(r"[\n,]", raw_labels):
                    item = item.strip()
                    if item:
                        labels.add(item)

            if "size-label-action" in uses and "sizes" in step_with:
                prefix = str(step_with.get("prefix", "size/"))
                size_map = json.loads(str(step_with["sizes"]))
                for size_name in size_map.values():
                    labels.add(f"{prefix}{size_name}")

            run_text = str(step.get("run") or "")
            if not run_text:
                continue

            step_env_json = json.dumps(step.get("env") or {})
            if "pull_request.labels" in step_env_json or "pull_request.labels" in run_text:
                for match in re.finditer(r"IN\(([^)]+)\)", run_text):
                    for quoted in re.findall(r'"([^"]+)"', match.group(1)):
                        labels.add(quoted)

            logical_lines: list[str] = []
            buf = ""
            for raw_line in run_text.splitlines():
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.endswith("\\"):
                    buf += stripped[:-1] + " "
                else:
                    logical_lines.append((buf + stripped).strip())
                    buf = ""
            if buf.strip():
                logical_lines.append(buf.strip())

            for line in logical_lines:
                if "gh label create " in line:
                    tokens = shlex.split(line)
                    idx = tokens.index("create")
                    name = tokens[idx + 1]
                    labels.add(name)
                    spec: dict[str, str] = {}
                    for opt_idx in range(idx + 2, len(tokens) - 1):
                        if tokens[opt_idx] == "--color":
                            spec["color"] = tokens[opt_idx + 1].lstrip("#")
                        elif tokens[opt_idx] == "--description":
                            spec["description"] = tokens[opt_idx + 1]
                    created_specs[name] = spec

                if re.search(r"\bgh\s+(?:issue|pr)\b", line):
                    for match in re.finditer(
                        r"--label(?:=|\s+)(?:\"([^\"]+)\"|'([^']+)'|([^\s\\]+))", line
                    ):
                        label = next(group for group in match.groups() if group is not None)
                        if not label.startswith("$"):
                            labels.add(label)

    return labels, created_specs


class SyncGithubLabelsBehaviorTest(unittest.TestCase):
    def _run_sync(
        self,
        config_labels: list[dict[str, Any]],
        initial_state: dict[str, Any],
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, Any], list[dict[str, Any]]]:
        bash_bin = shutil.which("bash")
        jq_bin = shutil.which("jq")
        self.assertIsNotNone(bash_bin, "bash must be available")
        self.assertIsNotNone(jq_bin, "jq must be available")
        assert bash_bin is not None
        assert jq_bin is not None

        with tempfile.TemporaryDirectory(prefix="sync-labels-test-") as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()

            fake_gh = bin_dir / "gh"
            fake_gh.write_text(f"#!{sys.executable}\n" + FAKE_GH_SCRIPT.split("\n", 1)[1])
            fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

            (bin_dir / "jq").symlink_to(jq_bin)

            config_path = tmp_path / "labels.json"
            config_path.write_text(json.dumps(config_labels))

            state_path = tmp_path / "state.json"
            state_path.write_text(json.dumps(initial_state))

            log_path = tmp_path / "calls.jsonl"
            log_path.write_text("")

            env = {
                "PATH": str(bin_dir),
                "GITHUB_REPOSITORY": "example/repo",
                "FAKE_GH_STATE": str(state_path),
                "FAKE_GH_LOG": str(log_path),
                "FAKE_GH_JQ": jq_bin,
                "HOME": str(tmp_path),
            }

            result = subprocess.run(
                [bash_bin, str(SYNC_SCRIPT), str(config_path)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

            final_state = json.loads(state_path.read_text())
            calls = [
                json.loads(line)
                for line in log_path.read_text().splitlines()
                if line.strip()
            ]
            return result, final_state, calls

    def test_creates_updates_renames_alias_once_and_deletes_unmanaged(self) -> None:
        config = [
            {"name": "area/ci", "color": "#0e8a16", "description": "CI and scripts"},
            {
                "name": "hold/upstream",
                "color": "ee0701",
                "aliases": ["hold", "upstream"],
                "description": "Blocked upstream",
            },
            {"name": "size/XS", "color": "009900"},
            {"name": "automation", "color": "1d76db", "description": "Managed by unattended automation"},
        ]
        initial = {
            "page_size": 2,
            "labels": [
                {"name": "area/ci", "color": "111111", "description": "old"},
                {"name": "hold", "color": "cccccc", "description": ""},
                {"name": "size/xs", "color": "123456", "description": "wrong case"},
                {"name": "obsolete", "color": "ffffff", "description": "remove me"},
            ],
        }

        result, final_state, calls = self._run_sync(config, initial)
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        by_name = {label["name"]: label for label in final_state["labels"]}
        self.assertEqual(
            by_name,
            {
                "area/ci": {"name": "area/ci", "color": "0e8a16", "description": "CI and scripts"},
                "hold/upstream": {
                    "name": "hold/upstream",
                    "color": "ee0701",
                    "description": "Blocked upstream",
                },
                "size/XS": {"name": "size/XS", "color": "009900", "description": ""},
                "automation": {
                    "name": "automation",
                    "color": "1d76db",
                    "description": "Managed by unattended automation",
                },
            },
        )

        get_calls = [call for call in calls if call["method"] == "GET"]
        self.assertEqual(len(get_calls), 1, f"expected one paginated list GET, got {get_calls}")

        alias_patches = [
            call
            for call in calls
            if call["method"] == "PATCH"
            and call["fields"].get("new_name") == "hold/upstream"
        ]
        self.assertEqual(
            len(alias_patches),
            1,
            f"alias rename must PATCH once without redundant second PATCH: {alias_patches}",
        )
        self.assertEqual(alias_patches[0]["path"], "repos/example/repo/labels/hold")

        deletes = [call["path"] for call in calls if call["method"] == "DELETE"]
        self.assertEqual(deletes, ["repos/example/repo/labels/obsolete"])

        posts = [call["fields"]["name"] for call in calls if call["method"] == "POST"]
        self.assertEqual(posts, ["automation"])

    def test_aborts_on_non_404_api_error_without_mutating(self) -> None:
        config = [{"name": "area/ci", "color": "0e8a16"}]
        initial = {
            "fail_list_status": 500,
            "fail_get_status": 500,
            "labels": [{"name": "area/ci", "color": "0e8a16", "description": ""}],
        }

        result, final_state, calls = self._run_sync(config, initial)
        self.assertNotEqual(result.returncode, 0, "non-404 API error must fail sync")
        self.assertIn("HTTP 500", result.stderr)

        mutations = [call for call in calls if call["method"] in ("POST", "PATCH", "DELETE")]
        self.assertEqual(mutations, [], f"expected no mutations on API error, got {mutations}")
        self.assertEqual(
            [label["name"] for label in final_state["labels"]],
            ["area/ci"],
        )

    def test_aborts_on_mid_pagination_error_without_partial_deletes(self) -> None:
        config = [{"name": "area/ci", "color": "0e8a16"}]
        initial = {
            "page_size": 2,
            "fail_list_on_page": 2,
            "labels": [
                {"name": "area/ci", "color": "0e8a16", "description": ""},
                {"name": "stale-page-1", "color": "ffffff", "description": ""},
                {"name": "stale-page-2", "color": "ffffff", "description": ""},
            ],
        }

        result, final_state, calls = self._run_sync(config, initial)
        self.assertNotEqual(result.returncode, 0, "mid-pagination failure must fail sync")

        deletes = [call for call in calls if call["method"] == "DELETE"]
        self.assertEqual(deletes, [], f"mid-pagination error must not delete page-1 labels: {deletes}")
        self.assertEqual(
            [label["name"] for label in final_state["labels"]],
            ["area/ci", "stale-page-1", "stale-page-2"],
        )


class GithubLabelMetadataContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.declared_entries = json.loads(LABELS_JSON.read_text())
        cls.declared_by_name = {entry["name"]: entry for entry in cls.declared_entries}

    def test_labels_json_entries_are_valid_and_case_insensitively_unique(self) -> None:
        self.assertIsInstance(self.declared_entries, list)
        self.assertTrue(self.declared_entries)
        seen_lower: set[str] = set()
        for entry in self.declared_entries:
            name = entry["name"]
            color = entry["color"].lstrip("#")
            self.assertRegex(color, r"^[0-9a-fA-F]{6}$", f"invalid color for {name}: {color}")
            lowered = name.lower()
            self.assertNotIn(lowered, seen_lower, f"duplicate label name (case-insensitive): {name}")
            seen_lower.add(lowered)

    def test_all_referenced_labels_are_declared_in_labels_json(self) -> None:
        referenced: dict[str, set[str]] = {}
        workflow_created_specs: dict[str, dict[str, str]] = {}

        for workflow in sorted(WORKFLOWS_DIR.glob("*.yaml")):
            wf_labels, created_specs = extract_workflow_labels(workflow)
            for label in wf_labels:
                referenced.setdefault(label, set()).add(workflow.relative_to(ROOT).as_posix())
            workflow_created_specs.update(created_specs)

        renovate_files = [RENOVATE_MAIN, *sorted(RENOVATE_DIR.glob("*.json5"))]
        for renovate_file in renovate_files:
            for label in collect_renovate_labels(load_json5(renovate_file)):
                referenced.setdefault(label, set()).add(renovate_file.relative_to(ROOT).as_posix())

        labeler = load_yaml(LABELER_YAML)
        for label in labeler:
            referenced.setdefault(label, set()).add(LABELER_YAML.relative_to(ROOT).as_posix())

        release = load_yaml(RELEASE_YAML)
        changelog = release.get("changelog") or {}
        for label in (changelog.get("exclude") or {}).get("labels") or []:
            if label != "*":
                referenced.setdefault(label, set()).add(RELEASE_YAML.relative_to(ROOT).as_posix())
        for category in changelog.get("categories") or []:
            for label in category.get("labels") or []:
                if label != "*":
                    referenced.setdefault(label, set()).add(RELEASE_YAML.relative_to(ROOT).as_posix())

        fast_update_text = FAST_UPDATE_RUNNER.read_text()
        for match in re.finditer(r"labels:\s*\[([^\]]+)\]", fast_update_text):
            for label in re.findall(r"['\"]([^'\"]+)['\"]", match.group(1)):
                referenced.setdefault(label, set()).add(FAST_UPDATE_RUNNER.relative_to(ROOT).as_posix())

        missing = {
            label: sorted(sources)
            for label, sources in sorted(referenced.items())
            if label not in self.declared_by_name
        }
        self.assertEqual(
            missing,
            {},
            f"labels referenced in workflows/configs are missing from .github/labels.json: {missing}",
        )

        for label, spec in sorted(workflow_created_specs.items()):
            declared = self.declared_by_name[label]
            with self.subTest(workflow_label=label):
                if "color" in spec:
                    self.assertEqual(declared["color"].lstrip("#").lower(), spec["color"].lower())
                if "description" in spec:
                    self.assertEqual(declared.get("description", ""), spec["description"])

    def test_labeler_concrete_paths_exist_and_cover_docs_and_scripts(self) -> None:
        labeler = load_yaml(LABELER_YAML)

        def patterns_for(label: str) -> list[str]:
            patterns: list[str] = []
            for rule in labeler.get(label) or []:
                for changed in rule.get("changed-files") or []:
                    globs = changed.get("any-glob-to-any-file")
                    if isinstance(globs, str):
                        patterns.append(globs)
                    elif isinstance(globs, list):
                        patterns.extend(globs)
            return patterns

        for label in labeler:
            for pattern in patterns_for(label):
                if not any(ch in pattern for ch in "*?["):
                    self.assertTrue(
                        (ROOT / pattern).exists(),
                        f".github/labeler.yaml references missing path {pattern!r} under {label}",
                    )

        docs_patterns = set(patterns_for("area/docs"))
        self.assertTrue(
            {"docs/**/*", "AGENTS.md", "CLAUDE.md", ".cursor/rules/**/*"}.issubset(docs_patterns),
            f"area/docs missing expected patterns: {docs_patterns}",
        )
        ci_patterns = set(patterns_for("area/ci"))
        self.assertTrue(
            {".github/**/*", "scripts/**/*"}.issubset(ci_patterns),
            f"area/ci missing expected patterns: {ci_patterns}",
        )

    def test_workflow_triggers_and_concurrency_contracts(self) -> None:
        enforce = load_yaml(WORKFLOWS_DIR / "meta-enforce-labels.yaml")
        pr_types = enforce["on"]["pull_request"]["types"]
        self.assertEqual(
            pr_types,
            ["opened", "reopened", "synchronize", "labeled", "unlabeled"],
        )

        label_sync = load_yaml(WORKFLOWS_DIR / "meta-label-sync.yaml")
        self.assertEqual(
            label_sync.get("concurrency"),
            {"group": "label-sync", "cancel-in-progress": False},
        )

        release_wf = load_yaml(WORKFLOWS_DIR / "schedule-release.yaml")
        self.assertIn("concurrency", release_wf)
        self.assertFalse(release_wf["concurrency"].get("cancel-in-progress", True))
        release_steps = release_wf["jobs"]["release"]["steps"]
        create_step = next(step for step in release_steps if step.get("name") == "Create Release")
        run_script = create_step["run"]
        self.assertIn("set -euo pipefail", run_script)
        self.assertIn("gh release list --limit 1 --json tagName --jq", run_script)
        self.assertNotIn("awk '{ print $1 }'", run_script)


if __name__ == "__main__":
    unittest.main()
