#!/usr/bin/env python3
"""Return a bounded Renovate queue hint without creating CI work."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from typing import Any

REPOSITORY = "shamubernetes/home-k8s"
MIN_CORE_REMAINING = 1500
MIN_GRAPHQL_REMAINING = 1500
MAX_ACTIVE_RUNS = 12
WORKFLOW_RUN_LOOKBACK_SECONDS = 24 * 60 * 60
WORKFLOW_RUN_SNAPSHOT_LIMIT = 1000
WORKFLOW_RUN_STATUSES = {
    "completed",
    "in_progress",
    "pending",
    "queued",
    "requested",
    "waiting",
}
ACTIVE_WORKFLOW_RUN_STATUSES = WORKFLOW_RUN_STATUSES - {"completed"}
ACTIVE_WORKFLOW_RUN_STATUS_QUERY_ORDER = (
    "requested",
    "pending",
    "queued",
    "waiting",
    "in_progress",
)
assert set(ACTIVE_WORKFLOW_RUN_STATUS_QUERY_ORDER) == ACTIVE_WORKFLOW_RUN_STATUSES
CHECK_RUN_STATUSES = {"completed", "in_progress", "pending", "queued", "requested", "waiting"}
CHECK_RUN_CONCLUSIONS = {
    "action_required",
    "cancelled",
    "failure",
    "neutral",
    "skipped",
    "stale",
    "startup_failure",
    "success",
    "timed_out",
}
CHECK_RUN_PAGE_SIZE = 100
MAX_CHECK_RUN_PAGES = 100


def gh_json(*args: str) -> Any:
    result = subprocess.run(
        ["gh", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return json.loads(result.stdout)


def fetch_check_runs(head_sha: str) -> dict[str, object]:
    first_page = gh_json(
        "api",
        f"repos/{REPOSITORY}/commits/{head_sha}/check-runs?per_page={CHECK_RUN_PAGE_SIZE}",
    )
    if not isinstance(first_page, dict):
        return {"total_count": -1, "check_runs": []}
    total_count = first_page.get("total_count")
    first_runs = first_page.get("check_runs")
    if type(total_count) is not int or not isinstance(first_runs, list) or not first_runs:
        return first_page

    runs = list(first_runs)
    page = 2
    while len(runs) < total_count and page <= MAX_CHECK_RUN_PAGES:
        next_page = gh_json(
            "api",
            f"repos/{REPOSITORY}/commits/{head_sha}/check-runs?per_page={CHECK_RUN_PAGE_SIZE}&page={page}",
        )
        if not isinstance(next_page, dict):
            return {"total_count": -1, "check_runs": []}
        page_total = next_page.get("total_count")
        page_runs = next_page.get("check_runs")
        if (
            type(page_total) is not int
            or page_total != total_count
            or not isinstance(page_runs, list)
        ):
            return {"total_count": -1, "check_runs": []}
        if not page_runs:
            break
        runs.extend(page_runs)
        page += 1

    return {"total_count": total_count, "check_runs": runs}


def checks_green(
    check_runs: dict[str, object],
    required_checks: set[tuple[str, int]],
    expected_head_sha: str,
) -> bool:
    runs = check_runs.get("check_runs")
    if not isinstance(runs, list) or not runs:
        return False

    total_count = check_runs.get("total_count")
    if type(total_count) is not int or total_count != len(runs):
        return False

    seen_ids: set[int] = set()
    latest_by_check: dict[tuple[str, int], tuple[int, str, str | None]] = {}
    for check in runs:
        if not isinstance(check, dict):
            return False
        run_id = check.get("id")
        name = check.get("name")
        if "app" not in check:
            return False
        app = check.get("app")
        if app is None:
            app_id: int | None = None
        elif isinstance(app, dict):
            raw_app_id = app.get("id")
            if type(raw_app_id) is not int or raw_app_id <= 0:
                return False
            app_id = raw_app_id
        else:
            return False

        status = check.get("status")
        conclusion = check.get("conclusion")
        if (
            type(run_id) is not int
            or run_id <= 0
            or run_id in seen_ids
            or not isinstance(name, str)
            or not name
            or status not in CHECK_RUN_STATUSES
            or (
                status == "completed"
                and (
                    not isinstance(conclusion, str)
                    or conclusion not in CHECK_RUN_CONCLUSIONS
                )
            )
            or (status != "completed" and conclusion is not None)
            or check.get("head_sha") != expected_head_sha
        ):
            return False
        seen_ids.add(run_id)

        if app_id is not None:
            key = (name, app_id)
            previous = latest_by_check.get(key)
            if previous is None or run_id > previous[0]:
                latest_by_check[key] = (run_id, status, conclusion)

    if not required_checks:
        return False
    for key in required_checks:
        latest = latest_by_check.get(key)
        if latest is None:
            return False
        _, latest_status, latest_conclusion = latest
        if latest_status != "completed" or latest_conclusion not in {
            "success",
            "neutral",
            "skipped",
        }:
            return False
    return True


def workflow_runs_valid(
    runs: object, *, expected_status: str | None = None
) -> bool:
    if not isinstance(runs, list):
        return False
    seen_ids: set[int] = set()
    for run in runs:
        if not isinstance(run, dict):
            return False
        database_id = run.get("databaseId")
        status = run.get("status")
        if (
            type(database_id) is not int
            or database_id in seen_ids
            or status not in WORKFLOW_RUN_STATUSES
            or (expected_status is not None and status != expected_status)
        ):
            return False
        seen_ids.add(database_id)
    return True


def main() -> int:
    protection = gh_json(
        "api",
        f"repos/{REPOSITORY}/branches/main/protection/required_status_checks",
    )
    configured_checks = protection.get("checks") if isinstance(protection, dict) else None
    if not isinstance(configured_checks, list):
        configured_checks = []
    required_checks = {
        (check["context"], check["app_id"])
        for check in configured_checks
        if isinstance(check, dict)
        and isinstance(check.get("context"), str)
        and type(check.get("app_id")) is int
        and check["app_id"] > 0
    }
    required_check_identity_complete = (
        bool(configured_checks) and len(required_checks) == len(configured_checks)
    )
    workflow_run_cutoff = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ",
        time.gmtime(time.time() - WORKFLOW_RUN_LOOKBACK_SECONDS),
    )
    workflow_run_snapshot = gh_json(
        "run",
        "list",
        "--repo",
        REPOSITORY,
        "--created",
        f">={workflow_run_cutoff}",
        "--limit",
        str(WORKFLOW_RUN_SNAPSHOT_LIMIT),
        "--json",
        "databaseId,status",
    )
    workflow_run_snapshot_valid = workflow_runs_valid(workflow_run_snapshot)
    workflow_run_snapshot_complete = workflow_run_snapshot_valid and (
        len(workflow_run_snapshot) < WORKFLOW_RUN_SNAPSHOT_LIMIT
    )
    recent_workflow_runs = [
        run
        for run in (
            workflow_run_snapshot if isinstance(workflow_run_snapshot, list) else []
        )
        if isinstance(run, dict)
        and run.get("status") in ACTIVE_WORKFLOW_RUN_STATUSES
    ]
    # Cover every older nonterminal state separately. The fixed creation-time
    # ranges do not overlap, and run IDs are deduplicated across status queries.
    older_workflow_run_snapshots = {
        status: gh_json(
            "run",
            "list",
            "--repo",
            REPOSITORY,
            "--created",
            f"<{workflow_run_cutoff}",
            "--status",
            status,
            "--limit",
            str(MAX_ACTIVE_RUNS),
            "--json",
            "databaseId,status",
        )
        for status in ACTIVE_WORKFLOW_RUN_STATUS_QUERY_ORDER
    }
    older_workflow_run_validity = {
        status: workflow_runs_valid(snapshot, expected_status=status)
        for status, snapshot in older_workflow_run_snapshots.items()
    }
    older_workflow_run_snapshots_valid = all(older_workflow_run_validity.values())
    older_workflow_run_snapshots_complete = (
        older_workflow_run_snapshots_valid
        and all(
            len(snapshot) < MAX_ACTIVE_RUNS
            for snapshot in older_workflow_run_snapshots.values()
        )
    )
    workflow_runs: dict[int, dict[str, Any]] = {}
    if workflow_run_snapshot_valid:
        for run in recent_workflow_runs:
            workflow_runs[run["databaseId"]] = run
    for status, snapshot in older_workflow_run_snapshots.items():
        if older_workflow_run_validity[status]:
            for run in snapshot:
                workflow_runs[run["databaseId"]] = run
    pull_requests = gh_json(
        "pr",
        "list",
        "--repo",
        REPOSITORY,
        "--state",
        "open",
        "--base",
        "main",
        "--author",
        "app/shamubot",
        "--limit",
        "100",
        "--json",
        "number,title,headRefOid,mergeable,mergeStateStatus,isDraft,updatedAt",
    )
    candidates = []
    if required_check_identity_complete:
        for pr in pull_requests:
            if (
                pr["isDraft"]
                or pr["mergeable"] != "MERGEABLE"
                or pr["mergeStateStatus"] not in {"CLEAN", "BEHIND"}
            ):
                continue
            check_runs = fetch_check_runs(pr["headRefOid"])
            if checks_green(check_runs, required_checks, pr["headRefOid"]):
                candidates.append(
                    {
                        "number": pr["number"],
                        "title": pr["title"],
                        "head_sha": pr["headRefOid"],
                        "mergeable": pr["mergeable"],
                        "merge_state": pr["mergeStateStatus"],
                        "updated_at": pr["updatedAt"],
                    }
                )
    # Sample quota after discovery so the mutation decision reflects every API
    # request the precheck itself consumed, including GraphQL PR inventory.
    rate_limit = gh_json("api", "rate_limit")
    core = rate_limit["resources"]["core"]
    graphql = rate_limit["resources"]["graphql"]

    quota_ok = core["remaining"] >= MIN_CORE_REMAINING
    graphql_quota_ok = graphql["remaining"] >= MIN_GRAPHQL_REMAINING
    run_capacity_ok = len(workflow_runs) < MAX_ACTIVE_RUNS
    mutation_allowed = (
        quota_ok
        and graphql_quota_ok
        and run_capacity_ok
        and workflow_run_snapshot_valid
        and workflow_run_snapshot_complete
        and older_workflow_run_snapshots_valid
        and older_workflow_run_snapshots_complete
        and required_check_identity_complete
    )
    context = {
        "repository": REPOSITORY,
        "open_renovate_pr_count": len(pull_requests),
        "green_precheck_candidates": candidates,
        "github_core_limit": core["limit"],
        "github_core_remaining": core["remaining"],
        "github_core_reset_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(core["reset"])
        ),
        "github_graphql_limit": graphql["limit"],
        "github_graphql_remaining": graphql["remaining"],
        "github_graphql_reset_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(graphql["reset"])
        ),
        "active_or_queued_workflow_run_count": len(workflow_runs),
        "mutation_allowed": mutation_allowed,
        "mutation_blockers": [
            blocker
            for blocked, blocker in (
                (not quota_ok, "github-core-quota-reserve"),
                (not graphql_quota_ok, "github-graphql-quota-reserve"),
                (not run_capacity_ok, "workflow-run-capacity"),
                (
                    not workflow_run_snapshot_valid
                    or not older_workflow_run_snapshots_valid,
                    "workflow-run-snapshot-malformed",
                ),
                (
                    not workflow_run_snapshot_complete
                    or not older_workflow_run_snapshots_complete,
                    "workflow-run-snapshot-truncated",
                ),
                (
                    not required_check_identity_complete,
                    "required-check-identity-incomplete",
                ),
            )
            if blocked
        ],
        "operator_contract": (
            "Read-only inventory is always allowed. Before every branch update, rerun, "
            "push, or merge, recheck quota and active runs. Never mutate more than one "
            "Renovate PR at a time. Never create no-op retrigger commits or queue-wide "
            "refresh waves. A mergeable BEHIND PR remains eligible and must not be "
            "updated solely for freshness. After a head mutation, wait for that exact "
            "head's checks to settle before another head mutation."
        ),
    }

    if not pull_requests:
        print(json.dumps({"wakeAgent": False, "context": context}, separators=(",", ":")))
        return 0

    print(json.dumps({"wakeAgent": True, "context": context}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (
        json.JSONDecodeError,
        KeyError,
        OSError,
        subprocess.SubprocessError,
        TypeError,
        ValueError,
    ) as exc:
        print(f"Renovate queue precheck failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
