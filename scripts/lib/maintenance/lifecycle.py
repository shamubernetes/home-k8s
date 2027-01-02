"""Maintenance silence lifecycle orchestration, HA verification, and probe runner."""

import datetime as dt
import json
import os
import re
import sys
import time
import uuid

from .lock import begin_lock
from .ownership import (
    build_kustomization_ownership,
    uses_kustomization_alert_ownership,
)
from .policy import (
    COMMENT_PREFIX,
    EXCLUDED_ALERTS,
    MANAGED_BY,
    VISIBLE_ALERTS,
    VISIBLE_APPLICATIONS,
    backup_alert,
    format_silence_comment,
    is_exclusive_kustomizations,
    matcher_signature,
    nonblocking_alert,
    require_canonical_matchers,
    scope_matchers,
    silence_definition_signature,
    silence_kustomizations,
    silence_scope,
    validate_begin_inputs,
    validate_kustomizations,
    validate_recovery,
    validate_scope,
    windows_compatible,
)
from .state import (
    MaintenanceConflictError,
    MaintenanceError,
    alert_identity,
    alert_identity_key,
    alert_matches_selector,
    clear_state,
    compact_alert,
    load_state,
    parse_timestamp,
    reported_alert,
    state_path,
    timestamp,
    utc_now,
    validate_persisted_alert_selectors,
    validate_persisted_alerts,
    write_state,
)
from .status_api import StatusApi

VERIFY_TIMEOUT_SECONDS = float(os.environ.get("MAINTENANCE_VERIFY_TIMEOUT_SECONDS", "20"))


def active_owned_silences(cluster):
    found = {}
    for _, silences in cluster.all_silences():
        for silence in silences:
            if (
                silence.get("status", {}).get("state") == "active"
                and silence.get("createdBy") == MANAGED_BY
                and silence.get("comment", "").startswith(COMMENT_PREFIX)
            ):
                found[silence.get("id", "unknown")] = silence
    return list(found.values())


def _active_warning_critical_identities(alerts_snapshot):
    recorded = {}
    for _, alerts in alerts_snapshot:
        for alert in alerts:
            labels = alert.get("labels", {})
            if (
                labels.get("severity") in {"warning", "critical"}
                and labels.get("alertname") not in EXCLUDED_ALERTS
            ):
                identity = alert_identity(alert)
                if identity.get("alertname"):
                    recorded[alert_identity_key(identity)] = identity
    return [recorded[key] for key in sorted(recorded)]


def unsilenced_blockers(
    cluster,
    allowed_alerts=None,
    include_suppressed=False,
    scope=None,
    recovery_alerts=None,
    alerts_snapshot=None,
    kustomizations=None,
    ownership=None,
    return_reported=False,
):
    allowed_alerts = allowed_alerts or []
    recovery_alerts = recovery_alerts or []
    blockers = {}
    allowed = {}
    reported = {}
    use_ownership = uses_kustomization_alert_ownership(kustomizations)
    resolved_ownership = ownership
    snapshot = cluster.all_alerts() if alerts_snapshot is None else alerts_snapshot
    for _, alerts in snapshot:
        for alert in alerts:
            status_obj = alert.get("status", {})
            labels = alert.get("labels", {})
            if (
                (include_suppressed or (status_obj.get("state") == "active" and not status_obj.get("silencedBy")))
                and labels.get("severity") in {"warning", "critical"}
                and labels.get("alertname") not in EXCLUDED_ALERTS
            ):
                item = compact_alert(alert)
                if use_ownership:
                    if backup_alert(alert):
                        continue
                    if resolved_ownership is None:
                        resolved_ownership = build_kustomization_ownership(
                            kustomizations,
                            allow_missing_kustomizations=True,
                        )
                    if not resolved_ownership.owns_alert(alert):
                        summary = reported_alert(alert)
                        reported[json.dumps(summary, sort_keys=True)] = summary
                        continue
                elif nonblocking_alert(alert, scope):
                    continue
                if any(alert_matches_selector(alert, selector) for selector in allowed_alerts):
                    allowed[json.dumps(item, sort_keys=True)] = item
                elif any(alert_matches_selector(alert, selector) for selector in recovery_alerts):
                    continue
                else:
                    blockers[json.dumps(item, sort_keys=True)] = item
    if return_reported:
        reported_list = sorted(
            reported.values(),
            key=lambda entry: (entry["alertname"], json.dumps(entry, sort_keys=True)),
        )
        return list(blockers.values()), list(allowed.values()), reported_list
    return list(blockers.values()), list(allowed.values())


