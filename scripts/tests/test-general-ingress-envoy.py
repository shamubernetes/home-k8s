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
    'renovate-webhook-external',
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
    ('audiobookshelf-envoy', 'envoy-internal', 'audiobookshelf.${HOME_DOMAIN}', 'PathPrefix', '/', 'audiobookshelf', 80, '0s'),
    ('calibre-web-automated-envoy', 'envoy-internal', 'calibre.${HOME_DOMAIN}', 'PathPrefix', '/', 'calibre-web-automated', 8083, ''),
    ('ceph-objectstore-envoy', 'envoy-internal', 'rgw.${HOME_DOMAIN}', 'PathPrefix', '/', 'rook-ceph-rgw-ceph-objectstore', 80, '0s'),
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
    ('home-assistant-envoy', 'envoy-internal', 'ha.${HOME_DOMAIN}', 'PathPrefix', '/', 'home-assistant', 8123, '0s'),
    ('hubble-ui-envoy', 'envoy-internal', 'hubble.${HOME_DOMAIN}', 'PathPrefix', '/', 'hubble-ui', 80, ''),
    ('konflate-envoy', 'envoy-internal', 'konflate.${HOME_DOMAIN}', 'PathPrefix', '/', 'konflate', 8080, ''),
    ('konflate-webhook-envoy', 'envoy-external', 'konflate-hooks.${HOME_DOMAIN}', 'Exact', '/hooks', 'konflate', 8080, ''),
    ('n8n-envoy', 'envoy-internal', 'n8n.${HOME_DOMAIN}', 'PathPrefix', '/', 'n8n', 5678, ''),
    ('onepassword-connect-envoy', 'envoy-internal', 'op-connect.${HOME_DOMAIN}', 'PathPrefix', '/', 'onepassword-connect', 8080, ''),
    ('pasta-envoy', 'envoy-internal', 'pasta.${HOME_DOMAIN}', 'PathPrefix', '/', 'pasta', 80, ''),
    ('plex-envoy', 'envoy-external,envoy-internal', 'plex.${HOME_DOMAIN}', 'PathPrefix', '/', 'plex', 32400, '0s'),
    ('pocket-id-envoy', 'envoy-internal', 'sso.${HOME_DOMAIN}', 'PathPrefix', '/', 'pocket-id', 1411, ''),
    ('prometheus-envoy', 'envoy-internal', 'prometheus.${HOME_DOMAIN}', 'PathPrefix', '/', 'kube-prometheus-stack-prometheus', 9090, ''),
    ('renovate-envoy', 'envoy-internal', 'renovate.${HOME_DOMAIN}', 'PathPrefix', '/', 'renovate', 8080, ''),
    ('renovate-webhook-external', 'envoy-external', 'renovate.${HOME_DOMAIN}', 'Exact', '/webhook', 'renovate', 8080, ''),
    ('romm-envoy', 'envoy-internal', 'romm.${HOME_DOMAIN}', 'PathPrefix', '/', 'romm', 8080, '0s'),
    ('rook-ceph-dashboard-envoy', 'envoy-internal', 'rook.${HOME_DOMAIN}', 'PathPrefix', '/', 'rook-ceph-mgr-dashboard', 7000, ''),
    ('searxng-envoy', 'envoy-internal', 'searxng.${HOME_DOMAIN}', 'PathPrefix', '/', 'searxng', 8080, ''),
    ('seerr-envoy', 'envoy-external', 'requests.${HOME_DOMAIN}', 'PathPrefix', '/', 'seerr', 80, ''),
    ('siren-envoy', 'envoy-internal', 'siren.${HOME_DOMAIN}', 'PathPrefix', '/', 'siren', 3000, ''),
    ('stash-envoy', 'envoy-internal', 'stash.${HOME_DOMAIN}', 'PathPrefix', '/', 'stash', 80, '0s'),
    ('tautulli-envoy', 'envoy-internal', 'tautulli.${HOME_DOMAIN}', 'PathPrefix', '/', 'tautulli', 80, ''),
    ('tracearr-envoy', 'envoy-internal', 'tracearr.${HOME_DOMAIN}', 'PathPrefix', '/', 'tracearr', 3000, ''),
    ('tubearchivist-envoy', 'envoy-internal', 'tube.${HOME_DOMAIN}', 'PathPrefix', '/', 'tubearchivist', 8000, '0s'),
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


