"""Alertmanager HA HTTP client, kubectl port-forwarding, and pod discovery."""

import contextlib
import json
import os
import queue
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .state import MaintenanceError


class AlertmanagerNotFoundError(MaintenanceError):
    pass


def kubectl_base():
    command = [os.environ.get("KUBECTL_BIN", "kubectl")]
    kubeconfig = os.environ.get("MAINTENANCE_KUBECONFIG")
    if kubeconfig:
        command.extend(["--kubeconfig", str(Path(kubeconfig).expanduser())])
    return command


def run_kubectl(args, input_text=None):
    try:
        return subprocess.run(
            [*kubectl_base(), *args],
            input=input_text,
            text=True,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MaintenanceError(f"kubectl command failed: {exc}") from exc


class AlertmanagerApi:
    def __init__(self, base_url, name):
        self.base_url = base_url.rstrip("/")
        self.name = name

    def request(self, path, method="GET", payload=None):
        body = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base_url + path, data=body, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                response_body = response.read()
        except urllib.error.HTTPError as exc:
            response_body = exc.read()
            detail = response_body.decode(errors="replace")
            cache_control_directives = {
                directive.strip().lower()
                for directive in (exc.headers.get("Cache-Control") or "").split(",")
                if directive.strip()
            }
            if (
                exc.code == 404
                and not response_body
                and "no-store" in cache_control_directives
            ):
                raise AlertmanagerNotFoundError(
                    f"Alertmanager member {self.name} {method} {path} returned its native empty HTTP 404"
                ) from exc
            raise MaintenanceError(
                f"Alertmanager member {self.name} {method} {path} returned HTTP {exc.code}: {detail[:500]}"
            ) from exc
        except urllib.error.URLError as exc:
            raise MaintenanceError(
                f"Alertmanager member {self.name} {method} {path} failed: {exc.reason}"
            ) from exc
        if not response_body:
            return None
        try:
            return json.loads(response_body)
        except json.JSONDecodeError as exc:
            raise MaintenanceError(
                f"Alertmanager member {self.name} {method} {path} returned non-JSON data"
            ) from exc

    def get_status(self):
        return self.request("/api/v2/status")

    def get_alerts(self):
        return self.request("/api/v2/alerts")

    def get_silences(self):
        return self.request("/api/v2/silences")

    def get_silence(self, silence_id):
        return self.request(f"/api/v2/silence/{urllib.parse.quote(silence_id, safe='')}")

    def get_optional_silence(self, silence_id):
        try:
            return self.get_silence(silence_id)
        except AlertmanagerNotFoundError:
            return None

    def put_silence(self, silence):
        result = self.request("/api/v2/silences", method="POST", payload=silence)
        silence_id = result.get("silenceID") if isinstance(result, dict) else None
        if not isinstance(silence_id, str) or not silence_id:
            raise MaintenanceError("Alertmanager did not return a silence ID")
        return silence_id

    def delete_silence(self, silence_id):
        self.request(
            f"/api/v2/silence/{urllib.parse.quote(silence_id, safe='')}", method="DELETE"
        )


class AlertmanagerCluster:
    def __init__(self, members):
        if not members:
            raise MaintenanceError("no Alertmanager members were configured")
        self.members = members

    @property
    def primary(self):
        return self.members[0]

    def require_healthy(self):
        for member in self.members:
            raw_status = member.get_status()
            if not isinstance(raw_status, dict):
                raise MaintenanceError(
                    f"Alertmanager member {member.name} returned malformed status payload"
                )
            cluster_status = raw_status.get("cluster")
            if not isinstance(cluster_status, dict):
                raise MaintenanceError(
                    f"Alertmanager member {member.name} returned malformed cluster status"
                )
            peers = cluster_status.get("peers")
            if peers is None:
                peers = []
            elif not isinstance(peers, list):
                raise MaintenanceError(
                    f"Alertmanager member {member.name} returned malformed cluster peers"
                )
            if cluster_status.get("status") != "ready" or len(peers) < 2:
                raise MaintenanceError(
                    "Alertmanager must report a ready HA cluster with at least two ready peers "
                    f"on every member ({member.name}: status={cluster_status.get('status')!r}, peers={len(peers)})"
                )
        if len(self.members) < 2:
            raise MaintenanceError(
                "maintenance requires direct verification against at least two Alertmanager members"
            )
        return len(self.members)

    def all_alerts(self):
        return [(member, member.get_alerts()) for member in self.members]

    def all_silences(self):
        return [(member, member.get_silences()) for member in self.members]

    def get_silences(self, silence_id):
        return [(member, member.get_silence(silence_id)) for member in self.members]

    def put_silence(self, payload):
        return self.primary.put_silence(payload)

    def delete_silence(self, silence_id):
        self.primary.delete_silence(silence_id)


class PortForward:
    def __init__(self, target):
        self.target = target
        self.process = None
        self.output = []

    @staticmethod
    def free_port():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def __enter__(self):
        port = self.free_port()
        namespace = os.environ.get("ALERTMANAGER_NAMESPACE", "observability")
        command = [
            *kubectl_base(),
            "-n",
            namespace,
            "port-forward",
            "--address=127.0.0.1",
            self.target,
            f"{port}:9093",
        ]
        try:
            self.process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise MaintenanceError(f"could not start kubectl port-forward: {exc}") from exc

        messages = queue.Queue()

        def read_output():
            assert self.process is not None and self.process.stdout is not None
            for line in self.process.stdout:
                self.output.append(line.rstrip())
                messages.put(line)
            messages.put(None)

        threading.Thread(target=read_output, daemon=True).start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                line = messages.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                break
            if "Forwarding from" in line:
                return f"http://127.0.0.1:{port}"
        details = "\n".join(self.output[-10:]) or "no output"
        self.close()
        raise MaintenanceError(f"kubectl port-forward did not become ready: {details}")

    def close(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.process = None

    def __exit__(self, exc_type, exc, traceback):
        del exc_type, exc, traceback
        self.close()


def discover_alertmanager_pods():
    namespace = os.environ.get("ALERTMANAGER_NAMESPACE", "observability")
    result = run_kubectl(
        [
            "-n",
            namespace,
            "get",
            "pods",
            "-l",
            "app.kubernetes.io/name=alertmanager",
            "-o",
            "json",
        ]
    )
    if result.returncode != 0:
        raise MaintenanceError(f"could not discover Alertmanager pods: {result.stderr.strip()}")
    try:
        items = json.loads(result.stdout).get("items", [])
    except json.JSONDecodeError as exc:
        raise MaintenanceError("kubectl returned non-JSON Alertmanager pod data") from exc
    ready = []
    for item in items:
        conditions = item.get("status", {}).get("conditions", [])
        if any(
            condition.get("type") == "Ready" and condition.get("status") == "True"
            for condition in conditions
        ):
            ready.append(item.get("metadata", {}).get("name"))
    ready = sorted(name for name in ready if name)
    if len(ready) < 2:
        raise MaintenanceError(
            f"maintenance requires at least two Ready Alertmanager pods; found {len(ready)}"
        )
    return ready


@contextlib.contextmanager
def alertmanager_cluster():
    configured = os.environ.get("ALERTMANAGER_URLS")
    if configured:
        urls = [url.strip() for url in configured.split(",") if url.strip()]
        if len(urls) < 2:
            raise MaintenanceError("ALERTMANAGER_URLS must contain at least two member URLs")
        if len(set(urls)) < 2 and not os.environ.get("MAINTENANCE_ALLOW_DUPLICATE_MEMBERS"):
            raise MaintenanceError("ALERTMANAGER_URLS must identify distinct members")
        yield AlertmanagerCluster(
            [AlertmanagerApi(url, f"configured-{index + 1}") for index, url in enumerate(urls)]
        )
        return
    with contextlib.ExitStack() as stack:
        members = []
        for pod in discover_alertmanager_pods():
            url = stack.enter_context(PortForward(f"pod/{pod}"))
            members.append(AlertmanagerApi(url, pod))
        yield AlertmanagerCluster(members)