def member_coverage(member, silence_id):
    silence = member.get_silence(silence_id)
    require_canonical_matchers(silence)
    scope = silence_scope(silence)
    if silence.get("status", {}).get("state") != "active":
        raise MaintenanceError(
            f"maintenance silence {silence_id} is not active on {member.name} "
            f"(state={silence.get('status', {}).get('state')!r})"
        )
    covered = []
    excluded = []
    unmatched = []
    wrongly_silenced = []
    for alert in member.get_alerts():
        labels = alert.get("labels", {})
        name = labels.get("alertname", "unknown")
        silenced_by = alert.get("status", {}).get("silencedBy") or []
        if (name in EXCLUDED_ALERTS or re.fullmatch(VISIBLE_ALERTS, name)
                or re.fullmatch(VISIBLE_APPLICATIONS, labels.get("application_name", ""))
                or (scope and name in scope.get("preserveAlertnames", []))):
            excluded.append(name)
            if silence_id in silenced_by:
                wrongly_silenced.append(name)
        elif silence_id in silenced_by:
            covered.append(name)
        elif not scope or alert.get("labels", {}).get("namespace") in scope["namespaces"]:
            unmatched.append(name)
    if unmatched or wrongly_silenced:
        raise MaintenanceError(
            f"coverage failed on {member.name}: unmatched={sorted(set(unmatched))}, "
            f"excluded-but-silenced={sorted(set(wrongly_silenced))}"
        )
    return silence, set(covered), set(excluded)


def verify_coverage(cluster, silence_id, expected_ends_at=None):
    deadline = time.monotonic() + VERIFY_TIMEOUT_SECONDS
    last_error = None
    while time.monotonic() < deadline:
        try:
            results = [member_coverage(member, silence_id) for member in cluster.members]
            signatures = {silence_definition_signature(result[0]) for result in results}
            if len(signatures) != 1:
                raise MaintenanceError("Alertmanager members report divergent silence definitions")
            if expected_ends_at is not None:
                actual_ends_at = results[0][0].get("endsAt")
                try:
                    matches_end = (
                        isinstance(actual_ends_at, str)
                        and parse_timestamp(actual_ends_at) == parse_timestamp(expected_ends_at)
                    )
                except ValueError:
                    matches_end = False
                if not matches_end:
                    raise MaintenanceError(
                        f"silence {silence_id} endsAt {actual_ends_at!r} "
                        f"did not match requested {expected_ends_at!r}"
                    )
            covered = set().union(*(result[1] for result in results))
            excluded = set().union(*(result[2] for result in results))
            return results[0][0], sorted(covered), sorted(excluded)
        except MaintenanceError as exc:
            last_error = exc
            time.sleep(0.5)
    raise MaintenanceError(
        f"maintenance coverage verification failed on every HA member: {last_error}"
    )


def owned_silences(cluster, silence_id, canonical=False):
    deadline = time.monotonic() + VERIFY_TIMEOUT_SECONDS
    last_error = None
    while time.monotonic() < deadline:
        try:
            silences = cluster.get_silences(silence_id)
            for member, silence in silences:
                if (
                    silence.get("createdBy") != MANAGED_BY
                    or not silence.get("comment", "").startswith(COMMENT_PREFIX)
                ):
                    raise MaintenanceError(
                        f"silence {silence_id} on {member.name} is not owned by {MANAGED_BY}"
                    )
                if canonical:
                    require_canonical_matchers(silence)
            return silences
        except MaintenanceError as exc:
            last_error = exc
            time.sleep(0.5)
    raise MaintenanceError(f"could not verify owned silence {silence_id} on every member: {last_error}")


def mutable_silence(silence):
    return {
        key: value
        for key, value in silence.items()
        if key in {"id", "matchers", "startsAt", "endsAt", "createdBy", "comment"}
    }


