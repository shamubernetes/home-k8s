#!/usr/bin/env python3
"""Tests for scripts/check-dragonfly-db-indices."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from lib.test_helpers import REPO_ROOT, clean_subprocess_env, load_script_module

SCRIPT_PATH = REPO_ROOT / "scripts" / "check-dragonfly-db-indices"
guard = load_script_module("check_dragonfly_db_indices", SCRIPT_PATH)


def _write(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


class DragonflyDbIndexGuardTests(unittest.TestCase):
    def test_detects_url_collision_across_distinct_apps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            apps = Path(tmp)
            _write(
                apps,
                "services/alpha/app/helmrelease.yaml",
                'REDIS_URL: "redis://dragonfly.database.svc.cluster.local:6379/13"\n',
            )
            _write(
                apps,
                "tools/beta/app/externalsecret.yaml",
                "REDIS_URL: redis://dragonfly.database.svc.cluster.local:6379/13\n",
            )

            _, errors = guard.check_dragonfly_db_indices(apps)
            self.assertEqual(len(errors), 1)
            self.assertIn("DB /13 collision", errors[0])
            self.assertIn("services/alpha", errors[0])
            self.assertIn("tools/beta", errors[0])

    def test_detects_split_host_and_redis_db_collision_with_url_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            apps = Path(tmp)
            _write(
                apps,
                "games/split-app/app/helmrelease.yaml",
                "REDIS_HOST: dragonfly.database.svc.cluster.local\nREDIS_PORT: \"6379\"\n",
            )
            _write(
                apps,
                "games/split-app/app/externalsecret.yaml",
                'REDIS_DB: "12"\n',
            )
            _write(
                apps,
                "services/url-app/app/helmrelease.yaml",
                "config: {NEXT_PRIVATE_REDIS_URL: redis://dragonfly.database.svc.cluster.local:6379/12}\n",
            )
            _write(
                apps,
                "tools/k8s-env-app/app/deployment.yaml",
                "\n".join(
                    [
                        "env:",
                        "- name: REDIS_HOST",
                        "  value: dragonfly.database.svc.cluster.local",
                        "- name: REDIS_DB",
                        '  value: "12"',
                    ]
                )
                + "\n",
            )

            _, errors = guard.check_dragonfly_db_indices(apps)
            self.assertEqual(len(errors), 1)
            self.assertIn("DB /12 collision across 3 apps", errors[0])
            self.assertIn("games/split-app", errors[0])
            self.assertIn("services/url-app", errors[0])
            self.assertIn("tools/k8s-env-app", errors[0])

    def test_allows_same_app_duplicate_refs_multi_db_and_ignores_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            apps = Path(tmp)
            _write(
                apps,
                "tools/multi/app/helmrelease.yaml",
                "\n".join(
                    [
                        "url: redis://dragonfly.database.svc.cluster.local:6379/13",
                        "rateLimitUrl: redis://dragonfly.database.svc.cluster.local:6379/14",
                    ]
                )
                + "\n",
            )
            _write(
                apps,
                "tools/multi/app/externalsecret.yaml",
                "\n".join(
                    [
                        "REDIS_URL: redis://dragonfly.database.svc.cluster.local:6379/13",
                        "REDIS_RATE_LIMIT_URL: redis://dragonfly.database.svc.cluster.local:6379/14",
                    ]
                )
                + "\n",
            )
            _write(
                apps,
                "services/other/app/helmrelease.yaml",
                "\n".join(
                    [
                        "# old: redis://dragonfly.database.svc.cluster.local:6379/13",
                        "REDIS_URL: redis://dragonfly.database.svc.cluster.local:6379/8",
                    ]
                )
                + "\n",
            )

            refs, errors = guard.check_dragonfly_db_indices(apps)
            self.assertEqual(errors, [])
            self.assertEqual(
                {(r.app, r.db_index) for r in refs},
                {("tools/multi", 13), ("tools/multi", 14), ("services/other", 8)},
            )

    def test_detects_implicit_zero_query_param_out_of_range_and_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            apps = Path(tmp)
            _write(
                apps,
                "services/implicit-url/app/helmrelease.yaml",
                "REDIS_URL: redis://dragonfly.database.svc.cluster.local:6379\n",
            )
            _write(
                apps,
                "tools/implicit-host/app/helmrelease.yaml",
                "REDIS_HOST: dragonfly.database.svc.cluster.local\n",
            )
            _write(
                apps,
                "services/query-db/app/helmrelease.yaml",
                "REDIS_URL: rediss://:pass@dragonfly.database.svc.cluster.local:6379/?db=16\n",
            )
            _write(
                apps,
                "tools/bad-db/app/helmrelease.yaml",
                "REDIS_URL: redis://dragonfly.database.svc.cluster.local:6379/not-a-number\n",
            )

            _, errors = guard.check_dragonfly_db_indices(apps)
            joined = "\n".join(errors)
            self.assertIn("DB /0 collision", joined)
            self.assertIn("DB /16 out of configured range 0..15", joined)
            self.assertIn("non-numeric Dragonfly DB path segment 'not-a-number'", joined)

    def test_cli_passes_on_repository_apps(self) -> None:
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--verbose"],
            cwd=REPO_ROOT,
            env=clean_subprocess_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        self.assertIn("unique Dragonfly DB index allocations", result.stdout)


if __name__ == "__main__":
    unittest.main()
