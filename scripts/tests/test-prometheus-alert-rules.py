#!/usr/bin/env python3
"""Exercise OomKilled and CloudNativePG PrometheusRule alert contracts with promtool.

Run: python3 scripts/tests/test-prometheus-alert-rules.py
Requires existing yq and promtool binaries, or PROMTOOL=/path/to/promtool.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from lib.test_helpers import REPO_ROOT as ROOT, load_yaml

KUBE_PROM_HR = ROOT / "kubernetes/apps/observability/kube-prometheus-stack/app/helmrelease.yaml"
CNPG_RULES = ROOT / "kubernetes/apps/database/cloudnative-pg/cluster/prometheusrule.yaml"
PROMTOOL = os.environ.get("PROMTOOL", "promtool")


def run_promtool_suite(groups: list[dict], tests: list[dict]) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="prometheus-alert-rules-") as tmp:
        tmp_path = Path(tmp)
        rules_file = tmp_path / "rules.json"
        tests_file = tmp_path / "tests.json"
        rules_file.write_text(json.dumps({"groups": groups}), encoding="utf-8")

        check = subprocess.run(
            [PROMTOOL, "check", "rules", str(rules_file)],
            text=True,
            capture_output=True,
            check=False,
        )
        if check.returncode != 0:
            raise AssertionError(f"promtool check rules failed:\n{check.stdout}{check.stderr}")

        tests_file.write_text(
            json.dumps(
                {
                    "rule_files": ["rules.json"],
                    "evaluation_interval": "1m",
                    "tests": tests,
                }
            ),
            encoding="utf-8",
        )
        return subprocess.run(
            [PROMTOOL, "test", "rules", str(tests_file)],
            text=True,
            capture_output=True,
            check=False,
        )


class PrometheusAlertRuleTests(unittest.TestCase):
    def test_oom_killed_fires_on_single_oom_and_ignores_non_oom_or_stale(self) -> None:
        groups = load_yaml(
            KUBE_PROM_HR,
            expression='.spec.values.additionalPrometheusRulesMap."oom-rules".groups',
        )
        base_labels = 'namespace="services",pod="demo-0",container="app",uid="u1"'
        oom_labels = f'{base_labels},reason="OOMKilled"'
        err_labels = f'{base_labels},reason="Error"'
        expected_alert = {
            "exp_labels": {
                "severity": "critical",
                "namespace": "services",
                "pod": "demo-0",
                "container": "app",
                "uid": "u1",
            },
            "exp_annotations": {
                "summary": "Container app in pod services/demo-0 has been OOMKilled 1 times in the last 10 minutes.",
            },
        }
        tests = [
            {
                "name": "single OOMKill fires immediately after 0->1 reason transition",
                "interval": "1m",
                "input_series": [
                    {
                        "series": f"kube_pod_container_status_restarts_total{{{base_labels}}}",
                        "values": "0+0x10 1+0x15",
                    },
                    {
                        "series": f"kube_pod_container_status_last_terminated_reason{{{oom_labels}}}",
                        "values": "0+0x10 1+0x15",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "11m",
                        "alertname": "OomKilled",
                        "exp_alerts": [expected_alert],
                    },
                    {
                        "eval_time": "25m",
                        "alertname": "OomKilled",
                        "exp_alerts": [],
                    },
                ],
            },
            {
                "name": "single OOMKill on newly created pod younger than 10m fires",
                "interval": "1m",
                "input_series": [
                    {
                        "series": f"kube_pod_container_status_restarts_total{{{base_labels}}}",
                        "values": "_ _ 0 0 1 1",
                    },
                    {
                        "series": f"kube_pod_container_status_last_terminated_reason{{{oom_labels}}}",
                        "values": "_ _ _ _ 1 1",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "4m",
                        "alertname": "OomKilled",
                        "exp_alerts": [
                            {
                                "exp_labels": expected_alert["exp_labels"],
                                "exp_annotations": {
                                    "summary": "Container app in pod services/demo-0 has been OOMKilled 1 times in the last 10 minutes.",
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "name": "historical OOMKill followed later by a non-OOM Error restart does not fire",
                "interval": "1m",
                "input_series": [
                    {
                        "series": f"kube_pod_container_status_restarts_total{{{base_labels}}}",
                        "values": "1+0x20 2+0x10",
                    },
                    {
                        "series": f"kube_pod_container_status_last_terminated_reason{{{oom_labels}}}",
                        "values": "1+0x20 0+0x10",
                    },
                    {
                        "series": f"kube_pod_container_status_last_terminated_reason{{{err_labels}}}",
                        "values": "0+0x20 1+0x10",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "22m",
                        "alertname": "OomKilled",
                        "exp_alerts": [],
                    },
                ],
            },
            {
                "name": "non-OOM restart does not fire",
                "interval": "1m",
                "input_series": [
                    {
                        "series": f"kube_pod_container_status_restarts_total{{{base_labels}}}",
                        "values": "0+0x10 1+0x5",
                    },
                    {
                        "series": f"kube_pod_container_status_last_terminated_reason{{{err_labels}}}",
                        "values": "0+0x10 1+0x5",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "11m",
                        "alertname": "OomKilled",
                        "exp_alerts": [],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_cnpg_backends_waiting_and_deadlocks(self) -> None:
        groups = load_yaml(CNPG_RULES, expression=".spec.groups")
        tests = [
            {
                "name": "BackendsWaiting fires after 5m above 5 waiting backends on timescaledb18",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'cnpg_backends_waiting_total{namespace="database",pod="timescaledb18-1"}',
                        "values": "0 6+0x10",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "4m",
                        "alertname": "BackendsWaiting",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "6m",
                        "alertname": "BackendsWaiting",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "namespace": "database",
                                    "pod": "timescaledb18-1",
                                },
                                "exp_annotations": {
                                    "description": "Pod timescaledb18-1 has 6 backends waiting on locks for more than 5 minutes.",
                                    "summary": "More than 5 PostgreSQL backends are waiting on locks.",
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "name": "BackendsWaiting ignores brief spikes and counts at or below 5",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'cnpg_backends_waiting_total{namespace="database",pod="postgres17-1"}',
                        "values": "0 12 12 12 0+0x8",
                    },
                    {
                        "series": 'cnpg_backends_waiting_total{namespace="database",pod="timescaledb18-2"}',
                        "values": "5+0x12",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "6m",
                        "alertname": "BackendsWaiting",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "10m",
                        "alertname": "BackendsWaiting",
                        "exp_alerts": [],
                    },
                ],
            },
            {
                "name": "DatabaseDeadlockConflicts ignores static historical deadlocks and fires on active bursts",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'cnpg_pg_stat_database_deadlocks{namespace="database",pod="postgres17-1",datname="historical"}',
                        "values": "25+0x45",
                    },
                    {
                        "series": 'cnpg_pg_stat_database_deadlocks{namespace="database",pod="postgres17-1",datname="burst"}',
                        "values": "25+0x15 28 31 34 37+0x25",
                    },
                    {
                        "series": 'cnpg_pg_stat_database_deadlocks{namespace="database",pod="postgres17-1",datname="minor"}',
                        "values": "25+0x15 30+0x25",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "15m",
                        "alertname": "DatabaseDeadlockConflicts",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "20m",
                        "alertname": "DatabaseDeadlockConflicts",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "namespace": "database",
                                    "pod": "postgres17-1",
                                    "datname": "burst",
                                },
                                "exp_annotations": {
                                    "description": "Pod postgres17-1 database burst had 13 deadlock conflicts in the last 15 minutes.",
                                    "summary": "Database deadlock conflicts exceeded 10 in the last 15 minutes.",
                                },
                            }
                        ],
                    },
                    {
                        "eval_time": "40m",
                        "alertname": "DatabaseDeadlockConflicts",
                        "exp_alerts": [],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_cnpg_postgres_backup_too_old(self) -> None:
        groups = load_yaml(CNPG_RULES, expression=".spec.groups")
        expected_alert = {
            "exp_labels": {
                "severity": "warning",
                "namespace": "database",
                "job": "database/postgres17",
            },
            "exp_annotations": {
                "description": (
                    "PostgreSQL cluster database/postgres17 in namespace database "
                    "has not completed a Barman base backup in the last 36 hours "
                    "(or no backup timestamp metric is reported)."
                ),
                "summary": "PostgreSQL Barman base backup is missing or older than 36 hours.",
            },
        }
        tests = [
            {
                "name": "fires once per cluster after 36h stale backup and ignores fresh cluster",
                "interval": "5m",
                "input_series": [
                    {
                        "series": 'barman_cloud_cloudnative_pg_io_last_available_backup_timestamp{namespace="database",job="database/postgres17",pod="postgres17-1",container="postgres",endpoint="metrics"}',
                        "values": "3600+0x460",
                    },
                    {
                        "series": 'barman_cloud_cloudnative_pg_io_last_available_backup_timestamp{namespace="database",job="database/postgres17",pod="postgres17-2",container="postgres",endpoint="metrics"}',
                        "values": "3600+0x460",
                    },
                    {
                        "series": 'barman_cloud_cloudnative_pg_io_last_available_backup_timestamp{namespace="database",job="database/timescaledb18",pod="timescaledb18-1",container="postgres",endpoint="metrics"}',
                        "values": "108000+0x460",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "37h10m",
                        "alertname": "PostgresBackupTooOld",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "37h20m",
                        "alertname": "PostgresBackupTooOld",
                        "exp_alerts": [expected_alert],
                    },
                ],
            },
            {
                "name": "fires when cnpg_collector_up is 1 with no backup timestamp and ignores collector down",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'cnpg_collector_up{cluster="postgres17",namespace="database",job="database/postgres17",pod="postgres17-1"}',
                        "values": "1+0x25",
                    },
                    {
                        "series": 'cnpg_collector_up{cluster="postgres17",namespace="database",job="database/postgres17",pod="postgres17-2"}',
                        "values": "1+0x25",
                    },
                    {
                        "series": 'cnpg_collector_up{cluster="timescaledb18",namespace="database",job="database/timescaledb18",pod="timescaledb18-1"}',
                        "values": "0+0x25",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "10m",
                        "alertname": "PostgresBackupTooOld",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "16m",
                        "alertname": "PostgresBackupTooOld",
                        "exp_alerts": [expected_alert],
                    },
                ],
            },
            {
                "name": "fires when backup timestamp is zero",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'barman_cloud_cloudnative_pg_io_last_available_backup_timestamp{namespace="database",job="database/postgres17",pod="postgres17-1"}',
                        "values": "0+0x20",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "16m",
                        "alertname": "PostgresBackupTooOld",
                        "exp_alerts": [expected_alert],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
