"""Reject inherited hourly backup triggers without changing retention history.

Run: python3 scripts/tests/test_backup_cadence.py (requires repo tool yq).
"""
from pathlib import Path
import re
import unittest

from lib.test_helpers import REPO_ROOT as ROOT, load_yaml_docs, render_kustomize_docs

VARIABLE = re.compile(r'^\$\{([A-Z][A-Z0-9_]*)(?::-([^}]*))?\}$')
DURATION_UNIT_SECONDS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}
DURATION_PART = re.compile(r'(\d+)([smhd])')
HEAVY_KOPIUR_APPS = ('stash', 'plex', 'sonarr', 'victoria-traces', 'victoria-metrics-ha')


def parse_duration_seconds(value):
    if not isinstance(value, str) or not value:
        return None
    parts = DURATION_PART.findall(value)
    if not parts or ''.join(num + unit for num, unit in parts) != value:
        return None
    return sum(int(num) * DURATION_UNIT_SECONDS[unit] for num, unit in parts)


def daily_utc_minute(cron, timezone, ny_offset_hours):
    fields = cron.split()
    if len(fields) == 6:
        # CNPG 6-field cron: second minute hour dom month dow
        minute_field, hour_field = fields[1], fields[2]
    elif len(fields) == 5:
        minute_field, hour_field = fields[0], fields[1]
    else:
        return None
    if not (minute_field.isdecimal() and hour_field.isdecimal()):
        return None
    minute, hour = int(minute_field), int(hour_field)
    if timezone == 'America/New_York':
        hour = (hour + ny_offset_hours) % 24
    elif timezone not in ('UTC', '', None):
        raise ValueError(f'Unsupported backup schedule timezone: {timezone}')
    return hour * 60 + minute


def circular_minute_gap(a, b):
    diff = abs(a - b)
    return min(diff, 1440 - diff)


def iter_backup_kustomizations():
    app_root = ROOT / 'kubernetes/apps'
    ks_files = sorted(set(app_root.rglob('ks.yaml')) | set(app_root.rglob('*-ks.yaml')))
    markers = (
        'kind: SnapshotSchedule',
        'kind: SnapshotReplication',
        'kind: ScheduledBackup',
        'kopiur-policy-base',
        'kopiur-repositories',
        'backup-native',
        'backup-candidate',
        'kopiur-nas',
        'kopiur-r2',
        'kopiur-postgres',
        'kopiur-api',
        'kopiur-es',
        'kopiur-native-auth',
    )
    for ks_path in ks_files:
        for doc in load_yaml_docs(ks_path):
            if not isinstance(doc, dict) or doc.get('kind') != 'Kustomization':
                continue
            spec = doc.get('spec') or {}
            if spec.get('suspend', False):
                continue
            rel = str(spec.get('path') or '').lstrip('./').rstrip('/')
            target = ROOT / rel
            if not target.is_dir():
                continue
            if any(
                any(marker in yml.read_text(encoding='utf-8') for marker in markers)
                for yml in target.rglob('*.yaml')
            ):
                yield ks_path, target


def resolve(value, variables):
    for _ in range(10):
        match = VARIABLE.fullmatch(value)
        if match is None:
            return value
        value = variables.get(match[1], match[2])
        if value is None:
            raise ValueError('Unresolved schedule variable: ' + match[1])
    raise ValueError('Schedule variable cycle')


def at_most_daily(cron):
    if cron in {'@daily', '@midnight', '@weekly', '@monthly', '@yearly', '@annually'}:
        return True
    fields = cron.split()
    if len(fields) != 5:
        return False
    return (fields[0].isdecimal() and 0 <= int(fields[0]) < 60
            and fields[1].isdecimal() and 0 <= int(fields[1]) < 24)


def yaml_json(expression, paths):
    return load_yaml_docs(*paths, expression=expression)


