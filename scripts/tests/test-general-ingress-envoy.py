#!/usr/bin/env python3
"""Transition contract for the general NGINX-to-Envoy route estate."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from lib.test_helpers import REPO_ROOT, load_yaml_docs

EXPECTED_ROUTE_NAMES = set([
    'adguard-home-origin-envoy',
    'adguard-home-secondary-envoy',
    'adguard-home-tertiary-envoy',
    'alertmanager-envoy',
    'atuin-envoy',
    'audiobookshelf-envoy',
    'calibre-web-automated-envoy',
    'ceph-objectstore-envoy',
    'changedetection-envoy',
    'convex-actions-envoy',
    'convex-api-envoy',
    'convex-dashboard-envoy',
    'cowtail-envoy',
    'cwa-bdl-envoy',
    'documenso-envoy',
    'firecrawl-envoy',
    'flux-webhook-envoy',
    'gatus-envoy',
    'gitmirror-envoy',
    'grafana-envoy',
    'grimmory-envoy',
    'hermes-webhooks-envoy',
    'home-assistant-envoy',
    'hubble-ui-envoy',
    'konflate-envoy',
    'konflate-webhook-envoy',
    'n8n-envoy',
    'onepassword-connect-envoy',
    'pasta-envoy',
    'plex-envoy',
    'pocket-id-envoy',
    'prometheus-envoy',
    'renovate-envoy',
    'romm-envoy',
    'rook-ceph-dashboard-envoy',
    'searxng-envoy',
    'seerr-envoy',
    'siren-envoy',
    'stash-envoy',
    'tautulli-envoy',
    'tracearr-envoy',
    'tubearchivist-envoy',
    'web-static-envoy',
    'wizarr-envoy',
    'zoo-fleet-envoy',
])
EXPECTED = [
    ('adguard-home-origin-envoy', 'envoy-internal', 'adguard.${HOME_DOMAIN}', 'PathPrefix', '/', 'adguard-home-origin', 3000, ''),
    ('adguard-home-secondary-envoy', 'envoy-internal', 'adguard-secondary.${HOME_DOMAIN}', 'PathPrefix', '/', 'adguard-home-secondary', 3000, ''),
    ('adguard-home-tertiary-envoy', 'envoy-internal', 'adguard-tertiary.${HOME_DOMAIN}', 'PathPrefix', '/', 'adguard-home-tertiary', 3000, ''),
    ('alertmanager-envoy', 'envoy-internal', 'alertmanager.${HOME_DOMAIN}', 'PathPrefix', '/', 'kube-prometheus-stack-alertmanager', 9093, ''),
    ('atuin-envoy', 'envoy-external', 'atuin.${HOME_DOMAIN}', 'PathPrefix', '/', 'atuin', 80, ''),
    ('audiobookshelf-envoy', 'envoy-internal', 'audiobookshelf.${HOME_DOMAIN}', 'PathPrefix', '/', 'audiobookshelf', 80, ''),
    ('calibre-web-automated-envoy', 'envoy-internal', 'calibre.${HOME_DOMAIN}', 'PathPrefix', '/', 'calibre-web-automated', 8083, ''),
    ('ceph-objectstore-envoy', 'envoy-internal', 'rgw.${HOME_DOMAIN}', 'PathPrefix', '/', 'rook-ceph-rgw-ceph-objectstore', 80, ''),
    ('changedetection-envoy', 'envoy-internal', 'changedetection.${HOME_DOMAIN}', 'PathPrefix', '/', 'changedetection-app', 5000, ''),
    ('convex-actions-envoy', 'envoy-internal', 'convex-actions.${HOME_DOMAIN}', 'PathPrefix', '/', 'convex-backend', 3211, ''),
    ('convex-api-envoy', 'envoy-internal', 'convex-api.${HOME_DOMAIN}', 'PathPrefix', '/', 'convex-backend', 3210, ''),
    ('convex-dashboard-envoy', 'envoy-internal', 'convex.${HOME_DOMAIN}', 'PathPrefix', '/', 'convex-dashboard', 6791, ''),
    ('cowtail-envoy', 'envoy-external', 'cowtail.${HOME_DOMAIN}', 'PathPrefix', '/', 'cowtail', 80, '86400s'),
    ('cwa-bdl-envoy', 'envoy-internal', 'books.${HOME_DOMAIN}', 'PathPrefix', '/', 'cwa-bdl', 8084, ''),
    ('documenso-envoy', 'envoy-internal', 'documenso.${HOME_DOMAIN}', 'PathPrefix', '/', 'documenso', 3000, ''),
    ('firecrawl-envoy', 'envoy-internal', 'firecrawl.${HOME_DOMAIN}', 'PathPrefix', '/', 'firecrawl-api', 3002, ''),
    ('flux-webhook-envoy', 'envoy-external', 'flux-webhook.${HOME_DOMAIN}', 'PathPrefix', '/hook/', 'webhook-receiver', 80, ''),
    ('gatus-envoy', 'envoy-internal', 'gatus.${HOME_DOMAIN}', 'PathPrefix', '/', 'gatus', 80, ''),
    ('gitmirror-envoy', 'envoy-external', 'gitmirror.${HOME_DOMAIN}', 'PathPrefix', '/webhooks/github', 'git-mirror-operator-github-webhook-service', 8082, ''),
    ('grafana-envoy', 'envoy-internal', 'grafana.${HOME_DOMAIN}', 'PathPrefix', '/', 'grafana-v5-service', 3000, ''),
    ('grimmory-envoy', 'envoy-internal', 'grimmory.${HOME_DOMAIN}', 'PathPrefix', '/', 'grimmory', 6060, ''),
    ('hermes-webhooks-envoy', 'envoy-external', 'hermes-webhooks.${HOME_DOMAIN}', 'Exact', '/webhooks/firecrawl-automation', 'hermes-webhooks', 80, ''),
    ('home-assistant-envoy', 'envoy-internal', 'ha.${HOME_DOMAIN}', 'PathPrefix', '/', 'home-assistant', 8123, ''),
    ('hubble-ui-envoy', 'envoy-internal', 'hubble.${HOME_DOMAIN}', 'PathPrefix', '/', 'hubble-ui', 80, ''),
    ('konflate-envoy', 'envoy-internal', 'konflate.${HOME_DOMAIN}', 'PathPrefix', '/', 'konflate', 8080, ''),
    ('konflate-webhook-envoy', 'envoy-external', 'konflate-hooks.${HOME_DOMAIN}', 'Exact', '/hooks', 'konflate', 8080, ''),
    ('n8n-envoy', 'envoy-internal', 'n8n.${HOME_DOMAIN}', 'PathPrefix', '/', 'n8n', 5678, ''),
    ('onepassword-connect-envoy', 'envoy-internal', 'op-connect.${HOME_DOMAIN}', 'PathPrefix', '/', 'onepassword-connect', 8080, ''),
    ('pasta-envoy', 'envoy-internal', 'pasta.${HOME_DOMAIN}', 'PathPrefix', '/', 'pasta', 80, ''),
    ('plex-envoy', 'envoy-external,envoy-internal', 'plex.${HOME_DOMAIN}', 'PathPrefix', '/', 'plex', 32400, ''),
    ('pocket-id-envoy', 'envoy-internal', 'sso.${HOME_DOMAIN}', 'PathPrefix', '/', 'pocket-id', 1411, ''),
    ('prometheus-envoy', 'envoy-internal', 'prometheus.${HOME_DOMAIN}', 'PathPrefix', '/', 'kube-prometheus-stack-prometheus', 9090, ''),
    ('renovate-envoy', 'envoy-external', 'renovate.${HOME_DOMAIN}', 'PathPrefix', '/', 'renovate', 8080, ''),
    ('romm-envoy', 'envoy-internal', 'romm.${HOME_DOMAIN}', 'PathPrefix', '/', 'romm', 8080, ''),
    ('rook-ceph-dashboard-envoy', 'envoy-internal', 'rook.${HOME_DOMAIN}', 'PathPrefix', '/', 'rook-ceph-mgr-dashboard', 7000, ''),
    ('searxng-envoy', 'envoy-internal', 'searxng.${HOME_DOMAIN}', 'PathPrefix', '/', 'searxng', 8080, ''),
    ('seerr-envoy', 'envoy-external', 'requests.${HOME_DOMAIN}', 'PathPrefix', '/', 'seerr', 80, ''),
    ('siren-envoy', 'envoy-internal', 'siren.${HOME_DOMAIN}', 'PathPrefix', '/', 'siren', 3000, ''),
    ('stash-envoy', 'envoy-internal', 'stash.${HOME_DOMAIN}', 'PathPrefix', '/', 'stash', 80, ''),
    ('tautulli-envoy', 'envoy-internal', 'tautulli.${HOME_DOMAIN}', 'PathPrefix', '/', 'tautulli', 80, ''),
    ('tracearr-envoy', 'envoy-internal', 'tracearr.${HOME_DOMAIN}', 'PathPrefix', '/', 'tracearr', 3000, ''),
    ('tubearchivist-envoy', 'envoy-internal', 'tube.${HOME_DOMAIN}', 'PathPrefix', '/', 'tubearchivist', 8000, ''),
    ('web-static-envoy', 'envoy-external', 'static.${HOME_DOMAIN}', 'PathPrefix', '/', 'web-static', 80, ''),
    ('wizarr-envoy', 'envoy-external', 'join.${HOME_DOMAIN}', 'PathPrefix', '/', 'wizarr', 5690, ''),
    ('zoo-fleet-envoy', 'envoy-external', 'fleet.${HOME_DOMAIN}', 'PathPrefix', '/', 'zoo-fleet', 3000, '300s'),
]

_PLACEHOLDER_RE = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def route_rows(document: dict) -> list[tuple]:
    name = document["metadata"]["name"]
    parent_names = ",".join(sorted(ref["name"] for ref in document["spec"]["parentRefs"]))
    hostnames = document["spec"]["hostnames"]
    if len(hostnames) != 1:
        raise AssertionError(f"{name} must declare exactly one hostname")
    host = hostnames[0]
    rows = []
    for rule in document["spec"]["rules"]:
        backends = rule.get("backendRefs") or []
        if not backends:
            continue
        matches = rule.get("matches") or [{"path": {"type": "PathPrefix", "value": "/"}}]
        timeout = str((rule.get("timeouts") or {}).get("request", ""))
        for backend in backends:
            for match in matches:
                path = match.get("path") or {"type": "PathPrefix", "value": "/"}
                rows.append((
                    name,
                    parent_names,
                    host,
                    path.get("type", "PathPrefix"),
                    path.get("value", "/"),
                    backend["name"],
                    int(backend["port"]),
                    timeout,
                ))
    return rows


def _dir_may_emit_httproute(app_dir: Path) -> bool:
    for kust in app_dir.rglob("kustomization.yaml"):
        text = kust.read_text(encoding="utf-8")
        if "httproute" in text or "envoy-httproute-" in text:
            return True
    return False


def _flux_envsubst(text: str, env: dict[str, str]) -> str:
    local_env = env.copy()
    for name in _PLACEHOLDER_RE.findall(text):
        local_env.setdefault(name, "${" + name + "}")
    return subprocess.run(
        ["flux", "envsubst"],
        input=text,
        text=True,
        stdout=subprocess.PIPE,
        env=local_env,
        check=True,
    ).stdout


def _render_httproutes(entry: tuple[Path, dict[str, str]]) -> list[dict]:
    app_dir, substitutions = entry
    rendered = subprocess.check_output(
        ["kubectl", "kustomize", str(app_dir)],
        cwd=REPO_ROOT,
        text=True,
    )
    if "kind: HTTPRoute" not in rendered:
        return []
    env = os.environ.copy()
    managed = []
    for key, value in substitutions.items():
        env[key] = str(value)
        managed.append(key)
    for _ in range(len(managed) + 1):
        changed = False
        for key in managed:
            updated = _flux_envsubst(env[key], env).rstrip("\n")
            if updated != env[key]:
                env[key] = updated
                changed = True
        if not changed:
            break
    documents = re.split(r"(?m)^---[ \t]*\n", rendered)
    rendered_docs = []
    for doc in documents:
        if re.search(
            r'(?m)^\s*kustomize\.toolkit\.fluxcd\.io/substitute:\s*(?:"disabled"|disabled)\s*$',
            doc,
        ):
            rendered_docs.append(doc)
        elif "kind: HTTPRoute" in doc:
            rendered_docs.append(_flux_envsubst(doc, env))
    if not rendered_docs:
        return []
    substituted = "---\n".join(rendered_docs)
    raw_json = subprocess.run(
        ["yq", "-o=json", "-N", "eval-all", "[.]", "-"],
        input=substituted,
        text=True,
        stdout=subprocess.PIPE,
        check=True,
    ).stdout
    docs = json.loads(raw_json)
    return [doc for doc in docs if isinstance(doc, dict) and doc.get("kind") == "HTTPRoute"]


def main() -> int:
    targets: list[tuple[Path, dict[str, str]]] = []
    seen_dirs: set[Path] = set()
    for ks_path in sorted(REPO_ROOT.glob("kubernetes/apps/**/ks.yaml")):
        for doc in load_yaml_docs(ks_path, eval_all=True, cwd=REPO_ROOT):
            if not isinstance(doc, dict) or doc.get("kind") != "Kustomization":
                continue
            spec_path = (doc.get("spec") or {}).get("path")
            if not isinstance(spec_path, str):
                continue
            app_dir = (REPO_ROOT / spec_path.removeprefix("./")).resolve()
            if app_dir in seen_dirs or not (app_dir / "kustomization.yaml").is_file():
                continue
            if not _dir_may_emit_httproute(app_dir):
                continue
            seen_dirs.add(app_dir)
            subs = ((doc.get("spec") or {}).get("postBuild") or {}).get("substitute") or {}
            targets.append((app_dir, subs))

    observed = []
    observed_names = set()
    with ThreadPoolExecutor(max_workers=8) as pool:
        for docs in pool.map(_render_httproutes, targets):
            for document in docs:
                name = document["metadata"]["name"]
                if name not in EXPECTED_ROUTE_NAMES:
                    continue
                if document.get("apiVersion") != "gateway.networking.k8s.io/v1":
                    raise AssertionError(f"{name} must use gateway.networking.k8s.io/v1")
                observed_names.add(name)
                observed.extend(route_rows(document))

    missing = sorted(EXPECTED_ROUTE_NAMES - observed_names)
    unexpected = sorted(observed_names - EXPECTED_ROUTE_NAMES)
    if missing or unexpected:
        raise AssertionError(f"route name mismatch: missing={missing} unexpected={unexpected}")
    if sorted(observed) != EXPECTED:
        expected_only = sorted(set(EXPECTED) - set(observed))
        observed_only = sorted(set(observed) - set(EXPECTED))
        raise AssertionError(f"route contract changed: expected_only={expected_only} observed_only={observed_only}")
    print(f"ok: general Envoy route contract ({len(observed_names)} routes, {len(observed)} path/backend bindings)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (AssertionError, subprocess.CalledProcessError) as error:
        print(f"general Envoy route contract failed: {error}", file=sys.stderr)
        raise SystemExit(1)
