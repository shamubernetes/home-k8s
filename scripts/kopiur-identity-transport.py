#!/usr/bin/env python3
"""Run only on the assigned ARC runner. Credentials arrive via stdin, never argv.

Create tiny isolated encrypted repositories in each owned real backend, destroy
producer containers, restore in fresh containers, then delete only the UUID-owned
synthetic repositories. No production captures, policies or retained points change.
"""
import argparse
import configparser
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import time
import uuid

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
TESTS_DIR = Path(__file__).resolve().parent / "tests"
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.lib import kopiur_docker

IMAGE = "ghcr.io/home-operations/kopiur-mover@sha256:49d3c4cb6fce429bad8ec9f694f1f8bb5d00b791654d79429928e95db54f4b22"
TOOL_IMAGE = "docker.io/library/busybox:1.37.0-musl@sha256:5cec3fc171c87218698e85a52af7087de727372aae264a787b8112901a5b0092"
TOOLS = ""
ACCOUNT = kopiur_docker.r2_account_id()
SUPPORTED_APPS = frozenset({"grimmory", "radarr", "atproto-pds"})
APPS = {"grimmory"}


def run(args, *, stdin=None, check=True, timeout=180.0):
    def _on_error(result):
        raise RuntimeError("isolated identity command failed with exit " + str(result.returncode))

    return kopiur_docker.run_command(
        args,
        stdin=stdin,
        check=check,
        timeout=timeout,
        on_error=_on_error,
        runner=subprocess.run,
    )


def interrupted(signum, frame):
    # Ignore repeated termination while bounded cleanup removes owned resources.
    kopiur_docker.ignore_termination_signals(signal)
    raise RuntimeError("identity drill interrupted by signal " + str(signum))


