#!/usr/bin/env python3
"""Run the rendered CWA snapshot hooks against a temporary config directory."""
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from lib.test_helpers import REPO_ROOT, render_kustomize_docs, write_executable

DATABASES = ('app.db', 'cwa.db', 'gdrive.db', 'calibre-library/metadata.db',
             'calibre-library/.calnotes/notes.db')


class CwaCaptureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        docs = render_kustomize_docs(REPO_ROOT / 'kubernetes/apps/media/calibre-web-automated/app')
        policy = next(d for d in docs if d['kind'] == 'SnapshotPolicy'
                      and d['metadata']['name'] == 'calibre-web-automated')
        cls.hooks = policy['spec']['hooks']

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name).resolve() / 'volume'
        for relative in DATABASES:
            path = self.config / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(path)
            db.executescript('CREATE TABLE state(value); INSERT INTO state VALUES(1);')
            db.close()
        self.staging = self.config / '.kopiur-cwa'
        # Calibre's tokenizer check only runs in the app image. Its exit status is the contract.
        self.calibre = Path(temp.name).resolve() / 'calibre-debug'
        self.notes_check(0)

    def notes_check(self, status):
        write_executable(self.calibre, f'#!/bin/sh\nexit {status}\n')

    def hook(self, when):
        code = self.hooks[when][0]['workloadExec']['command'][-1]
        code = code.replace('/usr/bin/calibre-debug', str(self.calibre)).replace('/config', str(self.config))
        return subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)

    def capture(self):
        result = self.hook('beforeSnapshot')
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads((self.staging / 'current.json').read_text())['generation']

    def generations(self):
        return sorted(p.name for p in self.staging.iterdir() if p.is_dir())

    def test_each_capture_replaces_every_earlier_generation(self):
        # An attempt killed before publication leaves a directory no pointer names.
        (self.staging / ('0' * 32) / 'calibre-library').mkdir(parents=True)
        seen = set()
        for _ in range(3):
            current = self.capture()
            seen.add(current)
            self.assertEqual(self.generations(), [current])
        self.assertEqual(len(seen), 3)
        for relative in DATABASES:
            self.assertTrue((self.staging / current / relative).is_file())

    def test_failed_capture_keeps_only_the_published_generation(self):
        current = self.capture()
        self.notes_check(1)
        self.assertNotEqual(self.hook('beforeSnapshot').returncode, 0)
        self.assertEqual(self.generations(), [current])
        self.assertEqual(json.loads((self.staging / 'current.json').read_text())['generation'], current)

    def test_after_snapshot_removes_the_staged_copy(self):
        self.capture()
        result = self.hook('afterSnapshot')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_hooks_leave_a_running_capture_alone(self):
        current = self.capture()
        running = os.open(self.staging, os.O_RDONLY)
        self.addCleanup(os.close, running)
        fcntl.flock(running, fcntl.LOCK_EX)
        for when in ('beforeSnapshot', 'afterSnapshot'):
            with self.subTest(hook=when):
                self.assertIn('BlockingIOError', self.hook(when).stderr)
                self.assertEqual(self.generations(), [current])


if __name__ == '__main__':
    unittest.main()
