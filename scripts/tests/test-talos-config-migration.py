#!/usr/bin/env python3
"""Synthetic and repository fixtures for native Talos rendering, schematic ID, and version guards."""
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
import tomllib
import unittest
from unittest import mock

from lib.test_helpers import REPO_ROOT as ROOT, load_script_module, load_yaml, load_yaml_docs

GUARD = ROOT / "scripts/require-talos-config-version"
RENDER = ROOT / "scripts/talos-render-configs"
SCHEMATIC = ROOT / "scripts/talos-schematic-id"
guard = load_script_module("guard", GUARD)
schematic_mod = load_script_module("talos_schematic_id", SCHEMATIC)

ACTIVE_SCHEMATIC_ID = "78b7c26f8b6144065d77e1f6eac22094a41d5bf4d3d2358550334cb1a1509fca"
BASE_HARDWARE_SCHEMATIC_ID = "5b3717ebb1bc80ddea39bb8ae3cfd3294bfcfb13e05dcd6f1aa54b8e8f9dbcc1"
VANILLA_SCHEMATIC_ID = "376567988ad370138ad8b2698212367b8edcb69b5fd68c80be1f2ec7d603b4ba"


class SchematicIdTests(unittest.TestCase):
    def test_committed_schematic_derives_active_factory_id(self):
        result = subprocess.run(
            [str(SCHEMATIC), "--verify", ACTIVE_SCHEMATIC_ID, str(ROOT / "talos/schematic.yaml")],
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), ACTIVE_SCHEMATIC_ID)

    def test_canonicalization_matches_factory_regardless_of_indentation_and_comments(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = pathlib.Path(raw)
            reformatted = tmp / "reformatted.yaml"
            reformatted.write_text(
                "# comment ignored by canonicalization\n"
                "customization:\n"
                "  systemExtensions:\n"
                "    officialExtensions:\n"
                "      - siderolabs/i915-ucode\n"
                "      - siderolabs/intel-ice-firmware\n"
                "      - siderolabs/intel-ucode\n",
                encoding="utf-8",
            )
            res = subprocess.run([str(SCHEMATIC), str(reformatted)], text=True, capture_output=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), BASE_HARDWARE_SCHEMATIC_ID)

            empty = tmp / "empty.yaml"
            empty.write_text("customization: {}\n", encoding="utf-8")
            empty_res = subprocess.run([str(SCHEMATIC), str(empty)], text=True, capture_output=True)
            self.assertEqual(empty_res.returncode, 0, empty_res.stderr)
            self.assertEqual(empty_res.stdout.strip(), VANILLA_SCHEMATIC_ID)

    def test_verify_mismatch_and_unknown_keys_fail_closed(self):
        mismatch = subprocess.run(
            [str(SCHEMATIC), "--verify", "0" * 64, str(ROOT / "talos/schematic.yaml")],
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn("schematic ID mismatch", mismatch.stderr)

        with tempfile.TemporaryDirectory() as raw:
            bad = pathlib.Path(raw) / "bad.yaml"
            bad.write_text(
                "customization:\n"
                "  unsupportedKey: true\n",
                encoding="utf-8",
            )
            bad_res = subprocess.run([str(SCHEMATIC), str(bad)], text=True, capture_output=True)
            self.assertNotEqual(bad_res.returncode, 0)
            self.assertIn("customization.unsupportedKey", bad_res.stderr)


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
        (self.talos_dir / "nodes").mkdir(parents=True)
        (self.talos_dir / "patches/global").mkdir(parents=True)
        (self.talos_dir / "cluster.yaml").write_text(
            "talosVersion: v1.14.9\n"
            "kubernetesVersion: v1.37.4\n"
            "clusterName: demo\n"
            "endpoint: https://10.0.0.10:6443\n"
            "podSubnets:\n"
            "- 10.69.0.0/16\n"
            "serviceSubnets:\n"
            "- 10.96.0.0/16\n"
            "certSANs:\n"
            "- 10.0.0.10\n"
            "nodes:\n"
            "- hostname: cp-1\n"
            "  ipAddress: 10.0.0.11\n"
            "  role: controlplane\n"
            "- hostname: wk-1\n"
            "  ipAddress: 10.0.0.12\n"
            "  role: worker\n",
            encoding="utf-8",
        )
        (self.talos_dir / "schematic.yaml").write_text(
            "customization:\n"
            "    systemExtensions:\n"
            "        officialExtensions:\n"
            "            - siderolabs/i915-ucode\n"
            "            - siderolabs/intel-ice-firmware\n"
            "            - siderolabs/intel-ucode\n",
            encoding="utf-8",
        )
        for tmpl in ("cluster.yaml.j2", "controlplane.yaml.j2", "worker.yaml.j2"):
            (self.talos_dir / tmpl).write_text("version: v1alpha1\n", encoding="utf-8")
        (self.talos_dir / "nodes/cp-1.yaml").write_text("machine: {}\n", encoding="utf-8")
        (self.talos_dir / "nodes/wk-1.yaml").write_text("machine: {}\n", encoding="utf-8")
        (self.talos_dir / "talsecret.sops.yaml").write_text("enc: fixture\nsops: {}\n", encoding="utf-8")
        (self.talos_dir / "patches/global/ghcr-auth.sops.yaml").write_text(
            "apiVersion: v1alpha1\n"
            "kind: RegistryAuthConfig\n"
            "name: ghcr.io\n"
            "username: ENC[AES256_GCM,data:abc]\n"
            "password: ENC[AES256_GCM,data:def]\n"
            "sops:\n"
            "  version: 3.13.3\n",
            encoding="utf-8",
        )
        self.secret = self.root / "secret.yaml"
        self.secret.write_text("secret: fixture\n", encoding="utf-8")
        self.plain_auth = self.root / "ghcr-auth.yaml"
        self.plain_auth.write_text(
            "apiVersion: v1alpha1\n"
            "kind: RegistryAuthConfig\n"
            "name: ghcr.io\n"
            "username: fixture\n"
            "password: fixture\n",
            encoding="utf-8",
        )
        self.age_key = self.root / "age.key"
        self.age_key.write_text("AGE-SECRET-KEY-FIXTURE\n", encoding="utf-8")
        self.log = self.root / "calls.jsonl"

        _write_executable(
            self.bin_dir / "minijinja-cli",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with pathlib.Path(os.environ["FAKE_CALL_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"tool": "minijinja-cli", "args": args}) + "\\n")
out_path = pathlib.Path(args[args.index("-o") + 1])
out_path.write_text("version: v1alpha1\\n", encoding="utf-8")
""",
        )
        _write_executable(
            self.bin_dir / "talosctl",
            """#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with pathlib.Path(os.environ["FAKE_CALL_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"tool": "talosctl", "args": args}) + "\\n")
if args[:2] == ["machineconfig", "patch"]:
    out_path = pathlib.Path(args[args.index("--output") + 1])
    out_path.write_text("version: v1alpha1\\n", encoding="utf-8")
    raise SystemExit(0)
if args[:2] == ["gen", "config"]:
    out_path = pathlib.Path(args[args.index("--output") + 1])
    out_path.write_text("context: demo\\n", encoding="utf-8")
    raise SystemExit(0)
if len(args) >= 4 and args[0] == "--talosconfig" and args[2] == "config":
    raise SystemExit(0)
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
target = args[-1]
if target.endswith("ghcr-auth.sops.yaml"):
    print("apiVersion: v1alpha1\\nkind: RegistryAuthConfig\\nname: ghcr.io\\nusername: u\\npassword: p")
else:
    print("secret: decrypted")
""",
        )

    def read_calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_render_configs_renders_patches_talosconfig_and_validates(self):
        for case_id, extra_args in (
            ("default-gitignore", []),
            ("no-gitignore-with-explicit-auth", ["--ghcr-auth-file", str(self.plain_auth), "--no-gitignore"]),
        ):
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
                if not extra_args:
                    self.assertEqual(calls[0]["tool"], "sops")
                    self.assertTrue((out_dir / ".gitignore").is_file())
                else:
                    self.assertFalse(any(c["tool"] == "sops" for c in calls))
                    self.assertFalse((out_dir / ".gitignore").exists())

                minijinja_calls = [c for c in calls if c["tool"] == "minijinja-cli"]
                self.assertEqual(len(minijinja_calls), 4)
                for call in minijinja_calls:
                    self.assertIn(f"schematicID={BASE_HARDWARE_SCHEMATIC_ID}", call["args"])
                cluster_calls = [c for c in minijinja_calls if c["args"][-3].endswith("cluster.yaml.j2")]
                self.assertEqual(len(cluster_calls), 2)
                self.assertIn("node=cp-1", cluster_calls[0]["args"])
                self.assertIn("node=wk-1", cluster_calls[1]["args"])

                talosctl_calls = [c["args"] for c in calls if c["tool"] == "talosctl"]
                self.assertEqual(len([a for a in talosctl_calls if a[:2] == ["machineconfig", "patch"]]), 2)
                self.assertTrue(
                    any(a[2:] == ["config", "endpoint", "10.0.0.11"] for a in talosctl_calls)
                )
                self.assertTrue(
                    any(a[2:] == ["config", "node", "10.0.0.11", "10.0.0.12"] for a in talosctl_calls)
                )
                validated_names = [
                    pathlib.Path(a[5]).name
                    for a in talosctl_calls
                    if a[:5] == ["validate", "--mode", "metal", "--strict", "--config"]
                ]
                self.assertEqual(validated_names, ["demo-cp-1.yaml", "demo-wk-1.yaml"])
                self.assertEqual((out_dir / "demo-cp-1.yaml").stat().st_mode & 0o777, 0o600)
                self.assertEqual((out_dir / "talosconfig").stat().st_mode & 0o777, 0o600)

    def test_render_configs_rejects_orphan_node_file_before_creating_output(self):
        (self.talos_dir / "nodes/orphan.yaml").write_text("machine: {}\n", encoding="utf-8")
        out_dir = self.root / "out-orphan"
        result = subprocess.run(
            [
                str(RENDER),
                "--talos-dir",
                str(self.talos_dir),
                "--secret-file",
                str(self.secret),
                "--ghcr-auth-file",
                str(self.plain_auth),
                "--out-dir",
                str(out_dir),
            ],
            env=_clean_env(self.bin_dir, FAKE_CALL_LOG=str(self.log)),
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("orphan.yaml", result.stderr)
        self.assertFalse(out_dir.exists())
        self.assertEqual(self.read_calls(), [])

    def test_render_configs_rejects_unencrypted_sops_markers_in_explicit_auth(self):
        bad_auth = self.root / "bad-auth.yaml"
        bad_auth.write_text(
            "apiVersion: v1alpha1\n"
            "kind: RegistryAuthConfig\n"
            "name: ghcr.io\n"
            "username: ENC[AES256_GCM,data:abc]\n"
            "password: plain\n",
            encoding="utf-8",
        )
        out_dir = self.root / "out-bad-auth"
        result = subprocess.run(
            [
                str(RENDER),
                "--talos-dir",
                str(self.talos_dir),
                "--secret-file",
                str(self.secret),
                "--ghcr-auth-file",
                str(bad_auth),
                "--out-dir",
                str(out_dir),
            ],
            env=_clean_env(self.bin_dir, FAKE_CALL_LOG=str(self.log)),
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("encrypted SOPS values", result.stderr)

    def test_talos_render_task_decrypts_secrets_and_runs_shared_pipeline(self):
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
        sops_calls = [c["args"] for c in calls if c["tool"] == "sops"]
        self.assertEqual(
            sops_calls,
            [
                ["--decrypt", str(self.talos_dir / "talsecret.sops.yaml")],
                ["--decrypt", str(self.talos_dir / "patches/global/ghcr-auth.sops.yaml")],
            ],
        )
        self.assertTrue((self.talos_dir / "clusterconfig/demo-cp-1.yaml").is_file())
        self.assertTrue((self.talos_dir / "clusterconfig/talosconfig").is_file())


class RepositoryRenderTests(unittest.TestCase):
    """Render the committed native Talos templates with the pinned tools and synthetic secrets."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = pathlib.Path(tmp.name)
        cls.talos_dir = cls.root / "talos"
        cls.talos_dir.mkdir()
        for name in (
            "cluster.yaml",
            "schematic.yaml",
            "cluster.yaml.j2",
            "controlplane.yaml.j2",
            "worker.yaml.j2",
        ):
            shutil.copy(ROOT / "talos" / name, cls.talos_dir / name)
        shutil.copytree(ROOT / "talos/nodes", cls.talos_dir / "nodes")
        cls.ghcr_auth = cls.root / "ghcr-auth.yaml"
        cls.ghcr_auth.write_text(
            "apiVersion: v1alpha1\n"
            "kind: RegistryAuthConfig\n"
            "name: ghcr.io\n"
            "username: fixture\n"
            "password: fixture\n",
            encoding="utf-8",
        )
        cls.secret = cls.root / "talsecret.yaml"
        subprocess.run(
            ["talosctl", "gen", "secrets", "--output-file", str(cls.secret)],
            text=True,
            capture_output=True,
            check=True,
        )
        cls.out_dir = cls.root / "out"
        result = cls.render(cls.out_dir)
        if result.returncode != 0:
            raise AssertionError(result.stdout + result.stderr)
        cls.nodes = {
            path.stem.removeprefix("titans-"): load_yaml_docs(path, eval_all=True)
            for path in cls.out_dir.glob("*.yaml")
        }
        cls.talosconfig = load_yaml(cls.out_dir / "talosconfig")
        cls.cluster = load_yaml(ROOT / "talos/cluster.yaml")

    @classmethod
    def render(cls, out_dir):
        return subprocess.run(
            [
                str(RENDER),
                "--talos-dir",
                str(cls.talos_dir),
                "--secret-file",
                str(cls.secret),
                "--ghcr-auth-file",
                str(cls.ghcr_auth),
                "--out-dir",
                str(out_dir),
                "--no-gitignore",
            ],
            text=True,
            capture_output=True,
        )

    def documents(self, node, kind):
        return [doc for doc in self.nodes[node] if doc.get("kind") == kind]

    def machine(self, node):
        return next(doc["machine"] for doc in self.nodes[node] if "machine" in doc)

    def cluster_doc(self, node):
        return next(doc["cluster"] for doc in self.nodes[node] if "cluster" in doc)

    def test_control_planes_read_secrets_written_before_talos_1_14_and_omit_podsecurity(self):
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
                self.assertEqual(self.documents(node, "KubeAdmissionControlConfig"), [])
                # Patching controlplane CA keys must retain CA certs too.
                self.assertTrue(self.machine(node)["ca"]["crt"])
                self.assertTrue(self.machine(node)["ca"]["key"])
                self.assertTrue(self.cluster_doc(node)["ca"]["crt"])
                self.assertTrue(self.cluster_doc(node)["ca"]["key"])
                (apiserver,) = self.documents(node, "KubeAPIServerConfig")
                self.assertEqual(apiserver["certExtraSANs"], self.cluster["certSANs"])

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

        for node, mac, address in (
            ("k8s-tethys", "58:47:ca:75:52:38", "10.100.47.48/24"),
            ("k8s-coeus", "58:47:ca:75:7a:32", "10.100.47.49/24"),
        ):
            with self.subTest(node=node):
                (alias,) = self.documents(node, "LinkAliasConfig")
                self.assertEqual(alias["name"], "ethSel0")
                self.assertIn(mac, alias["selector"]["match"])
                (link,) = self.documents(node, "LinkConfig")
                self.assertEqual((link["name"], link["addresses"]), ("ethSel0", [{"address": address}]))
                (cp_vip,) = self.documents(node, "Layer2VIPConfig")
                self.assertEqual((cp_vip["name"], cp_vip["link"]), ("10.100.47.10", "ethSel0"))

    def test_rhea_installs_onto_the_disk_with_the_ssd_wwid(self):
        install = self.machine("k8s-rhea")["install"]
        self.assertEqual(
            {key: value for key, value in install.items() if key.startswith("disk")},
            {"diskSelector": {"wwid": "naa.5002538d40fac3d2"}},
        )
        for node in ("k8s-oceanus", "k8s-tethys", "k8s-coeus", "k8s-chronos"):
            with self.subTest(node=node):
                self.assertEqual(self.machine(node)["install"]["disk"], "/dev/nvme0n1")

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

    def test_all_nodes_carry_derived_schematic_shared_docs_and_talosconfig_targets(self):
        expected_image = (
            f"factory.talos.dev/installer/{ACTIVE_SCHEMATIC_ID}:{self.cluster['talosVersion']}"
        )
        self.assertEqual(
            set(self.nodes),
            {"k8s-oceanus", "k8s-tethys", "k8s-coeus", "k8s-chronos", "k8s-rhea"},
        )
        for node in self.nodes:
            with self.subTest(node=node):
                machine = self.machine(node)
                self.assertEqual(machine["install"]["image"], expected_image)
                self.assertEqual(
                    machine["kubelet"]["image"],
                    f"ghcr.io/siderolabs/kubelet:{self.cluster['kubernetesVersion']}",
                )
                self.assertEqual(
                    machine["time"]["servers"],
                    ["time.cloudflare.com", "time.google.com", "10.100.47.100"],
                )
                self.assertEqual(
                    machine["kubelet"]["extraMounts"][0]["destination"],
                    "/var/openebs/local",
                )
                self.assertEqual(machine["nodeLabels"]["topology.kubernetes.io/region"], "main")
                self.assertEqual(machine["nodeLabels"]["topology.kubernetes.io/zone"], "b")
                self.assertEqual(machine["sysctls"].get("user.max_user_namespaces"), "11255")
                self.assertEqual(len(self.documents(node, "CRICustomizationConfig")), 1)
                self.assertEqual(len(self.documents(node, "EtcFileConfig")), 1)
                self.assertEqual(len(self.documents(node, "RegistryAuthConfig")), 1)
                self.assertEqual(len(self.documents(node, "ResolverConfig")), 1)

        ctx = self.talosconfig["contexts"]["titans"]
        self.assertEqual(ctx["endpoints"], ["10.100.47.35", "10.100.47.48", "10.100.47.49"])
        self.assertEqual(
            ctx["nodes"],
            ["10.100.47.35", "10.100.47.48", "10.100.47.49", "10.100.47.50", "10.100.47.51"],
        )
        self.assertEqual((self.out_dir / "talosconfig").stat().st_mode & 0o777, 0o600)

    def test_nodes_use_containerd_v2_cri_customization_and_spegel_registry_mirrors(self):
        expected_registries = ["docker.io", "ghcr.io", "quay.io", "registry.k8s.io"]
        expected_endpoint = [{"url": "http://127.0.0.1:30020"}]
        expected_cri_plugins = {
            "io.containerd.cri.v1.images": {
                "discard_unpacked_layers": False,
            },
            "io.containerd.cri.v1.runtime": {
                "device_ownership_from_security_context": True,
                "enable_unprivileged_ports": True,
                "enable_unprivileged_icmp": True,
            },
        }
        for node in self.nodes:
            with self.subTest(node=node):
                (cri_doc,) = self.documents(node, "CRICustomizationConfig")
                parsed_cri = tomllib.loads(cri_doc["content"])
                self.assertEqual(parsed_cri, {"plugins": expected_cri_plugins})

                mirrors = self.documents(node, "RegistryMirrorConfig")
                self.assertEqual([doc["name"] for doc in mirrors], expected_registries)
                for mirror in mirrors:
                    self.assertEqual(mirror["endpoints"], expected_endpoint)
                    self.assertFalse(mirror.get("skipFallback", False))

                (auth_doc,) = self.documents(node, "RegistryAuthConfig")
                self.assertEqual(auth_doc["name"], "ghcr.io")

        spegel_values = load_yaml(ROOT / "kubernetes/apps/kube-system/spegel/app/helm-values.yaml")
        self.assertIs(spegel_values["spegel"]["containerdMirrorAdd"], False)
        self.assertEqual(
            spegel_values["spegel"]["mirroredRegistries"],
            [f"https://{reg}" for reg in expected_registries],
        )
        self.assertEqual(spegel_values["service"]["registry"]["nodePort"], 30020)

        cilium_values = load_yaml(ROOT / "kubernetes/apps/kube-system/cilium/app/helm-values.yaml")
        self.assertIs(cilium_values["loadBalancer"]["serviceTopology"], True)

    def test_nodes_carry_watchdog_trim_scrub_kubeprism_auth_and_kubelet_hardening(self):
        for node in self.nodes:
            with self.subTest(node=node):
                watchdogs = self.documents(node, "WatchdogTimerConfig")
                self.assertEqual(len(watchdogs), 1)
                self.assertEqual(watchdogs[0]["device"], "/dev/watchdog0")
                self.assertIn(watchdogs[0]["timeout"], ("5m", "5m0s"))

                trims = self.documents(node, "FilesystemTrimConfig")
                self.assertEqual(len(trims), 1)
                self.assertEqual(trims[0]["interval"], "168h0m0s")

                scrubs = self.documents(node, "FilesystemScrubConfig")
                self.assertEqual(len(scrubs), 1)
                self.assertEqual(scrubs[0]["interval"], "168h0m0s")

                kubeprisms = self.documents(node, "KubePrismConfig")
                self.assertEqual(len(kubeprisms), 1)
                self.assertEqual(kubeprisms[0]["port"], 7445)
                self.assertNotIn("kubePrism", self.machine(node).get("features", {}))

                kubelet = self.machine(node)["kubelet"]
                self.assertIs(kubelet["defaultRuntimeSeccompProfileEnabled"], True)
                extra = kubelet["extraConfig"]
                self.assertEqual(extra["crashLoopBackOff"], {"maxContainerRestartPeriod": "60s"})
                self.assertEqual(extra["maxParallelImagePulls"], 3)
                self.assertIs(extra["serializeImagePulls"], False)
                self.assertEqual(extra["imageGCHighThresholdPercent"], 55)
                self.assertEqual(extra["imageGCLowThresholdPercent"], 50)
                self.assertEqual(extra["imageMinimumGCAge"], "2m")
                self.assertEqual(
                    extra["kubeReserved"],
                    {"cpu": "250m", "memory": "512Mi", "ephemeral-storage": "1Gi"},
                )
                self.assertEqual(
                    extra["systemReserved"],
                    {"cpu": "250m", "memory": "512Mi", "ephemeral-storage": "1Gi", "pid": "100"},
                )

        for cp_node in ("k8s-oceanus", "k8s-tethys", "k8s-coeus"):
            with self.subTest(controlplane=cp_node):
                (auth,) = self.documents(cp_node, "KubeAuthenticationConfig")
                self.assertEqual(
                    auth["configuration"],
                    {
                        "anonymous": {
                            "conditions": [
                                {"path": "/livez"},
                                {"path": "/readyz"},
                                {"path": "/healthz"},
                            ],
                            "enabled": True,
                        },
                        "jwt": [],
                    },
                )

    def test_nodes_ship_talos_service_and_kmsg_logs_to_local_relay(self):
        for node in self.nodes:
            with self.subTest(node=node):
                self.assertEqual(
                    self.machine(node)["logging"],
                    {
                        "destinations": [
                            {
                                "endpoint": "tcp://127.0.0.1:6050/",
                                "format": "json_lines",
                                "extraTags": {"node": node},
                            }
                        ]
                    },
                )
                (kmsg,) = self.documents(node, "KmsgLogConfig")
                self.assertEqual(kmsg["name"], "talos-logs-relay")
                self.assertEqual(kmsg["url"], "tcp://127.0.0.1:6050/")
                # KmsgLogConfig.extraTags was added in Talos v1.15; v1.14.9 nodes reject unknown keys.
                self.assertNotIn("extraTags", kmsg)

    def test_control_planes_allow_etcd_backup_role_for_system_upgrade_only(self):
        for cp_node in ("k8s-oceanus", "k8s-tethys", "k8s-coeus"):
            with self.subTest(controlplane=cp_node):
                api_access = self.machine(cp_node)["features"]["kubernetesTalosAPIAccess"]
                self.assertEqual(
                    api_access,
                    {
                        "enabled": True,
                        "allowedRoles": ["os:admin", "os:operator", "os:etcd:backup"],
                        "allowedKubernetesNamespaces": ["system-upgrade"],
                    },
                )

    def test_unknown_cluster_key_fails_before_rendering(self):
        cluster_file = self.talos_dir / "cluster.yaml"
        original = cluster_file.read_text(encoding="utf-8")
        self.addCleanup(cluster_file.write_text, original, encoding="utf-8")
        cluster_file.write_text(
            original.replace("  role: worker\n", "  role: worker\n  unsupportedSetting: {}\n", 1),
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
        (self.talos_dir / "cluster.yaml").write_text("talosVersion: v1.14.0\n", encoding="utf-8")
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

    def run_task(
        self,
        task_name: str,
        *,
        config: pathlib.Path,
        talosconfig: pathlib.Path,
        server_tag: str = "v1.14.0",
        extra_args: list[str] | None = None,
    ):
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
