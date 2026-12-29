"""Exercise the real Kyverno mutation offline. Requires kyverno and yq.

mise exec -- python3 -m unittest discover -s scripts/tests -p test_kopiur_mover_deadlines.py -v
"""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from lib.test_helpers import REPO_ROOT as REPO, load_yaml_docs

POLICY = REPO / 'kubernetes/apps/kyverno/kyverno/policies/kopiur-movers.yaml'
PREFIX = 'kopiur.home-operations.com/'
APPS = ('cwa-bdl', 'sabnzbd', 'listenarr')
DATABASE_APPS = {
    'arrs': ('bazarr', 'radarr', 'radarr-3d', 'sonarr', 'whisparr'),
    'media': ('grimmory', 'tubearchivist'),
}


def mover_labels(app):
    return [('config', app), ('config', app + '-nas-smb'),
            ('config', app + '-r2'), ('maintenance', app + '-nas-smb'),
            ('maintenance', app + '-r2'),
            ('snapshot-replication', app + '-nas-to-r2'), ('verify', app)]


def _kyverno_output_flag():
    help_result = subprocess.run(
        ['kyverno', 'apply', '--help'], capture_output=True, text=True, timeout=15,
    )
    return '--output-file' if '--output-file' in help_result.stdout else '--output'


class MoverDeadlineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.output_flag = _kyverno_output_flag()

    def build_job(self, key, value, namespace='arrs', manager='kopiur', name='deadline-fixture',
                  affinity=None):
        job = {
            'apiVersion': 'batch/v1', 'kind': 'Job',
            'metadata': {'name': name, 'namespace': namespace,
                         'labels': {'app.kubernetes.io/managed-by': manager,
                                    'app.kubernetes.io/component': key,
                                    PREFIX + key: value}},
            'spec': {'activeDeadlineSeconds': 172800,
                     'template': {'spec': {'restartPolicy': 'Never', 'containers': [
                         {'name': 'mover', 'image': 'fixture.invalid/not-executed:v1'}]}}},
        }
        if affinity is not None:
            job['spec']['template']['spec']['affinity'] = affinity
        return job

    def apply_jobs(self, specs):
        """Evaluate a batch of job specs in one kyverno + yq invocation."""
        jobs = []
        keys = []
        for idx, spec in enumerate(specs):
            key, value = spec[0], spec[1]
            namespace = spec[2] if len(spec) > 2 else 'arrs'
            manager = spec[3] if len(spec) > 3 else 'kopiur'
            base_name = spec[4] if len(spec) > 4 else 'deadline-fixture'
            affinity = spec[5] if len(spec) > 5 else None
            unique_name = f'{base_name}-{idx}'
            jobs.append(self.build_job(key, value, namespace, manager, unique_name, affinity))
            keys.append((namespace, unique_name))
        with tempfile.TemporaryDirectory() as tmp:
            resource = Path(tmp) / 'resources.yaml'
            output = Path(tmp) / 'mutated.yaml'
            resource.write_text('\n---\n'.join(json.dumps(job) for job in jobs))
            result = subprocess.run(
                ['kyverno', 'apply', str(POLICY), '--resource', str(resource),
                 self.output_flag, str(output), '--remove-color'],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(output.exists(), result.stdout + result.stderr)
            self.assertTrue(output.read_text().strip(), result.stdout + result.stderr)
            documents = load_yaml_docs(output, expression='select(. != null)')
            self.assertEqual(len(documents), len(jobs))
            by_key = {(doc['metadata']['namespace'], doc['metadata']['name']): doc for doc in documents}
            self.assertEqual(len(by_key), len(jobs))
            return [by_key[k] for k in keys]

    def test_bazarr_quick_placement_is_soft_and_specific(self):
        cases = (
            ('bazarr-vfy-q-fixture', 'bazarr', True),
            ('bazarr-vfy-d-fixture', 'bazarr', False),
            ('sonarr-vfy-q-fixture', 'sonarr', False),
        )
        mutated = self.apply_jobs([('verify', app, 'arrs', 'kopiur', name) for name, app, _ in cases])
        for (name, _, expected), doc in zip(cases, mutated):
            with self.subTest(name=name):
                spec = doc['spec']
                self.assertEqual(spec['activeDeadlineSeconds'], 3600)
                pod = spec['template']['spec']
                if expected:
                    self.assertEqual(pod['affinity'], {'nodeAffinity': {
                        'preferredDuringSchedulingIgnoredDuringExecution': [{
                            'weight': 100, 'preference': {'matchExpressions': [{
                                'key': 'kubernetes.io/hostname', 'operator': 'NotIn',
                                'values': ['k8s-rhea'],
                            }]},
                        }],
                    }})
                else:
                    self.assertNotIn('affinity', pod)

    def test_whisparr_quick_preference_preserves_existing_placement(self):
        required_key = 'requiredDuringSchedulingIgnoredDuringExecution'
        preferred_key = 'preferredDuringSchedulingIgnoredDuringExecution'
        required = {'nodeSelectorTerms': [{'matchExpressions': [{
            'key': 'kubernetes.io/hostname', 'operator': 'NotIn',
            'values': ['k8s-chronos', 'k8s-rhea'],
        }]}]}
        affinity = {'nodeAffinity': {required_key: required}}
        cases = (
            ('whisparr-vfy-q-fixture', 'whisparr', 'arrs', 'kopiur', True, 7200),
            ('whisparr-vfy-d-fixture', 'whisparr', 'arrs', 'kopiur', False, 3600),
            ('whisparr-vfy-q-fixture', 'radarr', 'arrs', 'kopiur', False, 3600),
            ('whisparr-vfy-q-fixture', 'whisparr', 'default', 'kopiur', False, 172800),
            ('whisparr-vfy-q-fixture', 'whisparr', 'arrs', 'other', False, 172800),
        )
        mutated = self.apply_jobs([
            ('verify', app, namespace, manager, name, affinity)
            for name, app, namespace, manager, _, _ in cases
        ])
        for (name, app, namespace, manager, changed, deadline), doc in zip(cases, mutated):
            with self.subTest(name=name, app=app, namespace=namespace, manager=manager):
                spec = doc['spec']
                self.assertEqual(spec['activeDeadlineSeconds'], deadline)
                expected: dict[str, object] = {required_key: required}
                if changed:
                    expected[preferred_key] = [{
                        'weight': 100, 'preference': {'matchExpressions': [{
                            'key': 'kubernetes.io/hostname', 'operator': 'NotIn',
                            'values': ['k8s-oceanus'],
                        }]},
                    }]
                self.assertEqual(spec['template']['spec']['affinity'], {'nodeAffinity': expected})

    def test_radarr_quick_verify_deadline_is_scoped(self):
        cases = (
            ('radarr-vfy-q-fixture', 'radarr', 'arrs', 'kopiur', 7200),
            ('radarr-vfy-d-fixture', 'radarr', 'arrs', 'kopiur', 3600),
            ('radarr-vfy-q-fixture', 'sonarr', 'arrs', 'kopiur', 3600),
            ('radarr-vfy-q-fixture', 'radarr', 'default', 'kopiur', 172800),
            ('radarr-vfy-q-fixture', 'radarr', 'arrs', 'other', 172800),
        )
        mutated = self.apply_jobs([
            ('verify', app, namespace, manager, name)
            for name, app, namespace, manager, _ in cases
        ])
        for (name, app, namespace, manager, deadline), doc in zip(cases, mutated):
            with self.subTest(name=name, app=app, namespace=namespace, manager=manager):
                spec = doc['spec']
                self.assertEqual(spec['activeDeadlineSeconds'], deadline)
                self.assertNotIn('affinity', spec['template']['spec'])

    def test_cohort_job_types_are_capped(self):
        cases = [(key, value) for app in APPS for key, value in mover_labels(app)]
        for (key, value), doc in zip(cases, self.apply_jobs(cases)):
            with self.subTest(key=key, value=value):
                self.assertEqual(doc['spec']['activeDeadlineSeconds'], 3600)

    def test_media_cohort_job_types_are_capped(self):
        cases = [
            (key, value, 'media')
            for app in ('kometa', 'audiobookshelf')
            for key, value in mover_labels(app) + [('op', 'snapshot-delete-batch')]
        ]
        for (key, value, _), doc in zip(cases, self.apply_jobs(cases)):
            with self.subTest(key=key, value=value):
                self.assertEqual(doc['spec']['activeDeadlineSeconds'], 3600)

    def test_media_allowlist_does_not_expand_other_namespaces(self):
        cases = [
            ('config', 'kometa', 'arrs'),
            ('config', 'audiobookshelf', 'default'),
            ('config', 'unrelated', 'media'),
            ('config', 'tunarr', 'media'),
            ('maintenance', 'tunarr-nas-smb', 'media'),
            ('snapshot-replication', 'tunarr-nas-to-r2', 'media'),
            ('verify', 'tunarr', 'media'),
            ('config', 'kometa', 'media', 'other-controller'),
        ]
        for arguments, doc in zip(cases, self.apply_jobs(cases)):
            with self.subTest(arguments=arguments):
                self.assertEqual(doc['spec']['activeDeadlineSeconds'], 172800)

    def test_database_cohort_job_types_are_capped(self):
        cases = [
            (key, value, namespace)
            for namespace, apps in DATABASE_APPS.items()
            for app in apps
            for key, value in mover_labels(app)
        ]
        for (key, value, namespace), doc in zip(cases, self.apply_jobs(cases)):
            with self.subTest(namespace=namespace, key=key, value=value):
                self.assertEqual(doc['spec']['activeDeadlineSeconds'], 3600)

    def test_database_allowlists_are_namespace_and_manager_scoped(self):
        namespaces = ('arrs', 'media', 'kopiur-canary', 'observability', 'services', 'default')
        cases = []
        for namespace, apps in DATABASE_APPS.items():
            excluded = [(other, 'kopiur') for other in namespaces if other != namespace]
            excluded += [(namespace, manager) for manager in ('other-controller', 'volsync')]
            for app in apps:
                for key, value in mover_labels(app):
                    for other, manager in excluded:
                        cases.append((key, value, other, manager))
        for (key, value, other, manager), doc in zip(cases, self.apply_jobs(cases)):
            with self.subTest(key=key, value=value, namespace=other, manager=manager):
                self.assertEqual(doc['spec']['activeDeadlineSeconds'], 172800)

    def test_database_allowlists_require_exact_label_values(self):
        cases = []
        for namespace, apps in DATABASE_APPS.items():
            for app in apps:
                labels = [('config', app + '-unrelated'), ('maintenance', app),
                          ('maintenance', app + '-nas'), ('snapshot-replication', app),
                          ('verify', app + '-r2'), ('unrelated-label', app)]
                for key, value in labels:
                    cases.append((key, value, namespace))
        for (key, value, namespace), doc in zip(cases, self.apply_jobs(cases)):
            with self.subTest(namespace=namespace, key=key, value=value):
                self.assertEqual(doc['spec']['activeDeadlineSeconds'], 172800)

    def test_deletion_coverage_and_volsync_exclusion_are_preserved(self):
        cases = [
            ('op', 'snapshot-delete-batch', namespace, manager, expected)
            for namespace in ('arrs', 'media', 'kopiur-canary', 'observability', 'services')
            for manager, expected in [('kopiur', 3600), ('volsync', 172800)]
        ]
        cases.append(('op', 'snapshot-delete-batch', 'default', 'kopiur', 172800))
        mutated = self.apply_jobs([(k, v, ns, mgr) for k, v, ns, mgr, _ in cases])
        for (_, _, namespace, manager, expected), doc in zip(cases, mutated):
            with self.subTest(namespace=namespace, manager=manager):
                self.assertEqual(doc['spec']['activeDeadlineSeconds'], expected)

    def test_original_replications_have_existing_scoped_cap(self):
        cases = []
        for app in ('radarr', 'whisparr'):
            value = app + '-k8s92-original-to-r2'
            cases.append((('snapshot-replication', value), 3600))
            for arguments in [('snapshot-replication', value, 'default'),
                              ('snapshot-replication', value, 'media'),
                              ('snapshot-replication', value, 'arrs', 'volsync'),
                              ('snapshot-replication', value + '-unrelated'),
                              ('config', value)]:
                cases.append((arguments, 172800))
        mutated = self.apply_jobs([args for args, _ in cases])
        for (arguments, expected), doc in zip(cases, mutated):
            with self.subTest(arguments=arguments):
                self.assertEqual(doc['spec']['activeDeadlineSeconds'], expected)

    def test_existing_coverage_is_preserved(self):
        cases = [('config', 'seerr'), ('maintenance', 'profilarr-nas-smb'),
                 ('snapshot-replication', 'seerr-nas-to-r2'),
                 ('verify', 'profilarr'), ('op', 'snapshot-delete-batch')]
        for (key, value), doc in zip(cases, self.apply_jobs(cases)):
            with self.subTest(key=key, value=value):
                self.assertEqual(doc['spec']['activeDeadlineSeconds'], 3600)

    def test_pds_mover_types_use_existing_cap(self):
        pairs = [('config', 'atproto-pds'), ('config', 'atproto-pds-nas-smb'),
                 ('config', 'atproto-pds-r2'), ('maintenance', 'atproto-pds-nas-smb'),
                 ('maintenance', 'atproto-pds-r2'), ('verify', 'atproto-pds'),
                 ('snapshot-replication', 'atproto-pds-nas-to-r2')]
        cases = []
        for key, value in pairs:
            cases.append(((key, value, 'services'), 3600))
            cases.append(((key, value, 'default'), 172800))
            cases.append(((key, value, 'services', 'volsync'), 172800))
            cases.append(((key, value + '-unrelated', 'services'), 172800))
        mutated = self.apply_jobs([args for args, _ in cases])
        for (args, expected), doc in zip(cases, mutated):
            with self.subTest(args=args):
                self.assertEqual(doc['spec']['activeDeadlineSeconds'], expected)

    def test_unrelated_jobs_are_unchanged(self):
        cases = [('config', 'unrelated'), ('config', 'cwa-bdl', 'default'),
                 ('config', 'cwa-bdl', 'arrs', 'other-controller'),
                 ('unrelated-label', 'cwa-bdl')]
        for arguments, doc in zip(cases, self.apply_jobs(cases)):
            with self.subTest(arguments=arguments):
                self.assertEqual(doc['spec']['activeDeadlineSeconds'], 172800)


if __name__ == '__main__':
    unittest.main()