def expire_silence(cluster, silence_id):
    cluster.delete_silence(silence_id)
    deadline = time.monotonic() + VERIFY_TIMEOUT_SECONDS
    last_states = {}
    while time.monotonic() < deadline:
        try:
            states = {
                member.name: silence.get("status", {}).get("state")
                for member, silence in cluster.get_silences(silence_id)
            }
        except MaintenanceError:
            time.sleep(0.5)
            continue
        last_states = states
        if states and all(state == "expired" for state in states.values()):
            return cluster.get_silences(silence_id)[0][1]
        time.sleep(0.5)
    raise MaintenanceError(
        f"silence {silence_id} did not expire on every Alertmanager member: {last_states}"
    )


def _begin_locked(cluster, lock, reason, duration, allowed_alerts=None, status_api=None,
                  independent_silences=None, recovery_alerts=None, recovery_plan=None,
                  scope=None, force=False, persist_state=False, kustomizations=None):
    lock.assert_healthy()
    if persist_state and (
        load_state(required=False) is not None or os.path.lexists(state_path())
    ):
        raise MaintenanceError(
            f"maintenance state already exists at {state_path()}; end or repair it explicitly"
        )
    peers = cluster.require_healthy()
    existing = active_owned_silences(cluster)
    if force:
        # A forced window opens alongside any other window and records the overlap.
        concurrent = [{"silenceId": other.get("id", "unknown"), "forced": True} for other in existing]
    else:
        explicit_approved = set(independent_silences or [])
        auto_approved = set()
        for other in existing:
            other_id = other.get("id", "unknown")
            other_kustomizations = silence_kustomizations(other)
            if windows_compatible(scope, kustomizations, other):
                auto_approved.add(other_id)
            elif other_id in explicit_approved:
                if (
                    scope
                    or (kustomizations is not None and other_kustomizations is not None)
                    or (kustomizations is not None and is_exclusive_kustomizations(kustomizations))
                ):
                    raise MaintenanceError("concurrent maintenance has overlapping or unknown scope")
        approved = auto_approved | explicit_approved
        existing_ids = {silence.get("id", "unknown") for silence in existing}
        if approved - existing_ids:
            raise MaintenanceError("independent silence IDs must identify active maintenance windows")
        concurrent = []
        for silence_id in sorted(approved):
            silences = owned_silences(cluster, silence_id, canonical=True)
            if not silences or any(s.get("status", {}).get("state") != "active" for _, s in silences):
                raise MaintenanceError(f"independent silence {silence_id} is not active on every member")
            definitions = {json.dumps(mutable_silence(s), sort_keys=True) for _, s in silences}
            if len(definitions) != 1:
                raise MaintenanceError(f"independent silence {silence_id} differs between members")
            verified = silences[0][1]
            if silence_id in auto_approved and not windows_compatible(scope, kustomizations, verified):
                raise MaintenanceError("concurrent maintenance scope changed during admission")
            if silence_id in explicit_approved and silence_id not in auto_approved:
                verified_kustomizations = silence_kustomizations(verified)
                if (
                    scope
                    or (kustomizations is not None and verified_kustomizations is not None)
                    or (kustomizations is not None and is_exclusive_kustomizations(kustomizations))
                ):
                    raise MaintenanceError("concurrent maintenance scope changed during admission")
            concurrent.append({"silenceId": silence_id,
                               "reason": verified["comment"][len(COMMENT_PREFIX):],
                               "endsAt": verified["endsAt"]})
        if existing_ids - approved:
            ids = ", ".join(sorted(existing_ids - approved))
            raise MaintenanceConflictError(
                f"an owned maintenance silence is already active ({ids}); renew or end it explicitly"
            )
    alerts_snapshot = cluster.all_alerts()
    # Recovery is admission-only. End/repair still require incident clearance.
    if recovery_alerts:
        for member, alerts in alerts_snapshot:
            for selector in recovery_alerts:
                matching = [alert for alert in alerts
                            if alert_matches_selector(alert, selector)]
                if not matching or any(alert.get("labels", {}).get("severity")
                                       not in {"warning", "critical"} for alert in matching):
                    raise MaintenanceError(
                        f"recovery selector must match an active warning/critical alert "
                        f"on {member.name}: {selector}"
                    )
                if any(alert_matches_selector(alert, baseline) for alert in matching
                       for baseline in (allowed_alerts or [])):
                    raise MaintenanceError("recovery alerts cannot also be admitted as baselines")
    active_alerts_at_begin = _active_warning_critical_identities(alerts_snapshot)
    blockers, allowed, reported_alerts = unsilenced_blockers(
        cluster,
        allowed_alerts,
        include_suppressed=True,
        scope=scope,
        recovery_alerts=recovery_alerts,
        alerts_snapshot=alerts_snapshot,
        kustomizations=None if force else kustomizations,
        return_reported=True,
    )
    if blockers and not force:
        names = ", ".join(item["alertname"] for item in blockers)
        raise MaintenanceError(
            "refusing routine maintenance while unrelated unsilenced warning/critical "
            f"alerts are active: {names}"
        )
    notice_id = None
    silence_id = None
    try:
        if status_api:
            lock.assert_healthy()
            notice_id = status_api.begin_notice(reason)
        now = utc_now()
        payload = {
            "matchers": scope_matchers(scope),
            "startsAt": timestamp(now),
            "endsAt": timestamp(now + duration),
            "createdBy": MANAGED_BY,
            "comment": format_silence_comment(reason, scope, kustomizations),
        }
        lock.assert_healthy()
        silence_id = cluster.put_silence(payload)
        silence, covered, excluded = verify_coverage(cluster, silence_id)
        lock.assert_healthy()
        result = {
            "silenceId": silence_id,
            "state": silence["status"]["state"],
            "startsAt": silence["startsAt"],
            "endsAt": silence["endsAt"],
            "reason": reason,
            "alertmanagerMembers": peers,
            "coveredAlerts": len(covered),
            "coveredAlertNames": covered,
            "excludedAlerts": excluded,
            "allowedBaselineAlerts": allowed,
            "recoveryActiveAlerts": recovery_alerts,
            "recoveryPlan": recovery_plan,
            "independentMaintenance": concurrent,
            "maintenanceScope": scope,
            "kustomizations": kustomizations,
            "activeAlertsAtBegin": active_alerts_at_begin,
            "reportedAlerts": [] if force else reported_alerts,
            "forced": force,
            "forcedOverAlerts": blockers if force else [],
        }
        if persist_state:
            write_state(
                {
                    "silenceId": silence_id,
                    "noticeId": notice_id,
                    "reason": reason,
                    "startedAt": result["startsAt"],
                    "endsAt": result["endsAt"],
                    "allowedActiveAlerts": allowed_alerts or [],
                    "recoveryActiveAlerts": recovery_alerts,
                    "recoveryPlan": recovery_plan,
                    "independentMaintenance": result["independentMaintenance"],
                    "maintenanceScope": result["maintenanceScope"],
                    "kustomizations": result["kustomizations"],
                    "activeAlertsAtBegin": active_alerts_at_begin,
                    "forced": result["forced"],
                },
                exclusive=True,
            )
            result["noticeId"] = notice_id
            result["publicStatus"] = "posted" if notice_id else "not-posted"
            result["stateFile"] = str(state_path())
        return result
    except Exception as action_error:
        cleanup_errors = []
        if silence_id:
            try:
                expire_silence(cluster, silence_id)
            except Exception as exc:
                cleanup_errors.append(f"silence cleanup failed: {exc}")
        if notice_id:
            try:
                status_api.resolve_notice(notice_id)
            except Exception as exc:
                cleanup_errors.append(f"notice cleanup failed: {exc}")
        if cleanup_errors:
            if persist_state:
                raise MaintenanceError(
                    f"maintenance begin failed ({action_error}); " + "; ".join(cleanup_errors)
                ) from action_error
            for error in cleanup_errors:
                print(
                    f"warning: failed to expire unverified silence {silence_id}: {error}",
                    file=sys.stderr,
                )
        raise


