#!/usr/bin/env python3
"""Fail-closed contract regressions for Bazarr's retained originals."""
import copy
import contextlib
import io
import socket
import json
from pathlib import Path
import runpy
import unittest

from lib.test_helpers import REPO_ROOT as ROOT

SCRIPT = ROOT / "scripts/kopiur-bazarr-original.py"
M = runpy.run_path(str(SCRIPT))


class OriginalTests(unittest.TestCase):
    def test_completed_receipt_survives_disconnected_private_peer(self):
        receipt = {"format": "synthetic-unit-receipt", "verified": True}
        writer, reader = socket.socketpair()
        reader.close()
        output = io.StringIO()
        with writer, contextlib.redirect_stdout(output), self.assertRaises(BrokenPipeError):
            M["deliver_receipt"](writer, receipt)
        self.assertEqual(json.loads(output.getvalue()), receipt)

    def test_completed_receipt_delivered_unchanged(self):
        receipt = {"format": "synthetic-unit-receipt", "verified": True}
        writer, reader = socket.socketpair()
        output = io.StringIO()
        with writer, reader, contextlib.redirect_stdout(output):
            M["deliver_receipt"](writer, receipt)
            self.assertEqual(json.loads(reader.recv(4096)), receipt)
        self.assertEqual(json.loads(output.getvalue()), receipt)

    def fields(self):
        return {"NAS_RCLONE_CONFIG": "[mnemosyne]\ntype=smb\nhost=10.100.47.100\nuser=kp-bazarr\npass=synthetic\ndomain=WORKGROUP\n",
                "NAS_KOPIA_PASSWORD": "synthetic-nas", "R2_KOPIA_PASSWORD": "synthetic-r2",
                "R2_ACCESS_KEY_ID": "synthetic-id", "R2_SECRET_ACCESS_KEY": "synthetic-secret",
                "R2_BUCKET": "kopiur-bazarr"}

    def results(self):
        proof = {"bundle_checksums_sha256": "a" * 64, "metadata": ["format=2"],
                 "table_counts": {"bazarr": {"table_shows": 1}},
                 "table_fingerprints": {"bazarr": {"table_shows": "b" * 32}},
                 "api": {"series": {"total": 1, "representative_record_equal": True}},
                 "paired_filetree_bytes_equal": 2, "native_restore": True,
                 "restored_app_ping": True, "network": "none-shared-namespace"}
        return {k: copy.deepcopy(proof) for k in ("nas", "r2")}

    def test_only_existing_dedicated_bazarr_destinations(self):
        M["validate_fields"](self.fields())
        for key, value in (("R2_BUCKET", "other-bucket"), ("R2_ACCESS_KEY_ID", ""), ("EXTRA", "admin")):
            fields = self.fields()
            fields[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                M["validate_fields"](fields)
        for before, after in (("kp-bazarr", "administrator"), ("10.100.47.100", "192.0.2.1"),
                              ("[mnemosyne]", "[unrelated]")):
            fields = self.fields()
            fields["NAS_RCLONE_CONFIG"] = fields["NAS_RCLONE_CONFIG"].replace(before, after)
            with self.subTest(after=after), self.assertRaises(ValueError):
                M["validate_fields"](fields)

    def test_independent_originals_require_identical_files_and_native_content(self):
        M["compare_results"](self.results())
        for key in ("bundle_checksums_sha256", "metadata", "table_counts", "table_fingerprints",
                    "api", "paired_filetree_bytes_equal"):
            results = self.results()
            results["r2"][key] = "different"
            with self.subTest(key=key), self.assertRaises(ValueError):
                M["compare_results"](results)

    def test_each_original_requires_native_boot_files_and_network_isolation(self):
        for key in ("native_restore", "restored_app_ping", "paired_filetree_bytes_equal", "network"):
            results = self.results()
            results["nas"][key] = results["r2"][key] = False
            with self.subTest(key=key), self.assertRaises(ValueError):
                M["compare_results"](results)

    def test_readonly_retained_ids_no_new_capture_or_pruning(self):
        self.assertEqual(M["ORIGINALS"], {"nas": "9a623d4c77684a42b970984ce9df7076",
                                        "r2": "c889e51bdf7ce94ee2f6b555e546842d"})
        text = SCRIPT.read_text()
        self.assertIn(" --readonly >/dev/null", text)
        self.assertNotIn("snapshot create", text)
        self.assertNotIn("rclone purge", text)
        self.assertNotIn("repository create", text)
        self.assertLess(text.index('containers.remove(name)'), text.index('NATIVE["restore_pvc"]'))
        self.assertIn('"media_dependency_qualified": False', text)
        self.assertIn('"legacy_retirement_authorized": False', text)

    def test_config_parser_never_echoes_secret_payload(self):
        import traceback
        fields = self.fields()
        fields["NAS_RCLONE_CONFIG"] = "SECRET_CANARY_WITHOUT_SECTION"
        try:
            M["validate_fields"](fields)
        except ValueError:
            output = traceback.format_exc()
        else:
            self.fail("malformed config accepted")
        self.assertNotIn("SECRET_CANARY", output)
        self.assertIn("invalid NAS configuration", output)

    def test_wrong_record_content_does_not_count_as_equality(self):
        check = M["NATIVE"]["validate_bazarr_api"]
        response = {"total": 1, "data": [{"sonarrSeriesId": 7, "title": "synthetic", "path": "/fixture"}]}
        native = lambda query: json.dumps({"title": "synthetic", "path": "/fixture"})
        self.assertTrue(check(response, 1, "table_shows", "sonarrSeriesId", native)["representative_record_equal"])
        for field in ("title", "path"):
            altered = copy.deepcopy(response)
            altered["data"][0][field] = "wrong"
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "record differs"):
                check(altered, 1, "table_shows", "sonarrSeriesId", native)
        with self.assertRaises(ValueError):
            check(response, 2, "table_shows", "sonarrSeriesId", native)
        with self.assertRaises(ValueError):
            check(response, 1, "table_shows", "sonarrSeriesId", lambda query: "")

    def test_complete_transfer_uses_large_copy_blocks_without_changing_bytes(self):
        import tarfile
        import tempfile
        from unittest import mock
        names = ["COMPLETE", "current", "current/SHA256SUMS"]
        names += ["current/" + n for n in ("bazarr.dump", "bazarr.toc", "application-config",
                                            "application-state.tar", "filetree.sha256", "metadata")]
        payload = b"x" * (2 * 1024 * 1024 + 7)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "complete.tar"
            with tarfile.open(archive, "w") as bundle:
                for name in names:
                    member = tarfile.TarInfo(".kopiur-postgres/" + name)
                    data = payload if name.endswith("application-state.tar") else b"x"
                    if name == "current":
                        member.type = tarfile.DIRTYPE
                    else:
                        member.size = len(data)
                    bundle.addfile(member, io.BytesIO(data) if member.isfile() else None)
            with mock.patch.object(tarfile, "copyfileobj", wraps=getattr(tarfile, "copyfileobj")) as copied:
                M["extract_original"](archive, root / "restored")
            self.assertTrue(copied.call_args_list)
            self.assertTrue(all(call.args[4] == 1024 * 1024
                                for call in copied.call_args_list))
            self.assertEqual((root / "restored/.kopiur-postgres/current/application-state.tar").read_bytes(), payload)

    def test_tmpfs_transfer_has_an_exact_safe_inventory(self):
        import io
        import tarfile
        import tempfile
        names = [".kopiur-postgres/COMPLETE", ".kopiur-postgres/current", ".kopiur-postgres/current/SHA256SUMS"]
        names += [".kopiur-postgres/current/" + n for n in ("bazarr.dump", "bazarr.toc", "application-config", "application-state.tar", "filetree.sha256", "metadata")]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "transfer.tar"
            for bad in (None, "../escape", ".kopiur-postgres/current", "link"):
                with tarfile.open(archive, "w") as bundle:
                    for name in names + ([bad] if bad else []):
                        member = tarfile.TarInfo(name)
                        if name == ".kopiur-postgres/current":
                            member.type = tarfile.DIRTYPE
                        elif name == "link":
                            member.type = tarfile.SYMTYPE
                            member.linkname = "/etc/passwd"
                        else:
                            member.size = 1
                        bundle.addfile(member, io.BytesIO(b"x") if member.isfile() else None)
                if bad:
                    with self.subTest(bad=bad), self.assertRaises(ValueError):
                        M["extract_original"](archive, root / "restored")
                else:
                    M["extract_original"](archive, root / "restored")
                    self.assertEqual((root / "restored/.kopiur-postgres/COMPLETE").read_bytes(), b"x")

    def test_native_recovery_compares_representative_application_records(self):
        scenarios = (ROOT / "scripts/lib/kopiur_postgres/scenarios.py").read_text()
        validators = (ROOT / "scripts/lib/kopiur_postgres/validators.py").read_text()
        self.assertIn('"table_fingerprints": fingerprints', scenarios)
        self.assertIn('response["total"] != expected', validators)
        self.assertIn('restored API record differs from native data', validators)
        self.assertIn('target_info["HostConfig"]["NetworkMode"] != "none"', scenarios)

    def test_whisparr_original_reader_budget_is_scoped_and_bounded(self):
        text = SCRIPT.read_text()
        workflow = (ROOT / ".github/workflows/recovery-verify.yaml").read_text()
        self.assertIn('reader_timeout = 1800 if app == "whisparr" else 900', text)
        self.assertIn('transfer_timeout = reader_timeout if app == "whisparr" else 300', text)
        self.assertIn('str(reader_timeout + transfer_timeout + 600) if app == "whisparr" else "1800"', text)
        self.assertIn("stdin=body.encode(), check=False, timeout=reader_timeout)", text)
        self.assertIn("inputs.suite == 'postgres-whisparr-original' && 75 || 45", workflow)
        self.assertIn("--readonly >/dev/null", text)

    def test_transfer_and_restorer_lifetime_use_the_effective_scoped_budget(self):
        import tempfile
        from types import SimpleNamespace
        from unittest import mock

        for app in ("bazarr", "radarr", "sonarr", "whisparr"):
            calls = []
            transfer = {}

            def run(*args, **kwargs):
                calls.append(args)
                if args[:3] == ("docker", "container", "inspect"):
                    nonce = args[-1].split("-")[-2]
                    payload = json.dumps([{"Config": {"Labels": {"k8s92.bazarr": nonce}}}]).encode()
                    return SimpleNamespace(returncode=0, stdout=payload, stderr=b"")
                if args[:3] == ("docker", "volume", "inspect"):
                    nonce = args[-1].rsplit("-", 1)[-1]
                    payload = json.dumps([{"Labels": {"k8s92.bazarr": nonce}}]).encode()
                    return SimpleNamespace(returncode=0, stdout=payload, stderr=b"")
                return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

            def at_transfer(*args, **kwargs):
                transfer.update(kwargs)
                raise RuntimeError("stopped at transfer boundary")

            scope = M["qualify"].__globals__
            with self.subTest(app=app), tempfile.TemporaryDirectory() as temporary, \
                    mock.patch.dict(scope["os"].environ, {"RUNNER_TEMP": temporary}), \
                    mock.patch.dict(scope, {"validate_fields": lambda fields, app: None,
                                           "originals_for": lambda app: {"nas": "a" * 32, "r2": "b" * 32},
                                           "run": run}), \
                    mock.patch.object(scope["subprocess"], "run", side_effect=at_transfer):
                with self.assertRaisesRegex(RuntimeError, "stopped at transfer boundary"):
                    M["qualify"](self.fields(), app)
                self.assertEqual(transfer["timeout"], 1800 if app == "whisparr" else 300)
                restorer = next(args for args in calls if args[:3] == ("docker", "run", "-d"))
                self.assertEqual(restorer[-1], "4200" if app == "whisparr" else "1800")
                self.assertTrue(any(args[:3] == ("docker", "rm", "-fv") for args in calls))

    def test_whisparr_exact_distinct_ids_and_reviewed_optional_originals(self):
        from unittest import mock
        with mock.patch.dict(M["os"].environ, {"ORIGINAL_NAS_SNAPSHOT": "a" * 32, "ORIGINAL_R2_SNAPSHOT": "b" * 32}):
            self.assertEqual(M["originals_for"]("whisparr"), {"nas": "a" * 32, "r2": "b" * 32})
            self.assertEqual(M["originals_for"]("bazarr"), {"nas": "a" * 32, "r2": "b" * 32})
            for value in ("", "b" * 31, "B" * 32, "a" * 32, "../escape"):
                with mock.patch.dict(M["os"].environ, {"ORIGINAL_R2_SNAPSHOT": value}), self.assertRaises(ValueError):
                    M["originals_for"]("whisparr")
        fields = self.fields()
        fields["R2_BUCKET"] = "kopiur-whisparr"
        fields["NAS_RCLONE_CONFIG"] = fields["NAS_RCLONE_CONFIG"].replace("kp-bazarr", "kp-whisparr")
        M["validate_fields"](fields, "whisparr")
        with self.assertRaises(ValueError):
            M["validate_fields"](self.fields(), "whisparr")

    def test_whisparr_transfer_requires_both_databases_and_no_other_members(self):
        import io
        import tarfile
        import tempfile
        names = [".kopiur-postgres/COMPLETE", ".kopiur-postgres/current", ".kopiur-postgres/current/SHA256SUMS"]
        names += [".kopiur-postgres/current/" + name for name in (
            "whisparrv3_main.dump", "whisparrv3_main.toc", "whisparrv3_logs.dump", "whisparrv3_logs.toc",
            "application-config", "application-state.tar", "filetree.sha256", "metadata")]
        databases = ["whisparrv3_main", "whisparrv3_logs"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "transfer.tar"
            for members in (names, names[:-1], names + ["unrelated.dump"]):
                with tarfile.open(archive, "w") as bundle:
                    for name in members:
                        member = tarfile.TarInfo(name)
                        if name == ".kopiur-postgres/current":
                            member.type = tarfile.DIRTYPE
                        else:
                            member.size = 1
                        bundle.addfile(member, io.BytesIO(b"x") if member.isfile() else None)
                if members == names:
                    M["extract_original"](archive, root / "restored", database=databases)
                else:
                    with self.assertRaises(ValueError):
                        M["extract_original"](archive, root / "restored", database=databases)
            with self.assertRaises(ValueError):
                M["extract_original"](archive, root / "restored", database=["whisparrv3_main"])

    def test_stage_timings_do_not_print_arguments_results_or_exception_text(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        for fails in (False, True):
            def operation(secret):
                if fails:
                    raise ValueError(secret)
                return secret
            output = io.StringIO()
            with self.subTest(fails=fails), redirect_stdout(output), \
                    mock.patch.object(M["time"], "monotonic", side_effect=[10, 12.5]):
                if fails:
                    with self.assertRaises(ValueError):
                        M["original_stage"]("nas", "native-restore", operation, "SECRET_CANARY")
                else:
                    self.assertEqual(M["original_stage"]("nas", "native-restore", operation, "SECRET_CANARY"),
                                     "SECRET_CANARY")
            self.assertNotIn("SECRET_CANARY", output.getvalue())
            records = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual(records[0]["state"], "started")
            self.assertEqual(records[1]["state"], "failed" if fails else "completed")
            self.assertEqual(records[1]["elapsed_seconds"], 2.5)

    def test_nonzero_restore_and_export_are_reported_failed_without_output(self):
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        for stage in ("native-restore", "archive-export"):
            result = SimpleNamespace(returncode=1, stdout=b"SECRET_CANARY", stderr=b"SECRET_CANARY")
            output = io.StringIO()
            with self.subTest(stage=stage), redirect_stdout(output):
                self.assertIs(M["original_stage"]("nas", stage, lambda: result), result)
            self.assertNotIn("SECRET_CANARY", output.getvalue())
            self.assertEqual(json.loads(output.getvalue().splitlines()[-1])["state"], "failed")

    def test_native_progress_reports_validation_entry_not_false_success(self):
        import tempfile
        stages = []
        with tempfile.TemporaryDirectory() as temporary, self.assertRaises(FileNotFoundError):
            M["NATIVE"]["restore_pvc"](Path(temporary), "whisparr", observe=stages.append)
        self.assertEqual(stages, ["bundle-validation"])

    def test_original_suite_retains_trusted_dispatch_boundary(self):
        text = (ROOT / ".github/workflows/recovery-verify.yaml").read_text()
        self.assertIn('postgres-bazarr-original|postgres-radarr', text)
        self.assertIn("github.ref == 'refs/heads/main'", text)
        self.assertIn('persist-credentials: false', text)
        self.assertIn('QUALIFICATION_COMMIT: ${{ inputs.commit }}', text)
        self.assertIn('"arrs/${app%-original}"', text)
        self.assertNotIn('upload-artifact', text)
        self.assertNotIn('pull_request:', text)

    def test_deliver_receipt_resets_socket_timeout_before_sendall(self):
        receipt = {"format": "synthetic-unit-receipt", "verified": True}
        writer, reader = socket.socketpair()
        output = io.StringIO()
        with writer, reader, contextlib.redirect_stdout(output):
            writer.settimeout(0.01)
            M["deliver_receipt"](writer, receipt)
            self.assertEqual(writer.gettimeout(), 30.0)
            self.assertEqual(json.loads(reader.recv(4096)), receipt)

    def test_qualify_cleanup_ignores_missing_container_removes_tools_and_preserves_root_error(self):
        import tempfile
        from types import SimpleNamespace
        from unittest import mock

        calls = []

        def fake_run(*args, **kwargs):
            calls.append(args)
            if args[:3] == ("docker", "run", "-d"):
                raise RuntimeError("root docker run failure")
            if args[:3] == ("docker", "container", "inspect") or args[:2] == ("docker", "inspect"):
                if kwargs.get("check", True):
                    raise RuntimeError("inspect failed on missing container")
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"Error: No such container: missing")
            if args[:3] == ("docker", "volume", "inspect"):
                nonce = args[-1].rsplit("-", 1)[-1]
                payload = json.dumps([{"Labels": {"k8s92.bazarr": nonce}}]).encode()
                return SimpleNamespace(returncode=0, stdout=payload, stderr=b"")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        scope = M["qualify"].__globals__
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.dict(scope["os"].environ, {"RUNNER_TEMP": temporary}), \
                mock.patch.dict(scope, {"validate_fields": lambda fields, app: None,
                                       "originals_for": lambda app: {"nas": "a" * 32, "r2": "b" * 32},
                                       "run": fake_run}):
            with self.assertRaisesRegex(RuntimeError, "root docker run failure"):
                M["qualify"](self.fields(), "bazarr")
        self.assertTrue(any(args[:3] == ("docker", "volume", "rm") for args in calls))

    def test_main_uses_unique_socket_dir_even_with_stale_channel_path(self):
        import tempfile
        import threading
        from unittest import mock

        scope = M["main"].__globals__
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            stale = Path(temporary) / "k8s92-bazarr-original-channel"
            stale.mkdir(mode=0o700)
            ready_event = threading.Event()
            announced = {}
            received = {}
            orig_print = print

            def capture_print(*args, **kwargs):
                line = " ".join(str(a) for a in args)
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    return
                if payload.get("bazarr_original_channel_ready"):
                    announced.update(payload)
                    ready_event.set()

            def client():
                if not ready_event.wait(timeout=5) or "socket" not in announced:
                    return
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(5)
                    sock.connect(announced["socket"])
                    sock.sendall(json.dumps({"hello": "world"}).encode())
                    sock.shutdown(socket.SHUT_WR)
                    received["data"] = json.loads(sock.recv(4096))

            worker = threading.Thread(target=client)
            worker.start()
            try:
                with mock.patch.dict(scope["os"].environ, {
                    "RUNNER_NAME": "arc-test",
                    "RUNNER_TEMP": temporary,
                    "QUALIFICATION_COMMIT": "a" * 40,
                }), \
                     mock.patch.object(scope["sys"], "platform", "linux"), \
                     mock.patch.object(scope["sys"], "argv", ["kopiur-bazarr-original.py", "--serve"]), \
                     mock.patch.object(scope["signal"], "signal"), \
                     mock.patch.dict(scope, {
                         "run": lambda *a, **k: None,
                         "qualify": lambda data, app: {"app": app, "ok": True},
                         "print": capture_print,
                     }):
                    M["main"]()
            finally:
                ready_event.set()
                worker.join(timeout=5)
                _ = orig_print
            self.assertFalse(worker.is_alive())
            self.assertEqual(received.get("data"), {"app": "bazarr", "ok": True})
            self.assertNotEqual(Path(announced["socket"]).parent, stale)
            self.assertFalse(Path(announced["socket"]).parent.exists())


if __name__ == "__main__":
    unittest.main()
