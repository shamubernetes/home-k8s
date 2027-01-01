"""The Home Assistant pre-backup step recovers from a download that was cut short."""
import asyncio
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import types
import unittest
from unittest import mock

from lib.test_helpers import REPO_ROOT

SOURCE = REPO_ROOT / "kubernetes/apps/home-assistant/home-assistant/backup-native/capture.py"


def load():
    spec = importlib.util.spec_from_file_location("ha_capture", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def add(archive, name, content):
    member = tarfile.TarInfo(name)
    member.size = len(content)
    archive.addfile(member, io.BytesIO(content))


def native_backup():
    config = io.BytesIO()
    with tarfile.open(fileobj=config, mode="w:gz") as archive:
        add(archive, "data/configuration.yaml", b"default_config:\n")
        add(archive, "data/.storage/auth", b"{}")
    backup = io.BytesIO()
    with tarfile.open(fileobj=backup, mode="w") as archive:
        add(archive, "backup.json", json.dumps({
            "slug": "fixture", "homeassistant": {"exclude_database": True}}).encode())
        add(archive, "homeassistant.tar.gz", config.getvalue())
    return backup.getvalue()


class RetainedDownloadTests(unittest.TestCase):
    def run_capture(self, root):
        with mock.patch.dict(sys.modules, {"aiohttp": types.ModuleType("aiohttp")}):
            asyncio.run(load().capture(root))

    def test_partial_download_is_dropped_and_complete_one_is_resumed(self):
        complete = native_backup()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pending = root / "homeassistant.tar.pending"

            pending.write_bytes(complete[:len(complete) // 20])
            # Going on to request a new backup needs the token, which a test has not.
            with self.assertRaisesRegex(FileNotFoundError, "/credentials/token"):
                self.run_capture(root)
            self.assertFalse(pending.exists())

            pending.write_bytes(complete)
            self.run_capture(root)
            self.assertEqual((root / "homeassistant.tar").read_bytes(), complete)
            self.assertFalse(pending.exists())


if __name__ == "__main__":
    unittest.main()
