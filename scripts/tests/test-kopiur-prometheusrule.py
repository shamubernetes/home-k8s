"""Exercise the deployed Kopiur stale selector with promtool, not a Python model.

Run: python3 scripts/tests/test-kopiur-prometheusrule.py
Requires existing yq and promtool binaries, or PROMTOOL=/path/to/promtool.
"""
import functools
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from lib.test_helpers import REPO_ROOT as ROOT, load_yaml, load_yaml_docs

RELEASE = ROOT / 'kubernetes/apps/kopiur-system/kopiur/app/helmrelease.yaml'
CUSTOM_RULES = ROOT / 'kubernetes/apps/kopiur-system/kopiur/app/prometheusrule.yaml'
NAMESPACE = 'home-assistant'
LEGACY = 'home-assistant-native'
REPLACEMENTS = [f'{LEGACY}-{part}' for part in ('bundle', 'config', 'git')]
TIMESTAMP = 'kopiur_policy_last_backup_success_timestamp_seconds'
SUCCESS = 'kopiur_snapshotpolicy_last_backup_success'
FAILURES = 'kopiur_snapshot_consecutive_failures'
EVAL_SECONDS = 200 * 3600
THRESHOLD = 194400


def series(metric, policy, value, namespace=NAMESPACE, **labels):
    labels = {'namespace': namespace, 'name' if metric == FAILURES else 'policy': policy,
              **labels}
    selector = ','.join(f'{key}={json.dumps(value)}' for key, value in labels.items())
    return {'series': f'{metric}{{{selector}}}', 'values': f'{value}+0x200'}


def timestamp(policy, age=1000, namespace=NAMESPACE, **labels):
    return series(TIMESTAMP, policy, EVAL_SECONDS - age, namespace, **labels)


def sample(policy, value, namespace=NAMESPACE, failed=False, **labels):
    labels = {'namespace': namespace, 'policy': policy, **labels}
    if failed:
        labels.update({'__name__': FAILURES, 'name': policy})
    selector = ','.join(f'{key}={json.dumps(value)}' for key, value in labels.items())
    return {'labels': '{' + selector + '}', 'value': value}