def begin(cluster, reason, duration, allowed_alerts=None, independent_silences=None,
          recovery_alerts=None, recovery_plan=None, scope=None, force=False, kustomizations=None):
    scope, recovery_alerts, kustomizations = validate_begin_inputs(
        reason, duration, allowed_alerts, independent_silences,
        recovery_alerts, recovery_plan, scope, force, kustomizations=kustomizations,
    )
    with begin_lock() as lock:
        return _begin_locked(
            cluster,
            lock,
            reason,
            duration,
            allowed_alerts=allowed_alerts,
            independent_silences=independent_silences,
            recovery_alerts=recovery_alerts,
            recovery_plan=recovery_plan,
            scope=scope,
            force=force,
            persist_state=False,
            kustomizations=kustomizations,
        )


def coordinated_begin(cluster, reason, duration, allowed_alerts=None, status_api=None,
                      independent_silences=None, recovery_alerts=None, recovery_plan=None, scope=None,
                      force=False, kustomizations=None, owner_pid=None):
    scope, recovery_alerts, kustomizations = validate_begin_inputs(
        reason, duration, allowed_alerts, independent_silences,
        recovery_alerts, recovery_plan, scope, force, kustomizations=kustomizations,
    )
    with begin_lock(owner_pid) as lock:
        return _begin_locked(
            cluster,
            lock,
            reason,
            duration,
            allowed_alerts=allowed_alerts,
            status_api=status_api,
            independent_silences=independent_silences,
            recovery_alerts=recovery_alerts,
            recovery_plan=recovery_plan,
            scope=scope,
            force=force,
            persist_state=True,
            kustomizations=kustomizations,
        )


