"""Plex metadata-link regression, using the production shell function."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


from lib.test_helpers import REPO_ROOT as REPO

SOURCE = REPO / 'kubernetes/apps/media/plex/app/capture.sh'

PORTABLE_FIND_SHIM = r'''#!/usr/bin/env python3
import os, stat, sys

real_find = sys.argv[1]
args = sys.argv[2:]
if '-printf' not in args:
    os.execv(real_find, [real_find, *args])

root = args[0]
pruned = set()
i = 1
while i < len(args):
    if args[i] == '-path' and i + 1 < len(args):
        pruned.add(os.path.normpath(args[i + 1]))
        i += 2
    else:
        i += 1

def entry_type(mode):
    if stat.S_ISREG(mode): return 'f'
    if stat.S_ISDIR(mode): return 'd'
    if stat.S_ISLNK(mode): return 'l'
    if stat.S_ISFIFO(mode): return 'p'
    if stat.S_ISSOCK(mode): return 's'
    if stat.S_ISBLK(mode): return 'b'
    if stat.S_ISCHR(mode): return 'c'
    return '?'

def emit(path):
    st = os.lstat(path)
    rel = '' if path == root else os.path.relpath(path, root)
    link = os.readlink(path) if stat.S_ISLNK(st.st_mode) else ''
    record = (
        f'{rel}/{entry_type(st.st_mode)}/{st.st_ino}/{st.st_size}/'
        f'{st.st_mtime:.10f}/{st.st_ctime:.10f}/{stat.S_IMODE(st.st_mode):o}/'
        f'{st.st_uid}/{st.st_gid}/{link}\0'
    )
    sys.stdout.buffer.write(os.fsencode(record))

def walk(current):
    norm = os.path.normpath(current)
    if norm in pruned:
        return
    emit(current)
    st = os.lstat(current)
    if not stat.S_ISDIR(st.st_mode):
        return
    for name in sorted(os.listdir(current)):
        walk(os.path.join(current, name))

walk(root)
'''

PORTABLE_READLINK_SHIM = r'''#!/usr/bin/env python3
import os, sys

args = sys.argv[1:]
if args and args[0] == '-e':
    if len(args) != 2 or not os.path.exists(args[1]):
        sys.exit(1)
    print(os.path.realpath(args[1]))
elif len(args) == 1:
    try:
        print(os.readlink(args[0]))
    except OSError:
        sys.exit(1)
else:
    sys.exit(1)
'''


def _supports_gnu_find_printf(binary):
    with tempfile.TemporaryDirectory() as probe_dir:
        res = subprocess.run(
            [binary, probe_dir, '-maxdepth', '0', '-printf', 'ok'],
            capture_output=True, text=True, timeout=5,
        )
        return res.returncode == 0 and res.stdout == 'ok'


def _supports_gnu_readlink_e(binary):
    with tempfile.TemporaryDirectory() as probe_dir:
        res = subprocess.run(
            [binary, '-e', probe_dir],
            capture_output=True, text=True, timeout=5,
        )
        return res.returncode == 0 and bool(res.stdout.strip())


class PlexLinks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / 'config'
        self.root.mkdir()
        (self.root / '.kopiur-native').mkdir()
        (self.root / 'Metadata').mkdir()
        (self.root / 'Metadata/original').write_bytes(b'original metadata')
        self.link = self.root / 'Metadata/link'
        source = SOURCE.read_text()
        function = source.split('state_inventory() {', 1)[1].split('\n}\n', 1)[0]

        find_bin = shutil.which('gfind') or shutil.which('find') or 'find'
        if _supports_gnu_find_printf(find_bin):
            find_def = 'find() { command ' + shlex.quote(find_bin) + ' "$@"; }'
        else:
            shim = Path(self.temp.name) / 'find_shim.py'
            shim.write_text(PORTABLE_FIND_SHIM)
            find_def = (
                'find() { ' + shlex.quote(sys.executable) + ' ' + shlex.quote(str(shim))
                + ' ' + shlex.quote(find_bin) + ' "$@"; }'
            )

        readlink_bin = shutil.which('greadlink') or shutil.which('readlink') or 'readlink'
        if _supports_gnu_readlink_e(readlink_bin):
            readlink_def = 'readlink() { command ' + shlex.quote(readlink_bin) + ' "$@"; }'
        else:
            shim = Path(self.temp.name) / 'readlink_shim.py'
            shim.write_text(PORTABLE_READLINK_SHIM)
            readlink_def = (
                'readlink() { ' + shlex.quote(sys.executable) + ' ' + shlex.quote(str(shim)) + ' "$@"; }'
            )

        self.command = '\n'.join([
            'set -euo pipefail',
            find_def,
            readlink_def,
            'state_inventory() {' + function + '\n}',
            'state_inventory',
        ])

    def inventory(self):
        return subprocess.run(['bash', '-c', self.command], capture_output=True, timeout=10,
                              env=dict(os.environ, root=str(self.root),
                                       output=str(self.root / '.kopiur-native'),
                                       databases='Plug-in Support/Databases'))

    def assert_rejected(self):
        result = self.inventory()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(b'unknown primary', result.stderr)
        self.assertNotIn(b'illegal option', result.stderr)
        self.assertIn(b'Metadata/original/', result.stdout)

    def test_relative_regular_target_is_preserved(self):
        self.link.symlink_to('original')
        result = self.inventory()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b'/original\0', result.stdout)
        self.assertEqual(self.link.readlink(), Path('original'))

    def test_parent_relative_target_inside_capture_is_supported(self):
        (self.root / 'Metadata/sub').mkdir()
        (self.root / 'Metadata/sub/link').symlink_to('../original')
        result = self.inventory()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_absolute_target_is_rejected_even_inside_capture(self):
        self.link.symlink_to(self.root / 'Metadata/original')
        self.assert_rejected()

    def test_escape_target_is_rejected(self):
        (self.root.parent / 'outside').write_bytes(b'not captured')
        self.link.symlink_to('../../outside')
        self.assert_rejected()

    def test_dangling_link_is_rejected(self):
        self.link.symlink_to('missing')
        self.assert_rejected()

    def test_excluded_target_is_rejected(self):
        (self.root / 'Cache').mkdir()
        (self.root / 'Cache/file').write_bytes(b'regeneratable')
        self.link.symlink_to('../Cache/file')
        self.assert_rejected()

    def test_directory_target_is_rejected(self):
        self.link.symlink_to('.')
        self.assert_rejected()

    def test_special_file_is_rejected(self):
        os.mkfifo(self.root / 'Metadata/pipe')
        self.assert_rejected()


if __name__ == '__main__':
    unittest.main()