class KopiurStaleSelectorTests(unittest.TestCase):
    def test_retained_original_requires_complete_fresh_replacement_coverage(self):
        for namespace, legacy, parts in (
            ('home-assistant', 'home-assistant-native', ('bundle', 'config', 'git')),
            ('tools', 'openviking-native', ('data', 'auth', 'models')),
        ):
            with self.subTest(namespace=namespace, policy=legacy):
                self.check_retained_original(namespace, legacy, parts)

    def check_retained_original(self, namespace, legacy_policy, parts):
        # Exercise the same fail-closed coverage contract for each retired policy.
        LEGACY = legacy_policy
        REPLACEMENTS = [f'{LEGACY}-{part}' for part in parts]

        series = functools.partial(globals()['series'], namespace=namespace)
        timestamp = functools.partial(globals()['timestamp'], namespace=namespace)
        sample = functools.partial(globals()['sample'], namespace=namespace)

        # Read the actual postRenderer expression so selector regressions fail.
        expression = load_yaml(
            RELEASE,
            expression=(
                '.spec.postRenderers[].kustomize.patches[].patch | from_yaml | .[] | '
                'select(.op == "replace" and .path == "/spec/groups/0/rules/1/expr") | .value'
            ),
        )
        legacy = [timestamp(LEGACY, THRESHOLD + 1), series(SUCCESS, LEGACY, 1)]
        stale_legacy = sample(LEGACY, THRESHOLD + 1)
        fresh = [timestamp(policy) for policy in REPLACEMENTS]
        cases = []

        def case(name, inputs, expected):
            cases.append({'name': name, 'interval': '1h', 'input_series': inputs,
                          'promql_expr_test': [{'expr': expression, 'eval_time': '200h',
                                                'exp_samples': expected}]})

        case('successful retained original with all three fresh replacements', legacy + fresh, [])
        case('replacement freshness boundary is inclusive', legacy + [
            timestamp(policy, THRESHOLD) for policy in REPLACEMENTS], [])
        case('legacy success zero is not exempt', [legacy[0], series(SUCCESS, LEGACY, 0)] + fresh,
             [stale_legacy])
        case('missing legacy success is not exempt', [legacy[0]] + fresh, [stale_legacy])
        case('no replacement metrics fails closed', legacy, [stale_legacy])
        case('legacy without a success timestamp still alerts on failures', [
            series(SUCCESS, LEGACY, 0), series(FAILURES, LEGACY, 2)] + fresh,
             [sample(LEGACY, 2, failed=True)])

        for policy in REPLACEMENTS:
            others = [timestamp(other) for other in REPLACEMENTS if other != policy]
            case(f'missing {policy} disables exemption', legacy + others, [stale_legacy])
            case(f'stale {policy} disables exemption and alerts itself',
                 legacy + others + [timestamp(policy, THRESHOLD + 1)],
                 [stale_legacy, sample(policy, THRESHOLD + 1)])
            case(f'active {policy} staleness remains visible',
                 [timestamp(policy, THRESHOLD + 1), series(SUCCESS, policy, 1)],
                 [sample(policy, THRESHOLD + 1)])
            case(f'active {policy} without success still alerts on failures',
                 [series(FAILURES, policy, 2), series(SUCCESS, policy, 0)],
                 [sample(policy, 2, failed=True)])
            case(f'wrong namespace {policy} cannot complete coverage',
                 legacy + others + [timestamp(policy, namespace='other')], [stale_legacy])
            case(f'lookalike {policy} cannot complete coverage',
                 legacy + others + [timestamp(policy + '-extra')], [stale_legacy])

        case('unrelated legacy policy in same namespace remains covered', legacy + fresh + [
            timestamp('other-native', THRESHOLD + 1), series(SUCCESS, 'other-native', 1)],
             [sample('other-native', THRESHOLD + 1)])
        case('same legacy policy in other namespace remains covered', legacy + fresh + [
            timestamp(LEGACY, THRESHOLD + 1, namespace='other'),
            series(SUCCESS, LEGACY, 1, namespace='other')],
             [sample(LEGACY, THRESHOLD + 1, namespace='other')])
        for success in (0, 1):
            case(f'preserve Radarr original success={success} behavior', [
                timestamp('radarr-k8s92-original', THRESHOLD + 1, namespace='arrs'),
                series(SUCCESS, 'radarr-k8s92-original', success, namespace='arrs')],
                 [] if success else [sample('radarr-k8s92-original', THRESHOLD + 1, namespace='arrs')])
        case('active Radarr daily policy remains covered', [
            timestamp('radarr', THRESHOLD + 1, namespace='arrs'),
            series(SUCCESS, 'radarr', 1, namespace='arrs')],
             [sample('radarr', THRESHOLD + 1, namespace='arrs')])
        for success in (0, 1):
            case(f'preserve retired Tunarr rollback success={success} behavior', [
                timestamp('tunarr-rollback', THRESHOLD + 1, namespace='media'),
                series(SUCCESS, 'tunarr-rollback', success, namespace='media')],
                 [] if success else [sample('tunarr-rollback', THRESHOLD + 1, namespace='media')])
        case('retired Tunarr rollback missing success metric remains covered', [
            timestamp('tunarr-rollback', THRESHOLD + 1, namespace='media')],
             [sample('tunarr-rollback', THRESHOLD + 1, namespace='media')])
        case('retired Tunarr rollback in other namespace remains covered', [
            timestamp('tunarr-rollback', THRESHOLD + 1, namespace='other'),
            series(SUCCESS, 'tunarr-rollback', 1, namespace='other')],
             [sample('tunarr-rollback', THRESHOLD + 1, namespace='other')])
        case('lookalike active Tunarr policy in media remains covered', [
            timestamp('tunarr', THRESHOLD + 1, namespace='media'),
            series(SUCCESS, 'tunarr', 1, namespace='media')],
             [sample('tunarr', THRESHOLD + 1, namespace='media')])
        for success in (0, 1):
            case(f'preserve retired Homarr success={success} behavior', [
                timestamp('homarr', THRESHOLD + 1, namespace='services'),
                series(SUCCESS, 'homarr', success, namespace='services')],
                 [] if success else [sample('homarr', THRESHOLD + 1, namespace='services')])
        case('retired Homarr missing success metric remains covered', [
            timestamp('homarr', THRESHOLD + 1, namespace='services')],
             [sample('homarr', THRESHOLD + 1, namespace='services')])
        case('retired Homarr in other namespace remains covered', [
            timestamp('homarr', THRESHOLD + 1, namespace='other'),
            series(SUCCESS, 'homarr', 1, namespace='other')],
             [sample('homarr', THRESHOLD + 1, namespace='other')])
        case('lookalike active Homarr policy in services remains covered', [
            timestamp('homarr-active', THRESHOLD + 1, namespace='services'),
            series(SUCCESS, 'homarr-active', 1, namespace='services')],
             [sample('homarr-active', THRESHOLD + 1, namespace='services')])
        case('success in repository A does not hide no-success failure in repository B', [
            timestamp('other-native', repository='a'),
            series(FAILURES, 'other-native', 2, repository='b')],
             [sample('other-native', 2, failed=True, repository='b')])

        with tempfile.TemporaryDirectory(prefix='kopiur-promql-') as temporary:
            fixture = Path(temporary) / 'tests.json'
            fixture.write_text(json.dumps({'evaluation_interval': '1h', 'tests': cases}))
            result = subprocess.run([os.environ.get('PROMTOOL', 'promtool'), 'test', 'rules',
                                     str(fixture)], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        print(f'Validated {len(cases)} Kopiur PromQL regression cases')


class KopiurSnapshotFailureTests(unittest.TestCase):
    def test_retained_failures_do_not_replay_when_latest_backup_fails(self):
        patched = load_yaml_docs(
            RELEASE,
            expression=(
                '.spec.postRenderers[].kustomize.patches[].patch | from_yaml | .[] | '
                'select(.op == "replace" and .path == "/spec/groups/0/rules/4/expr") | .value'
            ),
        )
        # On the pre-fix tree, exercise the actual upstream expression.
        if patched:
            detail = patched[0]
        else:
            chart = load_yaml(RELEASE.with_name('ocirepository.yaml'))['spec']
            url, version = chart['url'], chart['ref']['tag']
            with tempfile.TemporaryDirectory(prefix='kopiur-chart-render-') as chart_tmp:
                rendered_path = Path(chart_tmp) / 'rendered.yaml'
                subprocess.run([
                    str(ROOT / 'scripts/helm-template-retry'),
                    '--output', str(rendered_path),
                    '--',
                    'template', 'kopiur-controller', url, '--version', version,
                    '--set', 'monitoring.prometheusRule.enabled=true',
                ], check=True)
                rendered = rendered_path.read_text()
            detail = load_yaml(
                text=rendered,
                expression=(
                    'select(.kind == "PrometheusRule") | '
                    '.spec.groups[].rules[] | select(.alert == "KopiurSnapshotFailed") | .expr'
                ),
            )

        def snapshot(name, namespace=NAMESPACE):
            return series('kopiur_resource_phase', 'app', 1, namespace,
                          kind='Snapshot', phase='Failed', name=name)

        def expected(name, namespace=NAMESPACE):
            return {'labels': f'{{name="{name}",namespace="{namespace}",policy="app"}}', 'value': 1}

        status = series(SUCCESS, 'app', 1, repository='nas')
        status['values'] = '1+0x19 0+0x20'
        cases = [{
            'name': 'known policy becomes unhealthy without replaying retained objects',
            'interval': '1m',
            'input_series': [status, snapshot('old-a'), snapshot('old-b'), snapshot('newest')],
            'promql_expr_test': [
                {'expr': detail, 'eval_time': t, 'exp_samples': []} for t in ('10m', '30m')
            ],
        }, {
            'name': 'failed Snapshot without a matching policy signal still alerts',
            'interval': '1m',
            'input_series': [status, snapshot('standalone', 'other')],
            'promql_expr_test': [{
                'expr': detail, 'eval_time': '30m',
                'exp_samples': [expected('standalone', 'other')],
            }],
        }]
        with tempfile.TemporaryDirectory(prefix='kopiur-failure-promql-') as temporary:
            fixture = Path(temporary) / 'tests.json'
            fixture.write_text(json.dumps({'evaluation_interval': '1m', 'tests': cases}))
            result = subprocess.run([os.environ.get('PROMTOOL', 'promtool'), 'test', 'rules',
                                     str(fixture)], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class KopiurMaintenanceAndCacheAlertTests(unittest.TestCase):
    def run_rules_suite(self, groups, tests, interval='1m'):
        promtool = os.environ.get('PROMTOOL', 'promtool')
        with tempfile.TemporaryDirectory(prefix='kopiur-maint-cache-') as temporary:
            tmp_path = Path(temporary)
            rules_file = tmp_path / 'rules.json'
            tests_file = tmp_path / 'tests.json'
            rules_file.write_text(json.dumps({'groups': groups}), encoding='utf-8')
            check = subprocess.run(
                [promtool, 'check', 'rules', str(rules_file)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            tests_file.write_text(json.dumps({
                'rule_files': ['rules.json'],
                'evaluation_interval': interval,
                'tests': tests,
            }), encoding='utf-8')
            return subprocess.run(
                [promtool, 'test', 'rules', str(tests_file)],
                text=True, capture_output=True, check=False,
            )

    def test_maintenance_freshness_alerts_respect_enabled_and_suspended_state(self):
        self.assertTrue(CUSTOM_RULES.exists(), f'missing {CUSTOM_RULES}')
        groups = load_yaml(CUSTOM_RULES, expression='.spec.groups')
        # Evaluate at 48h (172800s): quick stale >18h (64800s), full stale >36h (129600s).
        tests = [{
            'name': 'quick and full maintenance staleness alert only on enabled unsuspended repos',
            'interval': '15m',
            'input_series': [
                # Enabled active repo with stale quick (>18h) and stale full (>36h)
                {
                    'series': 'kopiur_repository_maintenance_configured{kind="Repository",namespace="arrs",name="radarr-nas-smb"}',
                    'values': '1+0x200',
                },
                {
                    'series': 'kopiur_maintenance_quick_last_run_timestamp_seconds{namespace="observability",exported_namespace="arrs",name="radarr-nas-smb",repository="radarr-nas-smb",repository_kind="Repository",lease_owned_reason="LeaseClaimed"}',
                    'values': '3600+0x200',
                },
                {
                    'series': 'kopiur_maintenance_full_last_run_timestamp_seconds{namespace="observability",exported_namespace="arrs",name="radarr-nas-smb",repository="radarr-nas-smb",repository_kind="Repository",lease_owned_reason="LeaseClaimed"}',
                    'values': '3600+0x200',
                },
                # Enabled active repo with fresh quick and fresh full
                {
                    'series': 'kopiur_repository_maintenance_configured{kind="Repository",namespace="media",name="audiobookshelf-r2"}',
                    'values': '1+0x200',
                },
                {
                    'series': 'kopiur_maintenance_quick_last_run_timestamp_seconds{namespace="observability",exported_namespace="media",name="audiobookshelf-r2",repository="audiobookshelf-r2",repository_kind="Repository",lease_owned_reason="LeaseClaimed"}',
                    'values': '150000+0x200',
                },
                {
                    'series': 'kopiur_maintenance_full_last_run_timestamp_seconds{namespace="observability",exported_namespace="media",name="audiobookshelf-r2",repository="audiobookshelf-r2",repository_kind="Repository",lease_owned_reason="LeaseClaimed"}',
                    'values': '100000+0x200',
                },
                # Suspended retired repo (homarr) with old timestamps must NOT alert
                {
                    'series': 'kopiur_repository_maintenance_configured{kind="Repository",namespace="services",name="homarr-nas-smb"}',
                    'values': '1+0x200',
                },
                {
                    'series': 'kopiur_maintenance_quick_last_run_timestamp_seconds{namespace="observability",exported_namespace="services",name="homarr-nas-smb",repository="homarr-nas-smb",repository_kind="Repository",lease_owned_reason="RepositorySuspended"}',
                    'values': '3600+0x200',
                },
                {
                    'series': 'kopiur_maintenance_full_last_run_timestamp_seconds{namespace="observability",exported_namespace="services",name="homarr-nas-smb",repository="homarr-nas-smb",repository_kind="Repository",lease_owned_reason="RepositorySuspended"}',
                    'values': '3600+0x200',
                },
                # Repo with maintenance disabled (configured=0) must NOT alert
                {
                    'series': 'kopiur_repository_maintenance_configured{kind="Repository",namespace="arrs",name="bazarr-nas-smb"}',
                    'values': '0+0x200',
                },
                {
                    'series': 'kopiur_maintenance_quick_last_run_timestamp_seconds{namespace="observability",exported_namespace="arrs",name="bazarr-nas-smb",repository="bazarr-nas-smb",repository_kind="Repository",lease_owned_reason="LeaseClaimed"}',
                    'values': '3600+0x200',
                },
                {
                    'series': 'kopiur_maintenance_full_last_run_timestamp_seconds{namespace="observability",exported_namespace="arrs",name="bazarr-nas-smb",repository="bazarr-nas-smb",repository_kind="Repository",lease_owned_reason="LeaseClaimed"}',
                    'values': '3600+0x200',
                },
                # Enabled active repo that has NEVER recorded a quick or full run (>18h / >36h old)
                {
                    'series': 'kopiur_repository_maintenance_configured{kind="Repository",namespace="tools",name="never-ran-r2"}',
                    'values': '1+0x200',
                },
                {
                    'series': 'kopiur_maintenance_created_timestamp_seconds{namespace="observability",exported_namespace="tools",name="never-ran-r2",repository="never-ran-r2",repository_kind="Repository",lease_owned_reason="LeaseClaimed"}',
                    'values': '3600+0x200',
                },
                # Newly created enabled repo (<18h / <36h old) with no run yet must NOT alert
                {
                    'series': 'kopiur_repository_maintenance_configured{kind="Repository",namespace="tools",name="brand-new-r2"}',
                    'values': '1+0x200',
                },
                {
                    'series': 'kopiur_maintenance_created_timestamp_seconds{namespace="observability",exported_namespace="tools",name="brand-new-r2",repository="brand-new-r2",repository_kind="Repository",lease_owned_reason="LeaseClaimed"}',
                    'values': '140000+0x200',
                },
                # Suspended repo with no run ever must NOT alert
                {
                    'series': 'kopiur_repository_maintenance_configured{kind="Repository",namespace="services",name="suspended-never-ran"}',
                    'values': '1+0x200',
                },
                {
                    'series': 'kopiur_maintenance_created_timestamp_seconds{namespace="observability",exported_namespace="services",name="suspended-never-ran",repository="suspended-never-ran",repository_kind="Repository",lease_owned_reason="RepositorySuspended"}',
                    'values': '3600+0x200',
                },
            ],
            'alert_rule_test': [
                {
                    'eval_time': '19h15m',
                    'alertname': 'KopiurMaintenanceQuickStale',
                    'exp_alerts': [],
                },
                {
                    'eval_time': '20h',
                    'alertname': 'KopiurMaintenanceQuickStale',
                    'exp_alerts': [{
                        'exp_labels': {
                            'severity': 'warning',
                            'namespace': 'arrs',
                            'repository': 'radarr-nas-smb',
                        },
                        'exp_annotations': {
                            'summary': 'Kopiur quick maintenance is stale for arrs/radarr-nas-smb.',
                            'description': 'Repository arrs/radarr-nas-smb has maintenance enabled but has not completed quick maintenance in over 18 hours.',
                        },
                    }, {
                        'exp_labels': {
                            'severity': 'warning',
                            'namespace': 'tools',
                            'repository': 'never-ran-r2',
                        },
                        'exp_annotations': {
                            'summary': 'Kopiur quick maintenance is stale for tools/never-ran-r2.',
                            'description': 'Repository tools/never-ran-r2 has maintenance enabled but has not completed quick maintenance in over 18 hours.',
                        },
                    }],
                },
                {
                    'eval_time': '37h15m',
                    'alertname': 'KopiurMaintenanceFullStale',
                    'exp_alerts': [],
                },
                {
                    'eval_time': '38h',
                    'alertname': 'KopiurMaintenanceFullStale',
                    'exp_alerts': [{
                        'exp_labels': {
                            'severity': 'warning',
                            'namespace': 'arrs',
                            'repository': 'radarr-nas-smb',
                        },
                        'exp_annotations': {
                            'summary': 'Kopiur full maintenance is stale for arrs/radarr-nas-smb.',
                            'description': 'Repository arrs/radarr-nas-smb has maintenance enabled but has not completed full maintenance in over 36 hours.',
                        },
                    }, {
                        'exp_labels': {
                            'severity': 'warning',
                            'namespace': 'tools',
                            'repository': 'never-ran-r2',
                        },
                        'exp_annotations': {
                            'summary': 'Kopiur full maintenance is stale for tools/never-ran-r2.',
                            'description': 'Repository tools/never-ran-r2 has maintenance enabled but has not completed full maintenance in over 36 hours.',
                        },
                    }],
                },
            ],
        }]
        result = self.run_rules_suite(groups, tests, interval='15m')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_late_offsite_copies_and_missing_checks_alert(self):
        groups = load_yaml(CUSTOM_RULES, expression='.spec.groups')
        hour = 3600

        def copy(replication, hours, suffix='fcba52e4f99d4950-a8fd18bc'):
            return {'series': 'kopiur_snapshot_last_success_timestamp_seconds'
                              f'{{namespace="media",name="{replication}-copy-{suffix}"}}',
                    'values': f'{hours * hour}+0x400'}

        def verified(policy, hours):
            return {'series': f'kopiur_snapshot_verified_timestamp_seconds{{namespace="media",name="{policy}"}}',
                    'values': f'{hours * hour}+0x400'}

        def backup(policy, hours):
            return series(TIMESTAMP, policy, hours * hour, 'media')

        def firing(group, alertname, label):
            return [{'expr': f'ALERTS{{alertname="{alertname}",alertstate="firing"}}', 'eval_time': '100h',
                     'exp_samples': [{'labels': f'ALERTS{{alertname="{alertname}",alertstate="firing",'
                                                f'namespace="media",{label}="{name}",severity="warning"}}',
                                      'value': 1} for name in group]}]

        # Everything is read at hour 100, so a value of 40 means 60 hours old.
        tests = [{
            'name': 'only a live copy whose newest version is over 54 hours old alerts',
            'interval': '1h',
            'input_series': [
                copy('late-nas-to-r2', 40), copy('late-nas-to-r2', 20, 'aaaaaaaaaaaaaaaa-00000001'),
                # A long copy name has a shorter first part.
                copy('victoria-metrics-native-nas-to-r2', 40, 'f99960b-818ba27bdb41492d'),
                copy('one-missed-nas-to-r2', 50),
                copy('fresh-nas-to-r2', 90), copy('fresh-nas-to-r2', 1, 'aaaaaaaaaaaaaaaa-00000001'),
                copy('radarr-k8s92-original-to-r2', 1), copy('homarr-nas-to-r2', 1),
                copy('tunarr-rollback-nas-to-r2', 1), copy('tautulli-nas-to-r2-validation', 1),
                copy('wizarr-acceptance-to-r2-20260818205208', 1),
            ],
            'promql_expr_test': firing(
                ['late-nas-to-r2', 'victoria-metrics-native-nas-to-r2'],
                'KopiurOffsiteCopyStale', 'replication'),
        }, {
            'name': 'a policy with fresh backups alerts when its check stopped or never ran',
            'interval': '1h',
            'input_series': [
                backup('stopped', 90), verified('stopped', 20),
                backup('never', 90),
                backup('checked', 90), verified('checked', 60),
                backup('retired', 1), verified('retired', 1),
            ],
            'promql_expr_test': firing(['never', 'stopped'], 'KopiurVerificationStale', 'policy'),
        }]
        result = self.run_rules_suite(groups, tests, interval='1h')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_cache_volume_saturation_catches_ephemeral_peak_and_ignores_non_kopiur_pvcs(self):
        self.assertTrue(CUSTOM_RULES.exists(), f'missing {CUSTOM_RULES}')
        groups = load_yaml(CUSTOM_RULES, expression='.spec.groups')
        tests = [{
            'name': 'short-lived ephemeral kopia-cache spike >85% fires while <=85% and non-kopiur cache stay quiet',
            'interval': '1m',
            'input_series': [
                # Short-lived mover ephemeral PVC peaks at 90% for 2m then disappears
                {
                    'series': 'kubelet_volume_stats_used_bytes{namespace="arrs",persistentvolumeclaim="radarr-vfy-q-123-abc-kopia-cache",node="k8s-coeus"}',
                    'values': '_ _ 400 900 900 _ _ _ _ _ _ _ _ _ _',
                },
                {
                    'series': 'kubelet_volume_stats_capacity_bytes{namespace="arrs",persistentvolumeclaim="radarr-vfy-q-123-abc-kopia-cache",node="k8s-coeus"}',
                    'values': '_ _ 1000 1000 1000 _ _ _ _ _ _ _ _ _ _',
                },
                # Boundary: exactly 85% stays quiet
                {
                    'series': 'kubelet_volume_stats_used_bytes{namespace="arrs",persistentvolumeclaim="whisparr-primary-456-def-kopia-cache",node="k8s-tethys"}',
                    'values': '850+0x15',
                },
                {
                    'series': 'kubelet_volume_stats_capacity_bytes{namespace="arrs",persistentvolumeclaim="whisparr-primary-456-def-kopia-cache",node="k8s-tethys"}',
                    'values': '1000+0x15',
                },
                # Unrelated app cache PVC at 95% must not match
                {
                    'series': 'kubelet_volume_stats_used_bytes{namespace="arrs",persistentvolumeclaim="seerr-cache",node="k8s-rhea"}',
                    'values': '950+0x15',
                },
                {
                    'series': 'kubelet_volume_stats_capacity_bytes{namespace="arrs",persistentvolumeclaim="seerr-cache",node="k8s-rhea"}',
                    'values': '1000+0x15',
                },
                # Zero capacity guard
                {
                    'series': 'kubelet_volume_stats_used_bytes{namespace="arrs",persistentvolumeclaim="broken-kopia-cache",node="k8s-rhea"}',
                    'values': '100+0x15',
                },
                {
                    'series': 'kubelet_volume_stats_capacity_bytes{namespace="arrs",persistentvolumeclaim="broken-kopia-cache",node="k8s-rhea"}',
                    'values': '0+0x15',
                },
            ],
            'alert_rule_test': [
                {
                    'eval_time': '7m',
                    'alertname': 'KopiurCacheVolumeHighUtilization',
                    'exp_alerts': [],
                },
                {
                    'eval_time': '10m',
                    'alertname': 'KopiurCacheVolumeHighUtilization',
                    'exp_alerts': [{
                        'exp_labels': {
                            'severity': 'warning',
                            'namespace': 'arrs',
                            'persistentvolumeclaim': 'radarr-vfy-q-123-abc-kopia-cache',
                        },
                        'exp_annotations': {
                            'summary': 'Kopiur cache volume arrs/radarr-vfy-q-123-abc-kopia-cache exceeded 85% utilization.',
                            'description': 'Peak Kopiur mover cache utilization for arrs/radarr-vfy-q-123-abc-kopia-cache reached 90.0% in the last 6 hours. Increase moverDefaults.cache.capacity before Kopia fails with ENOSPC.',
                        },
                    }],
                },
            ],
        }]
        result = self.run_rules_suite(groups, tests, interval='1m')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
