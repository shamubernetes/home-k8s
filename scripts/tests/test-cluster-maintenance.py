#!/usr/bin/env python3
from __future__ import annotations

import datetime as dt
import importlib
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import types
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from lib.test_helpers import REPO_ROOT, load_script_module

UTC = dt.timezone.utc
MANAGED_BY = "home-k8s cluster-maintenance"
COMMENT_PREFIX = "cluster-maintenance: "


def timestamp(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def serve(server: ThreadingHTTPServer) -> None:
    # shutdown() waits for the next poll, which defaults to half a second.
    server.serve_forever(poll_interval=0.01)


class FakeAlertmanager:
    def __init__(self):
        self.cluster_status = "ready"
        self.peers = [{"name": "am-0"}, {"name": "am-1"}]
        self.alerts = []
        self.silences = {}
        self.posts = []
        self.deletes = []
        self.request_paths = []
        self.ignore_silence_application = False
        self.fail_posts = False
        self.fail_alert_reads_after_post = False
        self.post_silence_id_override: str | None = None
        self.preserve_existing_ends_at_on_post = False
        self.proxy_style_not_found: str | None = None
        self.mirror_source: FakeAlertmanager | None = None
        self.mirror_matchers: list[dict[str, object]] | None = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.thread = threading.Thread(target=serve, args=(self.server,), daemon=True)
        self.thread.start()

    @property
    def url(self):
        host = self.server.server_address[0]
        port = self.server.server_address[1]
        return f"http://{host}:{port}"

    def close(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()

    def add_alert(self, alertname, severity="warning", silenced_by=None, **labels):
        self.alerts.append(
            {
                "labels": {"alertname": alertname, "severity": severity, **labels},
                "status": {
                    "state": "suppressed" if silenced_by else "active",
                    "silencedBy": list(silenced_by or []),
                    "inhibitedBy": [],
                },
            }
        )

    def add_managed_silence(self, silence_id="maintenance-1", reason="test"):
        now = dt.datetime.now(UTC)
        self.silences[silence_id] = {
            "id": silence_id,
            "matchers": [
                {"name": "alertname", "value": ".+", "isRegex": True, "isEqual": True},
                {
                    "name": "alertname",
                    "value": "Watchdog|InfoInhibitor",
                    "isRegex": True,
                    "isEqual": False,
                },
                {
                    "name": "alertname",
                    "value": "Kopiur.+|KubeJobFailed|KubeJobNotCompleted",
                    "isRegex": True,
                    "isEqual": False,
                },
                {
                    "name": "application_name",
                    "value": "barman_cloud_backup",
                    "isRegex": True,
                    "isEqual": False,
                },
            ],
            "startsAt": timestamp(now - dt.timedelta(minutes=1)),
            "endsAt": timestamp(now + dt.timedelta(hours=4)),
            "createdBy": MANAGED_BY,
            "comment": COMMENT_PREFIX + reason,
            "status": {"state": "active"},
        }
        return silence_id

    def apply_silence(self, silence):
        silence_id = silence["id"]
        now = dt.datetime.now(UTC)
        ends_at = dt.datetime.fromisoformat(silence["endsAt"].replace("Z", "+00:00"))
        active = ends_at > now
        silence["status"] = {"state": "active" if active else "expired"}
        for alert in self.alerts:
            covered = True
            for matcher in silence["matchers"]:
                candidate = alert["labels"].get(matcher["name"], "")
                if matcher["isRegex"]:
                    matched = re.fullmatch(matcher["value"], candidate) is not None
                else:
                    matched = candidate == matcher["value"]
                if not matcher.get("isEqual", True):
                    matched = not matched
                covered = covered and matched
            ids = set(alert["status"].get("silencedBy", []))
            if active and covered:
                ids.add(silence_id)
            else:
                ids.discard(silence_id)
            alert["status"]["silencedBy"] = sorted(ids)
            alert["status"]["state"] = "suppressed" if ids else "active"

    def handler(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                del format, args
                return

            def send_json(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                owner.request_paths.append(("GET", self.path))
                if self.path == "/api/v2/status":
                    self.send_json(
                        200,
                        {
                            "cluster": {"status": owner.cluster_status, "peers": owner.peers},
                            "versionInfo": {"version": "test"},
                        },
                    )
                    return
                if self.path == "/api/v2/alerts":
                    if owner.fail_alert_reads_after_post and owner.posts:
                        self.send_json(500, {"message": "injected alert read failure"})
                        return
                    self.send_json(200, owner.alerts)
                    return
                if self.path == "/api/v2/silences":
                    self.send_json(200, list(owner.silences.values()))
                    return
                prefix = "/api/v2/silence/"
                if self.path.startswith(prefix):
                    silence_id = urllib.parse.unquote(self.path[len(prefix) :])
                    silence = owner.silences.get(silence_id)
                    if silence is None and owner.mirror_source is not None:
                        source = owner.mirror_source.silences.get(silence_id)
                        if source is not None:
                            silence = json.loads(json.dumps(source))
                            if owner.mirror_matchers is not None:
                                silence["matchers"] = owner.mirror_matchers
                            owner.silences[silence["id"]] = silence
                    if silence is None:
                        if owner.proxy_style_not_found == "html":
                            body = b"<html>proxy not found</html>"
                            self.send_response(404)
                            self.send_header("Content-Type", "text/html")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                        elif owner.proxy_style_not_found == "misleading-empty":
                            self.send_response(404)
                            self.send_header("Cache-Control", "x-no-store")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                        else:
                            self.send_response(404)
                            self.send_header("Cache-Control", "no-store")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                        return
                    self.send_json(200, silence)
                    return
                self.send_json(404, {"message": "not found"})

            def do_POST(self):
                owner.request_paths.append(("POST", self.path))
                if self.path != "/api/v2/silences":
                    self.send_json(404, {"message": "not found"})
                    return
                if owner.fail_posts:
                    self.send_json(500, {"message": "injected silence create failure"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length))
                owner.posts.append(payload)
                if owner.post_silence_id_override:
                    silence_id = owner.post_silence_id_override
                elif payload.get("id"):
                    silence_id = payload["id"]
                else:
                    index = 1
                    while (
                        owner.silences.get(f"maintenance-{index}", {})
                        .get("status", {})
                        .get("state")
                        == "active"
                    ):
                        index += 1
                    silence_id = f"maintenance-{index}"
                if (
                    owner.preserve_existing_ends_at_on_post
                    and silence_id in owner.silences
                ):
                    payload["endsAt"] = owner.silences[silence_id]["endsAt"]
                payload["id"] = silence_id
                owner.silences[silence_id] = payload
                if not owner.ignore_silence_application:
                    owner.apply_silence(payload)
                else:
                    payload["status"] = {"state": "active"}
                self.send_json(200, {"silenceID": silence_id})

            def do_DELETE(self):
                owner.request_paths.append(("DELETE", self.path))
                prefix = "/api/v2/silence/"
                if not self.path.startswith(prefix):
                    self.send_json(404, {"message": "not found"})
                    return
                silence_id = urllib.parse.unquote(self.path[len(prefix) :])
                silence = owner.silences.get(silence_id)
                if not silence:
                    self.send_json(404, {"message": "not found"})
                    return
                owner.deletes.append(silence_id)
                silence["endsAt"] = timestamp(dt.datetime.now(UTC))
                owner.apply_silence(silence)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        return Handler


class FakeStatusApi:
    def __init__(self):
        self.page_id = "page-1"
        self.notices = {}
        self.created = []
        self.resolved = []
        self.fail_creates = False
        self.fail_resolves = False
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.thread = threading.Thread(target=serve, args=(self.server,), daemon=True)
        self.thread.start()

    @property
    def url(self):
        host = self.server.server_address[0]
        port = self.server.server_address[1]
        return f"http://{host}:{port}"

    def close(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()

    def add_notice(self, notice_id="notice-1", message="Scheduled maintenance: test"):
        self.notices[notice_id] = {"id": notice_id, "message": message, "resolved": False}
        return notice_id

    def handler(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                del format, args

            def send_json(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/api/pages":
                    self.send_json(200, [{"id": owner.page_id, "slug": "thezoo"}])
                    return
                self.send_json(404, {"message": "not found"})

            def do_POST(self):
                if self.path != f"/api/pages/{owner.page_id}/notices":
                    self.send_json(404, {"message": "not found"})
                    return
                if owner.fail_creates:
                    self.send_json(500, {"message": "injected create failure"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length))
                notice_id = f"notice-{len(owner.notices) + 1}"
                notice = {"id": notice_id, **payload, "resolved": False}
                owner.notices[notice_id] = notice
                owner.created.append(notice_id)
                self.send_json(200, notice)

            def do_PUT(self):
                prefix = f"/api/pages/{owner.page_id}/notices/"
                suffix = "/resolve"
                if not self.path.startswith(prefix) or not self.path.endswith(suffix):
                    self.send_json(404, {"message": "not found"})
                    return
                if owner.fail_resolves:
                    self.send_json(500, {"message": "injected resolve failure"})
                    return
                notice_id = self.path[len(prefix) : -len(suffix)]
                notice = owner.notices.get(notice_id)
                if not notice:
                    self.send_json(404, {"message": "not found"})
                    return
                notice["resolved"] = True
                owner.resolved.append(notice_id)
                self.send_json(200, notice)

        return Handler


class ClusterMaintenanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo_root = REPO_ROOT
        cls.command = cls.repo_root / "scripts" / "cluster-maintenance"
        cls.module = load_script_module("cluster_maintenance_under_test", cls.command)
        cls.lock_module = importlib.import_module("scripts.lib.maintenance.lock")
        cls.lifecycle_module = importlib.import_module("scripts.lib.maintenance.lifecycle")

    def setUp(self):
        self.alertmanager = FakeAlertmanager()
        self.status_api = FakeStatusApi()
        self.tmpdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.alertmanager.close()
        self.status_api.close()
        self.tmpdir.cleanup()

    def command_env(self, **overrides):
        env = os.environ.copy()
        env["ALERTMANAGER_URLS"] = f"{self.alertmanager.url},{self.alertmanager.url}"
        env.pop("ALERTMANAGER_URL", None)
        env["MAINTENANCE_LOCK_FILE"] = str(Path(self.tmpdir.name) / "begin.lock")
        env["MAINTENANCE_VERIFY_TIMEOUT_SECONDS"] = "1"
        env["MAINTENANCE_ALLOW_DUPLICATE_MEMBERS"] = "1"
        env["MAINTENANCE_STATE_FILE"] = str(Path(self.tmpdir.name) / "maintenance.json")
        env["STATUS_API_URL"] = self.status_api.url
        env["STATUS_API_KEY"] = "test-key"
        env.update(overrides)
        return env

    def seed_state(self, silence_id, notice_id="notice-1", allowed_alerts=None):
        self.status_api.add_notice(notice_id)
        state = {
            "silenceId": silence_id,
            "noticeId": notice_id,
            "reason": "test",
            "startedAt": timestamp(dt.datetime.now(UTC) - dt.timedelta(minutes=1)),
            "endsAt": timestamp(dt.datetime.now(UTC) + dt.timedelta(hours=4)),
            "allowedActiveAlerts": allowed_alerts or [],
        }
        Path(self.tmpdir.name, "maintenance.json").write_text(json.dumps(state))

    def raw_command(self, *args, env=None):
        return subprocess.run(
            [str(self.command), *args],
            cwd=self.repo_root,
            env=env or self.command_env(),
            text=True,
            capture_output=True,
            timeout=15,
        )

    def run_command(self, *args, expected=0, env=None):
        result = self.raw_command(*args, env=env)
        self.assertEqual(
            result.returncode,
            expected,
            msg=f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return result

    def scoped_args(self):
        scope = {"namespaces": ["services", "database", "rook-ceph", "network", "security",
                                "external-secrets", "kube-system", "flux-system"],
                 "unrelatedNamespaces": ["home-assistant", "tools"]}
        path = Path(self.tmpdir.name, "scope.json")
        path.write_text(json.dumps(scope))
        return ["--scope-file", str(path)]

    def test_scoped_lifecycle_leaves_irrelevant_alerts_visible_including_new_alerts(self):
        for namespace in ("home-assistant", "tools"):
            self.alertmanager.add_alert("KopiurSnapshotsGated", namespace=namespace)
        output = json.loads(self.run_command("begin", "--reason", "Kanvil update",
                                            *self.scoped_args()).stdout)
        own = output["silenceId"]
        self.assertIn("maintenanceScope", output)
        for alert in self.alertmanager.alerts:
            self.assertNotIn(own, alert["status"]["silencedBy"])
        self.alertmanager.add_alert("UnrelatedWorkloadFailure", namespace="tools")
        self.run_command("renew", "--id", own, "--duration", "30m")
        self.run_command("end", "--id", own)
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_scoped_admission_rejects_dependencies_nodes_and_unknown_global_risks(self):
        cases = [{"namespace": ns} for ns in ("services", "database", "rook-ceph", "network",
                 "security", "external-secrets", "kube-system", "flux-system", "unknown")]
        cases += [{}, {"namespace": "tools", "node": "worker"},
                  {"namespace": "tools", "device": "sda"}]
        for labels in cases:
            with self.subTest(labels=labels):
                self.alertmanager.alerts.clear()
                self.alertmanager.add_alert("MaterialFailure", severity="critical", **labels)
                self.run_command("begin", "--reason", "Kanvil update", *self.scoped_args(), expected=1)
                self.assertEqual(self.alertmanager.posts, [])

    def test_scoped_end_rejects_new_relevant_regression_even_when_suppressed(self):
        own = json.loads(self.run_command("begin", "--reason", "Kanvil update",
                                         *self.scoped_args()).stdout)["silenceId"]
        self.alertmanager.add_alert("DatabaseDown", namespace="database", silenced_by=[own])
        self.run_command("end", "--id", own, expected=1)
        self.assertNotIn(own, self.alertmanager.deletes)

    def test_scoped_concurrency_allows_only_verified_disjoint_namespace_effects(self):
        other = self.alertmanager.add_managed_silence("other-window", "workload-only repair")
        scope = {"namespaces": ["tools"], "unrelatedNamespaces": ["services"]}
        silence = self.alertmanager.silences[other]
        silence["comment"] += self.module.SCOPE_MARKER + json.dumps(scope)
        silence["matchers"] = self.module.scope_matchers(scope)
        before = json.dumps(silence, sort_keys=True)
        own = json.loads(self.run_command("begin", "--reason", "Kanvil update",
                                         *self.scoped_args()).stdout)
        self.assertEqual(own["independentMaintenance"][0]["silenceId"], other)
        self.run_command("end", "--id", own["silenceId"])
        self.assertEqual(before, json.dumps(silence, sort_keys=True))
        self.assertNotIn(other, self.alertmanager.deletes)

    def test_scoped_concurrency_rejects_overlap_unknown_and_explicit_bypass(self):
        for namespaces in (None, ["database"], ["tools", "network"], ["unknown"]):
            with self.subTest(namespaces=namespaces):
                self.alertmanager.silences.clear()
                other = self.alertmanager.add_managed_silence("other-window", "other work")
                if namespaces:
                    scope = {"namespaces": namespaces, "unrelatedNamespaces": ["services"]}
                    silence = self.alertmanager.silences[other]
                    silence["comment"] += self.module.SCOPE_MARKER + json.dumps(scope)
                    silence["matchers"] = self.module.scope_matchers(scope)
                self.run_command("begin", "--reason", "Kanvil update", *self.scoped_args(),
                                 "--independent-silence", other, expected=1)
                self.assertEqual(self.alertmanager.posts, [])

    def test_invalid_scope_fails_closed(self):
        for scope in ({}, {"namespaces": ["services"], "unrelatedNamespaces": ["services"]},
                      {"namespaces": [".*"], "unrelatedNamespaces": ["tools"]},
                      {"namespaces": ["services"], "unrelatedNamespaces": [["tools"]]}):
            with self.subTest(scope=scope), self.assertRaises(self.module.MaintenanceError):
                self.module.validate_scope(scope)

    def test_scoped_window_preserves_same_namespace_backup_alert(self):
        # A failing backup never blocks the window, but a preserved one stays visible.
        scope = {"namespaces": ["tools"], "unrelatedNamespaces": [],
                 "preserveAlertnames": ["KopiurSnapshotFailed"]}
        path = Path(self.tmpdir.name, "preserve-scope.json")
        path.write_text(json.dumps(scope))
        self.alertmanager.add_alert("KopiurSnapshotFailed", namespace="tools", policy="example")
        own = json.loads(self.run_command("begin", "--reason", "Search rollout",
                                          "--scope-file", str(path)).stdout)["silenceId"]
        self.assertNotIn(own, self.alertmanager.alerts[-1]["status"]["silencedBy"])

    def test_preserved_alert_names_are_exact_literals(self):
        for names in ("Failure", [".*"], ["X|Y"], ["X", "X"], ["Watchdog"], [None]):
            with self.subTest(names=names), self.assertRaises(self.module.MaintenanceError):
                self.module.validate_scope({"namespaces": ["tools"], "unrelatedNamespaces": [],
                                            "preserveAlertnames": names})

    def test_scoped_stale_repair_keeps_unrelated_alerts_visible(self):
        own = json.loads(self.run_command("begin", "--reason", "Kanvil update",
                                         *self.scoped_args()).stdout)["silenceId"]
        self.alertmanager.add_alert("KopiurSnapshotsGated", namespace="tools")
        silence = self.alertmanager.silences[own]
        silence["endsAt"] = timestamp(dt.datetime.now(UTC) - dt.timedelta(seconds=1))
        self.alertmanager.apply_silence(silence)
        self.run_command("repair", "--id", own)
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_scoped_ha_coverage_rejects_broadened_namespace_matchers(self):
        second = FakeAlertmanager()
        second.mirror_source = self.alertmanager
        second.mirror_matchers = self.module.MAINTENANCE_MATCHERS
        try:
            env = self.command_env(ALERTMANAGER_URLS=f"{self.alertmanager.url},{second.url}")
            result = self.run_command("begin", "--reason", "Kanvil update", *self.scoped_args(),
                                      expected=1, env=env)
            self.assertIn("canonical maintenance matchers", result.stderr)
            self.assertEqual(self.alertmanager.deletes, ["maintenance-1"])
        finally:
            second.close()

    def test_independent_window_is_recorded_and_never_modified(self):
        existing = self.alertmanager.add_managed_silence('other-window', 'unrelated workload')
        before = json.dumps(self.alertmanager.silences[existing], sort_keys=True)
        result = self.run_command('begin', '--reason', 'separate backup',
                                  '--independent-silence', existing)
        output = json.loads(result.stdout)
        self.assertNotEqual(output['silenceId'], existing)
        self.assertEqual(output['independentMaintenance'][0]['silenceId'], existing)
        saved = json.loads(Path(self.tmpdir.name, 'maintenance.json').read_text())
        self.assertEqual(saved['independentMaintenance'], output['independentMaintenance'])
        self.run_command('end', '--id', output['silenceId'])
        self.assertEqual(before, json.dumps(self.alertmanager.silences[existing], sort_keys=True))
        self.assertNotIn(existing, self.alertmanager.deletes)

    def test_independent_window_does_not_allow_an_unlisted_window(self):
        self.alertmanager.add_managed_silence('approved')
        self.alertmanager.add_managed_silence('not-approved')
        result = self.run_command('begin', '--reason', 'separate backup',
                                  '--independent-silence', 'approved',
                                  expected=self.module.CONFLICT_EXIT_CODE)
        self.assertIn('not-approved', result.stderr)
        self.assertEqual(self.alertmanager.posts, [])

    def test_independent_window_rejects_stale_unknown_or_noncanonical_id(self):
        for mode in ('missing', 'expired', 'noncanonical'):
            with self.subTest(mode=mode):
                self.alertmanager.silences.clear()
                if mode != 'missing':
                    self.alertmanager.add_managed_silence('other-window')
                    if mode == 'expired':
                        self.alertmanager.silences['other-window']['status']['state'] = 'expired'
                    else:
                        self.alertmanager.silences['other-window']['matchers'] = []
                self.run_command('begin', '--reason', 'separate backup',
                                 '--independent-silence', 'other-window', expected=1)
                self.assertEqual(self.alertmanager.posts, [])

    def test_independent_window_still_requires_empty_local_state_and_healthy_alerts(self):
        existing = self.alertmanager.add_managed_silence('other-window')
        self.seed_state(existing)
        self.run_command('begin', '--reason', 'separate backup',
                         '--independent-silence', existing, expected=1)
        Path(self.tmpdir.name, 'maintenance.json').unlink()
        self.alertmanager.add_alert('CephHealthError', severity='critical')
        self.run_command('begin', '--reason', 'separate backup',
                         '--independent-silence', existing, expected=1)
        self.assertEqual(self.alertmanager.posts, [])

    def test_independent_window_requires_baseline_for_suppressed_critical_alert(self):
        existing = self.alertmanager.add_managed_silence('other-window')
        self.alertmanager.add_alert('CephHealthError', severity='critical', silenced_by=[existing], namespace='observability')
        self.alertmanager.alerts[0]['status']['state'] = 'suppressed'
        result = self.run_command('begin', '--reason', 'separate backup',
                                  '--independent-silence', existing, expected=1)
        self.assertIn('CephHealthError', result.stderr)
        self.assertEqual(self.alertmanager.posts, [])
        result = self.run_command('begin', '--reason', 'separate backup',
                                  '--independent-silence', existing,
                                  '--allow-active-alert', 'alertname=CephHealthError,namespace=observability')
        own = json.loads(result.stdout)['silenceId']
        self.assertNotEqual(own, existing)
        self.run_command('end', '--id', own)
        self.assertEqual(self.alertmanager.silences[existing]['status']['state'], 'active')

    def test_independent_window_requires_identical_definitions_on_both_members(self):
        existing = self.alertmanager.add_managed_silence('other-window')
        with mock.patch.object(self.lifecycle_module, 'begin_lock') as lock, \
             mock.patch.object(self.lifecycle_module, 'active_owned_silences', return_value=[self.alertmanager.silences[existing]]), \
             mock.patch.object(self.lifecycle_module, 'owned_silences') as read:
            lock.return_value.__enter__.return_value = types.SimpleNamespace(assert_healthy=lambda: None)
            original = self.alertmanager.silences[existing]
            divergent = json.loads(json.dumps(original))
            divergent['comment'] += ' changed'
            read.return_value = [(types.SimpleNamespace(name='am-0'), original),
                                 (types.SimpleNamespace(name='am-1'), divergent)]
            cluster = mock.Mock()
            with self.assertRaisesRegex(self.module.MaintenanceError, 'differs between members'):
                self.module.begin(cluster, 'backup', dt.timedelta(minutes=30), independent_silences=[existing])
            cluster.put_silence.assert_not_called()

    def test_routine_begin_creates_only_a_verified_bounded_silence(self):
        self.alertmanager.add_alert("RoutineInfo", severity="info")
        self.alertmanager.add_alert("Watchdog", severity="none")
        result = self.run_command("begin", "--reason", "Renovate PR #123", "--duration", "4h")
        output = json.loads(result.stdout)

        self.assertEqual(output["state"], "active")
        self.assertEqual(output["silenceId"], "maintenance-1")
        self.assertIsNone(output["noticeId"])
        self.assertEqual(output["publicStatus"], "not-posted")
        self.assertEqual(output["coveredAlerts"], 1)
        self.assertEqual(output["excludedAlerts"], ["Watchdog"])
        self.assertEqual(len(self.alertmanager.posts), 1)
        state = json.loads(Path(self.tmpdir.name, "maintenance.json").read_text())
        self.assertEqual(state["silenceId"], "maintenance-1")
        self.assertIsNone(state["noticeId"])
        self.assertEqual(self.status_api.notices, {})

        posted = self.alertmanager.posts[0]
        self.assertEqual(posted["createdBy"], MANAGED_BY)
        self.assertEqual(posted["comment"], COMMENT_PREFIX + "Renovate PR #123")
        self.assertEqual(
            posted["matchers"],
            [
                {"name": "alertname", "value": ".+", "isRegex": True, "isEqual": True},
                {
                    "name": "alertname",
                    "value": "Watchdog|InfoInhibitor",
                    "isRegex": True,
                    "isEqual": False,
                },
                {
                    "name": "alertname",
                    "value": "Kopiur.+|KubeJobFailed|KubeJobNotCompleted",
                    "isRegex": True,
                    "isEqual": False,
                },
                {
                    "name": "application_name",
                    "value": "barman_cloud_backup",
                    "isRegex": True,
                    "isEqual": False,
                },
            ],
        )
        routine, watchdog = self.alertmanager.alerts
        self.assertEqual(routine["status"]["silencedBy"], ["maintenance-1"])
        self.assertEqual(watchdog["status"]["silencedBy"], [])

    def kopiur_env(self):
        # Reports Kopiur as the manager of hook Jobs only, as Kopiur labels its own Jobs.
        fake = Path(self.tmpdir.name, "kubectl")
        fake.write_text('#!/bin/sh\ncase "$5" in *-prehook-0) printf kopiur ;; *) printf flux ;; esac\n')
        fake.chmod(0o755)
        return self.command_env(KUBECTL_BIN=str(fake))

    def test_failing_backups_never_block_begin_or_end(self):
        self.alertmanager.add_alert("KopiurLastBackupFailed", severity="critical", namespace="media")
        self.alertmanager.add_alert("KopiurBackupStale", namespace="arrs")
        self.alertmanager.add_alert("KubeJobFailed", namespace="tools", kubernetes_node="worker",
                                    job_name="ov-daily-native-data-20261123233737-prehook-0")
        # A scheduled CNPG backup outlasts the 5-minute transaction alert on every run.
        self.alertmanager.add_alert("LongRunningTransaction", namespace="database",
                                    pod="postgres17-2", application_name="barman_cloud_backup")
        env = self.kopiur_env()
        own = json.loads(self.run_command("begin", "--reason", "routine", env=env).stdout)["silenceId"]
        # The window does not hide them.
        for alert in self.alertmanager.alerts:
            self.assertNotIn(own, alert["status"]["silencedBy"], alert["labels"]["alertname"])
        self.run_command("end", "--id", own, env=env)

    def test_coverage_rejects_a_silenced_barman_backup_alert(self):
        own = json.loads(self.run_command("begin", "--reason", "routine").stdout)["silenceId"]
        # Alertmanager reports the backup alert as silenced by the window.
        self.alertmanager.ignore_silence_application = True
        self.alertmanager.add_alert("LongRunningTransaction", silenced_by=[own], namespace="database",
                                    application_name="barman_cloud_backup")
        result = self.run_command("renew", "--id", own, expected=1)
        self.assertIn("excluded-but-silenced=['LongRunningTransaction']", result.stderr)

    def test_forced_window_opens_over_another_window_and_alerts_and_always_ends(self):
        other = self.alertmanager.add_managed_silence("other-window", "other work")
        self.alertmanager.add_alert("CephHealthError", severity="critical")
        output = json.loads(self.run_command("begin", "--reason", "fast update", "--force").stdout)
        self.assertNotEqual(output["silenceId"], other)
        self.assertEqual([item["alertname"] for item in output["forcedOverAlerts"]], ["CephHealthError"])
        self.run_command("end", "--id", output["silenceId"])
        self.assertIn(output["silenceId"], self.alertmanager.deletes)
        self.assertNotIn(other, self.alertmanager.deletes)

    def test_force_cannot_be_combined_with_baselines(self):
        self.run_command("begin", "--reason", "fast update", "--force", "--allow-active-alert",
                         "alertname=CephHealthError,namespace=rook-ceph", expected=1)
        self.assertEqual(self.alertmanager.posts, [])

    def test_failed_restores_and_other_jobs_still_block_begin(self):
        for alertname, labels in (("KopiurRestoreFailed", {"namespace": "media"}),
                                  ("KubeJobFailed", {"namespace": "database",
                                                     "job_name": "snapshot-retention-29924850"}),
                                  ("LongRunningTransaction", {"namespace": "database",
                                                              "application_name": "psql"})):
            with self.subTest(alertname=alertname):
                self.alertmanager.alerts.clear()
                self.alertmanager.add_alert(alertname, **labels)
                result = self.run_command("begin", "--reason", "routine", env=self.kopiur_env(),
                                          expected=1)
                self.assertIn(alertname, result.stderr)

    def test_begin_fails_closed_when_unrelated_critical_alert_is_active(self):
        self.alertmanager.add_alert("CephHealthError", severity="critical")
        result = self.run_command(
            "begin", "--reason", "routine maintenance", expected=1
        )
        self.assertIn("CephHealthError", result.stderr)
        self.assertEqual(self.alertmanager.posts, [])
        self.assertEqual(self.status_api.resolved, [])

    def test_public_begin_posts_an_identified_maintenance_incident(self):
        result = self.run_command(
            "begin", "--reason", "public service migration", "--public-status"
        )
        output = json.loads(result.stdout)
        self.assertEqual(output["noticeId"], "notice-1")
        self.assertEqual(output["publicStatus"], "posted")
        notice = self.status_api.notices["notice-1"]
        self.assertEqual(notice["status"], "identified")
        self.assertEqual(notice["severity"], "warning")

    def test_public_begin_does_not_post_notice_when_admission_fails(self):
        self.alertmanager.add_alert("CephHealthError", severity="critical")
        result = self.run_command(
            "begin",
            "--reason",
            "public service migration",
            "--public-status",
            expected=1,
        )
        self.assertIn("CephHealthError", result.stderr)
        self.assertEqual(self.alertmanager.posts, [])
        self.assertEqual(self.status_api.created, [])
        self.assertEqual(self.status_api.resolved, [])
        self.assertEqual(self.status_api.notices, {})

    def test_public_begin_compensates_notice_and_silence_on_post_notice_failure(self):
        with self.subTest(failure="put_silence"):
            self.alertmanager.fail_posts = True
            try:
                result = self.run_command(
                    "begin", "--reason", "public migration", "--public-status", expected=1
                )
            finally:
                self.alertmanager.fail_posts = False
            self.assertIn("injected silence create failure", result.stderr)
            self.assertEqual(self.status_api.created, ["notice-1"])
            self.assertEqual(self.status_api.resolved, ["notice-1"])
            self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

        with self.subTest(failure="verify_coverage"):
            self.alertmanager.add_alert("RoutineInfo", severity="info")
            self.alertmanager.ignore_silence_application = True
            try:
                result = self.run_command(
                    "begin", "--reason", "public migration", "--public-status", expected=1
                )
            finally:
                self.alertmanager.ignore_silence_application = False
                self.alertmanager.alerts.clear()
            self.assertIn("coverage verification failed", result.stderr)
            self.assertEqual(self.alertmanager.deletes, ["maintenance-1"])
            self.assertEqual(self.status_api.created, ["notice-1", "notice-2"])
            self.assertEqual(self.status_api.resolved, ["notice-1", "notice-2"])
            self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

        with self.subTest(failure="write_state"):
            cluster = self.module.AlertmanagerCluster(
                [
                    self.module.AlertmanagerApi(self.alertmanager.url, "am-0"),
                    self.module.AlertmanagerApi(self.alertmanager.url, "am-1"),
                ]
            )
            env = {
                "MAINTENANCE_STATE_FILE": str(Path(self.tmpdir.name, "maintenance.json")),
                "MAINTENANCE_LOCK_FILE": str(Path(self.tmpdir.name, "begin.lock")),
                "STATUS_API_URL": self.status_api.url,
                "STATUS_API_KEY": "test-key",
            }
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(
                     self.lifecycle_module,
                     "write_state",
                     side_effect=self.module.MaintenanceError("disk full"),
                 ):
                with self.assertRaisesRegex(self.module.MaintenanceError, "disk full"):
                    self.module.coordinated_begin(
                        cluster,
                        "public migration",
                        dt.timedelta(hours=1),
                        status_api=self.module.StatusApi(),
                    )
            self.assertEqual(self.alertmanager.deletes, ["maintenance-1", "maintenance-1"])
            self.assertEqual(self.status_api.created, ["notice-1", "notice-2", "notice-3"])
            self.assertEqual(self.status_api.resolved, ["notice-1", "notice-2", "notice-3"])

    def test_begin_does_not_create_a_silence_when_public_notice_creation_fails(self):
        self.status_api.fail_creates = True
        result = self.run_command(
            "begin", "--reason", "public maintenance", "--public-status", expected=1
        )
        self.assertIn("status API", result.stderr)
        self.assertEqual(self.alertmanager.posts, [])
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def recovery_args(self):
        return ["begin", "--reason", "recover failed Radarr qualification", "--duration", "30m",
                "--recovery-plan", "https://github.com/shamubernetes/home-k8s/pull/5640",
                "--recover-active-alert",
                "alertname=KopiurSnapshotFailed,namespace=arrs,name=radarr-k8s92-original"]

    def test_recovery_admission_is_not_an_end_or_repair_baseline(self):
        self.alertmanager.add_alert("KopiurSnapshotFailed", namespace="arrs",
                                    name="radarr-k8s92-original")
        output = json.loads(self.run_command(*self.recovery_args()).stdout)
        state = json.loads(Path(self.tmpdir.name, "maintenance.json").read_text())
        self.assertEqual(state["allowedActiveAlerts"], [])
        self.assertEqual(output["allowedBaselineAlerts"], [])
        self.assertEqual(len(state["recoveryActiveAlerts"]), 1)
        self.run_command("end", "--id", output["silenceId"], expected=1)
        self.assertEqual(self.alertmanager.deletes, [])
        self.alertmanager.silences[output["silenceId"]]["status"] = {"state": "expired"}
        self.run_command("repair", "--id", output["silenceId"], expected=1)
        for selector in ["alertname=KopiurSnapshotFailed,namespace=arrs,name=radarr-k8s92-original",
                         "alertname=KopiurSnapshotFailed,namespace=arrs"]:
            self.run_command("repair", "--id", output["silenceId"],
                             "--allow-active-alert", selector, expected=1)
        state["allowedRepairAlerts"] = [{"alertname": "KopiurSnapshotFailed", "namespace": "arrs"}]
        state_file = Path(self.tmpdir.name, "maintenance.json")
        state_file.write_text(json.dumps(state))
        self.run_command("repair", "--id", output["silenceId"], expected=1)
        state["allowedActiveAlerts"] = state["allowedRepairAlerts"]
        state_file.write_text(json.dumps(state))
        self.run_command("end", "--id", output["silenceId"], expected=1)
        self.assertTrue(state_file.exists())
        self.alertmanager.alerts.clear()
        self.run_command("end", "--id", output["silenceId"])
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_recovery_rejects_severity_and_preserves_escalation_clearance(self):
        self.alertmanager.add_alert("KopiurSnapshotFailed", namespace="arrs",
                                    name="radarr-k8s92-original")
        args = self.recovery_args()
        args[-1] += ",severity=warning"
        self.run_command(*args, expected=1)
        self.assertEqual(self.alertmanager.posts, [])
        output = json.loads(self.run_command(*self.recovery_args()).stdout)
        self.alertmanager.silences[output["silenceId"]]["status"] = {"state": "expired"}
        state_file = Path(self.tmpdir.name, "maintenance.json")
        state = json.loads(state_file.read_text())
        state["recoveryActiveAlerts"][0]["severity"] = "warning"
        state["allowedActiveAlerts"] = [{"alertname": "KopiurSnapshotFailed", "namespace": "arrs"}]
        state_file.write_text(json.dumps(state))
        self.alertmanager.alerts[0]["labels"]["severity"] = "critical"
        self.run_command("repair", "--id", output["silenceId"], "--allow-active-alert",
                         "alertname=KopiurSnapshotFailed,namespace=arrs", expected=1)
        self.run_command("end", "--id", output["silenceId"], expected=1)
        self.assertTrue(state_file.exists())

    def test_recovery_requires_exact_plan_and_short_begin_and_renew(self):
        self.alertmanager.add_alert("KopiurSnapshotFailed", namespace="arrs",
                                    name="radarr-k8s92-original")
        args = self.recovery_args()
        for value in ["", "https://example.test/pull/5640", "https://github.com/shamubernetes/home-k8s/pull/0"]:
            bad = list(args)
            bad[bad.index("--recovery-plan") + 1] = value
            self.run_command(*bad, expected=1)
        bad = list(args)
        bad[bad.index("--duration") + 1] = "31m"
        self.run_command(*bad, expected=1)
        self.assertEqual(self.alertmanager.posts, [])
        output = json.loads(self.run_command(*args).stdout)
        posts = len(self.alertmanager.posts)
        self.run_command("renew", "--id", output["silenceId"], "--duration", "31m", expected=1)
        self.assertEqual(len(self.alertmanager.posts), posts)
        self.run_command("renew", "--id", output["silenceId"], "--duration", "30m")

    def test_recovery_rejects_other_alerts_and_wrong_or_missing_target(self):
        self.alertmanager.add_alert("KubePodCrashLooping", namespace="arrs", pod="radarr-0")
        self.run_command(*self.recovery_args(), expected=1)
        self.alertmanager.add_alert("KopiurSnapshotFailed", namespace="arrs",
                                    name="radarr-k8s92-original")
        self.run_command(*self.recovery_args(), expected=1)
        self.assertEqual(self.alertmanager.posts, [])

    def test_recovery_rejects_baseline_overlap(self):
        self.alertmanager.add_alert("KopiurSnapshotFailed", namespace="arrs",
                                    name="radarr-k8s92-original")
        self.run_command(*self.recovery_args(), "--allow-active-alert",
                         "alertname=KopiurSnapshotFailed,namespace=arrs", expected=1)
        self.assertEqual(self.alertmanager.posts, [])

    def test_routine_begin_checks_separately_silenced_alerts(self):
        self.alertmanager.add_alert("CephHealthError", severity="critical",
                                    silenced_by=["other-silence"], namespace="rook-ceph")
        self.alertmanager.alerts[0]["status"]["state"] = "suppressed"
        self.run_command("begin", "--reason", "routine", expected=1)
        self.assertEqual(self.alertmanager.posts, [])

    def test_begin_allows_one_exact_known_baseline_alert(self):
        self.alertmanager.add_alert(
            "SmartDeviceInterfaceSlow",
            severity="critical",
            kubernetes_node="k8s-rhea",
            device="sda",
        )
        result = self.run_command(
            "begin",
            "--reason",
            "routine maintenance",
            "--allow-active-alert",
            "alertname=SmartDeviceInterfaceSlow,kubernetes_node=k8s-rhea,device=sda",
        )
        output = json.loads(result.stdout)
        self.assertEqual(output["state"], "active")
        self.assertEqual(
            output["allowedBaselineAlerts"],
            [
                {
                    "alertname": "SmartDeviceInterfaceSlow",
                    "severity": "critical",
                    "namespace": None,
                    "node": "k8s-rhea",
                    "device": "sda",
                }
            ],
        )

    def test_begin_rejects_alert_outside_exact_baseline_selector(self):
        self.alertmanager.add_alert(
            "SmartDeviceInterfaceSlow",
            severity="critical",
            kubernetes_node="k8s-coeus",
            device="sda",
        )
        result = self.run_command(
            "begin",
            "--reason",
            "routine maintenance",
            "--allow-active-alert",
            "alertname=SmartDeviceInterfaceSlow,kubernetes_node=k8s-rhea,device=sda",
            expected=1,
        )
        self.assertIn("SmartDeviceInterfaceSlow", result.stderr)
        self.assertEqual(self.alertmanager.posts, [])

    def test_begin_rejects_unscoped_baseline_selector(self):
        result = self.run_command(
            "begin",
            "--reason",
            "routine maintenance",
            "--allow-active-alert",
            "alertname=SmartDeviceInterfaceSlow",
            expected=2,
        )
        self.assertIn("at least one identifying", result.stderr)

    def test_begin_requires_healthy_two_peer_alertmanager_cluster(self):
        self.alertmanager.peers = [{"name": "am-0"}]
        result = self.run_command(
            "begin", "--reason", "routine maintenance", expected=1
        )
        self.assertIn("two ready peers", result.stderr)
        self.assertEqual(self.alertmanager.posts, [])

    def test_begin_rejects_an_overlapping_owned_window(self):
        self.alertmanager.add_managed_silence("existing-maintenance")
        result = self.run_command(
            "begin", "--reason", "routine maintenance", expected=self.module.CONFLICT_EXIT_CODE
        )
        self.assertIn("already active", result.stderr)
        self.assertEqual(self.alertmanager.posts, [])

    def test_concurrent_begin_calls_leave_exactly_one_active_window(self):
        args = ("begin", "--reason", "concurrent maintenance", "--duration", "4h")
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: self.raw_command(*args), range(2)))
        self.assertEqual(sorted(result.returncode for result in results), [0, 1])
        active = [
            silence
            for silence in self.alertmanager.silences.values()
            if silence["status"]["state"] == "active"
        ]
        self.assertEqual(len(active), 1)

    def test_begin_expires_a_silence_when_coverage_verification_fails(self):
        self.alertmanager.add_alert("RoutineInfo", severity="info")
        self.alertmanager.ignore_silence_application = True
        result = self.run_command(
            "begin", "--reason", "routine maintenance", expected=1
        )
        self.assertIn("coverage verification failed", result.stderr)
        self.assertEqual(self.alertmanager.deletes, ["maintenance-1"])
        self.assertEqual(
            self.alertmanager.silences["maintenance-1"]["status"]["state"],
            "expired",
        )

    def test_renew_extends_only_a_managed_active_silence(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        old_end = self.alertmanager.silences[silence_id]["endsAt"]
        result = self.run_command("renew", "--id", silence_id, "--duration", "6h")
        output = json.loads(result.stdout)
        self.assertEqual(output["state"], "active")
        self.assertGreater(self.alertmanager.silences[silence_id]["endsAt"], old_end)
        self.assertEqual(self.alertmanager.posts[-1]["id"], silence_id)

    def test_failed_renewal_expires_the_unverified_silence(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        self.alertmanager.add_alert("RoutineInfo", severity="info")
        self.alertmanager.ignore_silence_application = True
        result = self.run_command(
            "renew", "--id", silence_id, "--duration", "12h", expected=1
        )
        self.assertIn("coverage verification failed", result.stderr)
        self.assertEqual(self.alertmanager.deletes, [silence_id])
        self.assertEqual(
            self.alertmanager.silences[silence_id]["status"]["state"], "expired"
        )

    def test_renew_rejects_drifted_matchers_before_writing(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        self.alertmanager.silences[silence_id]["matchers"] = [
            {
                "name": "alertname",
                "value": "OnlyThis",
                "isRegex": False,
                "isEqual": True,
            }
        ]
        result = self.run_command("renew", "--id", silence_id, expected=1)
        self.assertIn("canonical maintenance matchers", result.stderr)
        self.assertEqual(self.alertmanager.posts, [])

    def test_end_expires_only_a_managed_silence(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        result = self.run_command("end", "--id", silence_id)
        output = json.loads(result.stdout)
        self.assertEqual(output["state"], "expired")
        self.assertEqual(self.alertmanager.silences[silence_id]["status"]["state"], "expired")
        self.assertEqual(self.alertmanager.deletes, [silence_id])
        self.assertEqual(self.status_api.resolved, ["notice-1"])
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_routine_begin_and_end_need_no_status_api_key(self):
        env = self.command_env(STATUS_API_KEY="")
        started = self.run_command(
            "begin", "--reason", "deploy Kaneo", env=env
        )
        start_output = json.loads(started.stdout)
        self.assertIsNone(start_output["noticeId"])
        self.assertEqual(start_output["publicStatus"], "not-posted")
        ended = self.run_command(
            "end", "--id", start_output["silenceId"], env=env
        )
        end_output = json.loads(ended.stdout)
        self.assertEqual(end_output["noticeState"], "not-posted")
        self.assertEqual(self.status_api.notices, {})
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_end_preserves_silence_and_notice_while_cluster_alerts_are_unhealthy(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.alertmanager.add_alert(
            "CephHealthError", severity="critical", silenced_by=[silence_id]
        )
        self.seed_state(silence_id)
        result = self.run_command("end", "--id", silence_id, expected=1)
        self.assertIn("CephHealthError", result.stderr)
        self.assertEqual(self.alertmanager.deletes, [])
        self.assertEqual(self.status_api.resolved, [])
        self.assertTrue(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_end_persists_observed_expiry_before_notice_resolution(self):
        silence_id = self.alertmanager.add_managed_silence()
        observed_end = timestamp(dt.datetime.now(UTC) - dt.timedelta(minutes=1))
        self.alertmanager.silences[silence_id]["endsAt"] = observed_end
        self.alertmanager.silences[silence_id]["status"] = {"state": "expired"}
        self.seed_state(silence_id)
        state_path = Path(self.tmpdir.name, "maintenance.json")
        self.status_api.fail_resolves = True

        result = self.run_command("end", "--id", silence_id, expected=1)

        self.assertIn("injected resolve failure", result.stderr)
        state = json.loads(state_path.read_text())
        self.assertEqual(state["alertmanagerEndedAt"], observed_end)
        self.assertTrue(state_path.exists())

    def test_repair_requires_explicit_approval_for_a_separately_silenced_alert(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.alertmanager.silences[silence_id]["status"] = {"state": "expired"}
        baseline_id = "known-baseline"
        self.alertmanager.add_alert(
            "SmartDeviceInterfaceSlow",
            severity="critical",
            silenced_by=[baseline_id],
            kubernetes_node="k8s-rhea",
            device="sda",
        )
        self.seed_state(silence_id)

        rejected = self.run_command("repair", "--id", silence_id, expected=1)
        self.assertIn("SmartDeviceInterfaceSlow", rejected.stderr)
        self.assertEqual(self.alertmanager.deletes, [])
        self.assertTrue(Path(self.tmpdir.name, "maintenance.json").exists())

        result = self.run_command(
            "repair",
            "--id",
            silence_id,
            "--allow-active-alert",
            "alertname=SmartDeviceInterfaceSlow,kubernetes_node=k8s-rhea,device=sda",
        )

        output = json.loads(result.stdout)
        self.assertEqual(output["state"], "expired")
        self.assertEqual(output["repairState"], "cleared")
        self.assertEqual(self.alertmanager.deletes, [])
        self.assertEqual(self.alertmanager.alerts[0]["status"]["silencedBy"], [baseline_id])
        self.assertEqual(self.alertmanager.alerts[0]["status"]["state"], "suppressed")
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_repair_rejects_unscoped_baseline_selector(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.alertmanager.silences[silence_id]["status"] = {"state": "expired"}
        self.seed_state(silence_id)
        result = self.run_command(
            "repair",
            "--id",
            silence_id,
            "--allow-active-alert",
            "alertname=SmartDeviceInterfaceSlow",
            expected=2,
        )
        self.assertIn("at least one identifying", result.stderr)
        self.assertEqual(self.alertmanager.deletes, [])

    def test_repair_rejects_severity_as_the_only_scope_label(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.alertmanager.silences[silence_id]["status"] = {"state": "expired"}
        self.seed_state(silence_id)
        result = self.run_command(
            "repair",
            "--id",
            silence_id,
            "--allow-active-alert",
            "alertname=SmartDeviceInterfaceSlow,severity=critical",
            expected=2,
        )
        self.assertIn("other than severity", result.stderr)
        self.assertEqual(self.alertmanager.deletes, [])

    def test_repair_persists_allowance_for_an_interrupted_retry(self):
        silence_id = self.alertmanager.add_managed_silence()
        observed_end = timestamp(dt.datetime.now(UTC) - dt.timedelta(minutes=1))
        self.alertmanager.silences[silence_id]["endsAt"] = observed_end
        self.alertmanager.silences[silence_id]["status"] = {"state": "expired"}
        self.alertmanager.add_alert(
            "SmartDeviceInterfaceSlow",
            severity="critical",
            silenced_by=["known-baseline"],
            kubernetes_node="k8s-rhea",
            device="sda",
        )
        self.seed_state(silence_id)
        self.status_api.fail_resolves = True

        failed = self.run_command(
            "repair",
            "--id",
            silence_id,
            "--allow-active-alert",
            "alertname=SmartDeviceInterfaceSlow,kubernetes_node=k8s-rhea,device=sda",
            expected=1,
        )
        self.assertIn("injected resolve failure", failed.stderr)
        state = json.loads(Path(self.tmpdir.name, "maintenance.json").read_text())
        self.assertEqual(
            state["allowedRepairAlerts"],
            [
                {
                    "alertname": "SmartDeviceInterfaceSlow",
                    "kubernetes_node": "k8s-rhea",
                    "device": "sda",
                }
            ],
        )
        self.assertEqual(state["alertmanagerEndedAt"], observed_end)
        del self.alertmanager.silences[silence_id]

        self.status_api.fail_resolves = False
        retried = self.run_command("repair", "--id", silence_id)
        self.assertEqual(json.loads(retried.stdout)["noticeState"], "resolved")
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_repair_rejects_an_active_owned_silence(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        result = self.run_command("repair", "--id", silence_id, expected=1)
        self.assertIn("requires an expired owned silence", result.stderr)
        self.assertEqual(self.alertmanager.deletes, [])
        self.assertTrue(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_repair_rejects_invalid_persisted_alert_selectors(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.alertmanager.silences[silence_id]["status"] = {"state": "expired"}
        self.seed_state(
            silence_id,
            allowed_alerts=[
                {"alertname": "SmartDeviceInterfaceSlow", "severity": "critical"}
            ],
        )

        result = self.run_command("repair", "--id", silence_id, expected=1)

        self.assertIn("invalid alert selector", result.stderr)
        self.assertEqual(self.status_api.resolved, [])
        self.assertTrue(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_end_rejects_invalid_persisted_alert_selectors(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(
            silence_id,
            allowed_alerts=[
                {"alertname": "SmartDeviceInterfaceSlow", "severity": "critical"}
            ],
        )

        result = self.run_command("end", "--id", silence_id, expected=1)

        self.assertIn("invalid alert selector", result.stderr)
        self.assertEqual(self.alertmanager.deletes, [])
        self.assertEqual(self.status_api.resolved, [])
        self.assertTrue(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_end_rejects_falsy_malformed_persisted_alert_selectors(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        state_path = Path(self.tmpdir.name, "maintenance.json")
        state = json.loads(state_path.read_text())
        state["allowedActiveAlerts"] = {}
        state_path.write_text(json.dumps(state))

        result = self.run_command("end", "--id", silence_id, expected=1)

        self.assertIn("must be a list", result.stderr)
        self.assertEqual(self.alertmanager.deletes, [])
        self.assertEqual(self.status_api.resolved, [])
        self.assertTrue(state_path.exists())

    def test_repair_rejects_divergent_retained_silence_definitions(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.alertmanager.silences[silence_id]["status"] = {"state": "expired"}
        second = FakeAlertmanager()
        try:
            second.silences[silence_id] = json.loads(
                json.dumps(self.alertmanager.silences[silence_id])
            )
            second.silences[silence_id]["comment"] = COMMENT_PREFIX + "different reason"
            self.seed_state(silence_id)
            env = self.command_env(
                ALERTMANAGER_URLS=f"{self.alertmanager.url},{second.url}"
            )

            result = self.run_command("repair", "--id", silence_id, expected=1, env=env)

            self.assertIn("divergent silence definitions", result.stderr)
            self.assertEqual(self.status_api.resolved, [])
            self.assertTrue(Path(self.tmpdir.name, "maintenance.json").exists())
        finally:
            second.close()

    def test_repair_clears_state_after_alertmanager_garbage_collects_expired_silence(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        state_path = Path(self.tmpdir.name, "maintenance.json")
        state = json.loads(state_path.read_text())
        state["endsAt"] = timestamp(dt.datetime.now(UTC) - dt.timedelta(minutes=5))
        state_path.write_text(json.dumps(state))
        del self.alertmanager.silences[silence_id]

        result = self.run_command("repair", "--id", silence_id)

        output = json.loads(result.stdout)
        self.assertEqual(output["state"], "expired")
        self.assertEqual(output["repairState"], "cleared")
        self.assertFalse(state_path.exists())

    def test_repair_rejects_absent_silence_before_saved_expiry(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        del self.alertmanager.silences[silence_id]

        result = self.run_command("repair", "--id", silence_id, expected=1)

        self.assertIn("cannot treat absent silence", result.stderr)
        self.assertTrue(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_repair_rejects_proxy_style_not_found_responses(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        state_path = Path(self.tmpdir.name, "maintenance.json")
        state = json.loads(state_path.read_text())
        state["endsAt"] = timestamp(dt.datetime.now(UTC) - dt.timedelta(minutes=5))
        state_path.write_text(json.dumps(state))
        del self.alertmanager.silences[silence_id]
        self.alertmanager.proxy_style_not_found = "html"

        result = self.run_command("repair", "--id", silence_id, expected=1)

        self.assertIn("HTTP 404", result.stderr)
        self.assertIn("proxy not found", result.stderr)
        self.assertEqual(self.status_api.resolved, [])
        self.assertTrue(state_path.exists())

    def test_repair_rejects_empty_404_without_exact_no_store_directive(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        state_path = Path(self.tmpdir.name, "maintenance.json")
        state = json.loads(state_path.read_text())
        state["endsAt"] = timestamp(dt.datetime.now(UTC) - dt.timedelta(minutes=5))
        state_path.write_text(json.dumps(state))
        del self.alertmanager.silences[silence_id]
        self.alertmanager.proxy_style_not_found = "misleading-empty"

        result = self.run_command("repair", "--id", silence_id, expected=1)

        self.assertIn("HTTP 404", result.stderr)
        self.assertEqual(self.status_api.resolved, [])
        self.assertTrue(state_path.exists())

    def test_repair_uses_recorded_early_end_after_silence_is_garbage_collected(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        state_path = Path(self.tmpdir.name, "maintenance.json")
        state = json.loads(state_path.read_text())
        recorded_end = timestamp(dt.datetime.now(UTC) - dt.timedelta(minutes=1))
        state["alertmanagerEndedAt"] = recorded_end
        state_path.write_text(json.dumps(state))
        del self.alertmanager.silences[silence_id]

        result = self.run_command("repair", "--id", silence_id)

        output = json.loads(result.stdout)
        self.assertEqual(output["endedAt"], recorded_end)
        self.assertEqual(output["repairState"], "cleared")
        self.assertFalse(state_path.exists())

    def test_end_rejects_a_foreign_silence(self):
        silence_id = self.alertmanager.add_managed_silence()
        self.seed_state(silence_id)
        self.alertmanager.silences[silence_id]["createdBy"] = "someone else"
        result = self.run_command("end", "--id", silence_id, expected=1)
        self.assertIn("not owned", result.stderr)
        self.assertEqual(self.alertmanager.posts, [])

    def test_duration_is_bounded(self):
        result = self.run_command(
            "begin", "--reason", "routine maintenance", "--duration", "25h", expected=2
        )
        self.assertIn("24h", result.stderr)
        self.assertEqual(self.alertmanager.posts, [])

    def test_probe_creates_and_expires_a_nonmatching_silence(self):
        self.alertmanager.add_alert("RealAlert", severity="critical")
        result = self.run_command("probe")
        output = json.loads(result.stdout)
        self.assertEqual(output["createdState"], "active")
        self.assertEqual(output["finalState"], "expired")
        self.assertEqual(output["matchedAlerts"], 0)
        self.assertEqual(self.alertmanager.deletes, ["maintenance-1"])
        self.assertEqual(self.alertmanager.alerts[0]["status"]["silencedBy"], [])

    def test_probe_collision_is_rejected_before_creating_a_silence(self):
        collision = "__known_probe_collision__"
        self.alertmanager.add_alert(collision, severity="critical")
        env = self.command_env(MAINTENANCE_PROBE_ALERTNAME=collision)
        result = self.run_command("probe", expected=1, env=env)
        self.assertIn("collision", result.stderr)
        self.assertEqual(self.alertmanager.posts, [])

    def test_probe_always_expires_after_post_creation_failure(self):
        self.alertmanager.fail_alert_reads_after_post = True
        result = self.run_command("probe", expected=1)
        self.assertIn("injected alert read failure", result.stderr)
        self.assertEqual(self.alertmanager.deletes, ["maintenance-1"])
        self.assertEqual(
            self.alertmanager.silences["maintenance-1"]["status"]["state"],
            "expired",
        )

    def test_begin_fails_when_an_ha_member_does_not_receive_the_silence(self):
        second = FakeAlertmanager()
        try:
            env = self.command_env(
                ALERTMANAGER_URLS=f"{self.alertmanager.url},{second.url}"
            )
            result = self.run_command(
                "begin", "--reason", "replication test", expected=1, env=env
            )
            self.assertIn("every HA member", result.stderr)
            self.assertEqual(self.alertmanager.deletes, ["maintenance-1"])
        finally:
            second.close()

    def test_probe_rejects_a_broadened_matcher_on_an_ha_member(self):
        second = FakeAlertmanager()
        second.mirror_source = self.alertmanager
        second.mirror_matchers = [
            {"name": "alertname", "value": ".+", "isRegex": True, "isEqual": True}
        ]
        try:
            env = self.command_env(
                ALERTMANAGER_URLS=f"{self.alertmanager.url},{second.url}"
            )
            result = self.run_command("probe", expected=1, env=env)
            self.assertIn("definitionsMatch=False", result.stderr)
            self.assertEqual(self.alertmanager.deletes, ["maintenance-1"])
        finally:
            second.close()

    def test_lease_release_read_failure_warns_without_hiding_success(self):
        lock = self.module.KubernetesBeginLock()
        lock.acquired = True
        failure = types.SimpleNamespace(returncode=1, stdout="", stderr="temporary failure")
        stderr = io.StringIO()
        with mock.patch.object(self.lock_module, "run_kubectl", return_value=failure):
            with redirect_stderr(stderr):
                lock.__exit__(None, None, None)
        self.assertIn("will expire safely", stderr.getvalue())

    def test_lease_release_uses_resource_versioned_expiration_not_delete(self):
        lock = self.module.KubernetesBeginLock()
        lock.acquired = True
        lease = {
            "apiVersion": "coordination.k8s.io/v1",
            "kind": "Lease",
            "metadata": {
                "name": "cluster-maintenance-begin-lock",
                "namespace": "observability",
                "resourceVersion": "42",
            },
            "spec": {
                "holderIdentity": lock.identity,
                "leaseDurationSeconds": 120,
                "acquireTime": "2026-07-28T21:00:00.000000Z",
                "renewTime": "2026-07-28T21:00:00.000000Z",
            },
        }
        responses = [
            types.SimpleNamespace(returncode=0, stdout=json.dumps(lease), stderr=""),
            types.SimpleNamespace(returncode=0, stdout="", stderr=""),
        ]
        with mock.patch.object(self.lock_module, "run_kubectl", side_effect=responses) as run:
            lock.__exit__(None, None, None)
        args, payload = run.call_args_list[1].args
        released = json.loads(payload)
        self.assertEqual(args, ["replace", "-f", "-"])
        self.assertEqual(released["metadata"]["resourceVersion"], "42")
        self.assertEqual(released["spec"]["leaseDurationSeconds"], 1)
        self.assertTrue(released["spec"]["holderIdentity"].endswith("-released"))

    def test_lease_release_never_removes_a_successor_lock(self):
        lock = self.module.KubernetesBeginLock()
        lock.acquired = True
        lease = {
            "metadata": {"resourceVersion": "43"},
            "spec": {"holderIdentity": "successor"},
        }
        response = types.SimpleNamespace(
            returncode=0, stdout=json.dumps(lease), stderr=""
        )
        with mock.patch.object(self.lock_module, "run_kubectl", return_value=response) as run:
            lock.__exit__(None, None, None)
        self.assertEqual(run.call_count, 1)

    def test_lease_is_renewed_while_the_operation_is_running(self):
        lock = self.module.KubernetesBeginLock()
        lease = {
            "metadata": {"resourceVersion": "44"},
            "spec": {
                "holderIdentity": lock.identity,
                "leaseDurationSeconds": 120,
                "renewTime": "2026-07-28T21:00:00.000000Z",
            },
        }

        class OneCycle:
            calls = 0

            def wait(self, timeout):
                del timeout
                self.calls += 1
                return self.calls > 1

        lock.stop_renewal = OneCycle()
        responses = [
            types.SimpleNamespace(returncode=0, stdout=json.dumps(lease), stderr=""),
            types.SimpleNamespace(returncode=0, stdout="", stderr=""),
        ]
        with mock.patch.object(self.lock_module, "run_kubectl", side_effect=responses) as run:
            lock.renew_loop()
        self.assertIsNone(lock.renewal_error)
        args, payload = run.call_args_list[1].args
        renewed = json.loads(payload)
        self.assertEqual(args, ["replace", "-f", "-"])
        self.assertEqual(renewed["spec"]["holderIdentity"], lock.identity)
        self.assertNotEqual(
            renewed["spec"]["renewTime"], "2026-07-28T21:00:00.000000Z"
        )

    def test_lease_release_maintenance_error_warns_without_hiding_success(self):
        lease = {
            "metadata": {"resourceVersion": "45"},
            "spec": {"holderIdentity": "holder", "leaseDurationSeconds": 120},
        }
        for mode in ("get", "replace"):
            with self.subTest(mode=mode):
                lock = self.module.KubernetesBeginLock()
                lock.acquired = True
                lease["spec"]["holderIdentity"] = lock.identity
                side_effect = (
                    [self.module.MaintenanceError("kubectl get timed out")]
                    if mode == "get"
                    else [
                        types.SimpleNamespace(returncode=0, stdout=json.dumps(lease), stderr=""),
                        self.module.MaintenanceError("kubectl replace timed out"),
                    ]
                )
                stderr = io.StringIO()
                with mock.patch.object(self.lock_module, "run_kubectl", side_effect=side_effect):
                    with redirect_stderr(stderr):
                        lock.__exit__(None, None, None)
                self.assertIn("warning:", stderr.getvalue())
                self.assertIn("timed out", stderr.getvalue())

    def test_coordinated_begin_holds_lock_across_state_and_checks_health_before_put(self):
        events = []
        module = self.module

        class RecordingLock:
            def __init__(self, fail_before_put=False):
                self.fail_before_put = fail_before_put
                self.health_checks = 0

            def __enter__(self):
                events.append("lock_enter")
                return self

            def __exit__(self, exc_type, exc, traceback):
                del exc_type, exc, traceback
                events.append("lock_exit")

            def assert_healthy(self):
                self.health_checks += 1
                events.append(f"assert_healthy_{self.health_checks}")
                if self.fail_before_put and "begin_notice" in events:
                    raise module.MaintenanceError("lease lost before put")

        cluster = self.module.AlertmanagerCluster(
            [
                self.module.AlertmanagerApi(self.alertmanager.url, "am-0"),
                self.module.AlertmanagerApi(self.alertmanager.url, "am-1"),
            ]
        )
        orig_load = self.module.load_state
        orig_write = self.module.write_state
        orig_put = cluster.put_silence
        orig_verify = self.module.verify_coverage

        def record_load(*args, **kwargs):
            events.append("load_state")
            return orig_load(*args, **kwargs)

        def record_write(*args, **kwargs):
            events.append("write_state")
            return orig_write(*args, **kwargs)

        def record_put(*args, **kwargs):
            events.append("put_silence")
            return orig_put(*args, **kwargs)

        def record_verify(*args, **kwargs):
            events.append("verify_coverage")
            return orig_verify(*args, **kwargs)

        env = {
            "MAINTENANCE_STATE_FILE": str(Path(self.tmpdir.name, "maintenance.json")),
            "STATUS_API_URL": self.status_api.url,
            "STATUS_API_KEY": "test-key",
        }
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(self.lifecycle_module, "begin_lock", return_value=RecordingLock()), \
             mock.patch.object(self.lifecycle_module, "load_state", side_effect=record_load), \
             mock.patch.object(self.lifecycle_module, "write_state", side_effect=record_write), \
             mock.patch.object(self.lifecycle_module, "verify_coverage", side_effect=record_verify), \
             mock.patch.object(cluster, "put_silence", side_effect=record_put):
            status_api = self.module.StatusApi()
            orig_begin_notice = status_api.begin_notice

            def record_notice(reason):
                events.append("begin_notice")
                return orig_begin_notice(reason)

            with mock.patch.object(status_api, "begin_notice", side_effect=record_notice):
                self.module.coordinated_begin(
                    cluster, "ordered begin", dt.timedelta(hours=1), status_api=status_api
                )

        self.assertEqual(events[0], "lock_enter")
        self.assertEqual(events[-1], "lock_exit")
        for earlier, later in (
            ("lock_enter", "load_state"),
            ("load_state", "begin_notice"),
            ("begin_notice", "put_silence"),
            ("put_silence", "verify_coverage"),
            ("verify_coverage", "write_state"),
            ("write_state", "lock_exit"),
        ):
            self.assertLess(events.index(earlier), events.index(later), events)
        put_index = events.index("put_silence")
        self.assertTrue(
            events[put_index - 1].startswith("assert_healthy_"),
            f"expected lock.assert_healthy() immediately before put_silence, got {events}",
        )

        # Losing the lease immediately before put_silence must skip put_silence and resolve notice.
        events.clear()
        self.alertmanager.silences.clear()
        Path(self.tmpdir.name, "maintenance.json").unlink()
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(
                 self.lifecycle_module, "begin_lock", return_value=RecordingLock(fail_before_put=True)
             ), \
             mock.patch.object(cluster, "put_silence", side_effect=record_put):
            status_api = self.module.StatusApi()
            orig_begin_notice = status_api.begin_notice

            def record_notice_second(reason):
                events.append("begin_notice")
                return orig_begin_notice(reason)

            with mock.patch.object(status_api, "begin_notice", side_effect=record_notice_second):
                with self.assertRaisesRegex(self.module.MaintenanceError, "lease lost before put"):
                    self.module.coordinated_begin(
                        cluster, "lost lease", dt.timedelta(hours=1), status_api=status_api
                    )
        self.assertNotIn("put_silence", events)
        self.assertEqual(self.status_api.resolved, ["notice-2"])

    def test_coordinated_begin_exclusive_state_creation_prevents_overwrite(self):
        state_file = Path(self.tmpdir.name, "maintenance.json")
        existing_state = {"silenceId": "existing-owner", "reason": "other run"}
        cluster = self.module.AlertmanagerCluster(
            [
                self.module.AlertmanagerApi(self.alertmanager.url, "am-0"),
                self.module.AlertmanagerApi(self.alertmanager.url, "am-1"),
            ]
        )
        orig_put = cluster.put_silence

        def put_with_concurrent_state_creation(payload):
            silence_id = orig_put(payload)
            state_file.write_text(json.dumps(existing_state))
            return silence_id

        env = {
            "MAINTENANCE_STATE_FILE": str(state_file),
            "MAINTENANCE_LOCK_FILE": str(Path(self.tmpdir.name, "begin.lock")),
            "STATUS_API_URL": self.status_api.url,
            "STATUS_API_KEY": "test-key",
        }
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(cluster, "put_silence", side_effect=put_with_concurrent_state_creation):
            with self.assertRaisesRegex(self.module.MaintenanceError, "already exists"):
                self.module.coordinated_begin(
                    cluster,
                    "raced begin",
                    dt.timedelta(hours=1),
                    status_api=self.module.StatusApi(),
                )
        self.assertEqual(json.loads(state_file.read_text()), existing_state)
        self.assertEqual(self.alertmanager.deletes, ["maintenance-1"])
        self.assertEqual(self.status_api.resolved, ["notice-1"])

    def test_begin_reports_maintenance_error_for_unreadable_or_invalid_scope_file(self):
        missing = Path(self.tmpdir.name, "missing-scope.json")
        invalid = Path(self.tmpdir.name, "invalid-scope.json")
        invalid.write_text("{not-json")
        for path in (missing, invalid):
            with self.subTest(path=path.name):
                result = self.run_command(
                    "begin", "--reason", "scoped", "--scope-file", str(path), expected=1
                )
                self.assertIn("cluster-maintenance:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_forced_repair_clears_expired_window_even_while_alerts_are_active(self):
        self.alertmanager.add_alert("CephHealthError", severity="critical")
        output = json.loads(
            self.run_command("begin", "--reason", "fast update", "--force").stdout
        )
        silence_id = output["silenceId"]
        silence = self.alertmanager.silences[silence_id]
        silence["endsAt"] = timestamp(dt.datetime.now(UTC) - dt.timedelta(seconds=1))
        self.alertmanager.apply_silence(silence)

        repaired = json.loads(self.run_command("repair", "--id", silence_id).stdout)
        self.assertEqual(repaired["repairState"], "cleared")
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_renew_rejects_replacement_silence_id_and_expires_it(self):
        silence_id = self.alertmanager.add_managed_silence("maintenance-1")
        self.seed_state(silence_id)
        self.alertmanager.post_silence_id_override = "replacement-2"
        result = self.run_command("renew", "--id", silence_id, "--duration", "6h", expected=1)
        self.assertIn("replacement-2", result.stderr)
        self.assertIn("replacement-2", self.alertmanager.deletes)
        self.assertEqual(
            self.alertmanager.silences["replacement-2"]["status"]["state"], "expired"
        )

    def test_renew_rejects_unupdated_ends_at_and_expires_silence(self):
        silence_id = self.alertmanager.add_managed_silence("maintenance-1")
        self.seed_state(silence_id)
        self.alertmanager.preserve_existing_ends_at_on_post = True
        result = self.run_command("renew", "--id", silence_id, "--duration", "6h", expected=1)
        self.assertIn("endsAt", result.stderr)
        self.assertEqual(self.alertmanager.deletes, [silence_id])
        self.assertEqual(
            self.alertmanager.silences[silence_id]["status"]["state"], "expired"
        )

    def test_alertmanager_api_quotes_silence_id_in_get_and_delete(self):
        special_id = "id/with?special#chars"
        self.alertmanager.add_managed_silence(special_id)
        api = self.module.AlertmanagerApi(self.alertmanager.url, "am-0")
        fetched = api.get_silence(special_id)
        self.assertEqual(fetched["id"], special_id)
        api.delete_silence(special_id)
        expected_path = "/api/v2/silence/id%2Fwith%3Fspecial%23chars"
        self.assertIn(("GET", expected_path), self.alertmanager.request_paths)
        self.assertIn(("DELETE", expected_path), self.alertmanager.request_paths)

    def test_api_payload_validation_rejects_malformed_status_and_pages(self):
        env = {"STATUS_API_URL": self.status_api.url, "STATUS_API_KEY": "test-key"}
        with mock.patch.dict(os.environ, env):
            api = self.module.StatusApi()
            for payload in ({}, "oops", None, ["not-a-dict"], [{"slug": "thezoo", "id": None}]):
                with self.subTest(pages_payload=payload):
                    with mock.patch.object(api, "request", return_value=payload):
                        with self.assertRaises(self.module.MaintenanceError):
                            api.page_id()

        for payload in (
            None,
            [],
            "oops",
            {"cluster": []},
            {"cluster": {"status": "ready", "peers": "ab"}},
            {"cluster": {"status": "ready", "peers": {"a": 1, "b": 2}}},
        ):
            with self.subTest(status_payload=payload):
                member0 = mock.Mock(name="am-0")
                member0.name = "am-0"
                member0.get_status.return_value = payload
                member1 = mock.Mock(name="am-1")
                member1.name = "am-1"
                member1.get_status.return_value = {
                    "cluster": {"status": "ready", "peers": [{"name": "a"}, {"name": "b"}]}
                }
                cluster = self.module.AlertmanagerCluster([member0, member1])
                with self.assertRaises(self.module.MaintenanceError):
                    cluster.require_healthy()

    def test_begin_reads_alerts_once_for_blockers_and_allowed_baselines(self):
        self.alertmanager.add_alert(
            "SmartDeviceInterfaceSlow",
            severity="critical",
            kubernetes_node="k8s-rhea",
            device="sda",
        )
        cluster = self.module.AlertmanagerCluster(
            [
                self.module.AlertmanagerApi(self.alertmanager.url, "am-0"),
                self.module.AlertmanagerApi(self.alertmanager.url, "am-1"),
            ]
        )
        env = {"MAINTENANCE_LOCK_FILE": str(Path(self.tmpdir.name, "begin.lock"))}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(cluster, "all_alerts", wraps=cluster.all_alerts) as spy:
            self.module.begin(
                cluster,
                "single snapshot",
                dt.timedelta(hours=1),
                allowed_alerts=[
                    {
                        "alertname": "SmartDeviceInterfaceSlow",
                        "kubernetes_node": "k8s-rhea",
                        "device": "sda",
                    }
                ],
            )
        self.assertEqual(spy.call_count, 1)

    def test_cli_help_runs_outside_repo_cwd(self):
        for args in (
            ("--help",),
            ("begin", "--help"),
            ("renew", "--help"),
            ("status", "--help"),
            ("end", "--help"),
            ("repair", "--help"),
            ("probe", "--help"),
        ):
            with self.subTest(args=args):
                result = subprocess.run(
                    [str(self.command), *args],
                    cwd=self.tmpdir.name,
                    text=True,
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(
                    result.returncode,
                    0,
                    msg=f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
                )
                self.assertIn("usage:", result.stdout)

    def test_disjoint_kustomizations_hold_concurrent_windows_across_platform_and_workload(self):
        env_a = self.command_env(
            MAINTENANCE_STATE_FILE=str(Path(self.tmpdir.name, "state-a.json"))
        )
        env_b = self.command_env(
            MAINTENANCE_STATE_FILE=str(Path(self.tmpdir.name, "state-b.json"))
        )
        env_c = self.command_env(
            MAINTENANCE_STATE_FILE=str(Path(self.tmpdir.name, "state-c.json"))
        )
        first = json.loads(
            self.run_command(
                "begin",
                "--reason",
                "PR #101: kuberhealthy",
                "--kustomization",
                "kuberhealthy",
                env=env_a,
            ).stdout
        )
        second = json.loads(
            self.run_command(
                "begin",
                "--reason",
                "PR #102: gatus",
                "--kustomization",
                "gatus",
                env=env_b,
            ).stdout
        )
        third = json.loads(
            self.run_command(
                "begin",
                "--reason",
                "PR #103: kanvil",
                *self.scoped_args(),
                "--kustomization",
                "kanvil",
                env=env_c,
            ).stdout
        )
        ids = {first["silenceId"], second["silenceId"], third["silenceId"]}
        self.assertEqual(len(ids), 3)
        self.assertEqual(first["kustomizations"], ["kuberhealthy"])
        self.assertEqual(second["kustomizations"], ["gatus"])
        self.assertEqual(third["kustomizations"], ["kanvil"])
        # Silence matchers stay unchanged: cluster-wide for platform, namespace-scoped for workload.
        self.assertEqual(
            self.module.matcher_signature(self.alertmanager.silences[first["silenceId"]]["matchers"]),
            self.module.matcher_signature(self.module.MAINTENANCE_MATCHERS),
        )
        self.assertTrue(
            any(
                m["name"] == "namespace"
                for m in self.alertmanager.silences[third["silenceId"]]["matchers"]
            )
        )
        status_first = json.loads(
            self.run_command("status", "--id", first["silenceId"], env=env_a).stdout
        )
        self.assertEqual(status_first["kustomizations"], ["kuberhealthy"])
        saved_third = json.loads(Path(self.tmpdir.name, "state-c.json").read_text())
        self.assertEqual(saved_third["kustomizations"], ["kanvil"])
        self.run_command("end", "--id", second["silenceId"], env=env_b)
        self.assertEqual(
            self.alertmanager.silences[first["silenceId"]]["status"]["state"], "active"
        )
        self.assertEqual(
            self.alertmanager.silences[third["silenceId"]]["status"]["state"], "active"
        )
        self.run_command("end", "--id", first["silenceId"], env=env_a)
        self.run_command("end", "--id", third["silenceId"], env=env_c)

    def test_shared_kustomization_conflicts_with_conflict_exit_code_and_rejects_bypass(self):
        env_a = self.command_env(
            MAINTENANCE_STATE_FILE=str(Path(self.tmpdir.name, "state-a.json"))
        )
        env_b = self.command_env(
            MAINTENANCE_STATE_FILE=str(Path(self.tmpdir.name, "state-b.json"))
        )
        first = json.loads(
            self.run_command(
                "begin",
                "--reason",
                "PR #201: shared component",
                "--kustomization",
                "cluster-apps",
                "--kustomization",
                "plex",
                env=env_a,
            ).stdout
        )
        conflict = self.run_command(
            "begin",
            "--reason",
            "PR #202: plex",
            "--kustomization",
            "plex",
            expected=self.module.CONFLICT_EXIT_CODE,
            env=env_b,
        )
        self.assertIn(first["silenceId"], conflict.stderr)
        bypass = self.run_command(
            "begin",
            "--reason",
            "PR #202: plex",
            "--kustomization",
            "plex",
            "--independent-silence",
            first["silenceId"],
            expected=1,
            env=env_b,
        )
        self.assertIn("overlapping or unknown scope", bypass.stderr)

    def test_exclusive_kustomizations_conflict_in_both_directions(self):
        for exclusive_target in (
            "rook-ceph",
            "rook-ceph-cluster",
            "rook-ceph-csi",
            "cilium",
            "cilium-config",
            "cloudnative-pg",
            "cloudnative-pg-cluster",
            "cloudnative-pg-plugin",
            "flux-operator",
            "flux-instance",
            "cluster",
        ):
            with self.subTest(target=exclusive_target):
                self.alertmanager.silences.clear()
                self.alertmanager.posts.clear()
                state_a = Path(self.tmpdir.name, f"ex-a-{exclusive_target}.json")
                state_b = Path(self.tmpdir.name, f"ex-b-{exclusive_target}.json")
                env_a = self.command_env(MAINTENANCE_STATE_FILE=str(state_a))
                env_b = self.command_env(MAINTENANCE_STATE_FILE=str(state_b))

                # Exclusive PR waits for any open window with recorded targets.
                normal = json.loads(
                    self.run_command(
                        "begin",
                        "--reason",
                        "normal window",
                        "--kustomization",
                        "kuberhealthy",
                        env=env_a,
                    ).stdout
                )
                self.run_command(
                    "begin",
                    "--reason",
                    f"exclusive {exclusive_target}",
                    "--kustomization",
                    exclusive_target,
                    expected=self.module.CONFLICT_EXIT_CODE,
                    env=env_b,
                )
                self.run_command("end", "--id", normal["silenceId"], env=env_a)

                # Once exclusive window is open, later non-exclusive PRs wait for it.
                exclusive = json.loads(
                    self.run_command(
                        "begin",
                        "--reason",
                        f"exclusive {exclusive_target}",
                        "--kustomization",
                        exclusive_target,
                        env=env_b,
                    ).stdout
                )
                self.run_command(
                    "begin",
                    "--reason",
                    "later normal window",
                    "--kustomization",
                    "gatus",
                    expected=self.module.CONFLICT_EXIT_CODE,
                    env=env_a,
                )
                self.run_command("end", "--id", exclusive["silenceId"], env=env_b)

    def test_forced_window_records_kustomization_and_conflicts_only_on_overlap(self):
        env_fast = self.command_env(
            MAINTENANCE_STATE_FILE=str(Path(self.tmpdir.name, "fast.json"))
        )
        env_same = self.command_env(
            MAINTENANCE_STATE_FILE=str(Path(self.tmpdir.name, "same.json"))
        )
        env_other = self.command_env(
            MAINTENANCE_STATE_FILE=str(Path(self.tmpdir.name, "other.json"))
        )
        fast = json.loads(
            self.run_command(
                "begin",
                "--reason",
                "fast-update PR 55: kanvil",
                *self.scoped_args(),
                "--kustomization",
                "kanvil",
                "--force",
                env=env_fast,
            ).stdout
        )
        self.assertEqual(fast["kustomizations"], ["kanvil"])
        self.run_command(
            "begin",
            "--reason",
            "same app PR",
            "--kustomization",
            "kanvil",
            expected=self.module.CONFLICT_EXIT_CODE,
            env=env_same,
        )
        other = json.loads(
            self.run_command(
                "begin",
                "--reason",
                "disjoint app PR",
                "--kustomization",
                "kuberhealthy",
                env=env_other,
            ).stdout
        )
        self.assertEqual(other["kustomizations"], ["kuberhealthy"])
        self.run_command("end", "--id", other["silenceId"], env=env_other)
        self.run_command("end", "--id", fast["silenceId"], env=env_fast)

    def test_unrecorded_window_keeps_legacy_conflict_rules_and_unhealthy_am_exits_one(self):
        env_a = self.command_env(
            MAINTENANCE_STATE_FILE=str(Path(self.tmpdir.name, "legacy-a.json"))
        )
        env_b = self.command_env(
            MAINTENANCE_STATE_FILE=str(Path(self.tmpdir.name, "legacy-b.json"))
        )
        # Window without recorded Kustomizations blocks a Kustomization-recorded window.
        manual = json.loads(
            self.run_command("begin", "--reason", "manual maintenance", env=env_a).stdout
        )
        self.run_command(
            "begin",
            "--reason",
            "PR with kustomization",
            "--kustomization",
            "kuberhealthy",
            expected=self.module.CONFLICT_EXIT_CODE,
            env=env_b,
        )
        # Unhealthy Alertmanager still fails with exit 1 (not CONFLICT_EXIT_CODE).
        self.alertmanager.peers = [{"name": "am-0"}]
        unhealthy = self.run_command(
            "begin",
            "--reason",
            "PR with unhealthy AM",
            "--kustomization",
            "gatus",
            expected=1,
            env=env_b,
        )
        self.assertIn("two ready peers", unhealthy.stderr)
        self.alertmanager.peers = [{"name": "am-0"}, {"name": "am-1"}]
        self.run_command("end", "--id", manual["silenceId"], env=env_a)

    def test_invalid_kustomization_names_and_marker_injection_fail_closed(self):
        for bad in ("BadName", "has space", "../evil", "foo/bar"):
            with self.subTest(kustomization=bad):
                self.run_command(
                    "begin",
                    "--reason",
                    "bad kustomization",
                    "--kustomization",
                    bad,
                    expected=1,
                )
        self.run_command(
            "begin",
            "--reason",
            "injected" + self.module.KUSTOMIZATIONS_MARKER + '["kuberhealthy"]',
            expected=1,
        )

    def make_fake_kubectl(
        self,
        *,
        kustomizations=None,
        helmreleases=None,
        namespace_items=None,
        fail_error=None,
    ):
        """Write a deterministic fake kubectl serving Kustomizations, HelmReleases, and workloads."""
        data_file = Path(self.tmpdir.name, "kubectl-fixtures.json")
        data_file.write_text(
            json.dumps(
                {
                    "kustomizations": kustomizations or {},
                    "helmreleases": helmreleases or {},
                    "namespaceItems": namespace_items or {},
                    "failError": fail_error,
                }
            )
        )
        script = Path(self.tmpdir.name, "fake-kubectl.py")
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"data = json.loads(open({str(data_file)!r}).read())\n"
            "if data['failError']:\n"
            "    sys.stderr.write(data['failError'] + '\\n')\n"
            "    raise SystemExit(1)\n"
            "args = sys.argv[1:]\n"
            "ns = ''\n"
            "i = 0\n"
            "rest = []\n"
            "while i < len(args):\n"
            "    if args[i] == '-n':\n"
            "        ns = args[i + 1]\n"
            "        i += 2\n"
            "    elif args[i] == '--kubeconfig':\n"
            "        i += 2\n"
            "    elif args[i] == '-o':\n"
            "        i += 2\n"
            "    else:\n"
            "        rest.append(args[i])\n"
            "        i += 1\n"
            "if len(rest) >= 2 and rest[0] == 'get':\n"
            "    kind = rest[1]\n"
            "    name = rest[2] if len(rest) >= 3 else None\n"
            "    if kind.startswith('kustomization'):\n"
            "        obj = data['kustomizations'].get(name)\n"
            "        if obj is None:\n"
            "            sys.stderr.write(f'Error from server (NotFound): kustomizations \"{name}\" not found\\n')\n"
            "            raise SystemExit(1)\n"
            "        print(json.dumps(obj))\n"
            "        raise SystemExit(0)\n"
            "    if kind.startswith('helmrelease'):\n"
            "        obj = data['helmreleases'].get(f'{ns}/{name}')\n"
            "        if obj is None:\n"
            "            sys.stderr.write(f'Error from server (NotFound): helmreleases \"{name}\" not found\\n')\n"
            "            raise SystemExit(1)\n"
            "        print(json.dumps(obj))\n"
            "        raise SystemExit(0)\n"
            "    if ',' in kind:\n"
            "        items = data['namespaceItems'].get(ns, [])\n"
            "        print(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': items}))\n"
            "        raise SystemExit(0)\n"
            "sys.stderr.write(f'unexpected kubectl args: {args!r}\\n')\n"
            "raise SystemExit(1)\n"
        )
        script.chmod(0o755)
        return str(script)

    def kanvil_kubectl_fixtures(self):
        return {
            "kustomizations": {
                "kanvil": {
                    "metadata": {"name": "kanvil", "namespace": "flux-system"},
                    "spec": {"targetNamespace": "services"},
                    "status": {
                        "inventory": {
                            "entries": [
                                {"id": "services_kanvil_helm.toolkit.fluxcd.io_HelmRelease"},
                                {"id": "services_kanvil-secret_external-secrets.io_ExternalSecret"},
                                {"id": "services_kanvil-config__PersistentVolumeClaim"},
                            ]
                        }
                    },
                }
            },
            "helmreleases": {
                "services/kanvil": {
                    "metadata": {"name": "kanvil", "namespace": "services"},
                    "spec": {"releaseName": "kanvil", "targetNamespace": "services"},
                }
            },
            "namespace_items": {
                "services": [
                    {
                        "kind": "Deployment",
                        "metadata": {
                            "name": "kanvil",
                            "namespace": "services",
                            "annotations": {
                                "meta.helm.sh/release-name": "kanvil",
                                "meta.helm.sh/release-namespace": "services",
                            },
                            "labels": {"app.kubernetes.io/instance": "kanvil"},
                        },
                        "spec": {
                            "selector": {"matchLabels": {"app.kubernetes.io/name": "kanvil"}},
                            "template": {
                                "spec": {
                                    "volumes": [
                                        {"name": "data", "persistentVolumeClaim": {"claimName": "kanvil-data"}}
                                    ]
                                }
                            },
                        },
                    },
                    {
                        "kind": "ReplicaSet",
                        "metadata": {
                            "name": "kanvil-7f8b9c6d5",
                            "namespace": "services",
                            "ownerReferences": [{"kind": "Deployment", "name": "kanvil"}],
                        },
                    },
                    {
                        "kind": "Pod",
                        "metadata": {
                            "name": "kanvil-7f8b9c6d5-abcde",
                            "namespace": "services",
                            "labels": {"app.kubernetes.io/name": "kanvil"},
                            "ownerReferences": [{"kind": "ReplicaSet", "name": "kanvil-7f8b9c6d5"}],
                        },
                        "spec": {
                            "volumes": [
                                {"name": "data", "persistentVolumeClaim": {"claimName": "kanvil-data"}}
                            ]
                        },
                    },
                    {
                        "kind": "PersistentVolumeClaim",
                        "metadata": {
                            "name": "kanvil-data",
                            "namespace": "services",
                            "annotations": {
                                "meta.helm.sh/release-name": "kanvil",
                                "meta.helm.sh/release-namespace": "services",
                            },
                        },
                    },
                    {
                        "kind": "Deployment",
                        "metadata": {
                            "name": "homarr",
                            "namespace": "services",
                            "annotations": {"meta.helm.sh/release-name": "homarr"},
                        },
                        "spec": {"selector": {"matchLabels": {"app.kubernetes.io/name": "homarr"}}},
                    },
                    {
                        "kind": "Pod",
                        "metadata": {
                            "name": "homarr-6c5b4a3d2-zzzzz",
                            "namespace": "services",
                            "labels": {"app.kubernetes.io/name": "homarr"},
                        },
                    },
                    {
                        "kind": "PersistentVolumeClaim",
                        "metadata": {
                            "name": "homarr-config",
                            "namespace": "services",
                            "annotations": {"meta.helm.sh/release-name": "homarr"},
                        },
                    },
                ]
            },
        }

    def test_kustomization_window_opens_and_closes_past_unrelated_alerts_and_reports_them(self):
        kubectl = self.make_fake_kubectl(**self.kanvil_kubectl_fixtures())
        env = self.command_env(KUBECTL_BIN=kubectl)
        # Active before begin: another app in another namespace + another app in the same namespace.
        self.alertmanager.add_alert(
            "KubePodCrashLooping", severity="critical", namespace="media", pod="stash-7c4d9f8b7f-11111"
        )
        self.alertmanager.add_alert(
            "KubeDeploymentReplicasMismatch", severity="warning", namespace="services", deployment="homarr"
        )

        started = self.run_command(
            "begin", "--reason", "PR #901: kanvil", *self.scoped_args(), "--kustomization", "kanvil", env=env
        )
        start_output = json.loads(started.stdout)
        self.assertEqual(start_output["state"], "active")
        reported_begin = {item["alertname"]: item for item in start_output["reportedAlerts"]}
        self.assertEqual(set(reported_begin), {"KubePodCrashLooping", "KubeDeploymentReplicasMismatch"})
        self.assertEqual(reported_begin["KubePodCrashLooping"]["pod"], "stash-7c4d9f8b7f-11111")
        self.assertEqual(reported_begin["KubeDeploymentReplicasMismatch"]["deployment"], "homarr")
        self.assertIn("KubePodCrashLooping", started.stderr)
        self.assertIn("KubeDeploymentReplicasMismatch", started.stderr)

        saved = json.loads(Path(self.tmpdir.name, "maintenance.json").read_text())
        self.assertEqual(len(saved["activeAlertsAtBegin"]), 2)
        for recorded in saved["activeAlertsAtBegin"]:
            self.assertNotIn("severity", recorded)

        # New alerts on other apps start during the window.
        self.alertmanager.add_alert(
            "KubePodNotReady",
            severity="warning",
            namespace="arrs",
            pod="wizarr-5a6b7c8d9-22222",
            silenced_by=[start_output["silenceId"]],
        )
        self.alertmanager.add_alert(
            "KubePersistentVolumeFillingUp",
            severity="warning",
            namespace="services",
            persistentvolumeclaim="homarr-config",
            silenced_by=[start_output["silenceId"]],
        )

        ended = self.run_command("end", "--id", start_output["silenceId"], env=env)
        end_output = json.loads(ended.stdout)
        self.assertEqual(end_output["state"], "expired")
        reported_end = {item["alertname"]: item for item in end_output["reportedAlerts"]}
        self.assertEqual(
            set(reported_end),
            {
                "KubePodCrashLooping",
                "KubeDeploymentReplicasMismatch",
                "KubePodNotReady",
                "KubePersistentVolumeFillingUp",
            },
        )
        self.assertIn("KubePodNotReady", ended.stderr)
        self.assertIn("KubePersistentVolumeFillingUp", ended.stderr)
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_kustomization_window_blocks_for_owned_objects_and_workloadless_target_namespace_alerts(self):
        kubectl = self.make_fake_kubectl(**self.kanvil_kubectl_fixtures())
        env = self.command_env(KUBECTL_BIN=kubectl)

        # Active alert on an owned workload still blocks begin.
        self.alertmanager.add_alert(
            "KubeDeploymentReplicasMismatch", severity="warning", namespace="services", deployment="kanvil"
        )
        blocked_begin = self.run_command(
            "begin", "--reason", "PR #902: kanvil", "--kustomization", "kanvil", env=env, expected=1
        )
        self.assertIn("KubeDeploymentReplicasMismatch", blocked_begin.stderr)
        self.assertEqual(self.alertmanager.posts, [])

        # Clear and open cleanly, then test each owned category at end.
        cases = [
            (
                "helm_deployment",
                "KubeDeploymentReplicasMismatch",
                {"namespace": "services", "deployment": "kanvil"},
            ),
            (
                "owned_pod",
                "KubePodCrashLooping",
                {"namespace": "services", "pod": "kanvil-7f8b9c6d5-abcde"},
            ),
            (
                "helm_pvc",
                "KubePersistentVolumeFillingUp",
                {"namespace": "services", "persistentvolumeclaim": "kanvil-data"},
            ),
            (
                "inventory_pvc",
                "KubePersistentVolumeFillingUp",
                {"namespace": "services", "persistentvolumeclaim": "kanvil-config"},
            ),
            (
                "inventory_externalsecret",
                "ExternalSecretNotReady",
                {"namespace": "services", "name": "kanvil-secret"},
            ),
            (
                "target_kustomization",
                "FluxReconciliationFailure",
                {
                    "namespace": "flux-system",
                    "exported_namespace": "flux-system",
                    "kind": "Kustomization",
                    "name": "kanvil",
                },
            ),
            (
                "workloadless_target_namespace",
                "NamespaceQuotaAlmostFull",
                {
                    "namespace": "services",
                    "service": "kube-prometheus-stack-kube-state-metrics",
                    "job": "kube-state-metrics",
                },
            ),
        ]
        for case_name, alertname, labels in cases:
            with self.subTest(case=case_name):
                self.alertmanager.alerts.clear()
                self.alertmanager.silences.clear()
                self.alertmanager.deletes.clear()
                state_file = Path(self.tmpdir.name, f"owned-{case_name}.json")
                case_env = self.command_env(
                    KUBECTL_BIN=kubectl,
                    MAINTENANCE_STATE_FILE=str(state_file),
                )
                own = json.loads(
                    self.run_command(
                        "begin", "--reason", f"PR #902: {case_name}", "--kustomization", "kanvil", env=case_env
                    ).stdout
                )["silenceId"]
                self.alertmanager.add_alert(alertname, severity="warning", silenced_by=[own], **labels)
                blocked_end = self.run_command("end", "--id", own, env=case_env, expected=1)
                self.assertIn(alertname, blocked_end.stderr)
                self.assertNotIn(own, self.alertmanager.deletes)
                self.assertTrue(state_file.exists())

    def test_exclusive_kustomization_window_keeps_legacy_alert_rules(self):
        kubectl = self.make_fake_kubectl(**self.kanvil_kubectl_fixtures())
        for exclusive_target in ("rook-ceph-cluster", "cilium", "cluster-apps"):
            with self.subTest(target=exclusive_target):
                self.alertmanager.alerts.clear()
                self.alertmanager.silences.clear()
                self.alertmanager.posts.clear()
                self.alertmanager.deletes.clear()
                state_file = Path(self.tmpdir.name, f"exclusive-{exclusive_target}.json")
                env = self.command_env(KUBECTL_BIN=kubectl, MAINTENANCE_STATE_FILE=str(state_file))

                # Unrelated app alert still blocks begin for exclusive windows.
                self.alertmanager.add_alert(
                    "KubePodCrashLooping", severity="warning", namespace="media", pod="stash-0"
                )
                blocked_begin = self.run_command(
                    "begin", "--reason", f"exclusive {exclusive_target}", "--kustomization", exclusive_target,
                    env=env, expected=1,
                )
                self.assertIn("KubePodCrashLooping", blocked_begin.stderr)
                self.assertEqual(self.alertmanager.posts, [])

                # Unrelated app alert starting during the window still blocks end for exclusive windows.
                self.alertmanager.alerts.clear()
                own = json.loads(
                    self.run_command(
                        "begin", "--reason", f"exclusive {exclusive_target}", "--kustomization", exclusive_target,
                        env=env,
                    ).stdout
                )["silenceId"]
                self.alertmanager.add_alert(
                    "KubePodCrashLooping",
                    severity="warning",
                    namespace="media",
                    pod="stash-0",
                    silenced_by=[own],
                )
                blocked_end = self.run_command("end", "--id", own, env=env, expected=1)
                self.assertIn("KubePodCrashLooping", blocked_end.stderr)
                self.assertNotIn(own, self.alertmanager.deletes)

    def test_preexisting_alert_that_changes_severity_is_not_treated_as_new(self):
        kubectl = self.make_fake_kubectl(**self.kanvil_kubectl_fixtures())
        env = self.command_env(KUBECTL_BIN=kubectl)
        # Owned alert admitted via --allow-active-alert with severity=warning + unrelated alert at warning.
        self.alertmanager.add_alert(
            "KubeDeploymentReplicasMismatch", severity="warning", namespace="services", deployment="kanvil"
        )
        self.alertmanager.add_alert(
            "KubePodNotReady", severity="warning", namespace="media", pod="stash-0"
        )
        started = json.loads(
            self.run_command(
                "begin",
                "--reason",
                "PR #903: kanvil",
                "--kustomization",
                "kanvil",
                "--allow-active-alert",
                "alertname=KubeDeploymentReplicasMismatch,namespace=services,deployment=kanvil,severity=warning",
                env=env,
            ).stdout
        )
        # Both escalate from warning to critical during the window.
        for alert in self.alertmanager.alerts:
            alert["labels"]["severity"] = "critical"

        ended = json.loads(self.run_command("end", "--id", started["silenceId"], env=env).stdout)
        self.assertEqual(ended["state"], "expired")
        reported_names = {item["alertname"] for item in ended["reportedAlerts"]}
        self.assertEqual(reported_names, {"KubeDeploymentReplicasMismatch", "KubePodNotReady"})
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_kustomization_window_preserves_recovery_repair_and_force_behavior(self):
        kubectl = self.make_fake_kubectl(**self.kanvil_kubectl_fixtures())
        env = self.command_env(KUBECTL_BIN=kubectl)
        # Recovery alert on target + unrelated alert on another app.
        self.alertmanager.add_alert(
            "KubeDeploymentReplicasMismatch", severity="warning", namespace="services", deployment="kanvil"
        )
        self.alertmanager.add_alert(
            "KubePodCrashLooping", severity="warning", namespace="media", pod="stash-0"
        )
        started = json.loads(
            self.run_command(
                "begin",
                "--reason",
                "PR #904: recover kanvil",
                "--duration",
                "30m",
                "--kustomization",
                "kanvil",
                "--recovery-plan",
                "https://github.com/shamubernetes/home-k8s/pull/9040",
                "--recover-active-alert",
                "alertname=KubeDeploymentReplicasMismatch,namespace=services,deployment=kanvil",
                env=env,
            ).stdout
        )
        own = started["silenceId"]
        # Escalating the recovery alert must still block end and repair.
        self.alertmanager.alerts[0]["labels"]["severity"] = "critical"
        self.run_command("end", "--id", own, env=env, expected=1)
        self.alertmanager.silences[own]["status"] = {"state": "expired"}
        self.run_command("repair", "--id", own, env=env, expected=1)
        # Clearing the recovery incident allows end/repair even while unrelated stash remains.
        self.alertmanager.alerts.pop(0)
        repaired = json.loads(self.run_command("repair", "--id", own, env=env).stdout)
        self.assertEqual(repaired["repairState"], "cleared")
        self.assertEqual([item["alertname"] for item in repaired["reportedAlerts"]], ["KubePodCrashLooping"])

        # --force with --kustomization opens over an owned alert and closes without blocking.
        self.alertmanager.add_alert(
            "KubePodCrashLooping", severity="critical", namespace="services", pod="kanvil-7f8b9c6d5-abcde"
        )
        forced = json.loads(
            self.run_command(
                "begin", "--reason", "fast-update kanvil", "--kustomization", "kanvil", "--force", env=env
            ).stdout
        )
        self.run_command("end", "--id", forced["silenceId"], env=env)
        self.assertFalse(Path(self.tmpdir.name, "maintenance.json").exists())

    def test_kustomization_ownership_fails_closed_on_kubectl_error_and_handles_brand_new_app(self):
        # Non-NotFound kubectl failure must fail closed when alerts are active.
        broken_kubectl = self.make_fake_kubectl(fail_error="Unable to connect to the server")
        env_broken = self.command_env(KUBECTL_BIN=broken_kubectl)
        self.alertmanager.add_alert("KubePodCrashLooping", severity="warning", namespace="media", pod="stash-0")
        failed = self.run_command(
            "begin", "--reason", "PR #905: kanvil", "--kustomization", "kanvil", env=env_broken, expected=1
        )
        self.assertIn("Unable to connect", failed.stderr)
        self.assertEqual(self.alertmanager.posts, [])

        # Brand-new Kustomization (NotFound at begin) opens past unrelated alerts,
        # but fails closed at end if a new alert appears while the Kustomization is still missing,
        # and enforces inventory once present.
        empty_kubectl = self.make_fake_kubectl(kustomizations={})
        env_new = self.command_env(KUBECTL_BIN=empty_kubectl)
        started = json.loads(
            self.run_command(
                "begin", "--reason", "PR #906: newapp", "--kustomization", "kanvil", env=env_new
            ).stdout
        )
        self.alertmanager.add_alert(
            "KubePodNotReady",
            severity="warning",
            namespace="arrs",
            pod="wizarr-0",
            silenced_by=[started["silenceId"]],
        )
        missing_end = self.run_command("end", "--id", started["silenceId"], env=env_new, expected=1)
        self.assertIn("kanvil", missing_end.stderr)
        # Once deployed, end succeeds past both the pre-existing and new unrelated alerts.
        live_kubectl = self.make_fake_kubectl(**self.kanvil_kubectl_fixtures())
        env_live = self.command_env(KUBECTL_BIN=live_kubectl)
        ended = json.loads(self.run_command("end", "--id", started["silenceId"], env=env_live).stdout)
        self.assertEqual(ended["state"], "expired")
        self.assertEqual(
            {item["alertname"] for item in ended["reportedAlerts"]},
            {"KubePodCrashLooping", "KubePodNotReady"},
        )

    def test_kustomization_ownership_follows_operator_cr_owner_references(self):
        kubectl = self.make_fake_kubectl(
            kustomizations={
                "n8n": {
                    "metadata": {"name": "n8n", "namespace": "flux-system"},
                    "spec": {"targetNamespace": "services"},
                    "status": {
                        "inventory": {
                            "entries": [
                                {"id": "services_n8n_n8n.n8n.io_N8nInstance"},
                            ]
                        }
                    },
                },
                "grafana-operator-instance": {
                    "metadata": {"name": "grafana-operator-instance", "namespace": "flux-system"},
                    "spec": {"targetNamespace": "observability"},
                    "status": {
                        "inventory": {
                            "entries": [
                                {"id": "observability_grafana-v5_grafana.integreatly.org_Grafana"},
                            ]
                        }
                    },
                },
            },
            namespace_items={
                "services": [
                    {
                        "kind": "Deployment",
                        "metadata": {
                            "name": "n8n",
                            "namespace": "services",
                            "ownerReferences": [{"kind": "N8nInstance", "name": "n8n"}],
                        },
                        "spec": {"selector": {"matchLabels": {"app.kubernetes.io/name": "n8n"}}},
                    },
                    {
                        "kind": "ReplicaSet",
                        "metadata": {
                            "name": "n8n-6d7f8a9b1",
                            "namespace": "services",
                            "ownerReferences": [{"kind": "Deployment", "name": "n8n"}],
                        },
                    },
                    {
                        "kind": "Pod",
                        "metadata": {
                            "name": "n8n-6d7f8a9b1-abcde",
                            "namespace": "services",
                            "labels": {"app.kubernetes.io/name": "n8n"},
                            "ownerReferences": [{"kind": "ReplicaSet", "name": "n8n-6d7f8a9b1"}],
                        },
                    },
                    {
                        "kind": "PersistentVolumeClaim",
                        "metadata": {
                            "name": "n8n-data",
                            "namespace": "services",
                            "ownerReferences": [{"kind": "N8nInstance", "name": "n8n"}],
                        },
                    },
                    {
                        "kind": "Pod",
                        "metadata": {
                            "name": "homarr-6c5b4a3d2-zzzzz",
                            "namespace": "services",
                            "labels": {"app.kubernetes.io/name": "homarr"},
                        },
                    },
                ],
                "observability": [
                    {
                        "kind": "Deployment",
                        "metadata": {
                            "name": "grafana-v5-deployment",
                            "namespace": "observability",
                            "ownerReferences": [{"kind": "Grafana", "name": "grafana-v5"}],
                        },
                        "spec": {"selector": {"matchLabels": {"app": "grafana-v5"}}},
                    },
                    {
                        "kind": "ReplicaSet",
                        "metadata": {
                            "name": "grafana-v5-deployment-7b8c9d1e2",
                            "namespace": "observability",
                            "ownerReferences": [{"kind": "Deployment", "name": "grafana-v5-deployment"}],
                        },
                    },
                    {
                        "kind": "Pod",
                        "metadata": {
                            "name": "grafana-v5-deployment-7b8c9d1e2-xyz12",
                            "namespace": "observability",
                            "labels": {"app": "grafana-v5"},
                            "ownerReferences": [
                                {"kind": "ReplicaSet", "name": "grafana-v5-deployment-7b8c9d1e2"}
                            ],
                        },
                    },
                ],
            },
        )
        env = self.command_env(KUBECTL_BIN=kubectl)

        # Existing alert on N8nInstance-owned Pod must block begin.
        self.alertmanager.add_alert(
            "KubePodCrashLooping", severity="critical", namespace="services", pod="n8n-6d7f8a9b1-abcde"
        )
        blocked_begin = self.run_command(
            "begin", "--reason", "PR #907: n8n", "--kustomization", "n8n", env=env, expected=1
        )
        self.assertIn("KubePodCrashLooping", blocked_begin.stderr)

        # Unrelated same-namespace app still passes begin, while new N8nInstance Pod/PVC alerts block end.
        self.alertmanager.alerts.clear()
        self.alertmanager.add_alert(
            "KubePodCrashLooping", severity="warning", namespace="services", pod="homarr-6c5b4a3d2-zzzzz"
        )
        own = json.loads(
            self.run_command(
                "begin", "--reason", "PR #907: n8n", "--kustomization", "n8n", env=env
            ).stdout
        )["silenceId"]
        self.alertmanager.add_alert(
            "KubePersistentVolumeFillingUp",
            severity="warning",
            namespace="services",
            persistentvolumeclaim="n8n-data",
            silenced_by=[own],
        )
        blocked_pvc = self.run_command("end", "--id", own, env=env, expected=1)
        self.assertIn("KubePersistentVolumeFillingUp", blocked_pvc.stderr)

        # Grafana CR-owned Deployment Pod also blocks end for grafana-operator-instance.
        self.alertmanager.alerts.clear()
        self.alertmanager.silences.clear()
        graf_state = Path(self.tmpdir.name, "grafana-state.json")
        graf_env = self.command_env(KUBECTL_BIN=kubectl, MAINTENANCE_STATE_FILE=str(graf_state))
        graf_own = json.loads(
            self.run_command(
                "begin",
                "--reason",
                "PR #908: grafana",
                "--kustomization",
                "grafana-operator-instance",
                env=graf_env,
            ).stdout
        )["silenceId"]
        self.alertmanager.add_alert(
            "KubePodCrashLooping",
            severity="critical",
            namespace="observability",
            pod="grafana-v5-deployment-7b8c9d1e2-xyz12",
            silenced_by=[graf_own],
        )
        blocked_graf = self.run_command("end", "--id", graf_own, env=graf_env, expected=1)
        self.assertIn("KubePodCrashLooping", blocked_graf.stderr)


if __name__ == "__main__":
    unittest.main()
