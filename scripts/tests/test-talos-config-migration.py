#!/usr/bin/env python3
"""Synthetic fixtures for the Talos 1.14 config migration boundary."""
import contextlib
import io
import json
import os
import pathlib
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from lib.test_helpers import REPO_ROOT as ROOT, load_script_module, load_yaml_docs

APPEND = ROOT / "scripts/append-talos-config-documents"
GUARD = ROOT / "scripts/require-talos-config-version"
RENDER = ROOT / "scripts/talos-render-configs"
guard = load_script_module("guard", GUARD)

BASE = """version: v1alpha1
machine:
  type: controlplane
---
apiVersion: v1alpha1
kind: KubeAdmissionControlConfig
name: PodSecurity
configuration:
  defaults: {enforce: baseline, warn: restricted, audit: restricted}
---
apiVersion: v1alpha1
kind: KubeAdmissionControlConfig
name: OtherPlugin
configuration: {fixture: preserved}
"""
ETCD_ENCRYPTION = """---
apiVersion: v1alpha1
kind: KubeEtcdEncryptionConfig
config:
  resources:
  - providers:
    - secretbox:
        keys:
        - {name: key1, secret: fixture-secret}
    resources: [secrets]
"""
EXTRA = "apiVersion: v1alpha1\nkind: EtcFileConfig\nname: fixture.conf\ncontents: fixture-data\n"


class AppendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.out = self.root / "out"
        self.out.mkdir()
        self.config = self.out / "node.yaml"
        self.config.write_text(BASE)
        self.extra = self.root / "extra.yaml"
        self.extra.write_text(EXTRA)

    def invoke(self, extra=None):
        return subprocess.run([str(APPEND), str(self.out), str(extra or self.extra)], text=True, capture_output=True)

    def test_only_generated_podsecurity_removed(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        docs = load_yaml_docs(self.config, eval_all=True)
        self.assertEqual(len(docs), 3)
        self.assertEqual(docs[0]["machine"]["type"], "controlplane")
        self.assertEqual(docs[1]["name"], "OtherPlugin")
        self.assertEqual(docs[2]["name"], "fixture.conf")
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)

    def test_reentry_fails_without_changes(self):
        self.assertEqual(self.invoke().returncode, 0)
        before = self.config.read_bytes()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(self.config.read_bytes(), before)

    def test_nondefault_policy_refused(self):
        self.config.write_text(BASE.replace("enforce: baseline", "enforce: restricted"))
        before = self.config.read_bytes()
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(self.config.read_bytes(), before)

    def test_unexpected_etcd_encryption_providers_refused(self):
        for case, document in (
            ("renamed key", ETCD_ENCRYPTION.replace("key1", "key3")),
            ("second provider", ETCD_ENCRYPTION.replace("    resources:", "    - identity: {}\n    resources:")),
        ):
            with self.subTest(case=case):
                self.config.write_text(BASE + document)
                before = self.config.read_bytes()
                result = self.invoke()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("unexpected etcd encryption providers", result.stderr)
                self.assertEqual(self.config.read_bytes(), before)

    def test_missing_document_refused(self):
        before = self.config.read_bytes()
        self.assertNotEqual(self.invoke(self.root / "missing.yaml").returncode, 0)
        self.assertEqual(self.config.read_bytes(), before)

    def test_empty_batch_refused(self):
        self.config.unlink()
        self.assertNotEqual(self.invoke().returncode, 0)


