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

from lib.test_helpers import REPO_ROOT as ROOT, load_yaml, load_yaml_docs

KUBE_PROM_HR = ROOT / "kubernetes/apps/observability/kube-prometheus-stack/app/helmrelease.yaml"
ALERTMANAGER_CFG = ROOT / "kubernetes/apps/observability/kube-prometheus-stack/app/alertmanagerconfig.yaml"
CNPG_RULES = ROOT / "kubernetes/apps/database/cloudnative-pg/cluster/prometheusrule.yaml"
CERT_MANAGER_RULES = ROOT / "kubernetes/apps/cert-manager/cert-manager/app/prometheusrule.yaml"
EXTERNAL_DNS_CF_RULES = ROOT / "kubernetes/apps/network/external-dns/cloudflare/prometheusrule.yaml"
EXTERNAL_DNS_UNIFI_RULES = ROOT / "kubernetes/apps/network/external-dns/unifi/prometheusrule.yaml"
FLUX_RULES = ROOT / "kubernetes/apps/flux-system/monitoring/app/prometheusrule.yaml"
FLUX_PROVIDER = ROOT / "kubernetes/apps/flux-system/monitoring/app/provider.yaml"
FLUX_ALERT = ROOT / "kubernetes/apps/flux-system/monitoring/app/alert.yaml"
TALOS_LOGS_RELAY_RULES = (
    ROOT / "kubernetes/apps/observability-agents/talos-logs-relay/app/prometheusrule.yaml"
)
TALOS_BACKUP_RULES = (
    ROOT / "kubernetes/apps/system-upgrade/talos-backup/app/prometheusrule.yaml"
)
CEPH_STORAGE_RULES = (
    ROOT / "kubernetes/apps/observability/kube-prometheus-stack/app/ceph-storage-prometheusrule.yaml"
)
SMARTCTL_RULES = ROOT / "kubernetes/apps/observability-agents/smartctl-exporter/app/prometheusrule.yaml"
BLACKBOX_RULES = ROOT / "kubernetes/apps/observability/blackbox-exporter/app/prometheusrule.yaml"
INTERMISSION_RULES = ROOT / "kubernetes/apps/media/intermission/app/prometheusrule.yaml"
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
                "application_name": "barman_cloud_backup",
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

    def test_cert_manager_alerts(self) -> None:
        self.assertTrue(CERT_MANAGER_RULES.exists(), f"missing {CERT_MANAGER_RULES}")
        groups = load_yaml(CERT_MANAGER_RULES, expression=".spec.groups")
        tests = [
            {
                "name": "CertManagerAbsent fires when job is missing and stays quiet when up",
                "interval": "1m",
                "input_series": [],
                "alert_rule_test": [
                    {"eval_time": "9m", "alertname": "CertManagerAbsent", "exp_alerts": []},
                    {
                        "eval_time": "11m",
                        "alertname": "CertManagerAbsent",
                        "exp_alerts": [
                            {
                                "exp_labels": {"severity": "critical"},
                                "exp_annotations": {
                                    "description": "New certificates will not be able to be minted, and existing ones can't be renewed until cert-manager is back.",
                                    "summary": "cert-manager has disappeared from Prometheus service discovery.",
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "name": "CertManagerCertNotReady fires only on condition!=True == 1",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'up{job="cert-manager",namespace="cert-manager"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'certmanager_certificate_ready_status{condition="False",exported_namespace="network",name="broken-cert",namespace="cert-manager"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'certmanager_certificate_ready_status{condition="True",exported_namespace="network",name="healthy-cert",namespace="cert-manager"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'certmanager_certificate_ready_status{condition="False",exported_namespace="network",name="healthy-cert",namespace="cert-manager"}',
                        "values": "0+0x20",
                    },
                ],
                "alert_rule_test": [
                    {"eval_time": "11m", "alertname": "CertManagerAbsent", "exp_alerts": []},
                    {"eval_time": "9m", "alertname": "CertManagerCertNotReady", "exp_alerts": []},
                    {
                        "eval_time": "11m",
                        "alertname": "CertManagerCertNotReady",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "critical",
                                    "condition": "False",
                                    "exported_namespace": "network",
                                    "name": "broken-cert",
                                    "namespace": "cert-manager",
                                },
                                "exp_annotations": {
                                    "description": "This certificate has not been ready to serve traffic for at least 10m. If the cert is being renewed or there is another valid cert the ingress controller may be able to serve that instead.",
                                    "summary": "The cert network/broken-cert is not ready to serve traffic.",
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "name": "CertManagerHittingRateLimits fires on sustained HTTP 429 responses",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'certmanager_http_acme_client_request_count{host="acme-v02.api.letsencrypt.org",status="429"}',
                        "values": "0+1x15",
                    },
                    {
                        "series": 'certmanager_http_acme_client_request_count{host="acme-v02.api.letsencrypt.org",status="200"}',
                        "values": "0+5x15",
                    },
                ],
                "alert_rule_test": [
                    {"eval_time": "4m", "alertname": "CertManagerHittingRateLimits", "exp_alerts": []},
                    {
                        "eval_time": "7m",
                        "alertname": "CertManagerHittingRateLimits",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "critical",
                                    "host": "acme-v02.api.letsencrypt.org",
                                },
                                "exp_annotations": {
                                    "description": "Depending on the rate limit, cert-manager may be unable to generate certificates for up to a week.",
                                    "summary": "Cert manager hitting LetsEncrypt rate limits.",
                                },
                            }
                        ],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_external_dns_alerts(self) -> None:
        for path, job, absent_name, stalled_name in (
            (
                EXTERNAL_DNS_CF_RULES,
                "external-dns-cloudflare",
                "ExternalDNSCloudflareAbsent",
                "ExternalDNSCloudflareSyncStalled",
            ),
            (
                EXTERNAL_DNS_UNIFI_RULES,
                "external-dns-unifi",
                "ExternalDNSUnifiAbsent",
                "ExternalDNSUnifiSyncStalled",
            ),
        ):
            with self.subTest(job=job):
                self.assertTrue(path.exists(), f"missing {path}")
                groups = load_yaml(path, expression=".spec.groups")
                tests = [
                    {
                        "name": f"{absent_name} fires when controller scrape target is missing",
                        "interval": "1m",
                        "input_series": [],
                        "alert_rule_test": [
                            {"eval_time": "14m", "alertname": absent_name, "exp_alerts": []},
                            {
                                "eval_time": "16m",
                                "alertname": absent_name,
                                "exp_alerts": [
                                    {
                                        "exp_labels": {
                                            "severity": "critical",
                                        },
                                        "exp_annotations": {
                                            "summary": f"{job} has disappeared from Prometheus target discovery.",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "name": f"{stalled_name} fires after 15m without sync and stays quiet when fresh",
                        "interval": "1m",
                        "input_series": [
                            {
                                "series": f'up{{job="{job}",namespace="network",container="external-dns"}}',
                                "values": "1+0x30",
                            },
                            {
                                "series": f'external_dns_controller_last_sync_timestamp_seconds{{job="{job}",namespace="network",container="external-dns"}}',
                                "values": "60+0x30",
                            },
                        ],
                        "alert_rule_test": [
                            {"eval_time": "16m", "alertname": absent_name, "exp_alerts": []},
                            {"eval_time": "15m", "alertname": stalled_name, "exp_alerts": []},
                            {
                                "eval_time": "22m",
                                "alertname": stalled_name,
                                "exp_alerts": [
                                    {
                                        "exp_labels": {
                                            "severity": "warning",
                                            "job": job,
                                            "namespace": "network",
                                        },
                                        "exp_annotations": {
                                            "description": f"{job} in namespace network has not completed a DNS sync in more than 15 minutes.",
                                            "summary": f"{job} DNS reconciliation is stalled.",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "name": f"{stalled_name} stays quiet while sync timestamp advances",
                        "interval": "1m",
                        "input_series": [
                            {
                                "series": f'up{{job="{job}",namespace="network",container="external-dns"}}',
                                "values": "1+0x25",
                            },
                            {
                                "series": f'external_dns_controller_last_sync_timestamp_seconds{{job="{job}",namespace="network",container="external-dns"}}',
                                "values": "0+60x25",
                            },
                        ],
                        "alert_rule_test": [
                            {"eval_time": "25m", "alertname": stalled_name, "exp_alerts": []},
                        ],
                    },
                ]
                result = run_promtool_suite(groups, tests)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_flux_instance_alerts(self) -> None:
        groups = load_yaml(FLUX_RULES, expression=".spec.groups")
        tests = [
            {
                "name": "FluxInstanceAbsent fires when flux_instance_info is missing",
                "interval": "1m",
                "input_series": [],
                "alert_rule_test": [
                    {"eval_time": "14m", "alertname": "FluxInstanceAbsent", "exp_alerts": []},
                    {
                        "eval_time": "16m",
                        "alertname": "FluxInstanceAbsent",
                        "exp_alerts": [
                            {
                                "exp_labels": {"severity": "critical"},
                                "exp_annotations": {
                                    "summary": "FluxInstance metric has disappeared from Prometheus target discovery.",
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "name": "FluxInstanceNotReady fires on unready unsuspended instance and ignores healthy or suspended",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'flux_instance_info{exported_namespace="flux-system",name="flux",ready="False",reason="ReconciliationFailed",suspended="False"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'flux_instance_info{exported_namespace="flux-system",name="flux-suspended",ready="False",reason="Suspended",suspended="True"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'flux_instance_info{exported_namespace="flux-system",name="flux-healthy",ready="True",reason="ReconciliationSucceeded",suspended="False"}',
                        "values": "1+0x20",
                    },
                ],
                "alert_rule_test": [
                    {"eval_time": "16m", "alertname": "FluxInstanceAbsent", "exp_alerts": []},
                    {"eval_time": "14m", "alertname": "FluxInstanceNotReady", "exp_alerts": []},
                    {
                        "eval_time": "16m",
                        "alertname": "FluxInstanceNotReady",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "critical",
                                    "exported_namespace": "flux-system",
                                    "name": "flux",
                                    "reason": "ReconciliationFailed",
                                },
                                "exp_annotations": {
                                    "summary": "FluxInstance flux-system/flux is not ready (ReconciliationFailed).",
                                },
                            }
                        ],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_network_receive_errors_and_link_flap(self) -> None:
        groups = load_yaml(
            KUBE_PROM_HR,
            expression='.spec.values.additionalPrometheusRulesMap."network-rules".groups',
        )
        self.assertIsNotNone(groups, "missing network-rules in kube-prometheus-stack HelmRelease")
        tests = [
            {
                "name": "NetworkReceiveErrors fires warning at >0.1/s, critical at >1/s, and ignores virtual devices",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'node_network_receive_errs_total{job="node-exporter",instance="10.100.47.35:9100",kubernetes_node="k8s-oceanus",device="enp2s0"}',
                        "values": "0+30x15",
                    },
                    {
                        "series": 'node_network_receive_errs_total{job="node-exporter",instance="10.100.47.48:9100",kubernetes_node="k8s-tethys",device="enp2s0"}',
                        "values": "0+120x15",
                    },
                    {
                        "series": 'node_network_receive_errs_total{job="node-exporter",instance="10.100.47.35:9100",kubernetes_node="k8s-oceanus",device="veth1234"}',
                        "values": "0+300x15",
                    },
                ],
                "alert_rule_test": [
                    {"eval_time": "4m", "alertname": "NetworkReceiveErrors", "exp_alerts": []},
                    {
                        "eval_time": "10m",
                        "alertname": "NetworkReceiveErrors",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "job": "node-exporter",
                                    "instance": "10.100.47.35:9100",
                                    "kubernetes_node": "k8s-oceanus",
                                    "device": "enp2s0",
                                },
                                "exp_annotations": {
                                    "description": "Host NIC enp2s0 on k8s-oceanus is experiencing 0.50 receive errors/s over the last 5 minutes.",
                                    "summary": "Host NIC enp2s0 on k8s-oceanus has elevated receive errors.",
                                },
                            },
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "job": "node-exporter",
                                    "instance": "10.100.47.48:9100",
                                    "kubernetes_node": "k8s-tethys",
                                    "device": "enp2s0",
                                },
                                "exp_annotations": {
                                    "description": "Host NIC enp2s0 on k8s-tethys is experiencing 2.00 receive errors/s over the last 5 minutes.",
                                    "summary": "Host NIC enp2s0 on k8s-tethys has elevated receive errors.",
                                },
                            },
                            {
                                "exp_labels": {
                                    "severity": "critical",
                                    "job": "node-exporter",
                                    "instance": "10.100.47.48:9100",
                                    "kubernetes_node": "k8s-tethys",
                                    "device": "enp2s0",
                                },
                                "exp_annotations": {
                                    "description": "Host NIC enp2s0 on k8s-tethys is experiencing 2.00 receive errors/s over the last 5 minutes.",
                                    "summary": "Host NIC enp2s0 on k8s-tethys has critical receive errors.",
                                },
                            },
                        ],
                    },
                ],
            },
            {
                "name": "NetworkLinkFlap suppresses boot grace period and fires on post-boot physical link flaps",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'node_boot_time_seconds{job="node-exporter",instance="10.100.47.35:9100",kubernetes_node="k8s-oceanus"}',
                        "values": "0+0x35",
                    },
                    {
                        "series": 'node_network_carrier_changes_total{job="node-exporter",instance="10.100.47.35:9100",kubernetes_node="k8s-oceanus",device="enp2s0"}',
                        "values": "0 2 4 6 6+0x20 8 10 10+0x10",
                    },
                    {
                        "series": 'node_network_carrier_changes_total{job="node-exporter",instance="10.100.47.35:9100",kubernetes_node="k8s-oceanus",device="cilium_host"}',
                        "values": "0+2x35",
                    },
                ],
                "alert_rule_test": [
                    {"eval_time": "10m", "alertname": "NetworkLinkFlap", "exp_alerts": []},
                    {"eval_time": "20m", "alertname": "NetworkLinkFlap", "exp_alerts": []},
                    {
                        "eval_time": "28m",
                        "alertname": "NetworkLinkFlap",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "job": "node-exporter",
                                    "instance": "10.100.47.35:9100",
                                    "kubernetes_node": "k8s-oceanus",
                                    "device": "enp2s0",
                                },
                                "exp_annotations": {
                                    "description": "Host NIC enp2s0 on k8s-oceanus recorded 4 carrier state changes in the last 15 minutes.",
                                    "summary": "Host NIC enp2s0 on k8s-oceanus is flapping.",
                                },
                            }
                        ],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_network_receive_errors_inhibit_rules(self) -> None:
        inhibit_rules = load_yaml(ALERTMANAGER_CFG, expression=".spec.inhibitRules")
        per_interface = [
            rule
            for rule in inhibit_rules
            if rule.get("equal") == ["alertname", "instance", "device"]
            and {"name": "alertname", "value": "NetworkReceiveErrors", "matchType": "="} in rule.get("sourceMatch", [])
            and {"name": "severity", "value": "critical", "matchType": "="} in rule.get("sourceMatch", [])
            and {"name": "alertname", "value": "NetworkReceiveErrors", "matchType": "="} in rule.get("targetMatch", [])
            and {"name": "severity", "value": "warning", "matchType": "="} in rule.get("targetMatch", [])
        ]
        self.assertEqual(len(per_interface), 1, f"expected per-interface NetworkReceiveErrors inhibitRule, got {inhibit_rules}")

        generic_ns = [
            rule
            for rule in inhibit_rules
            if rule.get("equal") == ["alertname", "namespace"]
            and {"name": "severity", "value": "critical", "matchType": "="} in rule.get("sourceMatch", [])
        ]
        self.assertEqual(len(generic_ns), 1)
        self.assertIn(
            {"name": "alertname", "value": "NetworkReceiveErrors", "matchType": "!="},
            generic_ns[0].get("sourceMatch", []),
        )
        self.assertIn(
            {"name": "alertname", "value": "NetworkReceiveErrors", "matchType": "!="},
            generic_ns[0].get("targetMatch", []),
        )

    def test_talos_logs_not_shipping_fires_on_errors_drops_and_chunk_backlog(self) -> None:
        groups = load_yaml(TALOS_LOGS_RELAY_RULES, expression=".spec.groups")
        tests = [
            {
                "name": "single output error batch fires after 15m because 30m window outlasts for",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'fluentbit_output_errors_total{job="talos-logs-relay",name="victorialogs",pod="talos-logs-relay-a"}',
                        "values": "0+0x5 1+0x35",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "19m",
                        "alertname": "TalosLogsNotShipping",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "21m",
                        "alertname": "TalosLogsNotShipping",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "critical",
                                    "pod": "talos-logs-relay-a",
                                },
                                "exp_annotations": {
                                    "summary": "Relay talos-logs-relay-a cannot deliver the Talos logs of its node to VictoriaLogs.",
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "name": "dropped records fire after 15m",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'fluentbit_output_dropped_records_total{job="talos-logs-relay",name="victorialogs",pod="talos-logs-relay-b"}',
                        "values": "0+0x5 2+0x35",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "21m",
                        "alertname": "TalosLogsNotShipping",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "critical",
                                    "pod": "talos-logs-relay-b",
                                },
                                "exp_annotations": {
                                    "summary": "Relay talos-logs-relay-b cannot deliver the Talos logs of its node to VictoriaLogs.",
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "name": "sustained fs chunk backlog above 10 fires while brief spikes and <=10 stay quiet",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'fluentbit_storage_fs_chunks{job="talos-logs-relay",pod="talos-logs-relay-stalled"}',
                        "values": "0 11+0x25",
                    },
                    {
                        "series": 'fluentbit_storage_fs_chunks{job="talos-logs-relay",pod="talos-logs-relay-spike"}',
                        "values": "0 20 20 20 0+0x25",
                    },
                    {
                        "series": 'fluentbit_storage_fs_chunks{job="talos-logs-relay",pod="talos-logs-relay-at-limit"}',
                        "values": "10+0x25",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "15m",
                        "alertname": "TalosLogsNotShipping",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "17m",
                        "alertname": "TalosLogsNotShipping",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "critical",
                                    "pod": "talos-logs-relay-stalled",
                                },
                                "exp_annotations": {
                                    "summary": "Relay talos-logs-relay-stalled cannot deliver the Talos logs of its node to VictoriaLogs.",
                                },
                            }
                        ],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_talos_etcd_backup_alerts(self) -> None:
        self.assertTrue(TALOS_BACKUP_RULES.exists(), f"missing {TALOS_BACKUP_RULES}")
        groups = load_yaml(TALOS_BACKUP_RULES, expression=".spec.groups")
        tests = [
            {
                "name": "TalosEtcdBackupFailed fires on failed run newer than last success and clears after recovery",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'kube_cronjob_created{namespace="system-upgrade",cronjob="talos-backup"}',
                        "values": "1000+0x50",
                    },
                    {
                        "series": 'kube_cronjob_status_last_successful_time{namespace="system-upgrade",cronjob="talos-backup"}',
                        "values": "2000+0x30 4000+0x20",
                    },
                    {
                        "series": 'kube_job_owner{namespace="system-upgrade",job_name="talos-backup-failed",owner_kind="CronJob",owner_name="talos-backup"}',
                        "values": "1+0x50",
                    },
                    {
                        "series": 'kube_job_created{namespace="system-upgrade",job_name="talos-backup-failed"}',
                        "values": "3000+0x50",
                    },
                    {
                        "series": 'kube_job_status_failed{namespace="system-upgrade",job_name="talos-backup-failed"}',
                        "values": "0+0x5 2+0x45",
                    },
                ],
                "alert_rule_test": [
                    {"eval_time": "19m", "alertname": "TalosEtcdBackupFailed", "exp_alerts": []},
                    {
                        "eval_time": "21m",
                        "alertname": "TalosEtcdBackupFailed",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "namespace": "system-upgrade",
                                    "owner_name": "talos-backup",
                                },
                                "exp_annotations": {
                                    "summary": "Talos etcd snapshot CronJob system-upgrade/talos-backup failed.",
                                    "description": "The latest scheduled run of system-upgrade/talos-backup failed after the last successful etcd snapshot.",
                                },
                            }
                        ],
                    },
                    {"eval_time": "32m", "alertname": "TalosEtcdBackupFailed", "exp_alerts": []},
                ],
            },
            {
                "name": "TalosEtcdBackupFailed fires when first run fails before any success timestamp exists",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'kube_cronjob_created{namespace="system-upgrade",cronjob="talos-backup"}',
                        "values": "1000+0x25",
                    },
                    {
                        "series": 'kube_job_owner{namespace="system-upgrade",job_name="talos-backup-first",owner_kind="CronJob",owner_name="talos-backup"}',
                        "values": "1+0x25",
                    },
                    {
                        "series": 'kube_job_created{namespace="system-upgrade",job_name="talos-backup-first"}',
                        "values": "1200+0x25",
                    },
                    {
                        "series": 'kube_job_status_failed{namespace="system-upgrade",job_name="talos-backup-first"}',
                        "values": "1+0x25",
                    },
                ],
                "alert_rule_test": [
                    {"eval_time": "14m", "alertname": "TalosEtcdBackupFailed", "exp_alerts": []},
                    {
                        "eval_time": "16m",
                        "alertname": "TalosEtcdBackupFailed",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "namespace": "system-upgrade",
                                    "owner_name": "talos-backup",
                                },
                                "exp_annotations": {
                                    "summary": "Talos etcd snapshot CronJob system-upgrade/talos-backup failed.",
                                    "description": "The latest scheduled run of system-upgrade/talos-backup failed after the last successful etcd snapshot.",
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "name": "TalosEtcdBackupStale stays quiet within 36h and fires after 36h since last success",
                "interval": "5m",
                "input_series": [
                    {
                        "series": 'kube_cronjob_created{namespace="system-upgrade",cronjob="talos-backup"}',
                        "values": "0+0x460",
                    },
                    {
                        "series": 'kube_cronjob_status_last_successful_time{namespace="system-upgrade",cronjob="talos-backup"}',
                        "values": "3600+0x460",
                    },
                ],
                "alert_rule_test": [
                    {"eval_time": "37h10m", "alertname": "TalosEtcdBackupStale", "exp_alerts": []},
                    {
                        "eval_time": "37h20m",
                        "alertname": "TalosEtcdBackupStale",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "namespace": "system-upgrade",
                                    "cronjob": "talos-backup",
                                },
                                "exp_annotations": {
                                    "summary": "Talos etcd snapshot CronJob system-upgrade/talos-backup has not succeeded in over 36 hours.",
                                    "description": "system-upgrade/talos-backup has no successful etcd snapshot recorded within the last 36 hours.",
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "name": "TalosEtcdBackupStale waits 36h on new CronJob before alerting when never succeeded",
                "interval": "5m",
                "input_series": [
                    {
                        "series": 'kube_cronjob_created{namespace="system-upgrade",cronjob="talos-backup"}',
                        "values": "3600+0x460",
                    },
                ],
                "alert_rule_test": [
                    {"eval_time": "1h", "alertname": "TalosEtcdBackupStale", "exp_alerts": []},
                    {"eval_time": "37h10m", "alertname": "TalosEtcdBackupStale", "exp_alerts": []},
                    {
                        "eval_time": "37h20m",
                        "alertname": "TalosEtcdBackupStale",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "namespace": "system-upgrade",
                                    "cronjob": "talos-backup",
                                },
                                "exp_annotations": {
                                    "summary": "Talos etcd snapshot CronJob system-upgrade/talos-backup has not succeeded in over 36 hours.",
                                    "description": "system-upgrade/talos-backup has no successful etcd snapshot recorded within the last 36 hours.",
                                },
                            }
                        ],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ceph_storage_readonly_and_fencing_rules(self) -> None:
        groups = load_yaml(CEPH_STORAGE_RULES, expression=".spec.groups")
        pod_uid = "d108d9e0-f1fb-4dd9-9dc7-089c6671dce2"
        non_pvc_uid = "11111111-2222-3333-4444-555555555555"
        pv_name = "pvc-ad642f18-cb5c-487e-a6cc-f524a3a3a0c2"
        csi_mp = f"/var/lib/kubelet/pods/{pod_uid}/volumes/kubernetes.io~csi/{pv_name}/mount"
        local_mp = f"/var/lib/kubelet/pods/{non_pvc_uid}/volumes/kubernetes.io~host-path/data"
        tmpfs_mp = f"/var/lib/kubelet/pods/{pod_uid}/volumes/kubernetes.io~secret/cert"
        node_labels = (
            'job="node-exporter",namespace="observability",pod="node-exporter-a",'
            'container="node-exporter",endpoint="http-metrics",service="node-exporter",'
            'instance="10.100.47.50:9100",kubernetes_node="k8s-chronos"'
        )
        tests = [
            {
                "name": "KubeVolumeReadOnly maps CSI PVC and non-PVC volumes without node-exporter label collision",
                "interval": "1m",
                "input_series": [
                    {
                        "series": f'node_filesystem_readonly{{{node_labels},device="/dev/rbd14",fstype="ext4",mountpoint="{csi_mp}"}}',
                        "values": "1+0x10",
                    },
                    {
                        "series": f'node_filesystem_readonly{{{node_labels},device="/dev/nvme0n1p6",fstype="xfs",mountpoint="{local_mp}"}}',
                        "values": "1+0x10",
                    },
                    {
                        "series": f'node_filesystem_readonly{{{node_labels},device="tmpfs",fstype="tmpfs",mountpoint="{tmpfs_mp}"}}',
                        "values": "1+0x10",
                    },
                    {
                        "series": f'kube_pod_info{{uid="{pod_uid}",namespace="media",pod="sonarr-0"}}',
                        "values": "1+0x10",
                    },
                    {
                        "series": f'kube_pod_info{{uid="{non_pvc_uid}",namespace="tools",pod="helper-0"}}',
                        "values": "1+0x10",
                    },
                    {
                        "series": f'kube_persistentvolumeclaim_info{{namespace="media",volumename="{pv_name}",persistentvolumeclaim="sonarr-config",storageclass="ceph-block"}}',
                        "values": "1+0x10",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "1m",
                        "alertname": "KubeVolumeReadOnly",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "4m",
                        "alertname": "KubeVolumeReadOnly",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "critical",
                                    "job": "node-exporter",
                                    "instance": "10.100.47.50:9100",
                                    "kubernetes_node": "k8s-chronos",
                                    "device": "/dev/rbd14",
                                    "fstype": "ext4",
                                    "mountpoint": csi_mp,
                                    "uid": pod_uid,
                                    "volumename": pv_name,
                                    "namespace": "media",
                                    "pod": "sonarr-0",
                                    "persistentvolumeclaim": "sonarr-config",
                                    "storageclass": "ceph-block",
                                },
                                "exp_annotations": {
                                    "summary": "Read-only volume on pod media/sonarr-0 (PVC sonarr-config) on k8s-chronos",
                                    "description": (
                                        f"A volume mounted by pod media/sonarr-0 (PVC sonarr-config) on node k8s-chronos "
                                        f"is mounted read-only (device /dev/rbd14, mountpoint {csi_mp}). This typically "
                                        "follows errors=remount-ro after Ceph RBD session loss or storage I/O errors; "
                                        "once storage is healthy, scale the workload to 0 and back to remap it read-write."
                                    ),
                                },
                            },
                            {
                                "exp_labels": {
                                    "severity": "critical",
                                    "job": "node-exporter",
                                    "instance": "10.100.47.50:9100",
                                    "kubernetes_node": "k8s-chronos",
                                    "device": "/dev/nvme0n1p6",
                                    "fstype": "xfs",
                                    "mountpoint": local_mp,
                                    "uid": non_pvc_uid,
                                    "volumename": "data",
                                    "namespace": "tools",
                                    "pod": "helper-0",
                                },
                                "exp_annotations": {
                                    "summary": "Read-only volume on pod tools/helper-0 on k8s-chronos",
                                    "description": (
                                        f"A volume mounted by pod tools/helper-0 on node k8s-chronos "
                                        f"is mounted read-only (device /dev/nvme0n1p6, mountpoint {local_mp}). This typically "
                                        "follows errors=remount-ro after Ceph RBD session loss or storage I/O errors; "
                                        "once storage is healthy, scale the workload to 0 and back to remap it read-write."
                                    ),
                                },
                            },
                        ],
                    },
                ],
            },
            {
                "name": "KubeVolumeEmergencyReadOnly fires with pod and PVC labels and clears when recovered",
                "interval": "1m",
                "input_series": [
                    {
                        "series": f'node_filesystem_emergency_ro{{{node_labels},device="/dev/rbd14",mountpoint="{csi_mp}"}}',
                        "values": "1+0x5 0+0x5",
                    },
                    {
                        "series": f'kube_pod_info{{uid="{pod_uid}",namespace="media",pod="sonarr-0"}}',
                        "values": "1+0x10",
                    },
                    {
                        "series": f'kube_persistentvolumeclaim_info{{namespace="media",volumename="{pv_name}",persistentvolumeclaim="sonarr-config",storageclass="ceph-block"}}',
                        "values": "1+0x10",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "4m",
                        "alertname": "KubeVolumeEmergencyReadOnly",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "critical",
                                    "job": "node-exporter",
                                    "instance": "10.100.47.50:9100",
                                    "kubernetes_node": "k8s-chronos",
                                    "device": "/dev/rbd14",
                                    "mountpoint": csi_mp,
                                    "uid": pod_uid,
                                    "volumename": pv_name,
                                    "namespace": "media",
                                    "pod": "sonarr-0",
                                    "persistentvolumeclaim": "sonarr-config",
                                    "storageclass": "ceph-block",
                                },
                                "exp_annotations": {
                                    "summary": "Emergency read-only ext4 volume on pod media/sonarr-0 (PVC sonarr-config) on k8s-chronos",
                                    "description": (
                                        f"A volume mounted by pod media/sonarr-0 (PVC sonarr-config) on node k8s-chronos "
                                        f"entered ext4 emergency_ro (device /dev/rbd14, mountpoint {csi_mp}). The mount "
                                        "flag remains rw while writes silently fail. Scale the workload to 0 and back to "
                                        "unmap and remap the RBD device read-write."
                                    ),
                                },
                            }
                        ],
                    },
                    {
                        "eval_time": "8m",
                        "alertname": "KubeVolumeEmergencyReadOnly",
                        "exp_alerts": [],
                    },
                ],
            },
            {
                "name": "KubeVolumeEmergencyReadOnlyCollectorStale fires on stale or missing collector and stays quiet when fresh",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'up{job="node-exporter",instance="10.100.47.50:9100",kubernetes_node="k8s-chronos"}',
                        "values": "1+0x25",
                    },
                    {
                        "series": 'node_filesystem_emergency_ro_last_scan_timestamp_seconds{job="node-exporter",instance="10.100.47.50:9100",kubernetes_node="k8s-chronos"}',
                        "values": "0+60x25",
                    },
                    {
                        "series": 'up{job="node-exporter",instance="10.100.47.51:9100",kubernetes_node="k8s-rhea"}',
                        "values": "1+0x25",
                    },
                    {
                        "series": 'node_filesystem_emergency_ro_last_scan_timestamp_seconds{job="node-exporter",instance="10.100.47.51:9100",kubernetes_node="k8s-rhea"}',
                        "values": "0+0x25",
                    },
                    {
                        "series": 'up{job="node-exporter",instance="10.100.47.48:9100",kubernetes_node="k8s-tethys"}',
                        "values": "1+0x25",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "17m",
                        "alertname": "KubeVolumeEmergencyReadOnlyCollectorStale",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "job": "node-exporter",
                                    "instance": "10.100.47.51:9100",
                                    "kubernetes_node": "k8s-rhea",
                                },
                                "exp_annotations": {
                                    "summary": "emergency_ro collector stale or missing on k8s-rhea",
                                    "description": (
                                        "The node-exporter emergency-ro-collector sidecar on k8s-rhea (10.100.47.51:9100) "
                                        "has not refreshed node_filesystem_emergency_ro_last_scan_timestamp_seconds within "
                                        "the last 5 minutes. Ext4 emergency read-only detection is blind on this node until "
                                        "the sidecar recovers."
                                    ),
                                },
                            },
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "job": "node-exporter",
                                    "instance": "10.100.47.48:9100",
                                    "kubernetes_node": "k8s-tethys",
                                },
                                "exp_annotations": {
                                    "summary": "emergency_ro collector stale or missing on k8s-tethys",
                                    "description": (
                                        "The node-exporter emergency-ro-collector sidecar on k8s-tethys (10.100.47.48:9100) "
                                        "has not refreshed node_filesystem_emergency_ro_last_scan_timestamp_seconds within "
                                        "the last 5 minutes. Ext4 emergency read-only detection is blind on this node until "
                                        "the sidecar recovers."
                                    ),
                                },
                            },
                        ],
                    },
                ],
            },
            {
                "name": "CephClientFenced fires on blocklist growth and ignores expiry decreases",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'ceph_cluster_osd_blocklist_count{cluster="rook-ceph"}',
                        "values": "12+0x10 13+0x15 11+0x15",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "10m",
                        "alertname": "CephClientFenced",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "12m",
                        "alertname": "CephClientFenced",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "cluster": "rook-ceph",
                                },
                                "exp_annotations": {
                                    "summary": "A Ceph client was blocklisted (exclusive-lock break).",
                                    "description": (
                                        "ceph osd blocklist ls gained an entry in the last 10 minutes on cluster rook-ceph. "
                                        "If the blocklisted entry is a node kernel RBD client, RBD volumes mapped on that node "
                                        "will flip to read-only (or ext4 emergency_ro) on their next write. Recover by scaling "
                                        "affected RBD workloads on that node to 0 and back to unmap every image cleanly, or "
                                        "rebooting the node; do not force-delete pods or delete VolumeAttachments."
                                    ),
                                },
                            }
                        ],
                    },
                    {
                        "eval_time": "28m",
                        "alertname": "CephClientFenced",
                        "exp_alerts": [],
                    },
                ],
            },
            {
                "name": "CephMonElectionStorm ignores 1-2 cluster elections across 3 monitors and fires at 3+",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'ceph_mon_num_elections{cluster="rook-ceph",ceph_daemon="mon.g"}',
                        "values": "6+0x15 7+0x4 8+0x20 9+0x4 10+0x4 11+0x10",
                    },
                    {
                        "series": 'ceph_mon_num_elections{cluster="rook-ceph",ceph_daemon="mon.h"}',
                        "values": "9+0x15 10+0x4 11+0x20 12+0x4 13+0x4 14+0x10",
                    },
                    {
                        "series": 'ceph_mon_num_elections{cluster="rook-ceph",ceph_daemon="mon.i"}',
                        "values": "11+0x15 12+0x4 13+0x20 14+0x4 15+0x4 16+0x10",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "18m",
                        "alertname": "CephMonElectionStorm",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "22m",
                        "alertname": "CephMonElectionStorm",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "52m",
                        "alertname": "CephMonElectionStorm",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "cluster": "rook-ceph",
                                },
                                "exp_annotations": {
                                    "summary": "Ceph monitors are re-electing repeatedly.",
                                    "description": (
                                        "At least 3 Ceph monitor elections occurred in the last 15 minutes on cluster "
                                        "rook-ceph. A node may be dropping off the network or stalling; kernel RBD "
                                        "watches expire after 30s and subsequent exclusive-lock grabs can fence the client."
                                    ),
                                },
                            }
                        ],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_smart_selftest_rules_and_existing_smartctl_baseline(self) -> None:
        groups = load_yaml(SMARTCTL_RULES, expression=".spec.groups")
        tests = [
            {
                "name": "interrupted, failed, overdue thresholds, and running suppression",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'smart_selftest_result{instance="k8s-coeus",kubernetes_node="k8s-coeus",serial_number="A",test_type="extended"}',
                        "values": "1 _x14 0 _x14 0 _x14 0 _x14 0",
                    },
                    {
                        "series": 'smart_selftest_result{instance="k8s-coeus",kubernetes_node="k8s-coeus",serial_number="A",test_type="short"}',
                        "values": "2 _x14 0 _x14 0 _x14 0 _x14 0",
                    },
                    {
                        "series": 'smart_selftest_age_seconds{instance="k8s-coeus",kubernetes_node="k8s-coeus",serial_number="A",test_type="extended"}',
                        "values": "8640001+0x75",
                    },
                    {
                        "series": 'smart_selftest_age_seconds{instance="k8s-coeus",kubernetes_node="k8s-coeus",serial_number="B",test_type="short"}',
                        "values": "777601+0x75",
                    },
                    {
                        "series": 'smart_selftest_age_seconds{instance="k8s-coeus",kubernetes_node="k8s-coeus",serial_number="C",test_type="short"}',
                        "values": "777600+0x75",
                    },
                    {
                        "series": 'smart_selftest_age_seconds{instance="k8s-coeus",kubernetes_node="k8s-coeus",serial_number="D",test_type="short"}',
                        "values": "777601+0x75",
                    },
                    {
                        "series": 'smart_selftest_running{instance="k8s-coeus",kubernetes_node="k8s-coeus",serial_number="D",test_type="short"}',
                        "values": "1+0x75",
                    },
                    {
                        "series": 'smart_selftest_result{instance="k8s-coeus",kubernetes_node="k8s-coeus",serial_number="D",test_type="short"}',
                        "values": "1+0x75",
                    },
                    {
                        "series": 'smartctl_device_interface_speed{device="sda",instance="10.69.0.225:9633",namespace="observability",pod="smartctl-exporter-0-jrtnd",kubernetes_node="k8s-rhea",speed_type="current"}',
                        "values": "3000000000+0x75",
                    },
                    {
                        "series": 'smartctl_device_interface_speed{device="sda",instance="10.69.0.225:9633",namespace="observability",pod="smartctl-exporter-0-jrtnd",kubernetes_node="k8s-rhea",speed_type="max"}',
                        "values": "6000000000+0x75",
                    },
                ],
                "promql_expr_test": [
                    {
                        "expr": 'count(ALERTS{alertname="SmartSelfTestInterrupted",alertstate="firing"})',
                        "eval_time": "10m",
                        "exp_samples": [{"labels": "{}", "value": 1}],
                    },
                    {
                        "expr": 'count(ALERTS{alertname="SmartSelfTestFailed",alertstate="firing",severity="critical"})',
                        "eval_time": "10m",
                        "exp_samples": [{"labels": "{}", "value": 1}],
                    },
                    {
                        "expr": 'ALERTS{alertname=~"SmartSelfTest(Failed|Interrupted)",alertstate="firing"}',
                        "eval_time": "20m",
                        "exp_samples": [],
                    },
                    {
                        "expr": 'count(ALERTS{alertname="SmartSelfTestOverdue",alertstate="firing"})',
                        "eval_time": "65m",
                        "exp_samples": [{"labels": "{}", "value": 2}],
                    },
                    {
                        "expr": 'count(ALERTS{alertname="SmartDeviceInterfaceSlow",kubernetes_node="k8s-rhea",device="sda",alertstate="firing"})',
                        "eval_time": "20m",
                        "exp_samples": [{"labels": "{}", "value": 1}],
                    },
                ],
            },
            {
                "name": "missing history joins smartctl_device pod-IP instance via kubernetes_node and skips unsupported drives",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'smartctl_device{instance="10.69.1.71:9633",kubernetes_node="k8s-chronos",device="sda",protocol="ATA",serial_number="A"}',
                        "values": "1+0x75",
                    },
                    {
                        "series": 'smartctl_device{instance="10.69.7.17:9633",kubernetes_node="k8s-tethys",device="nvme0n1",protocol="NVMe",serial_number="A"}',
                        "values": "1+0x75",
                    },
                    {
                        "series": 'smartctl_device{instance="10.69.7.17:9633",kubernetes_node="k8s-tethys",device="sda",protocol="ATA",serial_number="B"}',
                        "values": "1+0x75",
                    },
                    {
                        "series": 'smartctl_device{instance="10.69.7.17:9633",kubernetes_node="k8s-tethys",device="nvme1n1",protocol="NVMe",serial_number="C"}',
                        "values": "1+0x75",
                    },
                    {
                        "series": 'smart_selftest_supported{instance="k8s-tethys",kubernetes_node="k8s-tethys",serial_number="C"}',
                        "values": "0+0x75",
                    },
                    {
                        "series": 'smart_selftest_result{instance="k8s-chronos",kubernetes_node="k8s-chronos",serial_number="A",test_type="short"}',
                        "values": "0+0x75",
                    },
                    {
                        "series": 'smart_selftest_result{instance="k8s-tethys",kubernetes_node="k8s-tethys",serial_number="B",test_type="short"}',
                        "values": "_x30 0+0x45",
                    },
                ],
                "promql_expr_test": [
                    {
                        "expr": 'group by (kubernetes_node, serial_number) (ALERTS{alertname="SmartSelfTestHistoryMissing",alertstate="firing"})',
                        "eval_time": "25m",
                        "exp_samples": [{"labels": '{kubernetes_node="k8s-tethys"}', "value": 1}],
                    },
                    {
                        "expr": 'group by (kubernetes_node, serial_number) (ALERTS{alertname="SmartSelfTestHistoryMissing",alertstate="firing"})',
                        "eval_time": "60m",
                        "exp_samples": [
                            {
                                "labels": '{kubernetes_node="k8s-tethys", serial_number="A"}',
                                "value": 1,
                            }
                        ],
                    },
                ],
            },
            {
                "name": "untested drive ignores obsolete replaced pod series once healthy and alerts if still untested after 9d",
                "interval": "30m",
                "input_series": [
                    {
                        "series": 'smart_selftest_age_seconds{pod="smart-maintenance-old",instance="k8s-rhea",kubernetes_node="k8s-rhea",serial_number="NEVER",test_type="short"}',
                        "values": "-1+0x48 _x412",
                    },
                    {
                        "series": 'smart_selftest_age_seconds{pod="smart-maintenance-new",instance="k8s-rhea",kubernetes_node="k8s-rhea",serial_number="NEVER",test_type="short"}',
                        "values": "_x49 -1+0x411",
                    },
                    {
                        "series": 'smart_selftest_age_seconds{pod="smart-maintenance-old",instance="k8s-rhea",kubernetes_node="k8s-rhea",serial_number="TESTED",test_type="short"}',
                        "values": "-1+0x48 _x412",
                    },
                    {
                        "series": 'smart_selftest_age_seconds{pod="smart-maintenance-new",instance="k8s-rhea",kubernetes_node="k8s-rhea",serial_number="TESTED",test_type="short"}',
                        "values": "_x49 -1+0x95 0+1800x316",
                    },
                ],
                "promql_expr_test": [
                    {
                        "expr": 'ALERTS{alertname="SmartSelfTestOverdue",alertstate="firing"}',
                        "eval_time": "168h",
                        "exp_samples": [],
                    },
                    {
                        "expr": 'group by (kubernetes_node, serial_number, test_type) (ALERTS{alertname="SmartSelfTestOverdue",alertstate="firing"})',
                        "eval_time": "220h",
                        "exp_samples": [
                            {
                                "labels": '{kubernetes_node="k8s-rhea", serial_number="NEVER", test_type="short"}',
                                "value": 1,
                            }
                        ],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_smart_maintenance_metrics_bridge_store_and_http_contract(self) -> None:
        import importlib.util
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer

        bridge_path = ROOT / "kubernetes/apps/observability-agents/smart-maintenance/app/metrics-bridge.py"
        spec = importlib.util.spec_from_file_location("smart_metrics_bridge", bridge_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        store = mod.MetricsStore(stale_seconds=60.0)
        initial = store.render(now_mono=10.0).decode("utf-8")
        self.assertIn("smart_selftest_bridge_last_import_timestamp_seconds 0.000", initial)
        self.assertNotIn("smart_selftest_result", initial)

        sample = 'smart_selftest_result{instance="k8s-rhea",serial_number="S1",test_type="short"} 0\n'
        store.update(sample.encode("utf-8"), now_mono=100.0, now_wall=1700000000.0)
        fresh = store.render(now_mono=159.0).decode("utf-8")
        self.assertIn(sample, fresh)
        self.assertIn("smart_selftest_bridge_last_import_timestamp_seconds 1700000000.000", fresh)

        stale = store.render(now_mono=161.0).decode("utf-8")
        self.assertNotIn("smart_selftest_result", stale)
        self.assertIn("smart_selftest_bridge_last_import_timestamp_seconds 1700000000.000", stale)

        live_store = mod.MetricsStore(stale_seconds=60.0)
        server = ThreadingHTTPServer(("127.0.0.1", 0), mod.make_handler(live_store))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=5)))
        port = server.server_address[1]

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), b"ok\n")

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/import",
            data=sample.encode("utf-8"),
            method="POST",
            headers={"Content-Type": "text/plain; version=0.0.4"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 204)

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn(sample, resp.read().decode("utf-8"))

        empty_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/import",
            data=b"   \n",
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(empty_req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_flux_resource_suspended_too_long_alert(self) -> None:
        groups = load_yaml(FLUX_RULES, expression=".spec.groups")
        tests = [
            {
                "name": "fires after 25h for suspended Kustomization and HelmRelease, respects opt-out and ignores other kinds",
                "interval": "5m",
                "input_series": [
                    {
                        "series": 'gotk_resource_info{customresource_kind="Kustomization",exported_namespace="flux-system",name="forgotten-ks",suspended="true",ready="True"}',
                        "values": "1+0x320",
                    },
                    {
                        "series": 'gotk_resource_info{customresource_kind="HelmRelease",exported_namespace="services",name="forgotten-hr",suspended="true",ready="True"}',
                        "values": "1+0x320",
                    },
                    {
                        "series": 'gotk_resource_info{customresource_kind="Kustomization",exported_namespace="flux-system",name="retired-app",suspended="true",suspend_alert_exempt="true",ready="True"}',
                        "values": "1+0x320",
                    },
                    {
                        "series": 'gotk_resource_info{customresource_kind="HelmRelease",exported_namespace="services",name="active-hr",ready="True"}',
                        "values": "1+0x320",
                    },
                    {
                        "series": 'gotk_resource_info{customresource_kind="GitRepository",exported_namespace="flux-system",name="suspended-repo",suspended="true",ready="True"}',
                        "values": "1+0x320",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "24h30m",
                        "alertname": "FluxResourceSuspendedTooLong",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "26h",
                        "alertname": "FluxResourceSuspendedTooLong",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "exported_namespace": "flux-system",
                                    "name": "forgotten-ks",
                                    "kind": "Kustomization",
                                },
                                "exp_annotations": {
                                    "summary": "Kustomization flux-system/forgotten-ks has been suspended for more than 25 hours.",
                                    "description": (
                                        "Kustomization flux-system/forgotten-ks has been suspended for more than 25 hours. "
                                        'Resume it once maintenance is complete or annotate it with alerts.home.arpa/allow-suspended="true" if intentionally retired.'
                                    ),
                                },
                            },
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "exported_namespace": "services",
                                    "name": "forgotten-hr",
                                    "kind": "HelmRelease",
                                },
                                "exp_annotations": {
                                    "summary": "HelmRelease services/forgotten-hr has been suspended for more than 25 hours.",
                                    "description": (
                                        "HelmRelease services/forgotten-hr has been suspended for more than 25 hours. "
                                        'Resume it once maintenance is complete or annotate it with alerts.home.arpa/allow-suspended="true" if intentionally retired.'
                                    ),
                                },
                            },
                        ],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_flux_alertmanager_provider_alert_and_routing_contract(self) -> None:
        import re

        self.assertTrue(FLUX_PROVIDER.exists(), f"missing {FLUX_PROVIDER}")
        self.assertTrue(FLUX_ALERT.exists(), f"missing {FLUX_ALERT}")

        rendered = subprocess.run(
            ["kubectl", "kustomize", str(FLUX_RULES.parent)],
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        docs = load_yaml_docs(text=rendered)

        providers = {
            d["metadata"]["name"]: d
            for d in docs
            if d.get("apiVersion") == "notification.toolkit.fluxcd.io/v1"
            and d.get("kind") == "Provider"
        }
        alerts = {
            d["metadata"]["name"]: d
            for d in docs
            if d.get("apiVersion") == "notification.toolkit.fluxcd.io/v1"
            and d.get("kind") == "Alert"
        }

        expected_replicas = {
            "alertmanager-0": "http://alertmanager-kube-prometheus-stack-0.alertmanager-operated.observability.svc.cluster.local:9093/api/v2/alerts/",
            "alertmanager-1": "http://alertmanager-kube-prometheus-stack-1.alertmanager-operated.observability.svc.cluster.local:9093/api/v2/alerts/",
        }
        self.assertEqual(set(providers.keys()), set(expected_replicas.keys()))
        self.assertEqual(set(alerts.keys()), set(expected_replicas.keys()))
        for name, expected_url in expected_replicas.items():
            provider = providers[name]
            self.assertEqual(provider["spec"]["type"], "alertmanager")
            self.assertEqual(provider["spec"]["address"], expected_url)
            alert = alerts[name]
            self.assertEqual(alert["spec"]["providerRef"]["name"], name)
            self.assertEqual(alert["spec"]["eventSeverity"], "error")

        # Both HA replica alerts must receive identical eventSources and exclusionList via replacement.
        self.assertEqual(
            alerts["alertmanager-1"]["spec"]["eventSources"],
            alerts["alertmanager-0"]["spec"]["eventSources"],
        )
        self.assertEqual(
            alerts["alertmanager-1"]["spec"]["exclusionList"],
            alerts["alertmanager-0"]["spec"]["exclusionList"],
        )
        alert = alerts["alertmanager-0"]

        sources = alert["spec"]["eventSources"]
        by_kind: dict[str, set[str]] = {}
        for src in sources:
            self.assertEqual(src["name"], "*")
            ns = src.get("namespace") or alert["metadata"].get("namespace", "flux-system")
            self.assertNotEqual(ns, "*", "Flux notification-controller does not support wildcard namespaces")
            by_kind.setdefault(src["kind"], set()).add(ns)

        for required_kind in (
            "GitRepository",
            "OCIRepository",
            "HelmRelease",
            "Kustomization",
            "FluxInstance",
            "ArtifactGenerator",
        ):
            self.assertIn(required_kind, by_kind, f"missing eventSource kind {required_kind}")

        # Every namespace owning a HelmRelease or OCIRepository in kubernetes/apps must be covered.
        apps_root = ROOT / "kubernetes/apps"
        ks_by_dir: dict[Path, str] = {}
        for ks in sorted(apps_root.rglob("ks.yaml")):
            docs = load_yaml_docs(ks)
            for doc in docs or []:
                if not isinstance(doc, dict) or doc.get("kind") != "Kustomization":
                    continue
                spec = doc.get("spec") or {}
                ns = str(spec.get("targetNamespace") or "").strip()
                path_val = str(spec.get("path") or "").strip()
                if ns and path_val and not ns.startswith("${"):
                    ks_by_dir[(ROOT / path_val.lstrip("./")).resolve()] = ns

        expected_hr_ns: set[str] = set()
        expected_oci_ns: set[str] = set()
        for manifest in sorted(apps_root.rglob("*.yaml")):
            text = manifest.read_text(encoding="utf-8", errors="ignore")
            has_hr = "kind: HelmRelease" in text
            has_oci = "kind: OCIRepository" in text
            if not (has_hr or has_oci):
                continue
            resolved = manifest.resolve()
            for ks_dir, ns in ks_by_dir.items():
                if ks_dir in resolved.parents:
                    if has_hr:
                        expected_hr_ns.add(ns)
                    if has_oci:
                        expected_oci_ns.add(ns)
                    break

        self.assertTrue(expected_hr_ns, "failed to discover HelmRelease namespaces")
        self.assertEqual(expected_hr_ns - by_kind["HelmRelease"], set())
        self.assertEqual(expected_oci_ns - by_kind["OCIRepository"], set())

        exclusions = alert["spec"].get("exclusionList") or []
        self.assertTrue(exclusions, "exclusionList must exclude transient network errors")
        compiled = [re.compile(pattern) for pattern in exclusions]
        for transient in (
            "failed to checkout and determine revision: dial tcp 140.82.114.4:443: i/o timeout",
            "Get \"https://ghcr.io/v2/\": context deadline exceeded",
            "read tcp 10.69.1.1:443: connection reset by peer",
            "dependency 'flux-system/external-secrets-secret-store' is not ready",
        ):
            self.assertTrue(
                any(r.search(transient) for r in compiled),
                f"transient error not excluded: {transient}",
            )
        for actionable in (
            "kustomize build failed: accumulating resources: open missing.yaml: no such file or directory",
            "Helm upgrade failed for release arrs/radarr: template: chart/templates/deploy.yaml:12: nil pointer",
            "admission webhook denied the request: Kyverno policy require-digest failed",
        ):
            self.assertFalse(
                any(r.search(actionable) for r in compiled),
                f"actionable error erroneously excluded: {actionable}",
            )

        # Flux alertmanager provider always sends severity=error; Cowtail route must capture it.
        routes = load_yaml(ALERTMANAGER_CFG, expression=".spec.route.routes")
        cowtail_route = next(r for r in routes if r.get("receiver") == "cowtail-investigate")
        sev_matcher = next(m for m in cowtail_route["matchers"] if m.get("name") == "severity")
        self.assertRegex("error", f"^(?:{sev_matcher['value']})$")

    def test_cnpg_connection_saturation_and_replica_colocation(self) -> None:
        groups = load_yaml(CNPG_RULES, expression=".spec.groups")
        tests = [
            {
                "name": "PostgresConnectionsHigh fires above 85% of max_connections after 5m and ignores <=85% or zero max",
                "interval": "1m",
                "input_series": [
                    # postgres17-1: 350 / 400 = 87.5% (>85%) -> fires
                    {
                        "series": 'cnpg_backends_total{namespace="database",job="database/postgres17",pod="postgres17-1",datname="app",state="active"}',
                        "values": "200+0x10",
                    },
                    {
                        "series": 'cnpg_backends_total{namespace="database",job="database/postgres17",pod="postgres17-1",datname="app",state="idle"}',
                        "values": "150+0x10",
                    },
                    {
                        "series": 'cnpg_pg_settings_setting{namespace="database",job="database/postgres17",pod="postgres17-1",name="max_connections"}',
                        "values": "400+0x10",
                    },
                    # postgres17-2: 340 / 400 = 85.0% (boundary) -> quiet
                    {
                        "series": 'cnpg_backends_total{namespace="database",job="database/postgres17",pod="postgres17-2",datname="app",state="active"}',
                        "values": "340+0x10",
                    },
                    {
                        "series": 'cnpg_pg_settings_setting{namespace="database",job="database/postgres17",pod="postgres17-2",name="max_connections"}',
                        "values": "400+0x10",
                    },
                    # Zero max_connections must not divide by zero
                    {
                        "series": 'cnpg_backends_total{namespace="database",job="database/timescaledb18",pod="timescaledb18-1",datname="tracearr",state="active"}',
                        "values": "10+0x10",
                    },
                    {
                        "series": 'cnpg_pg_settings_setting{namespace="database",job="database/timescaledb18",pod="timescaledb18-1",name="max_connections"}',
                        "values": "0+0x10",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "4m",
                        "alertname": "PostgresConnectionsHigh",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "6m",
                        "alertname": "PostgresConnectionsHigh",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "namespace": "database",
                                    "job": "database/postgres17",
                                    "pod": "postgres17-1",
                                },
                                "exp_annotations": {
                                    "summary": "PostgreSQL pod database/postgres17-1 exceeded 85% of max_connections.",
                                    "description": "PostgreSQL pod database/postgres17-1 (job database/postgres17) is using 87.5% of max_connections for more than 5 minutes.",
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "name": "PostgresReplicasColocated fires when two Running pods of one CNPG cluster share a node and ignores poolers, other clusters, or Failed pods",
                "interval": "1m",
                "input_series": [
                    # Colocated postgres17-1 and postgres17-2 on k8s-chronos -> fires
                    {
                        "series": 'kube_pod_info{namespace="database",pod="postgres17-1",created_by_kind="Cluster",created_by_name="postgres17",node="k8s-chronos"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_labels{namespace="database",pod="postgres17-1",label_app_kubernetes_io_managed_by="cloudnative-pg",label_app_kubernetes_io_component="database"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_status_phase{namespace="database",pod="postgres17-1",phase="Running"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_info{namespace="database",pod="postgres17-2",created_by_kind="Cluster",created_by_name="postgres17",node="k8s-chronos"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_labels{namespace="database",pod="postgres17-2",label_app_kubernetes_io_managed_by="cloudnative-pg",label_app_kubernetes_io_component="database"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_status_phase{namespace="database",pod="postgres17-2",phase="Running"}',
                        "values": "1+0x20",
                    },
                    # Different cluster (timescaledb18-1) on same node + Failed old pod + pooler pod -> quiet
                    {
                        "series": 'kube_pod_info{namespace="database",pod="timescaledb18-1",created_by_kind="Cluster",created_by_name="timescaledb18",node="k8s-chronos"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_labels{namespace="database",pod="timescaledb18-1",label_app_kubernetes_io_managed_by="cloudnative-pg",label_app_kubernetes_io_component="database"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_status_phase{namespace="database",pod="timescaledb18-1",phase="Running"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_info{namespace="database",pod="timescaledb18-2",created_by_kind="Cluster",created_by_name="timescaledb18",node="k8s-chronos"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_labels{namespace="database",pod="timescaledb18-2",label_app_kubernetes_io_managed_by="cloudnative-pg",label_app_kubernetes_io_component="database"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_status_phase{namespace="database",pod="timescaledb18-2",phase="Failed"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_info{namespace="database",pod="timescaledb18-pooler-abc",created_by_kind="ReplicaSet",created_by_name="timescaledb18-pooler",node="k8s-chronos"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_labels{namespace="database",pod="timescaledb18-pooler-abc",label_app_kubernetes_io_managed_by="cloudnative-pg",label_app_kubernetes_io_component="pooler"}',
                        "values": "1+0x20",
                    },
                    {
                        "series": 'kube_pod_status_phase{namespace="database",pod="timescaledb18-pooler-abc",phase="Running"}',
                        "values": "1+0x20",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "14m",
                        "alertname": "PostgresReplicasColocated",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "16m",
                        "alertname": "PostgresReplicasColocated",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "namespace": "database",
                                    "cluster": "postgres17",
                                    "node": "k8s-chronos",
                                },
                                "exp_annotations": {
                                    "summary": "CloudNativePG cluster database/postgres17 has colocated replicas on k8s-chronos.",
                                    "description": "2 running instances of CloudNativePG cluster database/postgres17 are scheduled on node k8s-chronos for more than 15 minutes, reducing high-availability resilience.",
                                },
                            }
                        ],
                    },
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ksm_custom_resource_state_exposes_kopiur_maintenance_and_flux_optout(self) -> None:
        ksm = load_yaml(KUBE_PROM_HR, expression='.spec.values."kube-state-metrics"')
        extra_rules = ksm["rbac"]["extraRules"]
        self.assertTrue(
            any(
                "kopiur.home-operations.com" in r.get("apiGroups", [])
                and "maintenances" in r.get("resources", [])
                for r in extra_rules
            ),
            "kube-state-metrics RBAC missing kopiur.home-operations.com/maintenances read rule",
        )
        resources = ksm["customResourceState"]["config"]["spec"]["resources"]
        flux_ks = next(
            r for r in resources if r["groupVersionKind"].get("kind") == "Kustomization"
        )
        flux_labels = flux_ks["metrics"][0]["each"]["info"]["labelsFromPath"]
        self.assertEqual(
            flux_labels.get("suspend_alert_exempt"),
            ["metadata", "annotations", "alerts.home.arpa/allow-suspended"],
        )
        maint = next(
            (r for r in resources if r["groupVersionKind"].get("kind") == "Maintenance"),
            None,
        )
        self.assertIsNotNone(maint, "kube-state-metrics customResourceState missing Kopiur Maintenance")
        self.assertEqual(maint["metricNamePrefix"], "kopiur_maintenance")
        metric_names = {m["name"] for m in maint["metrics"]}
        self.assertEqual(
            metric_names,
            {
                "created_timestamp_seconds",
                "quick_last_run_timestamp_seconds",
                "full_last_run_timestamp_seconds",
            },
        )
        self.assertEqual(
            maint["labelsFromPath"].get("lease_owned_reason"),
            ["status", "conditions", "[type=LeaseOwned]", "reason"],
        )

    def test_blackbox_nfs_probe_failed_fires_after_5m_and_ignores_transient_blips(self) -> None:
        groups = load_yaml(BLACKBOX_RULES, expression=".spec.groups")
        tests = [
            {
                "name": "ignores brief dip and other jobs, fires after 5m sustained failure",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'probe_success{job="nfs_probe",instance="10.100.47.100:2049"}',
                        "values": "1 0 1 1 0 0 0 0 0 0 0",
                    },
                    {
                        "series": 'probe_success{job="other_probe",instance="10.100.47.100:2049"}',
                        "values": "0+0x10",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "2m",
                        "alertname": "BlackboxNfsProbeFailed",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "8m",
                        "alertname": "BlackboxNfsProbeFailed",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "9m",
                        "alertname": "BlackboxNfsProbeFailed",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "job": "nfs_probe",
                                    "instance": "10.100.47.100:2049",
                                },
                                "exp_annotations": {
                                    "summary": "NFS endpoint 10.100.47.100:2049 is unreachable",
                                    "description": "Blackbox TCP/2049 probe for 10.100.47.100:2049 has failed for 5 minutes; zeroscaler-managed NFS workloads will scale to zero until connectivity returns.",
                                },
                            }
                        ],
                    },
                ],
            }
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_intermission_alerts_cover_absent_stalled_and_unknown_signal(self) -> None:
        groups = load_yaml(INTERMISSION_RULES, expression=".spec.groups")
        tests = [
            {
                "name": "fires PlaybackGateSignalUnknown after 1h and PlaybackGateStalled after 5m stale poll",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'intermission_last_poll_timestamp_seconds{namespace="media",name="plex"}',
                        "values": "0+0x70",
                    },
                    {
                        "series": 'intermission_signal{namespace="media",name="plex",signal="Unknown"}',
                        "values": "1+0x70",
                    },
                ],
                "alert_rule_test": [
                    {
                        "eval_time": "10m",
                        "alertname": "IntermissionAbsent",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "11m",
                        "alertname": "PlaybackGateStalled",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "namespace": "media",
                                    "name": "plex",
                                },
                                "exp_annotations": {
                                    "summary": "PlaybackGate plex has not polled for 5 minutes",
                                    "description": "The intermission controller is running but has not reconciled PlaybackGate media/plex in over 5 minutes.",
                                },
                            }
                        ],
                    },
                    {
                        "eval_time": "59m",
                        "alertname": "PlaybackGateSignalUnknown",
                        "exp_alerts": [],
                    },
                    {
                        "eval_time": "60m",
                        "alertname": "PlaybackGateSignalUnknown",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                    "namespace": "media",
                                    "name": "plex",
                                    "signal": "Unknown",
                                },
                                "exp_annotations": {
                                    "summary": "PlaybackGate plex cannot read playback from Tracearr",
                                    "description": "The gate holds media/plex fail-closed while the Tracearr signal is Unknown. Check Tracearr, its public API token, and its Plex connection.",
                                },
                            }
                        ],
                    },
                ],
            },
            {
                "name": "fires IntermissionAbsent when no poll metric is reported",
                "interval": "1m",
                "input_series": [],
                "alert_rule_test": [
                    {
                        "eval_time": "20m",
                        "alertname": "IntermissionAbsent",
                        "exp_alerts": [
                            {
                                "exp_labels": {
                                    "severity": "warning",
                                },
                                "exp_annotations": {
                                    "summary": "intermission is not reporting",
                                    "description": "No intermission poll metric for 15 minutes; the controller is down or not scraped.",
                                },
                            }
                        ],
                    }
                ],
            },
        ]
        result = run_promtool_suite(groups, tests)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