def renew(cluster, silence_id, duration):
    cluster.require_healthy()
    silences = owned_silences(cluster, silence_id, canonical=True)
    if any(silence.get("status", {}).get("state") != "active" for _, silence in silences):
        states = {member.name: silence.get("status", {}).get("state") for member, silence in silences}
        raise MaintenanceError(f"silence {silence_id} is not active on every member: {states}")
    payload = mutable_silence(silences[0][1])
    payload["endsAt"] = timestamp(utc_now() + duration)
    returned_id = cluster.put_silence(payload)
    if returned_id != silence_id:
        try:
            expire_silence(cluster, returned_id)
        except Exception as cleanup_error:
            print(
                f"warning: failed to expire unexpected replacement silence {returned_id}: {cleanup_error}",
                file=sys.stderr,
            )
        raise MaintenanceError(
            f"renewing silence {silence_id} created unexpected silence {returned_id}"
        )
    try:
        verified, covered, excluded = verify_coverage(
            cluster, silence_id, expected_ends_at=payload["endsAt"]
        )
    except Exception:
        try:
            expire_silence(cluster, silence_id)
        except Exception as cleanup_error:
            print(
                f"warning: failed to expire unverified renewed silence {silence_id}: {cleanup_error}",
                file=sys.stderr,
            )
        raise
    return {
        "silenceId": silence_id,
        "state": verified["status"]["state"],
        "startsAt": verified["startsAt"],
        "endsAt": verified["endsAt"],
        "coveredAlerts": len(covered),
        "coveredAlertNames": covered,
        "excludedAlerts": excluded,
    }


def coordinated_renew(cluster, silence_id, duration):
    state = load_state()
    validate_recovery(state.get("recoveryActiveAlerts"), state.get("recoveryPlan"),
                      duration, state.get("allowedActiveAlerts"))
    if state.get("silenceId") != silence_id:
        raise MaintenanceError(
            f"maintenance state belongs to silence {state.get('silenceId')}, not {silence_id}"
        )
    result = renew(cluster, silence_id, duration)
    state["endsAt"] = result["endsAt"]
    write_state(state)
    result["noticeId"] = state.get("noticeId")
    result["stateFile"] = str(state_path())
    return result


def end(cluster, silence_id):
    silences = owned_silences(cluster, silence_id)
    result = expire_silence(cluster, silence_id)
    return {
        "silenceId": silence_id,
        "state": result["status"]["state"],
        "endedAt": result["endsAt"],
        "reason": silences[0][1]["comment"][len(COMMENT_PREFIX) :],
    }