def _kustomize_docs(rel_dir: str) -> list[dict]:
    rendered = subprocess.check_output(
        ["kubectl", "kustomize", str(REPO_ROOT / rel_dir)],
        cwd=REPO_ROOT,
        text=True,
    )
    raw_json = subprocess.run(
        ["yq", "-o=json", "-N", "eval-all", "[.]", "-"],
        input=rendered,
        text=True,
        stdout=subprocess.PIPE,
        check=True,
    ).stdout
    return [doc for doc in json.loads(raw_json) if isinstance(doc, dict)]


def validate_envoy_trust_boundaries() -> None:
    envoy_docs = _kustomize_docs("kubernetes/apps/network/envoy-gateway/config")
    ctps = {
        doc["metadata"]["name"]: doc
        for doc in envoy_docs
        if doc.get("kind") == "ClientTrafficPolicy"
    }
    if set(ctps) != {"envoy-internal", "envoy-external"}:
        raise AssertionError(
            f"ClientTrafficPolicy must be split into envoy-internal and envoy-external, got {sorted(ctps)}"
        )
    for name, doc in ctps.items():
        spec = doc.get("spec") or {}
        if spec.get("targetSelectors"):
            raise AssertionError(f"ClientTrafficPolicy/{name} must use explicit targetRefs, not targetSelectors")
        target_refs = spec.get("targetRefs") or []
        if len(target_refs) != 1 or target_refs[0].get("kind") != "Gateway" or target_refs[0].get("name") != name:
            raise AssertionError(f"ClientTrafficPolicy/{name} must target Gateway/{name}, got {target_refs}")

    ext_xff = ((ctps["envoy-external"].get("spec") or {}).get("clientIPDetection") or {}).get("xForwardedFor") or {}
    if ext_xff.get("trustedCIDRs") != ["${CLUSTER_INTERNAL_CIDR}"]:
        raise AssertionError(
            f"ClientTrafficPolicy/envoy-external must scope xForwardedFor.trustedCIDRs to CLUSTER_INTERNAL_CIDR, got {ext_xff}"
        )
    expected_keepalive = {"idleTime": "60s", "interval": "10s", "probes": 3}
    for name, doc in ctps.items():
        spec = doc.get("spec") or {}
        if spec.get("http3") != {}:
            raise AssertionError(f"ClientTrafficPolicy/{name} must enable http3: {{}}, got {spec.get('http3')!r}")
        if (spec.get("http2") or {}).get("onInvalidMessage") != "TerminateStream":
            raise AssertionError(
                f"ClientTrafficPolicy/{name} must set http2.onInvalidMessage=TerminateStream, got {spec.get('http2')!r}"
            )
        if spec.get("tcpKeepalive") != expected_keepalive:
            raise AssertionError(
                f"ClientTrafficPolicy/{name} must set explicit tcpKeepalive={expected_keepalive}, got {spec.get('tcpKeepalive')!r}"
            )
        if ((spec.get("timeout") or {}).get("http") or {}).get("idleTimeout") != "600s":
            raise AssertionError(
                f"ClientTrafficPolicy/{name} must set timeout.http.idleTimeout=600s, got {spec.get('timeout')!r}"
            )

    btp = next(
        (
            doc
            for doc in envoy_docs
            if doc.get("kind") == "BackendTrafficPolicy" and doc.get("metadata", {}).get("name") == "envoy"
        ),
        None,
    )
    if btp is None:
        raise AssertionError("envoy-gateway/config must define BackendTrafficPolicy/envoy")
    btp_spec = btp.get("spec") or {}
    triggers = ((btp_spec.get("retry") or {}).get("retryOn") or {}).get("triggers")
    if triggers != ["reset-before-request"]:
        raise AssertionError(
            f"BackendTrafficPolicy/envoy must retry only on reset-before-request, got {triggers!r}"
        )
    if btp_spec.get("tcpKeepalive") != expected_keepalive:
        raise AssertionError(
            f"BackendTrafficPolicy/envoy must set explicit tcpKeepalive={expected_keepalive}, got {btp_spec.get('tcpKeepalive')!r}"
        )
    btp_http_timeout = (btp_spec.get("timeout") or {}).get("http") or {}
    if btp_http_timeout.get("connectionIdleTimeout") != "4s" or btp_http_timeout.get("requestTimeout") != "120s":
        raise AssertionError(
            f"BackendTrafficPolicy/envoy must set connectionIdleTimeout=4s and requestTimeout=120s, got {btp_http_timeout!r}"
        )
    compressor_types = [entry.get("type") for entry in (btp_spec.get("compressor") or [])]
    if compressor_types != ["Zstd", "Brotli", "Gzip"]:
        raise AssertionError(
            f"BackendTrafficPolicy/envoy must configure Zstd/Brotli/Gzip compressors, got {compressor_types!r}"
        )

    envoy_proxy = next(
        (
            doc
            for doc in envoy_docs
            if doc.get("kind") == "EnvoyProxy" and doc.get("metadata", {}).get("name") == "envoy"
        ),
        None,
    )
    if envoy_proxy is None:
        raise AssertionError("envoy-gateway/config must define EnvoyProxy/envoy")
    proxy_spec = envoy_proxy.get("spec") or {}
    envoy_service = (((proxy_spec.get("provider") or {}).get("kubernetes") or {}).get("envoyService")) or {}
    if envoy_service.get("allocateLoadBalancerNodePorts") is not False:
        raise AssertionError(
            f"EnvoyProxy/envoy must disable allocateLoadBalancerNodePorts, got {envoy_service!r}"
        )
    prom_compression = (((proxy_spec.get("telemetry") or {}).get("metrics") or {}).get("prometheus") or {}).get(
        "compression"
    ) or {}
    if prom_compression.get("type") != "Zstd":
        raise AssertionError(
            f"EnvoyProxy/envoy must enable Zstd compression for Prometheus metrics, got {prom_compression!r}"
        )

    envoy_ext_nps = [
        doc
        for doc in envoy_docs
        if doc.get("kind") == "NetworkPolicy" and doc.get("metadata", {}).get("name") == "envoy-external"
    ]
    if len(envoy_ext_nps) != 1:
        raise AssertionError("envoy-gateway/config must define NetworkPolicy/envoy-external")
    ext_np_spec = envoy_ext_nps[0].get("spec") or {}
    if (ext_np_spec.get("podSelector") or {}).get("matchLabels", {}).get(
        "gateway.envoyproxy.io/owning-gateway-name"
    ) != "envoy-external":
        raise AssertionError("NetworkPolicy/envoy-external must select envoy-external proxy pods")
    if ext_np_spec.get("policyTypes") != ["Ingress"]:
        raise AssertionError("NetworkPolicy/envoy-external must declare policyTypes: [Ingress]")
    ext_ingress = ext_np_spec.get("ingress") or []
    has_cloudflared = any(
        any(
            (peer.get("podSelector") or {}).get("matchLabels")
            == {"app.kubernetes.io/name": "cloudflared", "app.kubernetes.io/instance": "cloudflared"}
            and "namespaceSelector" not in peer
            for peer in (rule.get("from") or [])
        )
        and any(p.get("port") == 10443 and p.get("protocol") == "TCP" for p in (rule.get("ports") or []))
        for rule in ext_ingress
    )
    has_tailscale_router = any(
        any(
            (peer.get("namespaceSelector") or {}).get("matchLabels", {}).get("kubernetes.io/metadata.name")
            == "tailscale"
            and (peer.get("podSelector") or {}).get("matchLabels")
            == {
                "tailscale.com/parent-resource": "titans-subnet-router",
                "tailscale.com/parent-resource-type": "connector",
            }
            for peer in (rule.get("from") or [])
        )
        and {(p.get("protocol"), p.get("port")) for p in (rule.get("ports") or [])} >= {("TCP", 10080), ("TCP", 10443)}
        for rule in ext_ingress
    )
    has_non_pod_external = any(
        any(
            (peer.get("ipBlock") or {}).get("cidr") == "0.0.0.0/0"
            and "${CLUSTER_INTERNAL_CIDR}" in ((peer.get("ipBlock") or {}).get("except") or [])
            for peer in (rule.get("from") or [])
        )
        for rule in ext_ingress
    )
    has_prometheus = any(
        any(
            (peer.get("namespaceSelector") or {}).get("matchLabels", {}).get("kubernetes.io/metadata.name")
            == "observability"
            and (peer.get("podSelector") or {}).get("matchLabels", {}).get("app.kubernetes.io/name") == "prometheus"
            for peer in (rule.get("from") or [])
        )
        and any(p.get("port") == 19001 and p.get("protocol") == "TCP" for p in (rule.get("ports") or []))
        for rule in ext_ingress
    )
    if not (has_cloudflared and has_tailscale_router and has_non_pod_external and has_prometheus):
        raise AssertionError(
            "NetworkPolicy/envoy-external must permit cloudflared:10443, tailscale/titans-subnet-router:10080/10443, non-pod external traffic excluding CLUSTER_INTERNAL_CIDR, and observability/prometheus:19001"
        )

    pelican_docs = _kustomize_docs("kubernetes/apps/services/pelican/app")
    pelican_nps = [
        doc
        for doc in pelican_docs
        if doc.get("kind") == "NetworkPolicy" and doc.get("metadata", {}).get("name") == "pelican"
    ]
    if len(pelican_nps) != 1:
        raise AssertionError("services/pelican/app must define NetworkPolicy/pelican")
    pelican_spec = pelican_nps[0].get("spec") or {}
    if pelican_spec.get("policyTypes") != ["Ingress"]:
        raise AssertionError("NetworkPolicy/pelican must declare policyTypes: [Ingress]")
    pelican_ingress = pelican_spec.get("ingress") or []
    if len(pelican_ingress) != 1:
        raise AssertionError(f"NetworkPolicy/pelican must have exactly one ingress rule, got {pelican_ingress}")
    pelican_from = pelican_ingress[0].get("from") or []
    pelican_ports = pelican_ingress[0].get("ports") or []
    if pelican_from != [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "network"}},
            "podSelector": {"matchLabels": {"gateway.envoyproxy.io/owning-gateway-name": "envoy-external"}},
        }
    ] or pelican_ports != [{"protocol": "TCP", "port": 80}]:
        raise AssertionError(
            f"NetworkPolicy/pelican must permit TCP 80 only from network/envoy-external pods, got from={pelican_from} ports={pelican_ports}"
        )

    echo_docs = _kustomize_docs("kubernetes/apps/network/echo-server/app")
    echo_hr = next((doc for doc in echo_docs if doc.get("kind") == "HelmRelease"), None)
    if echo_hr is None:
        raise AssertionError("network/echo-server/app must include HelmRelease/echo-server")
    echo_route = ((echo_hr.get("spec") or {}).get("values") or {}).get("route", {}).get("app") or {}
    echo_rules = echo_route.get("rules") or []
    block_rule = next((r for r in echo_rules if r.get("name") == "block-metrics"), None)
    if block_rule is None:
        raise AssertionError("echo-server route must define a block-metrics rule matching PathPrefix /metrics")
    if block_rule.get("backendRefs"):
        raise AssertionError("echo-server block-metrics rule must not forward to any backendRefs")
    if block_rule.get("matches") != [{"path": {"type": "PathPrefix", "value": "/metrics"}}]:
        raise AssertionError(f"echo-server block-metrics rule must match PathPrefix /metrics, got {block_rule.get('matches')}")
    echo_sp = next(
        (
            doc
            for doc in echo_docs
            if doc.get("kind") == "SecurityPolicy"
            and doc.get("metadata", {}).get("name") == "echo-server-block-metrics"
        ),
        None,
    )
    if echo_sp is None:
        raise AssertionError("network/echo-server/app must include SecurityPolicy/echo-server-block-metrics")
    echo_sp_spec = echo_sp.get("spec") or {}
    if echo_sp_spec.get("targetRefs") != [
        {
            "group": "gateway.networking.k8s.io",
            "kind": "HTTPRoute",
            "name": "echo-server",
            "sectionName": "block-metrics",
        }
    ] or (echo_sp_spec.get("authorization") or {}).get("defaultAction") != "Deny":
        raise AssertionError(
            f"SecurityPolicy/echo-server-block-metrics must deny HTTPRoute/echo-server sectionName block-metrics, got {echo_sp_spec}"
        )

    renovate_docs = _kustomize_docs("kubernetes/apps/renovate/renovate/app")
    renovate_routes = {
        doc["metadata"]["name"]: doc
        for doc in renovate_docs
        if doc.get("kind") == "HTTPRoute"
    }
    if set(renovate_routes) != {"renovate-envoy", "renovate-webhook-external"}:
        raise AssertionError(
            f"renovate/app must split HTTPRoutes into renovate-envoy and renovate-webhook-external, got {sorted(renovate_routes)}"
        )
    ext_rules = (renovate_routes["renovate-webhook-external"].get("spec") or {}).get("rules") or []
    if len(ext_rules) != 2:
        raise AssertionError(
            f"HTTPRoute/renovate-webhook-external must define exactly webhook + 404 fallback rules, got {ext_rules}"
        )
    webhook_rule, fallback_rule = ext_rules
    if webhook_rule.get("matches") != [
        {"method": "POST", "path": {"type": "Exact", "value": "/webhook"}}
    ] or webhook_rule.get("backendRefs") != [{"name": "renovate", "port": 8080}]:
        raise AssertionError(
            f"HTTPRoute/renovate-webhook-external rule 0 must forward only POST Exact /webhook to renovate:8080, got {webhook_rule}"
        )
    if fallback_rule.get("backendRefs") or fallback_rule.get("matches") != [
        {"path": {"type": "PathPrefix", "value": "/"}}
    ] or fallback_rule.get("filters") != [
        {
            "type": "ExtensionRef",
            "extensionRef": {
                "group": "gateway.envoyproxy.io",
                "kind": "HTTPRouteFilter",
                "name": "renovate-not-public",
            },
        }
    ]:
        raise AssertionError(
            f"HTTPRoute/renovate-webhook-external fallback rule must return 404 via HTTPRouteFilter/renovate-not-public with no backendRefs, got {fallback_rule}"
        )
    renovate_filter = next(
        (
            doc
            for doc in renovate_docs
            if doc.get("kind") == "HTTPRouteFilter"
            and doc.get("metadata", {}).get("name") == "renovate-not-public"
        ),
        None,
    )
    if renovate_filter is None:
        raise AssertionError("renovate/app must include HTTPRouteFilter/renovate-not-public")
    direct_response = (renovate_filter.get("spec") or {}).get("directResponse") or {}
    if direct_response.get("statusCode") != 404:
        raise AssertionError(
            f"HTTPRouteFilter/renovate-not-public must return 404, got {direct_response}"
        )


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
    validate_envoy_trust_boundaries()
    print(f"ok: general Envoy route contract ({len(observed_names)} routes, {len(observed)} path/backend bindings)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (AssertionError, subprocess.CalledProcessError) as error:
        print(f"general Envoy route contract failed: {error}", file=sys.stderr)
        raise SystemExit(1)
