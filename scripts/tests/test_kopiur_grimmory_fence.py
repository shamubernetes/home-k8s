#!/usr/bin/env python3
"""Local gates for the app-local fence, with real Linux behavior proved on ARC."""
import ast
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest

from lib.test_helpers import REPO_ROOT as ROOT

FENCE = ROOT / 'kubernetes/apps/media/grimmory/app/fence.sh'
LEASE_LIB = ROOT / 'kubernetes/components/kopiur-lease-lib/lease-lib.sh'
NATIVE = ROOT / 'scripts/kopiur-grimmory-fence-native.py'


class FenceContract(unittest.TestCase):
    def setUp(self):
        self.source = FENCE.read_text()
        self.lib_source = LEASE_LIB.read_text()

    def test_shell_syntax(self):
        self.assertEqual(subprocess.run(['sh', '-n', str(FENCE)], capture_output=True).returncode, 0)
        self.assertEqual(subprocess.run(['sh', '-n', str(LEASE_LIB)], capture_output=True).returncode, 0)

    def test_numeric_inputs(self):
        code = f'. "{LEASE_LIB}"\nlease_number "$1"'
        for value in ('1', '1800', '1791834000', '1791834000000'):
            self.assertEqual(subprocess.run(['sh', '-c', code, 'number', value]).returncode, 0, value)
        for value in ('', '0', '001', '-1', '1;true', '2 3', '17918340000000'):
            self.assertNotEqual(subprocess.run(['sh', '-c', code, 'number', value]).returncode, 0, value)

    def test_missing_and_unknown_modes_reject(self):
        for args in ([], ['bad'], ['check'], ['release'], ['acquire'], ['supervise', 'true']):
            self.assertNotEqual(subprocess.run(['sh', str(FENCE), *args], capture_output=True).returncode, 0, args)

    def test_private_root_control(self):
        self.assertIn('LEASE_OWNER_UID=0', self.source)
        self.assertIn('"${_lease_uid}:700"', self.lib_source)
        self.assertIn('"${_lease_uid}:600"', self.lib_source)
        self.assertIn('[ ! -L "$_lease_dir/$_lease_name" ]', self.lib_source)
        self.assertIn('flock -n 8', self.source)
        self.assertIn('(set -C;', self.source)
        self.assertNotIn('eval ', self.source)
        self.assertNotIn('source ', self.source)
        self.assertNotIn('eval ', self.lib_source)
        self.assertNotIn('source ', self.lib_source)

    def test_identity_and_entire_group(self):
        self.assertIn('568:568:568:568', self.source)
        self.assertIn('"$(birth "$pid")" = "$started"', self.source)
        self.assertIn('"$pid:$pid"', self.source)
        self.assertIn('"$native"/task/[0-9]*/status', self.source)
        self.assertIn('case "$kind" in T|Z)', self.source)
        self.assertIn('su-exec 568:568 /bin/kill', self.source)

    def test_fixed_absolute_and_monotonic_bounds(self):
        self.assertIn('max_hold=1800', self.source)
        self.assertIn('mono_remaining=$((_lease_end - $(monotonic)))', self.lib_source)
        self.assertIn('remaining=$((_lease_deadline - $(date +%s)))', self.lib_source)
        self.assertIn('while read_request && [ "$(monotonic)" -lt "$restart_end" ]; do sleep 0.25; done', self.source)
        self.assertIn('cmp -s "$state/request" "$state/active"', self.source)

    def test_autonomous_resume_and_term_cleanup(self):
        self.assertIn('signal_group CONT || reject', self.source)
        cleanup = self.source.split('cleanup() {', 1)[1].split('trap cleanup', 1)[0]
        self.assertNotIn('signal_group CONT', cleanup)
        self.assertIn('signal_group KILL', cleanup)
        self.assertNotIn('kill -0 "$child"', self.source)
        self.assertIn('child_alive', self.source)
        self.assertIn('trap cleanup EXIT', self.source)
        self.assertIn('rm -f "$state/active" "$state/child"', self.source)

    def test_changed_uptime_epoch_keeps_absolute_startup_hold(self):
        prefix = self.source.split('read_child() {', 1)[0]
        old = '00000000-0000-4000-8000-000000000001'
        new = '00000000-0000-4000-8000-000000000002'
        for same_epoch in (False, True):
            with tempfile.TemporaryDirectory(prefix='grimm-fence-test-') as temp:
                path = Path(temp)
                deadline = int(time.time()) + 25
                (path / 'request').write_text(f'{old} {"a" * 32} {deadline} 1 {old}\n')
                program = prefix.replace('state=/runtime-escrow/fence', f'state={temp}')
                program = program.replace('$(cat /proc/sys/kernel/random/boot_id)', old if same_epoch else new)
                program += '\nsecure() { return 0; }\nmonotonic() { printf 999999999; }\nread_request\n'
                result = subprocess.run(['sh', '-c', program, str(FENCE)], capture_output=True)
                self.assertEqual(result.returncode == 0, not same_epoch)

    def test_lease_expiry_subsecond_monotonic_budget(self):
        deadline = int(time.time()) + 5
        code = (
            f'. "{LEASE_LIB}"\n'
            'monotonic() { printf 10000; }\n'
            'lease_check_expiry "$1" "$2" "$3" 1800 1\n'
        )
        # 500ms monotonic remaining is still unexpired for minimum=0, but rejected for minimum=1.
        self.assertEqual(subprocess.run(['sh', '-c', code, 'expiry', str(deadline), '10500', '0']).returncode, 0)
        self.assertNotEqual(subprocess.run(['sh', '-c', code, 'expiry', str(deadline), '10500', '1']).returncode, 0)
        self.assertNotEqual(subprocess.run(['sh', '-c', code, 'expiry', str(deadline), '10000', '0']).returncode, 0)

    def test_acquire_and_supervise_use_separate_staging_files(self):
        pod_uid = '00000000-0000-4000-8000-000000000001'
        boot_id = '00000000-0000-4000-8000-000000000002'
        token_uuid = '11111111-2222-3333-4444-555555555555'
        deadline = int(time.time()) + 120
        with tempfile.TemporaryDirectory(prefix='grimm-stage-') as temp:
            base = Path(temp)
            state = base / 'state'
            state.mkdir(mode=0o700)
            # Pre-seed stale $state/pending (as left by an interrupted run) and $state/supervisor-pending.
            (state / 'pending').write_text('stale-pending\n')
            (state / 'supervisor-pending').write_text('supervisor-write\n')
            uuid_file = base / 'uuid'
            uuid_file.write_text(token_uuid + '\n')
            boot_file = base / 'boot_id'
            boot_file.write_text(boot_id + '\n')
            fakebin = base / 'bin'
            fakebin.mkdir()
            for name, body in (
                ('id', '#!/bin/sh\nprintf "0\\n"\n'),
                ('flock', '#!/bin/sh\nexit 0\n'),
            ):
                p = fakebin / name
                p.write_text(body)
                p.chmod(0o755)
            # Extract acquire body from fence.sh and run with stubbed secure/read_child/check/monotonic.
            prefix = self.source.split('case ${1:-} in', 1)[0]
            acquire_body = self.source.split('  acquire)\n', 1)[1].split('  check)\n', 1)[0].rsplit(';;', 1)[0]
            program = (
                prefix.replace('state=/runtime-escrow/fence', f'state={state}')
                + '\nsecure() { return 0; }\n'
                + 'read_child() { return 0; }\n'
                + 'monotonic() { printf 10000; }\n'
                + 'check() { cp "$state/request" "$state/active"; return 0; }\n'
                + acquire_body
                    .replace('/proc/sys/kernel/random/uuid', str(uuid_file))
                    .replace('/proc/sys/kernel/random/boot_id', str(boot_file))
            )
            env = {
                'PATH': f'{fakebin}:{os.environ["PATH"]}',
                'KOPIUR_POD_UID': pod_uid,
            }
            res = subprocess.run(
                ['sh', '-c', program, str(FENCE), 'acquire', str(deadline), '10'],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual((state / 'supervisor-pending').read_text(), 'supervisor-write\n')
            self.assertEqual(list(state.glob('client-pending-*')), [])

            # Also verify acquire cleans up its client-pending-$token file if interrupted before mv.
            (state / 'request').unlink()
            (state / 'active').unlink()
            interrupt_program = program.replace(
                'secure() { return 0; }',
                'secure() { return 0; }\nmv() { kill -TERM 0; }',
            )
            interrupted = subprocess.run(
                ['sh', '-c', interrupt_program, str(FENCE), 'acquire', str(deadline), '10'],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                start_new_session=True,
            )
            self.assertNotEqual(interrupted.returncode, 0)
            self.assertEqual(list(state.glob('client-pending-*')), [])

    def test_supervise_resumes_java_when_request_expires_mid_stop(self):
        pod_uid = '00000000-0000-4000-8000-000000000001'
        boot_id = '00000000-0000-4000-8000-000000000002'
        token = 'a' * 32
        deadline = int(time.time()) + 60
        with tempfile.TemporaryDirectory(prefix='grimm-midstop-') as temp:
            base = Path(temp)
            state = base / 'state'
            state.mkdir(mode=0o700)
            boot_file = base / 'boot_id'
            boot_file.write_text(boot_id + '\n')
            req_line = f'{pod_uid} {token} {deadline} 60000 {boot_id}\n'
            (state / 'request').write_text(req_line)
            sig_log = base / 'signals.log'
            loop_body = (
                self.source.split('    while child_alive; do\n', 1)[1]
                .split('    wait "$child"\n', 1)[0]
            )
            prefix = self.source.split('birth() {', 1)[0]
            harness = (
                prefix.replace('state=/runtime-escrow/fence', f'state={state}')
                + f'\nboot_file={boot_file}\n'
                + f'sig_log={sig_log}\n'
                + 'child=4242\nchild_birth=1\nfenced=0\n'
                + 'cleanup() {\n'
                + '  if [ "$fenced" = 1 ]; then printf "KILL\\n" >>"$sig_log"; fi\n'
                + '}\n'
                + 'trap cleanup EXIT\n'
                + 'signal_group() { printf "%s\\n" "$1" >>"$sig_log"; }\n'
                + 'sleep() { :; }\n'
                + 'iter=0\n'
                + 'child_alive() { iter=$((iter + 1)); [ "$iter" -le 2 ]; }\n'
                + 'req_calls=0\n'
                + 'read_request() {\n'
                + '  req_calls=$((req_calls + 1))\n'
                + '  if [ "$req_calls" -eq 1 ]; then\n'
                + f'    pod={pod_uid}; epoch={boot_id}; return 0\n'
                + '  fi\n'
                + '  rm -f "$state/request"\n'
                + '  return 1\n'
                + '}\n'
                + 'stopped_group() { return 1; }\n'
                + 'while child_alive; do\n'
                + loop_body.replace('/proc/sys/kernel/random/boot_id', str(boot_file))
                + 'printf "FENCED=%s\\n" "$fenced"\n'
            )
            res = subprocess.run(
                ['sh', '-c', harness, str(FENCE)],
                env={**os.environ, 'KOPIUR_POD_UID': pod_uid},
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            signals = sig_log.read_text().splitlines()
            self.assertEqual(signals, ['STOP', 'CONT'])
            self.assertIn('FENCED=0', res.stdout)
            self.assertFalse((state / 'active').exists())

    def test_real_native_not_assert_or_external(self):
        native = NATIVE.read_text()
        self.assertFalse(any(isinstance(n, ast.Assert) for n in ast.walk(ast.parse(native))))
        for value in ('--network', "'none'", "'--log-driver=none'", "'--cap-drop=ALL'", 'owned_cleanup_verified', 'production_shared_books_acceptance', 'replacement_preserves_absolute_expiry'):
            self.assertIn(value, native)
        self.assertNotIn('--privileged', native)
        self.assertNotIn('SYS_PTRACE', native)
        self.assertNotIn('SYS_ADMIN', native)
        self.assertNotIn('kubectl', native)
        self.assertNotIn('assert ', native)


if __name__ == '__main__':
    unittest.main()
