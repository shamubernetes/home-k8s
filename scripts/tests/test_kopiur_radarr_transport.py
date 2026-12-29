import os
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib.test_helpers import REPO_ROOT as ROOT

SCRIPT = ROOT / "scripts/kopiur-identity-transport.py"
M = runpy.run_path(str(SCRIPT))


class TransportTests(unittest.TestCase):
    def fields(self, app="radarr"):
        return {
            "NAS_RCLONE_CONFIG": f"[mnemosyne]\ntype=smb\nhost=10.100.47.100\nuser=kp-{app}\npass=synthetic\ndomain=WORKGROUP\n",
            "NAS_KOPIA_PASSWORD": "synthetic",
            "NAS_USERNAME": f"kp-{app}",
            "NAS_SHARE": f"kopiur-{app}",
            "R2_KOPIA_PASSWORD": "synthetic",
            "R2_ACCESS_KEY_ID": "synthetic",
            "R2_SECRET_ACCESS_KEY": "synthetic",
            "R2_BUCKET": f"kopiur-{app}",
        }

    def test_app_flag_supports_radarr_and_grimmory(self):
        self.assertEqual(M["parse_args"](["--serve"]).app, "grimmory")
        self.assertEqual(M["parse_args"](["--app", "grimmory", "--serve"]).app, "grimmory")
        self.assertEqual(M["parse_args"](["--app", "radarr", "--serve"]).app, "radarr")
        with self.assertRaises(SystemExit):
            M["parse_args"](["--app", "bazarr", "--serve"])

    def test_only_selected_app_is_allowed(self):
        with self.assertRaises(AssertionError):
            M["exercise_payload"]({"app": "bazarr", "fields": self.fields("bazarr")}, allowed_apps={"radarr"})
        with self.assertRaises(AssertionError):
            M["exercise_payload"]({"app": "grimmory", "fields": self.fields("grimmory")}, allowed_apps={"radarr"})

    def test_rejects_other_bucket_before_any_docker_call(self):
        fields = self.fields("radarr")
        fields["R2_BUCKET"] = "kopiur-bazarr"
        with self.assertRaises(AssertionError):
            M["exercise_payload"]({"app": "radarr", "fields": fields}, allowed_apps={"radarr"})

    def test_malformed_config_error_never_exposes_input(self):
        fields = self.fields("radarr")
        fields["NAS_RCLONE_CONFIG"] = "sensitive-invalid-config"
        with self.assertRaises(ValueError) as caught:
            M["exercise_payload"]({"app": "radarr", "fields": fields}, allowed_apps={"radarr"})
        self.assertNotIn("sensitive", str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)

    def test_extra_credential_is_rejected(self):
        fields = self.fields("radarr")
        fields["OTHER_PASSWORD"] = "synthetic"
        with self.assertRaises(ValueError):
            M["exercise_payload"]({"app": "radarr", "fields": fields}, allowed_apps={"radarr"})

    def test_r2_account_id_is_env_configurable_and_not_hardcoded(self):
        source = SCRIPT.read_text()
        self.assertNotIn("0834f4848c703f1fcf5b524bdf5f1722", source)
        self.assertNotIn("0834f4848c703f1fcf5b524bdf5f1722", (ROOT / "scripts/lib/kopiur_docker.py").read_text())
        kd = M["kopiur_docker"]
        with patch.dict(os.environ, {"KOPIUR_R2_ACCOUNT_ID": "a" * 32}, clear=False):
            self.assertEqual(kd.r2_account_id(), "a" * 32)
        with patch.dict(os.environ, {"KOPIUR_R2_ACCOUNT_ID": "", "KOPIUR_R2_ENDPOINT": "b" * 32 + ".r2.cloudflarestorage.com"}, clear=False):
            self.assertEqual(kd.r2_account_id(), "b" * 32)
        with patch.dict(os.environ, {"KOPIUR_R2_ACCOUNT_ID": "not-valid"}, clear=False):
            with self.assertRaises(ValueError):
                kd.r2_account_id()

    def test_cleanup_is_scoped_and_verified(self):
        drill = M["Drill"]("radarr", self.fields("radarr"))
        self.assertRegex(drill.path, r"^identity-fixtures/run7-[0-9a-f]{32}$")
        source = SCRIPT.read_text()
        self.assertIn('"owned_fixture_repositories_removed": True', source)
        self.assertIn('self.path + "/" not in listing.stdout.decode().splitlines()', source)
        self.assertIn('"producer_removed_before_restore": True', source)
        self.assertIn('"wrong_encryption_password_denied": True', source)
        self.assertNotIn("--privileged", source)
        self.assertNotIn("cgroup", source)

    def test_interruption_runs_bounded_drill_cleanup(self):
        globals_ = M["exercise_payload"].__globals__
        drill = M["Drill"]("radarr", self.fields("radarr"))
        with patch.object(M["signal"], "signal") as signals, \
             patch.dict(globals_, {"run": lambda *a, **k: None, "Drill": lambda *a: drill}), \
             patch.object(drill, "exercise", side_effect=lambda kind: M["interrupted"](15, None)), \
             patch.object(drill, "cleanup") as cleanup:
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                M["exercise_payload"]({"app": "radarr", "fields": self.fields("radarr")}, allowed_apps={"radarr"})
            cleanup.assert_called_once_with()
            self.assertEqual(signals.call_count, 2)
        source = SCRIPT.read_text()
        self.assertLess(source.index("signal.signal(signal.SIGTERM, interrupted)"), source.index("serve_main(args.app"))

    def test_normal_cleanup_ignores_signals_and_checks_both_backends(self):
        drill = M["Drill"]("radarr", self.fields("radarr"))
        with patch.object(M["signal"], "signal") as signals, \
             patch.object(drill, "start", return_value="owned"), \
             patch.object(drill, "exec", return_value=SimpleNamespace(stdout=b"")) as execute:
            drill.cleanup()
            self.assertEqual(signals.call_count, 2)
            self.assertEqual(execute.call_count, 4)
            self.assertIn("mnemosyne:kopiur-radarr", execute.call_args_list[0].args[1])
            self.assertIn("r2:kopiur-radarr", execute.call_args_list[2].args[1])

    def test_interrupted_volume_creation_is_cleaned(self):
        globals_ = M["main"].__globals__
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[:3] == ["docker", "volume", "create"]:
                M["interrupted"](15, None)
            if args[:3] == ["docker", "volume", "inspect"]:
                nonce = globals_["TOOLS"].rsplit("-", 1)[1]
                return SimpleNamespace(returncode=0, stdout=nonce.encode(), stderr=b"")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as temporary, \
             patch.dict(M["os"].environ, {"RUNNER_NAME": "owned", "RUNNER_TEMP": temporary}), \
             patch.object(M["sys"], "platform", "linux"), \
             patch.object(M["signal"], "signal"), \
             patch.dict(globals_, {"run": fake_run}):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                M["main"](["--app", "radarr", "--serve"])
            self.assertFalse((Path(temporary) / "k8s92-radarr-transport-channel").exists())
            self.assertTrue(any(args[:3] == ["docker", "volume", "rm"] for args in calls))

    def test_dispatch_stays_on_trusted_main(self):
        source = (ROOT / ".github/workflows/recovery-verify.yaml").read_text()
        self.assertIn("github.ref == 'refs/heads/main'", source)
        self.assertIn("persist-credentials: false", source)
        self.assertIn("inputs.suite == 'radarr-transport'", source)
        self.assertIn("scripts/kopiur-identity-transport.py --app radarr --serve", source)
        self.assertIn("KUBECONFIG: /dev/null", source)


if __name__ == "__main__":
    unittest.main()
