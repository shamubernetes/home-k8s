"""Atomic JSON state persistence, timestamps/duration parsing, and selector validation."""

import argparse
import contextlib
import datetime as dt
import errno
import json
import os
import tempfile
from pathlib import Path

UTC = dt.timezone.utc
DEFAULT_DURATION = dt.timedelta(hours=4)
MAX_DURATION = dt.timedelta(hours=24)
RECOVERY_MAX_DURATION = dt.timedelta(minutes=30)
CONFLICT_EXIT_CODE = 4


class MaintenanceError(RuntimeError):
    pass


class MaintenanceConflictError(MaintenanceError):
    """Raised when begin cannot proceed because another active maintenance window conflicts."""
    pass


def state_path():
    configured = os.environ.get("MAINTENANCE_STATE_FILE")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".local" / "state" / "home-k8s" / "cluster-maintenance.json"


def load_state(required=True):
    path = state_path()
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        if required:
            raise MaintenanceError(f"maintenance state file does not exist: {path}")
        return None
    except (OSError, json.JSONDecodeError) as exc:
        raise MaintenanceError(f"could not read maintenance state {path}: {exc}") from exc


def write_state(state, exclusive=False):
    path = state_path()
    serialized = json.dumps(state, separators=(",", ":"), sort_keys=True) + "\n"
    temporary = None
    created_exclusive = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            temporary = Path(handle.name)
            os.chmod(temporary, 0o600)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        if exclusive:
            try:
                os.link(temporary, path)
            except FileExistsError as exc:
                raise MaintenanceError(
                    f"maintenance state already exists at {path}; end or repair it explicitly"
                ) from exc
            except OSError as exc:
                if exc.errno not in {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV}:
                    raise
                try:
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError as exists_exc:
                    raise MaintenanceError(
                        f"maintenance state already exists at {path}; end or repair it explicitly"
                    ) from exists_exc
                created_exclusive = True
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    os.fchmod(fd, 0o600)
                    handle.write(serialized)
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                with contextlib.suppress(OSError):
                    temporary.unlink()
                temporary = None
        else:
            os.replace(temporary, path)
            temporary = None
    except MaintenanceError:
        raise
    except OSError as exc:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()
        if created_exclusive:
            with contextlib.suppress(OSError):
                path.unlink()
        raise MaintenanceError(f"could not persist maintenance state {path}: {exc}") from exc


def load_scope_file(path):
    if path is None:
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MaintenanceError(f"could not read maintenance scope {path}: {exc}") from exc


def clear_state(silence_id):
    state = load_state()
    if state.get("silenceId") != silence_id:
        raise MaintenanceError(
            f"maintenance state belongs to silence {state.get('silenceId')}, not {silence_id}"
        )
    try:
        state_path().unlink()
    except OSError as exc:
        raise MaintenanceError(f"could not remove maintenance state {state_path()}: {exc}") from exc


def utc_now():
    return dt.datetime.now(UTC)