class VersionTests(unittest.TestCase):
    def test_server_not_client_controls_boundary(self):
        output = "Client:\nTalos v1.14.0\nServer:\n\tTag: v1.13.10\n"
        with self.assertRaises(ValueError):
            guard.require_server(output, "v1.14.0")

    def test_matching_server_passes(self):
        self.assertEqual(guard.require_server("Server:\n Tag: v1.14.1\n", "v1.14.0"), "v1.14.1")

    def test_multiple_or_missing_servers_refused(self):
        for output in ["Client:\nTalos v1.14.0\n", "Server:\n Tag: v1.14.0\n Tag: v1.14.0\n"]:
            with self.subTest(output=output), self.assertRaises(ValueError):
                guard.require_server(output, "v1.14.0")

    def test_prerelease_and_future_minor_refused(self):
        for tag in ["v1.14.0-beta.1", "v1.15.0"]:
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                guard.require_server(f"Server:\n Tag: {tag}\n", "v1.14.0")

    def test_missing_talosctl_fails_cleanly_without_traceback(self):
        with tempfile.TemporaryDirectory() as empty_bin:
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in {"BASH_ENV", "ENV", "TALOSCONFIG"}
            }
            env["PATH"] = empty_bin
            result = subprocess.run(
                [sys.executable, str(GUARD), "--node", "10.0.0.1", "--target-version", "v1.14.0"],
                env=env,
                text=True,
                capture_output=True,
            )
        self.assertEqual(result.returncode, 1)
        self.assertIn("Talos config compatibility refused:", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_talosctl_timeout_uses_30s_and_fails_cleanly(self):
        recorded = {}

        def fake_run(cmd, **kwargs):
            recorded["cmd"] = cmd
            recorded["timeout"] = kwargs.get("timeout")
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout") or 30)

        stderr = io.StringIO()
        argv = [str(GUARD), "--node", "10.0.0.1", "--target-version", "v1.14.0"]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch("subprocess.run", side_effect=fake_run),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                runpy.run_path(str(GUARD), run_name="__main__")
            except SystemExit as exc:
                exit_code = exc.code
            except subprocess.TimeoutExpired as exc:
                self.fail(f"unhandled TimeoutExpired escaped CLI: {exc}")
            else:
                self.fail("expected SystemExit(1) on talosctl timeout")

        self.assertEqual(recorded.get("timeout"), 30)
        self.assertEqual(exit_code, 1)
        self.assertIn("Talos config compatibility refused:", stderr.getvalue())


def _write_executable(path: pathlib.Path, content: str) -> pathlib.Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _clean_env(bin_dir: pathlib.Path, **extra: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"BASH_ENV", "ENV", "TALOSCONFIG", "SOPS_AGE_KEY_FILE"}
    }
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env.update(extra)
    return env


class RenderConfigsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.talos_dir = self.root / "talos"
        patches = self.talos_dir / "patches/global"
        patches.mkdir(parents=True)
        (self.talos_dir / "talconfig.yaml").write_text("talosVersion: v1.14.0\n", encoding="utf-8")
        (self.talos_dir / "talsecret.sops.yaml").write_text("enc: fixture\n", encoding="utf-8")
        (patches / "containerd.yaml").write_text(
            "apiVersion: v1alpha1\nkind: EtcFileConfig\nname: containerd.conf\ncontents: cri\n",
            encoding="utf-8",
        )
        (patches / "nfs.yaml").write_text(
            "apiVersion: v1alpha1\nkind: EtcFileConfig\nname: nfs.conf\ncontents: nfs\n",
            encoding="utf-8",
        )
        self.secret = self.root / "secret.yaml"
        self.secret.write_text("secret: fixture\n", encoding="utf-8")
        self.age_key = self.root / "age.key"
        self.age_key.write_text("AGE-SECRET-KEY-FIXTURE\n", encoding="utf-8")
        self.log = self.root / "calls.jsonl"

        _write_executable(
            self.bin_dir / "talhelper",
            f"""#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with pathlib.Path(os.environ["FAKE_CALL_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "talhelper", "args": args}}) + "\\n")
if args and args[0] == "genschema":
    schema = {{"properties": {{"talosVersion": {{}}}}, "additionalProperties": False}}
    pathlib.Path(args[args.index("--file") + 1]).write_text(
        json.dumps({{"$ref": "#/$defs/Config", "$defs": {{"Config": schema}}}}), encoding="utf-8"
    )
    raise SystemExit(0)
if args and args[0] == "genconfig":
    out_dir = pathlib.Path(args[args.index("--out-dir") + 1])
    out_dir.mkdir(parents=True, exist_ok=True)
    if os.environ.get("FAKE_TALHELPER_EMPTY") != "1":
        (out_dir / "node.yaml").write_text({BASE!r}, encoding="utf-8")
    raise SystemExit(0)
raise SystemExit(2)
""",
        )
        _write_executable(
            self.bin_dir / "talosctl",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with pathlib.Path(os.environ["FAKE_CALL_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"tool": "talosctl", "args": args}) + "\\n")
if args[:4] == ["validate", "--mode", "metal", "--strict"]:
    raise SystemExit(0)
raise SystemExit(2)
""",
        )
        _write_executable(
            self.bin_dir / "sops",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with pathlib.Path(os.environ["FAKE_CALL_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"tool": "sops", "args": args}) + "\\n")
print("decrypted: fixture")
""",
        )

    def read_calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_render_configs_appends_documents_and_validates(self):
        for case_id, extra_args in (("render", []), ("validate", ["--no-gitignore"])):
            with self.subTest(case=case_id):
                if self.log.exists():
                    self.log.unlink()
                out_dir = self.root / f"out-{case_id}"
                result = subprocess.run(
                    [
                        str(RENDER),
                        "--talos-dir",
                        str(self.talos_dir),
                        "--secret-file",
                        str(self.secret),
                        "--out-dir",
                        str(out_dir),
                        *extra_args,
                    ],
                    env=_clean_env(self.bin_dir, FAKE_CALL_LOG=str(self.log)),
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.read_calls()
                self.assertEqual(
                    calls,
                    [
                        {"tool": "talhelper", "args": ["genschema", "--file", "/dev/stdout"]},
                        {
                            "tool": "talhelper",
                            "args": [
                                "genconfig",
                                "--config-file",
                                str(self.talos_dir / "talconfig.yaml"),
                                "--secret-file",
                                str(self.secret),
                                "--out-dir",
                                str(out_dir),
                                *extra_args,
                            ],
                        },
                        {
                            "tool": "talosctl",
                            "args": [
                                "validate",
                                "--mode",
                                "metal",
                                "--strict",
                                "--config",
                                str(out_dir / "node.yaml"),
                            ],
                        },
                    ],
                )
                docs = load_yaml_docs(out_dir / "node.yaml", eval_all=True)
                self.assertEqual(
                    [doc.get("name") for doc in docs[1:]],
                    ["OtherPlugin", "containerd.conf", "nfs.conf"],
                )

    def test_render_configs_fails_on_empty_output(self):
        out_dir = self.root / "out-empty"
        result = subprocess.run(
            [
                str(RENDER),
                "--talos-dir",
                str(self.talos_dir),
                "--secret-file",
                str(self.secret),
                "--out-dir",
                str(out_dir),
            ],
            env=_clean_env(
                self.bin_dir,
                FAKE_CALL_LOG=str(self.log),
                FAKE_TALHELPER_EMPTY="1",
            ),
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(call["tool"] == "talosctl" for call in self.read_calls()))

    def test_talos_render_task_runs_shared_pipeline_and_rejects_empty_output(self):
        result = subprocess.run(
            ["task", "-d", str(ROOT), "talos:render", f"TALOS_DIR={self.talos_dir}"],
            cwd=ROOT,
            env=_clean_env(
                self.bin_dir,
                FAKE_CALL_LOG=str(self.log),
                SOPS_AGE_KEY_FILE=str(self.age_key),
            ),
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.read_calls()
        self.assertEqual([call["tool"] for call in calls], ["sops", "talhelper", "talhelper", "talosctl"])
        self.assertNotIn("--no-gitignore", calls[2]["args"])
        docs = load_yaml_docs(self.talos_dir / "clusterconfig/node.yaml", eval_all=True)
        self.assertEqual(
            [doc.get("name") for doc in docs[1:]],
            ["OtherPlugin", "containerd.conf", "nfs.conf"],
        )

        # Also verify talos:render fails non-zero when zero rendered configs exist.
        (self.talos_dir / "clusterconfig/node.yaml").unlink()
        self.log.unlink()
        empty_res = subprocess.run(
            ["task", "-d", str(ROOT), "talos:render", f"TALOS_DIR={self.talos_dir}"],
            cwd=ROOT,
            env=_clean_env(
                self.bin_dir,
                FAKE_CALL_LOG=str(self.log),
                FAKE_TALHELPER_EMPTY="1",
                SOPS_AGE_KEY_FILE=str(self.age_key),
            ),
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(empty_res.returncode, 0)
        self.assertFalse(any(call["tool"] == "talosctl" for call in self.read_calls()))


class RepositoryRenderTests(unittest.TestCase):
    """Render the committed talconfig with the pinned tools and throwaway secrets."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = pathlib.Path(tmp.name)
        cls.talos_dir = cls.root / "talos"
        cls.talos_dir.mkdir()
        shutil.copy(ROOT / "talos/talconfig.yaml", cls.talos_dir)
        shutil.copytree(ROOT / "talos/patches", cls.talos_dir / "patches")
        (cls.talos_dir / "patches/global/ghcr-auth.sops.yaml").write_text(
            "apiVersion: v1alpha1\nkind: RegistryAuthConfig\nname: ghcr.io\nusername: fixture\npassword: fixture\n",
            encoding="utf-8",
        )
        cls.secret = cls.root / "talsecret.yaml"
        cls.secret.write_text(
            subprocess.run(["talhelper", "gensecret"], text=True, capture_output=True, check=True).stdout,
            encoding="utf-8",
        )
        out_dir = cls.root / "out"
        result = cls.render(out_dir)
        if result.returncode != 0:
            raise AssertionError(result.stdout + result.stderr)
        cls.nodes = {
            path.stem.removeprefix("titans-"): load_yaml_docs(path, eval_all=True)
            for path in out_dir.glob("*.yaml")
        }

    @classmethod
    def render(cls, out_dir):
        return subprocess.run(
            [
                str(RENDER),
                "--talos-dir", str(cls.talos_dir),
                "--secret-file", str(cls.secret),
                "--out-dir", str(out_dir),
                "--no-gitignore",
            ],
            text=True,
            capture_output=True,
        )

    def documents(self, node, kind):
        return [doc for doc in self.nodes[node] if doc.get("kind") == kind]

    def machine(self, node):
        return next(doc["machine"] for doc in self.nodes[node] if "machine" in doc)

    def test_control_planes_read_secrets_written_before_talos_1_14(self):
        for node in ("k8s-oceanus", "k8s-tethys", "k8s-coeus"):
            with self.subTest(node=node):
                (document,) = self.documents(node, "KubeEtcdEncryptionConfig")
                (resource,) = document["config"]["resources"]
                secret = resource["providers"][0]["secretbox"]["keys"][0]["secret"]
                self.assertTrue(secret)
                self.assertEqual(
                    resource,
                    {
                        "resources": ["secrets"],
                        "providers": [
                            {"secretbox": {"keys": [{"name": "key2", "secret": secret}]}},
                            {"identity": {}},
                        ],
                    },
                )

    def test_nodes_keep_the_kernel_link_name_their_live_address_uses(self):
        links = {
            "k8s-oceanus": ("enp2s0", "10.100.47.35/24"),
            "k8s-chronos": ("enp0s31f6", "10.100.47.50/24"),
            "k8s-rhea": ("enp2s0", "10.100.47.51/24"),
        }
        for node, (name, address) in links.items():
            with self.subTest(node=node):
                self.assertEqual(self.documents(node, "LinkAliasConfig"), [])
                (link,) = self.documents(node, "LinkConfig")
                self.assertEqual((link["name"], link["addresses"]), (name, [{"address": address}]))
        (vip,) = self.documents("k8s-oceanus", "Layer2VIPConfig")
        self.assertEqual(vip["link"], "enp2s0")

    def test_rhea_installs_onto_the_disk_with_the_ssd_wwid(self):
        install = self.machine("k8s-rhea")["install"]
        self.assertEqual(
            {key: value for key, value in install.items() if key.startswith("disk")},
            {"diskSelector": {"wwid": "naa.5002538d40fac3d2"}},
        )

    def test_chronos_alone_overrides_nic_settings(self):
        names = ("net.core.netdev_budget", "net.core.netdev_budget_usecs", "net.core.netdev_max_backlog")
        for node in self.nodes:
            with self.subTest(node=node):
                sysctls = self.machine(node)["sysctls"]
                expected = (["600", None, "8192"], [])
                if node == "k8s-chronos":
                    expected = (["1200", "4000", "16384"], [("enp0s31f6", {"rx": 4096, "tx": 4096})])
                self.assertEqual(
                    (
                        [sysctls.get(name) for name in names],
                        [(doc["name"], doc["rings"]) for doc in self.documents(node, "EthernetConfig")],
                    ),
                    expected,
                )

    def test_unknown_talconfig_key_fails_before_rendering(self):
        talconfig = self.talos_dir / "talconfig.yaml"
        original = talconfig.read_text(encoding="utf-8")
        self.addCleanup(talconfig.write_text, original, encoding="utf-8")
        talconfig.write_text(
            original.replace("  controlPlane: false\n", "  controlPlane: false\n  unsupportedSetting: {}\n", 1),
            encoding="utf-8",
        )
        out_dir = self.root / "out-unknown-key"
        result = self.render(out_dir)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("nodes[3].unsupportedSetting", result.stderr)
        self.assertFalse(out_dir.exists())


class TalosTaskPreconditionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.talos_dir = self.root / "talos"
        self.talos_dir.mkdir()
        (self.talos_dir / "talconfig.yaml").write_text("talosVersion: v1.14.0\n", encoding="utf-8")
        self.config = self.root / "node.yaml"
        self.config.write_text("version: v1alpha1\n", encoding="utf-8")
        self.talosconfig = self.root / "talosconfig"
        self.talosconfig.write_text("context: test\n", encoding="utf-8")
        self.log = self.root / "talosctl.jsonl"

        _write_executable(
            self.bin_dir / "talosctl",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with pathlib.Path(os.environ["FAKE_TALOSCTL_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
if args[:1] == ["version"]:
    tag = os.environ.get("FAKE_TALOS_SERVER_TAG", "v1.14.0")
    print(f"Client:\\n\\tTag: v1.14.0\\nServer:\\n\\tTag: {tag}")
    raise SystemExit(0)
if args[:1] in (["apply-config"], ["validate"]):
    raise SystemExit(0)
raise SystemExit(2)
""",
        )

    def read_calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def run_task(self, task_name: str, *, config: pathlib.Path, talosconfig: pathlib.Path, server_tag: str = "v1.14.0", extra_args: list[str] | None = None):
        if self.log.exists():
            self.log.unlink()
        return subprocess.run(
            [
                "task",
                "-d",
                str(ROOT),
                task_name,
                f"TALOS_DIR={self.talos_dir}",
                "node=10.0.0.1",
                f"config={config}",
                *(extra_args or []),
            ],
            cwd=ROOT,
            env=_clean_env(
                self.bin_dir,
                FAKE_TALOSCTL_LOG=str(self.log),
                FAKE_TALOS_SERVER_TAG=server_tag,
                TALOSCONFIG=str(talosconfig),
            ),
            text=True,
            capture_output=True,
        )

    def test_diff_and_apply_reject_missing_config_before_talosctl(self):
        missing = self.root / "missing.yaml"
        for task_name in ("talos:diff", "talos:apply"):
            with self.subTest(task=task_name):
                res = self.run_task(task_name, config=missing, talosconfig=self.talosconfig)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Rendered config not found", res.stderr)
                self.assertEqual(self.read_calls(), [])

    def test_diff_and_apply_reject_missing_talosconfig_before_talosctl(self):
        missing = self.root / "missing-talosconfig"
        for task_name in ("talos:diff", "talos:apply"):
            with self.subTest(task=task_name):
                res = self.run_task(task_name, config=self.config, talosconfig=missing)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("TALOSCONFIG must point to a valid Talos client config", res.stderr)
                self.assertEqual(self.read_calls(), [])

    def test_diff_and_apply_reject_older_server_version(self):
        for task_name in ("talos:diff", "talos:apply"):
            with self.subTest(task=task_name):
                res = self.run_task(
                    task_name,
                    config=self.config,
                    talosconfig=self.talosconfig,
                    server_tag="v1.13.10",
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Upgrade this node to the target Talos version", res.stderr)
                calls = self.read_calls()
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][:1], ["version"])

    def test_diff_succeeds_when_shared_preconditions_pass(self):
        res = self.run_task("talos:diff", config=self.config, talosconfig=self.talosconfig)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        calls = self.read_calls()
        self.assertEqual(
            calls,
            [
                ["version", "--nodes", "10.0.0.1", "--short"],
                ["apply-config", "--nodes", "10.0.0.1", "--file", str(self.config), "--dry-run"],
            ],
        )

    def test_apply_rejects_invalid_mode_before_talosctl(self):
        res = self.run_task(
            "talos:apply",
            config=self.config,
            talosconfig=self.talosconfig,
            extra_args=["mode=invalid"],
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("mode must be no-reboot, try, or staged", res.stderr)
        self.assertEqual(self.read_calls(), [])


if __name__ == "__main__":
    unittest.main()