class CadenceTests(unittest.TestCase):
    def test_frequency_examples(self):
        for cron in ('0 1 * * *', '59 23 * * 0', '@daily', '@weekly'):
            with self.subTest(cron=cron):
                self.assertTrue(at_most_daily(cron))
        for cron in ('0 * * * *', '*/15 1 * * *', '0 */6 * * *',
                     '0 1,2 * * *', '@hourly', 'bad'):
            with self.subTest(cron=cron):
                self.assertFalse(at_most_daily(cron))

    def test_resolve_default_and_reference(self):
        variables = {'VOLSYNC_SCHEDULE': '${DAILY}', 'DAILY': '7 1 * * *'}
        self.assertEqual(resolve('${VOLSYNC_SCHEDULE}', variables), '7 1 * * *')
        self.assertEqual(resolve('${MISSING:-0 2 * * *}', variables), '0 2 * * *')
        with self.assertRaises(ValueError):
            resolve('${MISSING}', variables)
        with self.assertRaises(ValueError):
            resolve('${LOOP}', {'LOOP': '${LOOP}'})

    def test_tunarr_retirement_keeps_nas_dns_and_recovery(self):
        app = ROOT / 'kubernetes/apps/media/tunarr'
        dns_owner, = yaml_json('.', [app / 'ks.yaml'])
        self.assertFalse(dns_owner['spec'].get('suspend', False))
        self.assertTrue(dns_owner['spec']['prune'])
        self.assertNotEqual(dns_owner['metadata'].get('annotations', {}).get('kustomize.toolkit.fluxcd.io/reconcile'), 'disabled')
        app_root, = yaml_json('.', [app / 'app/kustomization.yaml'])
        self.assertEqual(set(app_root['resources']), {'./service-nas-dns.yaml'})
        dns, = yaml_json('.', [app / 'app/service-nas-dns.yaml'])
        self.assertEqual(dns['metadata']['name'], 'tunarr-nas-dns')
        self.assertEqual(dns['spec']['type'], 'ExternalName')
        owner, = yaml_json('.', [app / 'backups-ks.yaml'])
        self.assertEqual(owner['spec']['path'], './kubernetes/apps/media/tunarr/backups')
        self.assertFalse(owner['spec']['prune'])
        self.assertEqual(owner['spec']['deletionPolicy'], 'Orphan')
        root, = yaml_json('.', [app / 'backups/kustomization.yaml'])
        self.assertEqual(set(root['resources']), {'./kopiur-rollback-original.yaml', './kopiur-original-nas-restore.yaml', './kopiur-original-r2-restore.yaml', './kopiur-native-consumers.yaml'})
        self.assertEqual(
            set(root['components']),
            {
                '../../../../components/legacy-volsync-recovery-secrets',
                '../../../../components/kopiur-original-sqlite-lib',
            },
        )
        for entry in root['resources']:
            self.assertTrue((app / 'backups' / entry).resolve().is_relative_to(app / 'backups'))
        native = yaml_json('.', [app / 'backups/kopiur-rollback-original.yaml'])
        self.assertEqual({d['kind'] for d in native}, {'SnapshotPolicy', 'SnapshotSchedule', 'Snapshot', 'SnapshotReplication'})
        policy = next(d for d in native if d['kind'] == 'SnapshotPolicy')
        self.assertTrue(policy['spec']['suspend'])
        schedule = next(d for d in native if d['kind'] == 'SnapshotSchedule')
        self.assertTrue(schedule['spec']['schedule']['suspend'])
        replication = next(d for d in native if d['kind'] == 'SnapshotReplication')
        self.assertTrue(replication['spec']['suspend'])
        point = next(d for d in native if d['kind'] == 'Snapshot')
        self.assertTrue(point['spec']['pin'])
        self.assertEqual(point['spec']['deletionPolicy'], 'Retain')
        self.assertEqual(schedule['spec']['schedule']['cron'], '44 2 * * *')
        self.assertFalse(schedule['spec']['schedule']['runOnCreate'])
        self.assertNotIn('hooks', policy['spec'])
        self.assertEqual(policy['spec']['sources'][0]['pvc']['name'], 'tunarr')
        for receipt in ['kopiur-original-nas-restore.yaml', 'kopiur-original-r2-restore.yaml']:
            restored, = yaml_json('.', [app / 'backups' / receipt])
            self.assertEqual(restored['kind'], 'Restore')
            self.assertNotEqual(restored['spec']['target']['pvc']['name'], 'tunarr')
        consumers = yaml_json('.', [app / 'backups/kopiur-native-consumers.yaml'])
        self.assertEqual({d['kind'] for d in consumers}, {'Job', 'NetworkPolicy'})
        self.assertEqual(sum(d['kind'] == 'Job' for d in consumers), 2)
        for job in [d for d in consumers if d['kind'] == 'Job']:
            pod = job['spec']['template']['spec']
            self.assertFalse(pod['automountServiceAccountToken'])
            original = next(v for v in pod['volumes'] if v['name'] == 'original')
            self.assertTrue(original['persistentVolumeClaim']['readOnly'])
            self.assertNotEqual(original['persistentVolumeClaim']['claimName'], 'tunarr')
        self.assertFalse((app / 'backups/replicationsource.yaml').exists())
        rendered = render_kustomize_docs(app / 'backups', ks_path=app / 'backups-ks.yaml')
        access = [d for d in rendered if d['kind'] == 'ExternalSecret']
        self.assertEqual({d['spec']['target']['name'] for d in access},
                         {'tunarr-volsync-secret', 'tunarr-volsync-r2-secret'})

    def test_all_declared_backup_cadences(self):
        common_path = ROOT / 'kubernetes/flux/vars/volsync-schedules.yaml'
        common, = yaml_json('.data', [common_path])
        self.assertTrue(common)
        for name, value in common.items():
            with self.subTest(variable=name):
                self.assertTrue(at_most_daily(resolve(value, common)), value)

        app_root = ROOT / 'kubernetes/apps'
        paths = list(app_root.rglob('ks.yaml')) + list(app_root.rglob('*-ks.yaml'))
        for path in app_root.rglob('*.yaml'):
            text = path.read_text()
            if any('kind: ' + kind in text for kind in (
                    'SnapshotSchedule', 'SnapshotReplication', 'ReplicationSource')):
                paths.append(path)
        expression = ('select(.kind == "Kustomization" or .kind == "SnapshotSchedule" '
                      'or .kind == "SnapshotReplication" or .kind == "ReplicationSource") | '
                      '{"path": filename, "kind": .kind, "name": .metadata.name, '
                      '"vars": (.spec.postBuild.substitute // {}), '
                      '"cron": (.spec.schedule.cron // .spec.trigger.schedule)}')
        records = yaml_json(expression, sorted(set(paths)))
        app_variables = {}
        for record in records:
            if record['kind'] == 'Kustomization':
                app_variables.setdefault(str(Path(record['path']).parent), {}).update(record['vars'])
        checked = 0
        for record in records:
            variables = dict(common)
            relative = Path(record['path']).relative_to(app_root) if str(record['path']).startswith(str(app_root) + '/') else None
            if relative:
                variables.update(app_variables.get(str(app_root / relative.parts[0] / relative.parts[1]), {}))
            if record['kind'] == 'Kustomization':
                crons = [value for name, value in record['vars'].items()
                         if name.startswith('VOLSYNC_') and 'SCHEDULE' in name]
                variables.update(record['vars'])
            else:
                crons = [record['cron']] if record['cron'] else []
            for value in crons:
                with self.subTest(path=record['path'], name=record['name']):
                    self.assertTrue(at_most_daily(resolve(value, variables)), value)
                    checked += 1
        self.assertGreater(checked, len(common))

    def test_core_platform_kopiur_hardening_contracts(self):
        # Part 1: Core platform Kopiur Repositories enable maintenance (with staggered schedules)
        # and backend health probes.
        repo_dirs = (
            ROOT / 'kubernetes/apps/security/pocket-id/backup-backends',
            ROOT / 'kubernetes/apps/observability/victoria-metrics-ha/backup-backends',
            ROOT / 'kubernetes/apps/observability/victoria-traces/backup-backends',
            ROOT / 'kubernetes/apps/adguard-home/adguard-home/backup-candidate',
        )
        seen_schedules = {}
        for repo_dir in repo_dirs:
            docs = render_kustomize_docs(repo_dir)
            repos = [d for d in docs if d.get('kind') == 'Repository']
            self.assertEqual(len(repos), 2, f'Expected NAS + R2 repositories in {repo_dir}')
            for repo in repos:
                name = repo['metadata']['name']
                spec = repo['spec']
                with self.subTest(repo=name):
                    maint = spec.get('maintenance') or {}
                    self.assertIs(maint.get('enabled'), True, f'{name} maintenance disabled')
                    schedule = maint.get('schedule') or {}
                    quick_cron = (schedule.get('quick') or {}).get('cron')
                    full_cron = (schedule.get('full') or {}).get('cron')
                    self.assertTrue(quick_cron and full_cron, f'{name} missing maintenance schedule')
                    pair = (quick_cron, full_cron)
                    self.assertNotIn(pair, seen_schedules, f'{name} collides with {seen_schedules.get(pair)}')
                    seen_schedules[pair] = name
                    probe = (spec.get('health') or {}).get('probe') or {}
                    self.assertIs(probe.get('enabled'), True, f'{name} health probe disabled')

        # Part 2: Stdlib Python Kopiur hooks/jobs use a pinned Python alpine image.
        python_alpine_re = re.compile(r'^docker\.io/library/python:3\.\d+-alpine@sha256:[0-9a-f]{64}$')

        pocket_id_docs = render_kustomize_docs(ROOT / 'kubernetes/apps/security/pocket-id/backup-native')
        pocket_id_policy = next(d for d in pocket_id_docs if d.get('kind') == 'SnapshotPolicy')
        pocket_id_publish = next(
            c for c in pocket_id_policy['spec']['hooks']['beforeSnapshot'][0]['runJob']['jobSpec']['template']['spec']['containers']
            if c['name'] == 'publish'
        )
        self.assertRegex(pocket_id_publish['image'], python_alpine_re)

        vm_docs = render_kustomize_docs(ROOT / 'kubernetes/apps/observability/victoria-metrics-ha/app')
        vm_policy = next(
            d for d in vm_docs
            if d.get('kind') == 'SnapshotPolicy' and d['metadata']['name'] == 'victoria-metrics-native'
        )
        vm_capture = next(
            c for c in vm_policy['spec']['hooks']['beforeSnapshot'][0]['runJob']['jobSpec']['template']['spec']['containers']
            if c['name'] == 'capture'
        )
        self.assertRegex(vm_capture['image'], python_alpine_re)

        tautulli_docs = render_kustomize_docs(ROOT / 'kubernetes/apps/observability/tautulli/app')
        tautulli_job = next(
            d for d in tautulli_docs
            if d.get('kind') == 'Job' and d['metadata']['name'] == 'tautulli-k92-sqlite-originals'
        )
        tautulli_verify = next(
            c for c in tautulli_job['spec']['template']['spec']['containers']
            if c['name'] == 'verify'
        )
        self.assertRegex(tautulli_verify['image'], python_alpine_re)

        # Part 3: pocket-id deep verification PVC capacity matches or exceeds capture staging PVC.
        capture_pvc = next(
            d for d in pocket_id_docs
            if d.get('kind') == 'PersistentVolumeClaim' and d['metadata']['name'] == 'pocket-id-kopiur-capture'
        )
        capture_storage = capture_pvc['spec']['resources']['requests']['storage']
        deep_capacity = pocket_id_policy['spec']['verification']['deep']['capacity']
        gi_re = re.compile(r'^(\d+)Gi$')
        capture_match = gi_re.fullmatch(capture_storage)
        deep_match = gi_re.fullmatch(deep_capacity)
        self.assertIsNotNone(capture_match, capture_storage)
        self.assertIsNotNone(deep_match, deep_capacity)
        self.assertGreaterEqual(int(deep_match[1]), int(capture_match[1]))

    def test_live_repositories_probe_their_backend_and_run_maintenance(self):
        # Tunarr is frozen; its repositories only hold the retained rollback original.
        frozen = {'tunarr-nas-smb', 'tunarr-r2'}
        probe = {'enabled': True, 'interval': '30m', 'failureThreshold': 3, 'onFailure': 'Degrade'}
        repositories = {}
        for ks_path, target in iter_backup_kustomizations():
            for doc in render_kustomize_docs(target, ks_path=ks_path):
                if isinstance(doc, dict) and doc.get('kind') == 'Repository':
                    repositories[doc['metadata']['name']] = doc['spec']
        self.assertLessEqual(frozen | {'romm-r2', 'plex-nas-smb'}, set(repositories))
        for name, spec in sorted(repositories.items()):
            if name in frozen or spec.get('suspend') or spec.get('mode') == 'ReadOnly':
                continue
            with self.subTest(repo=name):
                self.assertEqual((spec.get('health') or {}).get('probe'), probe)
                # Without maintenance the index grows until connecting outlasts the probe deadline.
                self.assertIs((spec.get('maintenance') or {}).get('enabled'), True)
        for name in sorted(frozen):
            self.assertIs(repositories[name]['maintenance']['enabled'], False)

    def test_active_backups_are_checked_and_old_ones_deleted(self):
        suspended_repositories, policies, replications = set(), {}, {}
        for ks_path, target in iter_backup_kustomizations():
            for doc in render_kustomize_docs(target, ks_path=ks_path):
                if not isinstance(doc, dict):
                    continue
                if doc.get('kind') == 'Repository' and doc['spec'].get('suspend'):
                    suspended_repositories.add(doc['metadata']['name'])
                elif doc.get('kind') == 'SnapshotPolicy' and not doc['spec'].get('suspend'):
                    policies[doc['metadata']['name']] = doc['spec']
                elif doc.get('kind') == 'SnapshotReplication' and not doc['spec'].get('suspend'):
                    replications[doc['metadata']['name']] = doc['spec']
        # The owner's rule. Deletion is permanent, so a smaller number loses backups.
        rule = {'keepDaily': 7, 'keepWeekly': 4, 'keepMonthly': 4}
        own_rule = {'talos-backup': {'keepDaily': 14, 'keepWeekly': 4}}
        self.assertLessEqual({'plex-nas-to-r2', 'grimmory-nas-to-r2'}, set(replications))
        for name, spec in sorted(replications.items()):
            if spec['sourceRef']['name'] in suspended_repositories:
                continue
            with self.subTest(replication=name):
                expected = own_rule.get(name.removesuffix('-nas-to-r2'), rule)
                self.assertEqual(spec.get('pruning'), {'retention': expected})
        self.assertLessEqual({'plex', 'atproto-pds', 'grimmory', 'openviking-native-data'}, set(policies))
        for name, spec in sorted(policies.items()):
            if spec['repository']['name'] in suspended_repositories:
                continue
            with self.subTest(policy=name):
                # Kopiur silently backs up only the first of several listed sources.
                self.assertEqual(len(spec['sources']), 1)
                # With Retain, Kopiur drops the Kubernetes object and keeps the data.
                self.assertEqual(spec.get('defaultDeletionPolicy'), 'Delete')
                self.assertEqual(spec.get('retention'), own_rule.get(name, rule))
                verification = spec.get('verification') or {}
                # Reading every kept snapshot in full each day moved about 1 TB a day.
                self.assertEqual(verification.get('verifyFilesPercent'), 10)
                self.assertRegex(verification['quick']['schedule']['cron'], r'^\d+ \d+ \* \* \*$')
                self.assertRegex(verification['deep']['schedule']['cron'], r'^\d+ \d+ \* \* \d$')
                self.assertTrue(verification['deep'].get('capacity'))

    def test_homarr_retirement_holds_kopiur_work(self):
        app = ROOT / 'kubernetes/apps/services/homarr'
        docs = render_kustomize_docs(app / 'app', ks_path=app / 'ks.yaml')
        specs = {(d['kind'], d['metadata']['name']): d['spec'] for d in docs if 'spec' in d}
        held = {('Repository', 'homarr-nas-smb'), ('Repository', 'homarr-r2')}
        for key in sorted(held):
            with self.subTest(repo=key[1]):
                self.assertIs(specs[key].get('suspend'), True)
                self.assertIs(specs[key]['health']['probe']['enabled'], False)
                self.assertIs(specs[key]['maintenance']['enabled'], False)
        self.assertNotIn('verification', specs['SnapshotPolicy', 'homarr'])
        # Kopiur reports a suspended Repository, and a policy on one, as Ready=False,
        # so a Flux health check on either would never pass.
        flux, = load_yaml_docs(app / 'ks.yaml')
        checked = {(c['kind'], c['name']) for c in flux['spec']['healthChecks']}
        self.assertEqual(checked & (held | {('SnapshotPolicy', 'homarr')}), set())

    def test_active_backup_schedules_are_staggered_with_jitter(self):
        active_jobs = []
        missing_or_zero_jitter = []
        for ks_path, target in iter_backup_kustomizations():
            app_name = target.relative_to(ROOT / 'kubernetes/apps').parts[1]
            for doc in render_kustomize_docs(target, ks_path=ks_path):
                if not isinstance(doc, dict):
                    continue
                kind = doc.get('kind')
                spec = doc.get('spec') or {}
                if kind == 'ScheduledBackup':
                    if spec.get('suspend', False):
                        continue
                    cron = str(spec.get('schedule') or '')
                    if daily_utc_minute(cron, 'UTC', 5) is None:
                        continue
                    active_jobs.append((kind, app_name, doc['metadata']['name'], cron, 'UTC'))
                elif kind in ('SnapshotSchedule', 'SnapshotReplication'):
                    sched = spec.get('schedule') or {}
                    if spec.get('suspend', False) or sched.get('suspend', False):
                        continue
                    cron = str(sched.get('cron') or '')
                    tz = str(sched.get('timezone') or 'UTC')
                    jitter = sched.get('jitter')
                    jitter_seconds = parse_duration_seconds(jitter)
                    if jitter_seconds is None or jitter_seconds <= 0:
                        missing_or_zero_jitter.append(
                            f"{app_name}/{kind}/{doc['metadata']['name']} (jitter={jitter!r})"
                        )
                    active_jobs.append((kind, app_name, doc['metadata']['name'], cron, tz))

        failures = []
        if missing_or_zero_jitter:
            failures.append(f'missing/zero jitter: {missing_or_zero_jitter}')

        for label, ny_offset in (('EST', 5), ('EDT', 4)):
            by_minute = {}
            heavy_by_kind = {'SnapshotSchedule': [], 'SnapshotReplication': []}
            for kind, app_name, name, cron, tz in active_jobs:
                minute = daily_utc_minute(cron, tz, ny_offset)
                self.assertIsNotNone(minute, f'Expected daily cron for {app_name}/{kind}/{name}: {cron}')
                by_minute.setdefault(minute, []).append(f'{kind}:{name}')
                if app_name in HEAVY_KOPIUR_APPS and kind in heavy_by_kind:
                    heavy_by_kind[kind].append((minute, app_name, name))

            collisions = {
                f'{m // 60:02d}:{m % 60:02d}Z': jobs
                for m, jobs in sorted(by_minute.items())
                if len(jobs) > 1
            }
            if collisions:
                failures.append(f'collisions ({label}): {collisions}')

            for kind, entries in heavy_by_kind.items():
                entries.sort()
                for i in range(len(entries)):
                    for j in range(i + 1, len(entries)):
                        gap = circular_minute_gap(entries[i][0], entries[j][0])
                        if gap < 15:
                            failures.append(
                                f'heavy {kind} gap {gap}m < 15m ({label}): '
                                f'{entries[i][2]} vs {entries[j][2]}'
                            )
        self.assertEqual(failures, [], '\n'.join(failures))

    def test_kopiur_externalsecrets_use_hourly_refresh(self):
        too_frequent = set()
        for ks_path, target in iter_backup_kustomizations():
            for doc in render_kustomize_docs(target, ks_path=ks_path):
                if not isinstance(doc, dict) or doc.get('kind') != 'ExternalSecret':
                    continue
                name = (doc.get('metadata') or {}).get('name', '')
                if 'kopiur' not in name:
                    continue
                interval = (doc.get('spec') or {}).get('refreshInterval')
                seconds = parse_duration_seconds(interval)
                if seconds is not None and seconds < 3600:
                    too_frequent.add(f'{name}={interval}')
        self.assertEqual(sorted(too_frequent), [],
                         f'Kopiur ExternalSecrets should refresh at >= 1h: {sorted(too_frequent)}')

if __name__ == '__main__':
    unittest.main()