class Drill:
    def __init__(self, app, fields):
        self.app, self.fields = app, fields
        self.nonce = uuid.uuid4().hex
        self.path = "identity-fixtures/run7-" + self.nonce
        self.containers = []
        self.bytes = secrets.token_bytes(4096)
        self.stage = "initial"
        self.deadline = time.monotonic() + 180

    def run(self, args, *, stdin=None, check=True, timeout=180):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("identity request exceeded absolute deadline")
        return run(args, stdin=stdin, check=check, timeout=min(timeout, remaining))

    def start(self):
        name = "k8s92-identity-" + self.nonce + "-" + str(len(self.containers))
        self.containers.append(name)
        self.run(["docker", "run", "-d", "--name", name, "--label", "k8s92.identity=" + self.nonce,
             "--user", "568:568", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--read-only", "--memory", "256m", "--cpus", "0.5", "--tmpfs",
             "/tmp:rw,nosuid,size=16m,mode=1777", "--tmpfs",
             "/work:rw,nosuid,size=192m,uid=568,gid=568,mode=0700",
             "--mount", "type=volume,src=" + TOOLS + ",dst=/tools,readonly,volume-nocopy",
             "--entrypoint", "/tools/busybox", IMAGE, "sh", "-c", "/tools/sleep 900"])
        return name

    def exec(self, container, body, *, password=None, check=True):
        f = self.fields
        config = f["NAS_RCLONE_CONFIG"] + ("\n[r2]\ntype = s3\nprovider = Cloudflare\n"
            "access_key_id = " + f["R2_ACCESS_KEY_ID"] + "\nsecret_access_key = " + f["R2_SECRET_ACCESS_KEY"] +
            "\nendpoint = https://" + ACCOUNT + ".r2.cloudflarestorage.com\nregion = auto\n")
        values = {"HOME": "/work", "KOPIA_PASSWORD": password or f["NAS_KOPIA_PASSWORD"],
                  "AWS_ACCESS_KEY_ID": f["R2_ACCESS_KEY_ID"], "AWS_SECRET_ACCESS_KEY": f["R2_SECRET_ACCESS_KEY"],
                  "RCLONE_CONFIG": "/work/rclone.conf"}
        values["TMPDIR"] = "/work/tmp"
        values["KOPIA_CONFIG_PATH"] = "/work/repository.config"
        values["KOPIA_LOG_DIR"] = "/work/log"
        values["KOPIA_CACHE_DIRECTORY"] = "/work/cache"
        values["KOPIA_CHECK_FOR_UPDATES"] = "false"
        values["PATH"] = "/tools:/usr/local/bin:/usr/bin:/bin"
        prefix = "set -eu\numask 077\n" + "\n".join("export " + k + "=" + shlex.quote(v) for k, v in values.items())
        prefix += "\nmkdir -p /work/tmp\n"
        prefix += "\nprintf '%s' " + shlex.quote(config) + " > /work/rclone.conf\n"
        prefix += "k() { kopia \"$@\"; }\n"
        result = self.run(["docker", "exec", "-i", container, "/tools/busybox", "sh", "-s"],
                          stdin=(prefix + body).encode(), check=False)
        if check and result.returncode:
            message = result.stderr.decode(errors="replace").lower()
            codes = [code for code in ("unknown long flag", "required flag", "accessdenied",
                     "access_denied", "logon_failure", "invalid repository password",
                     "no such file or directory", "connection refused", "unable to decrypt",
                     "operation not permitted", "permission denied", "read-only file system",
                     "device or resource busy", "already exists", "not empty",
                     "error creating directory", "error creating file", "error setting attributes",
                     "could not change owner", "could not change permissions", "could not change mod time",
                     "unable to get snapshot root", "unable to open snapshot", "unable to create output",
                     "invalid object", "invalid snapshot", "context deadline exceeded", "out of memory")
                     if code in message]
            flags = sorted(set(re.findall(r"--[a-z][a-z0-9-]{0,60}", message)))
            raise RuntimeError("identity stage " + self.stage + " failed: " +
                               json.dumps({"exit": result.returncode, "categories": codes, "flags": flags}))
        return result

    def remove(self, name, *, missing_ok=False):
        present = kopiur_docker.inspect_owned(
            "container",
            name,
            "k8s92.identity",
            self.nonce,
            docker_fn=lambda *a, check=True: self.run(["docker", *a], check=check),
            mismatch_error="container ownership changed",
            mismatch_exc=AssertionError,
        )
        if not present:
            if not missing_ok:
                raise RuntimeError("owned container missing before removal")
            if name in self.containers:
                self.containers.remove(name)
            return
        self.run(["docker", "rm", "-f", name])
        if name in self.containers:
            self.containers.remove(name)

    def backend(self, kind):
        if kind == "nas":
            return "rclone --remote-path=" + shlex.quote("mnemosyne:kopiur-" + self.app + "/" + self.path) + " --rclone-args=--config=/work/rclone.conf"
        return "s3 --bucket=kopiur-" + self.app + " --prefix=" + self.path + "/ --endpoint=" + ACCOUNT + ".r2.cloudflarestorage.com --region=auto"

    def exercise(self, kind):
        self.stage = kind + "-capture"
        password = self.fields["NAS_KOPIA_PASSWORD" if kind == "nas" else "R2_KOPIA_PASSWORD"]
        producer = self.start()
        octal = "".join("\\%03o" % b for b in self.bytes)
        body = "mkdir -p /work/source\nprintf '%b' " + shlex.quote(octal) + " > /work/source/fixture.bin\n"
        body += "k repository create " + self.backend(kind) + " >/dev/null\n"
        body += "k snapshot create /work/source --json\n"
        result = self.exec(producer, body, password=password)
        snapshot = json.loads(result.stdout)
        assert isinstance(snapshot, dict)
        object_id = snapshot["rootEntry"]["obj"]
        assert re.fullmatch(r"[A-Za-z0-9]+", object_id), "unexpected snapshot object ID"
        if kind == "nas":
            guest_config = "[mnemosyne]\ntype = smb\nhost = 10.100.47.100\nuser = guest\npass =\ndomain = WORKGROUP\n"
            self.stage = "nas-guest"
            body = "printf '%s' " + shlex.quote(guest_config) + " > /work/guest.conf\n"
            body += "rclone --config=/work/guest.conf lsf mnemosyne:kopiur-" + self.app + " --max-depth=1\n"
            guest = self.exec(producer, body, check=False)
            message = guest.stderr.lower()
            guest_denials = [code for code in (b"status_access_denied", b"status_logon_failure",
                            b"0xc0000022", b"0xc000006d", b"access denied", b"permission denied")
                            if code in message]
            assert guest.returncode and guest_denials, ("guest auth denial not proven", guest.returncode, guest_denials)
        self.remove(producer)
        self.stage = kind + "-wrong-password"
        wrong = self.start()
        denied = self.exec(wrong, "k repository connect " + self.backend(kind) + " >/dev/null\n",
                           password=secrets.token_hex(32), check=False)
        message = denied.stderr.lower()
        assert denied.returncode and any(code in message for code in
            (b"invalid repository password", b"unable to decrypt")), "password denial was not proven"
        self.remove(wrong)
        restorer = self.start()
        self.stage = kind + "-restore"
        body = "k repository connect " + self.backend(kind) + " >/dev/null\n"
        body += "k snapshot restore " + object_id + " /work/restored >/dev/null\nsha256sum /work/restored/fixture.bin\n"
        result = self.exec(restorer, body, password=password)
        assert result.stdout.decode().split()[0] == hashlib.sha256(self.bytes).hexdigest(), "restored bytes differ"
        self.remove(restorer)
        return {"backend": kind, "snapshot_id": snapshot["id"], "object_id": object_id,
                "producer_removed_before_restore": True, "wrong_encryption_password_denied": True,
                "fresh_container_direct_restore": True, "bytes_equal": 4096,
                "guest_access_denied": True if kind == "nas" else None}

    def cleanup(self):
        active_exc = sys.exc_info()[1]
        kopiur_docker.ignore_termination_signals(signal)
        # Terminate owned active exec processes before purging their repository.
        # Cleanup has its own short absolute budget even after request expiry.
        self.deadline = time.monotonic() + 90
        failures = []
        for container in list(self.containers):
            try:
                self.remove(container, missing_ok=True)
            except Exception:
                failures.append("owned-container-stop")
        try:
            cleanup = self.start()
            for remote in ("mnemosyne:kopiur-" + self.app + "/" + self.path,
                           "r2:kopiur-" + self.app + "/" + self.path):
                try:
                    root = remote.split("/", 1)[0]
                    command = "rclone --config=/work/rclone.conf lsf " + shlex.quote(root) + " --recursive --dirs-only 2>/dev/null\n"
                    listing = self.exec(cleanup, command)
                    if self.path + "/" in listing.stdout.decode().splitlines():
                        self.exec(cleanup, "rclone --config=/work/rclone.conf purge " + shlex.quote(remote) + " >/dev/null 2>/dev/null\n")
                    listing = self.exec(cleanup, command)
                    assert self.path + "/" not in listing.stdout.decode().splitlines(), "owned repository remains"
                except Exception:
                    failures.append("owned-repository-purge-readback")
        except Exception:
            failures.append("cleanup-container-start")
        finally:
            for container in list(self.containers):
                try:
                    self.remove(container, missing_ok=True)
                except Exception:
                    failures.append("owned-container-remove")
        if failures and active_exc is None:
            raise RuntimeError("identity cleanup failed: " + ",".join(failures))


