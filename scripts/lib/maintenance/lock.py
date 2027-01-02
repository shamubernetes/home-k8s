"""File and Kubernetes Lease locking for concurrent maintenance begin operations."""

import datetime as dt
import fcntl
import json
import os
import socket
import sys
import threading
import time
import uuid

from .alertmanager import run_kubectl
from .state import (
    MaintenanceConflictError,
    MaintenanceError,
    lease_timestamp,
    parse_timestamp,
    utc_now,
)

LEASE_NAME = "cluster-maintenance-begin-lock"
LEASE_DURATION_SECONDS = 120
LEASE_RENEW_INTERVAL_SECONDS = 30


class BeginLock:
    """Shared begin-lock checks; owner_pid is the parent process the window is opened for."""

    owner_pid = None

    def assert_healthy(self):
        # A killed parent cannot close the window, so its orphaned begin must not leave one open.
        if self.owner_pid is not None and os.getppid() != self.owner_pid:
            raise MaintenanceError(f"owner process {self.owner_pid} exited before its window opened")


class FileBeginLock(BeginLock):
    def __init__(self, path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.handle = open(self.path, "a+", encoding="utf-8")
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, traceback):
        del exc_type, exc, traceback
        if self.handle is not None:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()


class KubernetesBeginLock(BeginLock):
    def __init__(self):
        self.namespace = os.environ.get("ALERTMANAGER_NAMESPACE", "observability")
        self.identity = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4()}"
        self.acquired = False
        self.stop_renewal = threading.Event()
        self.renewal_thread = None
        self.renewal_error = None

    def manifest(self, resource_version=None):
        metadata = {"name": LEASE_NAME, "namespace": self.namespace}
        if resource_version:
            metadata["resourceVersion"] = resource_version
        return {
            "apiVersion": "coordination.k8s.io/v1",
            "kind": "Lease",
            "metadata": metadata,
            "spec": {
                "holderIdentity": self.identity,
                "leaseDurationSeconds": LEASE_DURATION_SECONDS,
                "acquireTime": lease_timestamp(utc_now()),
                "renewTime": lease_timestamp(utc_now()),
            },
        }

    def get(self):
        return run_kubectl(
            ["-n", self.namespace, "get", "lease", LEASE_NAME, "-o", "json"]
        )

    def start_renewal(self):
        self.renewal_thread = threading.Thread(target=self.renew_loop, daemon=True)
        self.renewal_thread.start()

    def renew_loop(self):
        while not self.stop_renewal.wait(LEASE_RENEW_INTERVAL_SECONDS):
            try:
                current = self.get()
                if current.returncode != 0:
                    raise MaintenanceError(
                        f"could not renew maintenance Lease: {current.stderr.strip()}"
                    )
                lease = json.loads(current.stdout)
                if lease.get("spec", {}).get("holderIdentity") != self.identity:
                    raise MaintenanceError("maintenance Lease ownership was lost")
                lease["spec"]["renewTime"] = lease_timestamp(utc_now())
                lease["spec"]["leaseDurationSeconds"] = LEASE_DURATION_SECONDS
                renewed = run_kubectl(["replace", "-f", "-"], json.dumps(lease))
                if renewed.returncode != 0:
                    raise MaintenanceError(
                        f"could not renew maintenance Lease: {renewed.stderr.strip()}"
                    )
            except (MaintenanceError, json.JSONDecodeError) as exc:
                self.renewal_error = MaintenanceError(str(exc))
                return

    def assert_healthy(self):
        super().assert_healthy()
        if self.renewal_error:
            raise self.renewal_error

    def __enter__(self):
        deadline = time.monotonic() + 15
        last_holder = None
        while time.monotonic() < deadline:
            current = self.get()
            if current.returncode != 0:
                if "NotFound" not in current.stderr and "not found" not in current.stderr.lower():
                    raise MaintenanceError(
                        f"could not read maintenance Lease: {current.stderr.strip()}"
                    )
                created = run_kubectl(
                    ["create", "-f", "-"], json.dumps(self.manifest())
                )
                if created.returncode == 0:
                    self.acquired = True
                    self.start_renewal()
                    return self
                if "AlreadyExists" in created.stderr:
                    continue
                raise MaintenanceError(
                    f"could not create maintenance Lease: {created.stderr.strip()}"
                )

            try:
                lease = json.loads(current.stdout)
            except json.JSONDecodeError as exc:
                raise MaintenanceError("kubectl returned non-JSON Lease data") from exc
            spec = lease.get("spec", {})
            renew_time = spec.get("renewTime") or spec.get("acquireTime")
            duration = int(spec.get("leaseDurationSeconds") or LEASE_DURATION_SECONDS)
            active = renew_time and parse_timestamp(renew_time) + dt.timedelta(seconds=duration) > utc_now()
            if active:
                last_holder = spec.get("holderIdentity")
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(0.5, remaining))
                continue
            last_holder = None
            replaced = run_kubectl(
                ["replace", "-f", "-"],
                json.dumps(self.manifest(lease.get("metadata", {}).get("resourceVersion"))),
            )
            if replaced.returncode == 0:
                self.acquired = True
                self.start_renewal()
                return self
            if "Conflict" not in replaced.stderr:
                raise MaintenanceError(
                    f"could not acquire maintenance Lease: {replaced.stderr.strip()}"
                )
        if last_holder:
            raise MaintenanceConflictError(
                f"another cluster-maintenance begin operation holds the Lease ({last_holder})"
            )
        raise MaintenanceError("timed out acquiring the cluster-maintenance begin Lease")

    def __exit__(self, exc_type, exc, traceback):
        del exc_type, exc, traceback
        if not self.acquired:
            return
        self.stop_renewal.set()
        if self.renewal_thread is not None:
            self.renewal_thread.join(timeout=5)
        try:
            current = self.get()
        except MaintenanceError as release_error:
            print(
                "warning: could not read maintenance Lease during release; "
                f"it will expire safely: {release_error}",
                file=sys.stderr,
            )
            return
        if current.returncode != 0:
            print(
                "warning: could not read maintenance Lease during release; "
                f"it will expire safely: {current.stderr.strip()}",
                file=sys.stderr,
            )
            return
        try:
            lease = json.loads(current.stdout)
        except json.JSONDecodeError:
            print(
                "warning: kubectl returned non-JSON Lease data during release; "
                "it will expire safely",
                file=sys.stderr,
            )
            return
        if not isinstance(lease, dict) or not isinstance(lease.get("spec"), dict):
            print(
                "warning: kubectl returned malformed Lease data during release; "
                "it will expire safely",
                file=sys.stderr,
            )
            return
        if lease.get("spec", {}).get("holderIdentity") != self.identity:
            return
        lease["spec"]["holderIdentity"] = f"{self.identity}-released"
        lease["spec"]["leaseDurationSeconds"] = 1
        lease["spec"]["renewTime"] = lease_timestamp(
            utc_now() - dt.timedelta(seconds=2)
        )
        try:
            released = run_kubectl(["replace", "-f", "-"], json.dumps(lease))
        except MaintenanceError as release_error:
            print(
                "warning: could not expire maintenance Lease; "
                f"it will age out safely: {release_error}",
                file=sys.stderr,
            )
            return
        if released.returncode != 0:
            print(
                "warning: could not expire maintenance Lease; "
                f"it will age out safely: {released.stderr.strip()}",
                file=sys.stderr,
            )


def begin_lock(owner_pid=None):
    path = os.environ.get("MAINTENANCE_LOCK_FILE")
    lock = FileBeginLock(path) if path else KubernetesBeginLock()
    lock.owner_pid = owner_pid
    return lock