def post_maintenance_blockers(
    cluster,
    allowed_alerts=None,
    required_clearance=None,
    scope=None,
    kustomizations=None,
    active_alerts_at_begin=None,
    ownership=None,
):
    scope = validate_scope(scope)
    if kustomizations is not None:
        kustomizations = validate_kustomizations(kustomizations)
    use_ownership = uses_kustomization_alert_ownership(kustomizations)
    begin_keys = (
        {alert_identity_key(entry) for entry in (active_alerts_at_begin or [])}
        if use_ownership
        else set()
    )
    resolved_ownership = ownership
    cluster.require_healthy()
    blockers = {}
    reported = {}
    for member, alerts in cluster.all_alerts():
        for alert in alerts:
            labels = alert.get("labels", {})
            alertname = labels.get("alertname", "unknown")
            if alertname in EXCLUDED_ALERTS or labels.get("severity") not in {"warning", "critical"}:
                continue
            # A severity escalation must not turn the incident into a baseline.
            recovery_incident = any(
                alert_matches_selector(alert, {k: v for k, v in selector.items() if k != "severity"})
                for selector in (required_clearance or [])
            )
            key = json.dumps(labels, sort_keys=True)
            if use_ownership:
                if not recovery_incident:
                    if backup_alert(alert):
                        continue
                    is_preexisting = alert_identity_key(alert) in begin_keys
                    is_allowed = any(
                        alert_matches_selector(alert, selector)
                        for selector in (allowed_alerts or [])
                    )
                    if is_preexisting or is_allowed:
                        entry = reported.setdefault(key, reported_alert(alert, members=[]))
                        if member.name not in entry["members"]:
                            entry["members"].append(member.name)
                            entry["members"].sort()
                        continue
                    if resolved_ownership is None:
                        resolved_ownership = build_kustomization_ownership(
                            kustomizations,
                            allow_missing_kustomizations=False,
                        )
                    if not resolved_ownership.owns_alert(alert):
                        entry = reported.setdefault(key, reported_alert(alert, members=[]))
                        if member.name not in entry["members"]:
                            entry["members"].append(member.name)
                            entry["members"].sort()
                        continue
            elif not recovery_incident and (
                nonblocking_alert(alert, scope)
                or any(
                    alert_matches_selector(alert, selector)
                    for selector in (allowed_alerts or [])
                )
            ):
                continue
            blockers.setdefault(key, {"members": [], **compact_alert(alert)})["members"].append(
                member.name
            )
    if blockers:
        details = sorted(blockers.values(), key=lambda item: item["alertname"])
        raise MaintenanceError(
            "refusing to end maintenance while warning/critical alerts remain active: "
            + json.dumps(details, separators=(",", ":"))
        )
    return sorted(
        reported.values(),
        key=lambda item: (item["alertname"], json.dumps(item, sort_keys=True)),
    )


def coordinated_end(cluster, silence_id, status_api=None):
    state = load_state()
    if state.get("silenceId") != silence_id:
        raise MaintenanceError(
            f"maintenance state belongs to silence {state.get('silenceId')}, not {silence_id}"
        )
    notice_id = state.get("noticeId")
    allowed_active_alerts = validate_persisted_alert_selectors(
        state.get("allowedActiveAlerts", []), "allowedActiveAlerts"
    )
    recovery_alerts = validate_persisted_alert_selectors(
        state.get("recoveryActiveAlerts", []), "recoveryActiveAlerts"
    )
    raw_kustomizations = state.get("kustomizations")
    kustomizations = (
        validate_kustomizations(raw_kustomizations)
        if raw_kustomizations is not None
        else None
    )
    active_alerts_at_begin = validate_persisted_alerts(
        state.get("activeAlertsAtBegin", []), "activeAlertsAtBegin"
    )
    # Ending a forced window only makes alerts visible again, so nothing holds it open.
    reported_alerts = []
    if state.get("forced") is not True:
        reported_alerts = post_maintenance_blockers(
            cluster,
            allowed_active_alerts,
            recovery_alerts,
            state.get("maintenanceScope"),
            kustomizations=kustomizations,
            active_alerts_at_begin=active_alerts_at_begin,
        )
    current = status(cluster, silence_id)
    if current["state"] == "active":
        result = end(cluster, silence_id)
        state["alertmanagerEndedAt"] = result["endedAt"]
        write_state(state)
    elif current["state"] == "expired":
        result = {
            "silenceId": silence_id,
            "state": "expired",
            "endedAt": current["endsAt"],
            "reason": current["reason"],
        }
        state["alertmanagerEndedAt"] = result["endedAt"]
        write_state(state)
    else:
        raise MaintenanceError(
            f"silence {silence_id} is in unexpected state {current['state']!r}"
        )
    if notice_id:
        (status_api or StatusApi()).resolve_notice(notice_id)
    clear_state(silence_id)
    result["noticeId"] = notice_id
    result["noticeState"] = "resolved" if notice_id else "not-posted"
    result["reportedAlerts"] = reported_alerts
    return result


