"""PDS-specific capture regression tests reconciled to the live online helper."""
import ast
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from lib.test_helpers import REPO_ROOT as REPO, load_script_module

SCRIPT = REPO / 'kubernetes/apps/services/atproto-pds/app/kopiur-runtime/capture.cjs'


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.store = self.base / 'store'
        self.store.mkdir()
        for name in ('account', 'sequencer', 'did_cache'):
            with closing(sqlite3.connect(self.store / (name + '.sqlite'))) as db:
                db.execute('create table fixture(n integer)')
                db.execute('insert into fixture values(0)')
                db.commit()
        (self.store / 'actors').mkdir()
        (self.store / 'blocks').mkdir()
        (self.store / 'blocks/.private').write_bytes(b'original-store')
        os.chmod(self.store / 'blocks/.private', 0o600)
        self.env = os.environ | {
            'PDS_DATA_DIRECTORY': str(self.store),
            'PDS_BLOBSTORE_DISK_LOCATION': str(self.store / 'blocks'),
            'PDS_JWT_SECRET': 'fixture-jwt',
            'PDS_ADMIN_PASSWORD': 'fixture-admin',
            'PDS_PLC_ROTATION_KEY_K256_PRIVATE_KEY_HEX': '01' * 32,
        }
        self.env.pop('NODE_OPTIONS', None)

    def run_capture(self, mode='capture', **env):
        effective = self.env | env
        command = ['node', str(SCRIPT), mode]
        if os.environ.get('RUNNER_NAME'):
            image = 'ghcr.io/bluesky-social/pds@sha256:74c650cd620eee2e6e0272b4cb76036a0271523b1742f61f813b79dc5a8b5273'
            command = ['docker', 'run', '--rm', '--network=none', '--read-only',
                       '--cap-drop=ALL', '--security-opt=no-new-privileges',
                       '--user', str(os.getuid()) + ':' + str(os.getgid()),
                       '-v', str(self.base) + ':' + str(self.base),
                       '-v', str(SCRIPT.parent) + ':' + str(SCRIPT.parent) + ':ro']
            for key, value in effective.items():
                if key.startswith('PDS_'):
                    command += ['-e', key + '=' + value]
            command += ['--entrypoint', 'timeout', image, '30', 'node', str(SCRIPT), mode]
        return subprocess.run(command, env=effective, capture_output=True, text=True,
                              timeout=120 if os.environ.get('RUNNER_NAME') else 30)

    def test_live_online_escrow_generation_and_runtime(self):
        for _ in range(2):
            result = self.run_capture()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.run_capture('verify').returncode, 0)
            bundle = self.store / '.kopiur-pds'
            marker = json.loads((bundle / 'COMPLETE').read_text())
            self.assertEqual(marker['format'], 2)
            self.assertEqual(marker['contract'], 'online-csi-crash-consistent-pds-volume')
            current = bundle / 'current'
            runtime = json.loads((current / 'runtime.json').read_text())
            self.assertEqual(runtime['PDS_JWT_SECRET'], self.env['PDS_JWT_SECRET'])
            self.assertEqual((current / 'runtime.json').stat().st_mode & 0o777, 0o600)
            for row in (current / 'SHA256SUMS').read_text().splitlines():
                digest, name = row.split('  ')
                self.assertEqual(hashlib.sha256((current / name).read_bytes()).hexdigest(), digest)

    def test_changes_links_and_missing_escrow_fail_closed(self):
        for kind in ('symlink', 'hardlink', 'missing-runtime', 'incumbent-hold'):
            with self.subTest(kind=kind):
                self.assertEqual(self.run_capture().returncode, 0)
                env = {}
                link = self.store / 'blocks/other'
                if kind == 'symlink':
                    link.symlink_to(self.store / 'blocks/.private')
                elif kind == 'hardlink':
                    os.link(self.store / 'blocks/.private', link)
                elif kind == 'incumbent-hold':
                    (self.store / '.kopiur-pds/coordination').mkdir(exist_ok=True, mode=0o700)
                    (self.store / '.kopiur-pds/coordination/request').write_text('hold')
                else:
                    env['PDS_JWT_SECRET'] = ''
                result = self.run_capture(**env)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.store / '.kopiur-pds/COMPLETE').exists())
                self.assertNotIn('fixture-admin', result.stderr + result.stdout)
                if kind == 'incumbent-hold':
                    (self.store / '.kopiur-pds/coordination/request').unlink()
                if link.is_symlink() or link.exists():
                    link.unlink()

    def test_broken_helper_symlink_invalidates_success(self):
        self.assertEqual(self.run_capture().returncode, 0)
        (self.store / '.kopiur-pds/pending').symlink_to(self.base / 'absent')
        self.assertNotEqual(self.run_capture().returncode, 0)
        self.assertFalse((self.store / '.kopiur-pds/COMPLETE').exists())

    def test_previous_directory_removed_after_complete(self):
        self.assertEqual(self.run_capture().returncode, 0)
        self.assertEqual(self.run_capture().returncode, 0)
        bundle = self.store / '.kopiur-pds'
        self.assertTrue((bundle / 'COMPLETE').exists())
        self.assertFalse((bundle / 'previous').exists())
        self.assertEqual(self.run_capture('verify').returncode, 0)

    def test_concurrent_capture_rejected_without_touching_staging(self):
        self.assertEqual(self.run_capture().returncode, 0)
        preload = self.base / 'hold-pending.cjs'
        preload.write_text(
            "const fs = require('node:fs');\n"
            "const path = require('node:path');\n"
            "const orig = fs.mkdirSync;\n"
            "fs.mkdirSync = function(p, opts) {\n"
            "  const res = orig.call(this, p, opts);\n"
            "  if (String(p).endsWith('/pending')) {\n"
            "    fs.writeFileSync(path.join(p, 'active-holder'), 'held', {mode: 0o600});\n"
            "    fs.writeSync(1, 'READY\\n');\n"
            "    fs.readSync(0, Buffer.alloc(1), 0, 1, null);\n"
            "  }\n"
            "  return res;\n"
            "};\n"
        )
        holder = subprocess.Popen(
            ['node', str(SCRIPT), 'capture'],
            env=self.env | {'NODE_OPTIONS': '--require=' + str(preload)},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        def stop_holder():
            if holder.stdin and not holder.stdin.closed:
                holder.stdin.close()
            if holder.poll() is None:
                try:
                    os.killpg(holder.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                holder.wait(timeout=5)
            for stream in (holder.stdout, holder.stderr):
                if stream and not stream.closed:
                    stream.close()
        self.addCleanup(stop_holder)
        assert holder.stdout is not None and holder.stdin is not None
        ready = holder.stdout.readline().strip()
        self.assertEqual(ready, 'READY')
        sentinel = self.store / '.kopiur-pds/pending/active-holder'
        self.assertTrue(sentinel.exists())
        rival = subprocess.run(
            ['node', str(SCRIPT), 'capture'],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(rival.returncode, 0)
        self.assertTrue(sentinel.exists(), 'concurrent capture wiped active pending staging tree')
        holder.stdin.close()
        holder.wait(timeout=15)
        self.assertEqual(holder.returncode, 0, holder.stderr.read() if holder.stderr else '')
        self.assertTrue((self.store / '.kopiur-pds/COMPLETE').exists())

    def test_digest_streams_in_fixed_chunks_without_readfilesync(self):
        counter = self.base / 'readsync-count.txt'
        preload = self.base / 'stream-spy.cjs'
        preload.write_text(
            "const fs = require('node:fs');\n"
            "const origReadFile = fs.readFileSync;\n"
            "const origRead = fs.readSync;\n"
            "let chunks = 0;\n"
            "fs.readFileSync = function(p, ...rest) {\n"
            "  if (String(p).endsWith('/runtime.json')) {\n"
            "    throw new Error('readFileSync called on hashed file: ' + p);\n"
            "  }\n"
            "  return origReadFile.call(this, p, ...rest);\n"
            "};\n"
            "fs.readSync = function(...args) {\n"
            "  const n = origRead.apply(this, args);\n"
            "  if (n > 0) chunks += 1;\n"
            "  return n;\n"
            "};\n"
            "process.on('exit', () => {\n"
            f"  fs.writeFileSync({json.dumps(str(counter))}, String(chunks));\n"
            "});\n"
        )
        env = self.env | {
            f'PDS_LARGE_FIXTURE_{i}': 'x' * (32 * 1024) for i in range(5)
        } | {
            'NODE_OPTIONS': '--require=' + str(preload),
        }
        cap = subprocess.run(['node', str(SCRIPT), 'capture'], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(cap.returncode, 0, cap.stderr)
        self.assertGreaterEqual(int(counter.read_text()), 3)
        ver = subprocess.run(['node', str(SCRIPT), 'verify'], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(ver.returncode, 0, ver.stderr)
        self.assertGreaterEqual(int(counter.read_text()), 3)

    def test_live_helper_has_no_writer_control(self):
        source = SCRIPT.read_text()
        self.assertIn("'online-csi-crash-consistent-pds-volume'", source)
        self.assertNotIn('child_process', source)

    def test_embedded_native_python_compiles(self):
        native_path = REPO / 'scripts/kopiur_pds_native.py'
        tree = ast.parse(native_path.read_text())
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            for i, arg in enumerate(call.args):
                if isinstance(arg, ast.Constant) and arg.value == 'python3':
                    code = call.args[i + 2]
                    if isinstance(code, ast.Constant) and isinstance(code.value, str):
                        ast.parse(code.value)
        source = next(n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
                      and isinstance(n.value, str) and "COMPLETE" in n.value)
        self.assertIn('online-csi-crash-consistent-pds-volume', source)

    def test_native_drill_stops_producer_before_staging_volume(self):
        native = load_script_module('kopiur_pds_native_test', REPO / 'scripts/kopiur_pds_native.py')
        drill = native.Drill()
        drill.containers = ['fixture-pds']
        drill.volumes = ['source-vol', 'nas-vol']
        drill.transport = mock.Mock()
        drill.transport.capture.side_effect = ['nas-cap', 'r2-cap']
        drill.transport.restore.side_effect = lambda _cap, _vol: {}
        events = []

        def fake_docker(*args, **kwargs):
            events.append(args)
            return ''

        with mock.patch.object(native, 'docker', side_effect=fake_docker), \
             mock.patch.object(drill, 'volume', side_effect=['point-vol', 'r2-vol']), \
             mock.patch.object(drill, 'ready', side_effect=lambda *a, **kw: events.append(('ready', *a))), \
             mock.patch.object(drill, 'manifest', return_value=[['account.sqlite', 0o100600, 1000, 1000, 'a' * 64]]):
            drill.volumes.append('point-vol')
            drill.quiesce_copy_resume('fixture-pds', [('source-vol', 'nas-vol')])

        stop_idx = events.index(('stop', '--time=15', 'fixture-pds'))
        rm_idx = events.index(('rm', '-f', 'fixture-pds'))
        ready_idx = events.index(('ready', 'fixture-pds', '/xrpc/_health'))
        copy_idx = next(i for i, args in enumerate(events)
                        if args[:2] == ('run', '--rm') and any('cp -a /source/.' in str(a) for a in args))
        self.assertLess(ready_idx, stop_idx)
        self.assertLess(stop_idx, rm_idx)
        self.assertLess(rm_idx, copy_idx)
        self.assertNotIn('fixture-pds', drill.containers)


if __name__ == '__main__':
    unittest.main()