def timestamp(value):
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def lease_timestamp(value):
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_timestamp(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse_duration(value):
    suffixes = {"m": dt.timedelta(minutes=1), "h": dt.timedelta(hours=1)}
    if len(value) < 2 or value[-1] not in suffixes:
        raise argparse.ArgumentTypeError("duration must use whole minutes or hours, such as 30m or 4h")
    try:
        amount = int(value[:-1])
    except ValueError as exc:
        raise argparse.ArgumentTypeError("duration must use whole minutes or hours, such as 30m or 4h") from exc
    duration = amount * suffixes[value[-1]]
    if duration <= dt.timedelta(0):
        raise argparse.ArgumentTypeError("duration must be greater than zero")
    if duration > MAX_DURATION:
        raise argparse.ArgumentTypeError("duration must not exceed 24h")
    return duration


def compact_alert(alert):
    labels = alert.get("labels", {})
    return {
        "alertname": labels.get("alertname", "unknown"),
        "severity": labels.get("severity", "unknown"),
        "namespace": labels.get("namespace"),
        "node": labels.get("node") or labels.get("kubernetes_node"),
        "device": labels.get("device"),
    }


_REPORTED_DETAIL_LABELS = (
    "exported_namespace",
    "pod",
    "exported_pod",
    "deployment",
    "statefulset",
    "daemonset",
    "replicaset",
    "job_name",
    "cronjob",
    "persistentvolumeclaim",
    "workload",
    "name",
    "kind",
)


def alert_identity(alert_or_labels):
    """Return canonical identifying labels for an alert, excluding severity."""
    if isinstance(alert_or_labels, dict) and isinstance(alert_or_labels.get("labels"), dict):
        labels = alert_or_labels["labels"]
    elif isinstance(alert_or_labels, dict):
        labels = alert_or_labels
    else:
        labels = {}
    return {
        key: value
        for key, value in sorted(labels.items())
        if key != "severity" and isinstance(key, str) and key and isinstance(value, str)
    }


def alert_identity_key(alert_or_labels):
    return json.dumps(alert_identity(alert_or_labels), sort_keys=True, separators=(",", ":"))


def reported_alert(alert, *, members=None):
    item = compact_alert(alert)
    labels = alert.get("labels", {})
    for key in _REPORTED_DETAIL_LABELS:
        value = labels.get(key)
        if value:
            item[key] = value
    if members is not None:
        item["members"] = sorted(set(members))
    return item


def format_reported_alerts(command, alerts):
    formatted = []
    for item in alerts:
        parts = [f"severity={item.get('severity', 'unknown')}"]
        ns = item.get("exported_namespace") or item.get("namespace")
        if ns:
            parts.append(f"namespace={ns}")
        for key in (
            "pod",
            "exported_pod",
            "deployment",
            "statefulset",
            "daemonset",
            "replicaset",
            "job_name",
            "cronjob",
            "persistentvolumeclaim",
            "workload",
            "name",
            "node",
            "device",
        ):
            value = item.get(key)
            if value:
                parts.append(f"{key}={value}")
        formatted.append(f"{item.get('alertname', 'unknown')} ({', '.join(parts)})")
    return f"cluster-maintenance: non-blocking alerts active at {command}: " + "; ".join(formatted)


def validate_persisted_alerts(alerts, field):
    if not isinstance(alerts, list):
        raise MaintenanceError(f"maintenance state {field} must be a list")
    validated = []
    for entry in alerts:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("alertname"), str)
            or not entry["alertname"]
            or any(
                not isinstance(name, str) or not name or not isinstance(value, str)
                for name, value in entry.items()
            )
        ):
            raise MaintenanceError(f"maintenance state {field} contains an invalid alert entry")
        validated.append(alert_identity(entry))
    return validated


def has_identifying_alert_scope(labels):
    return "alertname" in labels and bool(set(labels) - {"alertname", "severity"})


def validate_persisted_alert_selectors(selectors, field):
    if not isinstance(selectors, list):
        raise MaintenanceError(f"maintenance state {field} must be a list")
    for selector in selectors:
        if (
            not isinstance(selector, dict)
            or any(
                not isinstance(name, str)
                or not name
                or not isinstance(expected, str)
                or not expected
                for name, expected in selector.items()
            )
            or not has_identifying_alert_scope(selector)
        ):
            raise MaintenanceError(
                f"maintenance state {field} contains an invalid alert selector"
            )
    return selectors


def parse_alert_selector(value):
    labels = {}
    for item in value.split(","):
        name, separator, expected = item.partition("=")
        name = name.strip()
        expected = expected.strip()
        if not separator or not name or not expected:
            raise argparse.ArgumentTypeError(
                "active-alert selectors must use label=value pairs separated by commas"
            )
        labels[name] = expected
    if not has_identifying_alert_scope(labels):
        raise argparse.ArgumentTypeError(
            "active-alert selectors must include alertname and at least one identifying "
            "scoping label other than severity"
        )
    return labels


def alert_matches_selector(alert, selector):
    labels = alert.get("labels", {})
    return all(labels.get(name) == expected for name, expected in selector.items())