def exercise_payload(payload, deadline=None, *, allowed_apps=None):
    app, fields = payload["app"], payload["fields"]
    required = {"NAS_RCLONE_CONFIG", "NAS_KOPIA_PASSWORD", "NAS_USERNAME", "NAS_SHARE",
                "R2_KOPIA_PASSWORD", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"}
    if set(fields) != required or not all(isinstance(v, str) and v for v in fields.values()):
        raise ValueError("invalid dedicated transport fields")
    permitted = APPS if allowed_apps is None else set(allowed_apps)
    assert app in permitted and fields["R2_BUCKET"] == "kopiur-" + app
    assert fields["NAS_USERNAME"] == "kp-" + app and fields["NAS_SHARE"] == "kopiur-" + app
    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read_string(fields["NAS_RCLONE_CONFIG"])
    except configparser.Error:
        raise ValueError("invalid private NAS configuration") from None
    assert config.sections() == ["mnemosyne"]
    assert dict(config["mnemosyne"]) == {"type": "smb", "host": "10.100.47.100",
        "user": "kp-" + app, "domain": "WORKGROUP", "pass": config["mnemosyne"]["pass"]}
    assert config["mnemosyne"]["pass"]
    if app == "radarr":
        if set(payload) != {"app", "fields"}:
            raise ValueError("only the existing dedicated Radarr transport is accepted")
        remaining = 600 if deadline is None else max(0.01, deadline - time.monotonic() - 90)
        run(["docker", "pull", "--platform", "linux/amd64", IMAGE], timeout=min(600, remaining))
        drill = Drill(app, fields)
        if deadline is not None:
            drill.deadline = min(drill.deadline, deadline - 90)
        try:
            results = [drill.exercise(kind) for kind in ("nas", "r2")]
        finally:
            drill.cleanup()
        return {"app": app, "runner": os.environ["RUNNER_NAME"], "mover_image": IMAGE,
                "results": results, "owned_fixture_repositories_removed": True}
    if app == "grimmory":
        if "original" not in payload:
            raise ValueError("Grimmory requires the retained-original contract")
        import kopiur_grimmory_original
        return kopiur_grimmory_original.exercise(sys.modules[__name__], payload,
                                                deadline or time.monotonic() + 1200)
    if "original" in payload:
        import kopiur_pds_original
        return kopiur_pds_original.exercise(sys.modules[__name__], payload,
                                           deadline or time.monotonic() + 1200)
    import kopiur_pds_native
    return kopiur_pds_native.exercise(sys.modules[__name__], app, fields,
                                      deadline or time.monotonic() + 1200)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Run isolated Kopiur backend transport qualification.")
    parser.add_argument("--app", choices=sorted(SUPPORTED_APPS), default="grimmory")
    parser.add_argument("--serve", action="store_true")
    return parser.parse_args(argv)


def _receive_payload(connection, receive_deadline):
    return kopiur_docker.receive_json_payload(
        connection,
        receive_deadline,
        size_error="identity request exceeds bound",
        timeout_error="identity receive absolute deadline exceeded",
        monotonic=time.monotonic,
    )


def serve_main(app, serve):
    if sys.platform != "linux" or not os.environ.get("RUNNER_NAME"):
        raise RuntimeError("identity drill is restricted to an assigned Linux ARC runner")
    if app == "radarr" and not serve:
        raise RuntimeError("transport qualification requires the assigned ARC dispatch")
    if not serve:
        print(json.dumps(exercise_payload(json.load(sys.stdin), allowed_apps={app})))
        return
    # A dedicated trusted-main ARC dispatch owns this private in-memory channel.
    # The operator resolves each approved vault item and sends it through stdin
    # to the exact allocated runner, never through GitHub secrets or disk files.
    channel_name = "k8s92-radarr-transport-channel" if app == "radarr" else "k8s92-identity-channel"
    results = {}
    allowed = {app}
    deadline = time.monotonic() + (900 if app == "radarr" else 1800)
    with kopiur_docker.unix_channel(
        channel_name,
        os.environ["RUNNER_TEMP"],
        socket_factory=socket.socket,
    ) as (listener, path):
        if app == "radarr":
            ready = {"radarr_transport_channel_ready": True, "runner": os.environ["RUNNER_NAME"], "socket": path}
        else:
            ready = {"identity_channel_ready": True, "runner": os.environ["RUNNER_NAME"],
                     "socket": path, "required_apps": len(allowed)}
        print(json.dumps(ready), flush=True)
        while len(results) < len(allowed):
            listener.settimeout(max(0.01, (600 if app == "radarr" else deadline - time.monotonic())))
            with listener.accept()[0] as connection:
                receive_deadline = min(deadline - 90, time.monotonic() + 30)
                payload = _receive_payload(connection, receive_deadline)
                if app == "radarr" and (set(payload) != {"app", "fields"} or payload["app"] != "radarr"):
                    raise ValueError("only the existing dedicated Radarr transport is accepted")
                assert payload["app"] in allowed and payload["app"] not in results
                receipt = exercise_payload(payload, deadline, allowed_apps=allowed)
                results[payload["app"]] = receipt
                encoded = kopiur_docker.send_json_receipt(connection, receipt, timeout=30)
                print(encoded, flush=True)
    if app != "radarr":
        assert set(results) == allowed
        print(json.dumps({"identity_qualification_count": len(results), "all_passed": True}))


def main(argv=None):
    global TOOLS, APPS
    args = parse_args(argv)
    APPS = {args.app}
    if sys.platform != "linux" or not os.environ.get("RUNNER_NAME"):
        raise RuntimeError("identity drill requires an assigned Linux ARC runner")
    if args.app == "radarr" and not args.serve:
        raise RuntimeError("transport qualification requires the assigned ARC dispatch")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    if args.app == "grimmory":
        import kopiur_grimmory_original
        for image in (kopiur_grimmory_original.MARIA, kopiur_grimmory_original.GRIMM):
            run(["docker", "pull", image], timeout=600)
        subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", str(TESTS_DIR),
                        "-p", "test_kopiur_grimmory_original.py", "-v"], check=True, timeout=300)
    elif args.app == "atproto-pds":
        import kopiur_pds_native
        run(["docker", "pull", kopiur_pds_native.PDS], timeout=600)
        subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", str(TESTS_DIR),
                        "-p", "test_kopiur_pds_capture.py", "-v"], check=True, timeout=300)
    # Production is distroless. Supply credential-free static shell tooling from
    # a pinned image in a separate read-only volume. Kopia/rclone remain exactly
    # the production image binaries; no secret or application bytes enter tools.
    nonce = uuid.uuid4().hex
    TOOLS = ("k8s92-radarr-tools-" if args.app == "radarr" else "k8s92-identity-tools-") + nonce
    try:
        run(["docker", "pull", TOOL_IMAGE], timeout=600)
        kopiur_docker.volume(
            TOOLS,
            label_key="k8s92.identity.tools",
            label_value=nonce,
            docker_fn=lambda *a: run(["docker", *a]),
        )
        run(["docker", "run", "--rm", "--read-only", "--network", "none",
             "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--mount", "type=volume,src=" + TOOLS + ",dst=/tools,volume-nocopy",
             TOOL_IMAGE, "sh", "-c", "cp /bin/busybox /tools/busybox && /tools/busybox --install -s /tools"])
        serve_main(args.app, args.serve)
    finally:
        active_exc = sys.exc_info()[1]
        kopiur_docker.ignore_termination_signals(signal)
        probe = run(["docker", "volume", "inspect", "--format",
                     '{{ index .Labels "k8s92.identity.tools" }}', TOOLS], check=False)
        if probe.returncode == 0:
            if probe.stdout.decode().strip() != nonce:
                if active_exc is None:
                    raise RuntimeError("tool volume ownership changed")
            else:
                try:
                    run(["docker", "volume", "rm", TOOLS])
                except Exception:
                    if active_exc is None:
                        raise
        elif b"no such volume" not in probe.stderr.lower() and b"no such object" not in probe.stderr.lower():
            if active_exc is None:
                raise RuntimeError("tool volume absence could not be verified")


if __name__ == "__main__":
    main()
