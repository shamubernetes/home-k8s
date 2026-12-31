"""Canonical Alertmanager matcher construction, scope validation, and alert classification."""

import functools
import json
import re
import urllib.parse

from ..rollout_scope import (
    EXCLUSIVE_KUSTOMIZATIONS,
    is_exclusive_kustomizations,
    kustomizations_conflict,
)
from .alertmanager import run_kubectl
from .state import (
    MaintenanceError,
    RECOVERY_MAX_DURATION,
    validate_persisted_alert_selectors,
)

MANAGED_BY = "home-k8s cluster-maintenance"
COMMENT_PREFIX = "cluster-maintenance: "
EXCLUDED_ALERTS = {"Watchdog", "InfoInhibitor"}
# Backup failures stay visible through every window. A silence cannot tell a Kopiur
# Job's failure from another Job's, so no Job failure alert is silenced.
VISIBLE_ALERTS = "Kopiur.+|KubeJobFailed|KubeJobNotCompleted"
# A running CNPG barman backup outlasts LongRunningTransaction's threshold on every run.
VISIBLE_APPLICATIONS = "barman_cloud_backup"
MAINTENANCE_MATCHERS = [
    {"name": "alertname", "value": ".+", "isRegex": True, "isEqual": True},
    {
        "name": "alertname",
        "value": "Watchdog|InfoInhibitor",
        "isRegex": True,
        "isEqual": False,
    },
    {"name": "alertname", "value": VISIBLE_ALERTS, "isRegex": True, "isEqual": False},
    {"name": "application_name", "value": VISIBLE_APPLICATIONS, "isRegex": True, "isEqual": False},
]
SCOPE_MARKER = "\nmaintenance-scope: "
KUSTOMIZATIONS_MARKER = "\nmaintenance-kustomizations: "
_STRUCTURED_MARKERS = (SCOPE_MARKER, KUSTOMIZATIONS_MARKER)
_KUSTOMIZATION_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
JOB_ALERTS = {"KubeJobFailed", "KubeJobNotCompleted"}


def matcher_signature(matchers):
    return sorted(
        (
            matcher.get("name"),
            matcher.get("value"),
            bool(matcher.get("isRegex")),
            bool(matcher.get("isEqual", True)),
        )
        for matcher in matchers
    )


def silence_definition_signature(silence):
    return (
        silence.get("id"),
        silence.get("startsAt"),
        silence.get("endsAt"),
        silence.get("createdBy"),
        silence.get("comment"),
        tuple(matcher_signature(silence.get("matchers", []))),
    )


def validate_scope(scope):
    if scope is None:
        return None
    required = {"namespaces", "unrelatedNamespaces"}
    if (not isinstance(scope, dict) or not required <= scope.keys()
            or scope.keys() - required - {"preserveAlertnames"}):
        raise MaintenanceError("maintenance scope requires namespaces and unrelatedNamespaces")
    for key in required:
        values = scope[key]
        if (not isinstance(values, list) or (key == "namespaces" and not values)
                or any(not isinstance(v, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", v)
                       for v in values) or len(set(values)) != len(values)):
            raise MaintenanceError(f"invalid maintenance scope {key}")
    if set(scope["namespaces"]) & set(scope["unrelatedNamespaces"]):
        raise MaintenanceError("maintenance scope namespaces overlap")
    names = scope.get("preserveAlertnames", [])
    if (not isinstance(names, list) or len(names) > 20
            or any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name)
                   or name in EXCLUDED_ALERTS for name in names)
            or len(set(names)) != len(names)):
        raise MaintenanceError("invalid maintenance scope preserveAlertnames")
    return scope


def validate_kustomizations(kustomizations, *, allow_duplicates=False):
    if kustomizations is None:
        return None
    if not isinstance(kustomizations, (list, tuple)) or not kustomizations:
        raise MaintenanceError("invalid maintenance kustomizations")
    if any(
        not isinstance(name, str) or not _KUSTOMIZATION_NAME_RE.fullmatch(name)
        for name in kustomizations
    ):
        raise MaintenanceError("invalid maintenance kustomizations")
    if allow_duplicates:
        return sorted(set(kustomizations))
    if len(set(kustomizations)) != len(kustomizations):
        raise MaintenanceError("invalid maintenance kustomizations")
    return list(kustomizations)


def _marker_payload(comment, marker):
    if marker not in comment:
        return None
    parts = comment.split(marker)
    if len(parts) != 2:
        raise MaintenanceError(f"duplicate structured marker {marker.strip()}")
    first_line, sep, tail = parts[1].partition("\n")
    if sep and not any(
        tail.startswith(other.lstrip("\n"))
        for other in _STRUCTURED_MARKERS
        if other != marker
    ):
        raise MaintenanceError("invalid trailing data after structured maintenance metadata")
    return first_line


def silence_scope(silence):
    comment = silence.get("comment", "")
    raw = _marker_payload(comment, SCOPE_MARKER)
    if raw is None:
        return None
    try:
        return validate_scope(json.loads(raw))
    except (ValueError, TypeError) as exc:
        raise MaintenanceError("invalid structured maintenance scope") from exc


def silence_kustomizations(silence):
    comment = silence.get("comment", "")
    raw = _marker_payload(comment, KUSTOMIZATIONS_MARKER)
    if raw is None:
        return None
    try:
        return validate_kustomizations(json.loads(raw))
    except (ValueError, TypeError) as exc:
        raise MaintenanceError("invalid structured maintenance kustomizations") from exc