def coordinated_repair(cluster, silence_id, allowed_alerts=None, status_api=None):
    state = load_state()
    if state.get("silenceId") != silence_id:
        raise MaintenanceError(
            f"maintenance state belongs to silence {state.get('silenceId')}, not {silence_id}"
        )
    cluster.require_healthy()
    retained = [member.get_optional_silence(silence_id) for member in cluster.members]
    if all(silence is None for silence in retained):
        recorded_end = state.get("alertmanagerEndedAt") or state.get("endsAt")
        ended_at = parse_timestamp(recorded_end)
        if ended_at > utc_now():
            raise MaintenanceError(
                f"repair cannot treat absent silence {silence_id} as expired before {recorded_end}"
            )
        current = {
            "silenceId": silence_id,
            "state": "expired",
            "endsAt": recorded_end,
            "reason": state.get("reason", "unknown maintenance"),
        }
    elif any(silence is None for silence in retained):
        raise MaintenanceError(
            f"Alertmanager members disagree whether silence {silence_id} exists"
        )
    else:
        retained_silences = [silence for silence in retained if silence is not None]
        for member, silence in zip(cluster.members, retained_silences, strict=True):
            if (
                silence.get("id") != silence_id
                or silence.get("createdBy") != MANAGED_BY
                or not silence.get("comment", "").startswith(COMMENT_PREFIX)
            ):
                raise MaintenanceError(
                    f"silence {silence_id} on {member.name} is not the expected owned silence"
                )
        if len({silence_definition_signature(silence) for silence in retained_silences}) != 1:
            raise MaintenanceError("Alertmanager members report divergent silence definitions")
        states = {silence.get("status", {}).get("state") for silence in retained_silences}
        if len(states) != 1:
            raise MaintenanceError(
                f"Alertmanager members report divergent silence states for {silence_id}"
            )
        silence = retained_silences[0]
        current = {
            "silenceId": silence_id,
            "state": next(iter(states)),
            "endsAt": silence.get("endsAt"),
            "reason": silence["comment"][len(COMMENT_PREFIX) :],
        }
    if current["state"] != "expired":
        raise MaintenanceError(
            f"repair requires an expired owned silence; {silence_id} is {current['state']!r}"
        )
    persisted_active_alerts = validate_persisted_alert_selectors(
        state.get("allowedActiveAlerts", []), "allowedActiveAlerts"
    )
    persisted_repair_alerts = validate_persisted_alert_selectors(
        state.get("allowedRepairAlerts", []), "allowedRepairAlerts"
    )
    repair_alerts = [*persisted_repair_alerts, *(allowed_alerts or [])]
    recovery_alerts = validate_persisted_alert_selectors(
        state.get("recoveryActiveAlerts", []), "recoveryActiveAlerts"
    )
    raw_kustomizations = state.get("kustomizations")
    kustomizations = (
        validate_kustomizations(raw_kustomizations)
        if raw_kustomizations is not None
        else None
    )
    active_alerts_at_begin = validate_persisted_alerts(
        state.get("activeAlertsAtBegin", []), "activeAlertsAtBegin"
    )
    reported_alerts = []
    if state.get("forced") is not True:
        reported_alerts = post_maintenance_blockers(
            cluster,
            [*persisted_active_alerts, *repair_alerts],
            recovery_alerts,
            state.get("maintenanceScope"),
            kustomizations=kustomizations,
            active_alerts_at_begin=active_alerts_at_begin,
        )
    state_changed = False
    if repair_alerts != persisted_repair_alerts:
        state["allowedRepairAlerts"] = repair_alerts
        state_changed = True
    if state.get("alertmanagerEndedAt") != current["endsAt"]:
        state["alertmanagerEndedAt"] = current["endsAt"]
        state_changed = True
    if state_changed:
        write_state(state)
    notice_id = state.get("noticeId")
    if notice_id:
        (status_api or StatusApi()).resolve_notice(notice_id)
    clear_state(silence_id)
    return {
        "silenceId": silence_id,
        "state": "expired",
        "endedAt": current["endsAt"],
        "reason": current["reason"],
        "noticeId": notice_id,
        "noticeState": "resolved" if notice_id else "not-posted",
        "repairState": "cleared",
        "reportedAlerts": reported_alerts,
    }


def status(cluster, silence_id):
    silences = owned_silences(cluster, silence_id)
    states = {member.name: silence.get("status", {}).get("state") for member, silence in silences}
    if len(set(states.values())) != 1:
        raise MaintenanceError(f"Alertmanager members report divergent silence states: {states}")
    silence = silences[0][1]
    return {
        "silenceId": silence_id,
        "state": next(iter(states.values())),
        "memberStates": states,
        "startsAt": silence.get("startsAt"),
        "endsAt": silence.get("endsAt"),
        "reason": silence["comment"][len(COMMENT_PREFIX) :],
        "kustomizations": silence_kustomizations(silence),
        "matchers": silence.get("matchers", []),
    }