def format_silence_comment(reason, scope=None, kustomizations=None):
    comment = COMMENT_PREFIX + reason
    if scope:
        comment += SCOPE_MARKER + json.dumps(scope, sort_keys=True)
    if kustomizations:
        comment += KUSTOMIZATIONS_MARKER + json.dumps(sorted(kustomizations))
    return comment


def windows_compatible(scope, kustomizations, other_silence):
    """Return True when an incoming window may run alongside other_silence automatically."""
    other_kustomizations = silence_kustomizations(other_silence)
    if kustomizations is not None and other_kustomizations is not None:
        return not kustomizations_conflict(kustomizations, other_kustomizations)
    if kustomizations is not None and is_exclusive_kustomizations(kustomizations):
        return False
    if other_kustomizations is not None and is_exclusive_kustomizations(other_kustomizations):
        return False
    if scope:
        other_scope = silence_scope(other_silence)
        return bool(
            other_scope
            and set(other_scope["namespaces"]).issubset(scope["unrelatedNamespaces"])
        )
    return False


def scope_matchers(scope):
    matchers = MAINTENANCE_MATCHERS + ([{
        "name": "namespace", "value": "|".join(sorted(scope["namespaces"])),
        "isRegex": True, "isEqual": True,
    }] if scope else [])
    if scope and scope.get("preserveAlertnames"):
        matchers.append({"name": "alertname", "value": "|".join(sorted(scope["preserveAlertnames"])),
                         "isRegex": True, "isEqual": False})
    return matchers


def unrelated_alert(alert, scope):
    if not scope:
        return False
    labels = alert.get("labels", {})
    # An exporter namespace must not hide node/storage/cluster risk.
    infrastructure = {"node", "kubernetes_node", "device", "mountpoint", "storageclass",
                      "persistentvolume", "ceph_daemon", "cluster_id"}
    return (labels.get("namespace") in scope["unrelatedNamespaces"]
            and not any(labels.get(key) for key in infrastructure))


@functools.lru_cache(maxsize=None)
def kopiur_job(namespace, name):
    # An unreadable Job is not proven to be a backup, so its alert still blocks.
    try:
        result = run_kubectl(["-n", namespace, "get", "job", name, "-o",
                              "jsonpath={.metadata.labels.app\\.kubernetes\\.io/managed-by}"])
    except MaintenanceError:
        return False
    return result.returncode == 0 and result.stdout.strip() == "kopiur"


def backup_alert(alert):
    # A failing backup never holds up maintenance: Kopiur's backup, repository and
    # snapshot alerts, a failed Job Kopiur runs, and any alert raised by a running
    # CNPG barman backup. A failing restore still blocks.
    labels = alert.get("labels", {})
    name = labels.get("alertname", "")
    if re.fullmatch(VISIBLE_APPLICATIONS, labels.get("application_name", "")):
        return True
    if name.startswith("Kopiur"):
        return name != "KopiurRestoreFailed"
    if name in JOB_ALERTS and labels.get("namespace") and labels.get("job_name"):
        return kopiur_job(labels["namespace"], labels["job_name"])
    return False


def nonblocking_alert(alert, scope):
    return unrelated_alert(alert, scope) or backup_alert(alert)


def require_canonical_matchers(silence):
    silence_kustomizations(silence)
    if matcher_signature(silence.get("matchers", [])) != matcher_signature(scope_matchers(silence_scope(silence))):
        raise MaintenanceError(
            f"silence {silence.get('id', 'unknown')} does not have the canonical maintenance matchers"
        )


def validate_recovery(recovery_alerts, recovery_plan, duration, allowed_alerts=None):
    if not recovery_alerts:
        if recovery_plan:
            raise MaintenanceError("recovery plan requires exact recovery alerts")
        return
    validate_persisted_alert_selectors(recovery_alerts, "recoveryActiveAlerts")
    plan = urllib.parse.urlsplit(recovery_plan or "")
    parts = plan.path.split("/")
    if (plan.scheme != "https" or plan.netloc != "github.com"
            or len(parts) != 5 or parts[1:4] != ["shamubernetes", "home-k8s", "pull"]
            or not parts[4].isascii() or not parts[4].isdigit() or int(parts[4]) < 1
            or plan.query or plan.fragment):
        raise MaintenanceError("recovery requires an exact home-k8s protected rollback PR URL")
    if duration > RECOVERY_MAX_DURATION:
        raise MaintenanceError("recovery maintenance duration must not exceed 30m")
    for selector in recovery_alerts:
        if "severity" in selector:
            raise MaintenanceError("recovery selectors must identify incidents independently of severity")
        if selector["alertname"] in EXCLUDED_ALERTS:
            raise MaintenanceError("recovery cannot admit heartbeat/helper alerts")
        if any(all(selector.get(k) == v for k, v in baseline.items())
               for baseline in (allowed_alerts or [])):
            raise MaintenanceError("recovery alerts cannot also be admitted as baselines")


def validate_begin_inputs(reason, duration, allowed_alerts, independent_silences,
                          recovery_alerts, recovery_plan, scope, force, kustomizations=None):
    scope = validate_scope(scope)
    kustomizations = validate_kustomizations(kustomizations, allow_duplicates=True)
    if force and (recovery_alerts or independent_silences or allowed_alerts):
        raise MaintenanceError("--force cannot be combined with recovery, baseline or independent options")
    if any(marker in reason for marker in _STRUCTURED_MARKERS):
        raise MaintenanceError("reason must not contain structured maintenance scope")
    recovery_alerts = recovery_alerts or []
    validate_recovery(recovery_alerts, recovery_plan, duration, allowed_alerts)
    return scope, recovery_alerts, kustomizations