def _probe(cluster, lock):
    lock.assert_healthy()
    peers = cluster.require_healthy()
    probe_name = os.environ.get(
        "MAINTENANCE_PROBE_ALERTNAME",
        f"__ClusterMaintenanceLifecycleProbe_{uuid.uuid4().hex}__",
    )
    for member, alerts in cluster.all_alerts():
        if any(alert.get("labels", {}).get("alertname") == probe_name for alert in alerts):
            raise MaintenanceError(
                f"probe alert name collision exists on {member.name}; no silence was created"
            )
    now = utc_now()
    payload = {
        "matchers": [
            {"name": "alertname", "value": probe_name, "isRegex": False, "isEqual": True}
        ],
        "startsAt": timestamp(now),
        "endsAt": timestamp(now + dt.timedelta(minutes=2)),
        "createdBy": MANAGED_BY,
        "comment": COMMENT_PREFIX + "API lifecycle probe",
    }
    silence_id = None
    action_error = None
    result = None
    try:
        silence_id = cluster.put_silence(payload)
        deadline = time.monotonic() + VERIFY_TIMEOUT_SECONDS
        states = {}
        definitions_match = False
        definition_details = []
        while time.monotonic() < deadline:
            try:
                silences = cluster.get_silences(silence_id)
                definition_details = [
                    {
                        "member": member.name,
                        "matchers": matcher_signature(silence.get("matchers", [])),
                        "startsAt": silence.get("startsAt"),
                        "endsAt": silence.get("endsAt"),
                        "createdBy": silence.get("createdBy"),
                        "comment": silence.get("comment"),
                    }
                    for member, silence in silences
                ]
                member_definitions = {
                    (
                        tuple(matcher_signature(silence.get("matchers", []))),
                        silence.get("startsAt"),
                        silence.get("endsAt"),
                        silence.get("createdBy"),
                        silence.get("comment"),
                    )
                    for _, silence in silences
                }
                expected_start = parse_timestamp(payload["startsAt"])
                expected_end = parse_timestamp(payload["endsAt"])
                definitions_match = len(member_definitions) == 1 and all(
                    matcher_signature(silence.get("matchers", []))
                    == matcher_signature(payload["matchers"])
                    and silence.get("createdBy") == payload["createdBy"]
                    and silence.get("comment") == payload["comment"]
                    and expected_start
                    <= parse_timestamp(silence.get("startsAt"))
                    <= expected_start + dt.timedelta(seconds=5)
                    and parse_timestamp(silence.get("endsAt")) == expected_end
                    for _, silence in silences
                )
                states = {
                    member.name: silence.get("status", {}).get("state")
                    for member, silence in silences
                }
                if (
                    definitions_match
                    and states
                    and all(state == "active" for state in states.values())
                ):
                    break
            except MaintenanceError:
                pass
            time.sleep(0.5)
        else:
            raise MaintenanceError(
                f"probe silence {silence_id} did not converge on every member: "
                f"definitionsMatch={definitions_match}, states={states}, "
                f"definitions={definition_details}"
            )
        matching = []
        for member, alerts in cluster.all_alerts():
            for alert in alerts:
                if silence_id in (alert.get("status", {}).get("silencedBy") or []):
                    matching.append({"member": member.name, **compact_alert(alert)})
        if matching:
            raise MaintenanceError(f"probe silence unexpectedly matched active alerts: {matching}")
        lock.assert_healthy()
        result = {
            "silenceId": silence_id,
            "createdState": "active",
            "matchedAlerts": 0,
            "alertmanagerMembers": peers,
        }
    except Exception as exc:
        action_error = exc
    finally:
        cleanup_error = None
        if silence_id:
            try:
                expired = expire_silence(cluster, silence_id)
                if result is not None:
                    result["finalState"] = expired["status"]["state"]
            except Exception as exc:
                cleanup_error = exc
        if cleanup_error:
            if action_error:
                raise MaintenanceError(
                    f"probe failed ({action_error}) and cleanup failed ({cleanup_error})"
                ) from action_error
            raise cleanup_error
        if action_error:
            raise action_error
    return result


def probe(cluster):
    with begin_lock() as lock:
        return _probe(cluster, lock)
