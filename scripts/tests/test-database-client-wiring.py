#!/usr/bin/env python3
"""Verify apps wire up the shared databases safely (K8S-210).

1. Passwords templated into a connection URL are percent-encoded, so rotating one to
   a value with @ : / # ? % or a space cannot break URL parsing.
2. A Flux Kustomization whose manifests name the shared Postgres host waits for the
   cluster, directly or through another dependency.
"""
from __future__ import annotations

import re
import unittest

from lib.test_helpers import REPO_ROOT, load_yaml_docs

APPS_ROOT = REPO_ROOT / "kubernetes" / "apps"
POSTGRES_CLUSTER = "cloudnative-pg-cluster"
_URL_PASSWORD_RE = re.compile(r"\w+://[^\s:/@]*(?:\{\{[^}]*\}\})?:\{\{([^}]*)\}\}@")
# urlquery alone turns a space into "+", which URL userinfo decoders keep as a plus.
_ENCODED_SUFFIX = '| urlquery | replace "+" "%20"'
# Some apps read the host from the shared 1Password item instead of naming it.
_POSTGRES_HOST_RE = re.compile(r"\bpostgres17-(?:rw|pooler)[\w-]*\.database\b|property: POSTGRES_HOST\b")


class DatabaseClientWiringTests(unittest.TestCase):
    maxDiff = None

    def test_url_passwords_are_percent_encoded(self) -> None:
        passwords = [
            (f"{path.relative_to(REPO_ROOT)}:{number}", expression.strip())
            for path in sorted(APPS_ROOT.rglob("*.yaml"))
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            for expression in _URL_PASSWORD_RE.findall(line)
        ]
        self.assertTrue(passwords, "no templated connection URLs found")
        raw = [where for where, expression in passwords if not expression.endswith(_ENCODED_SUFFIX)]
        self.assertEqual(raw, [], f"append {_ENCODED_SUFFIX} to the password")

    def test_postgres_clients_wait_for_the_cluster(self) -> None:
        depends_on: dict[str, set[str]] = {}
        clients: set[str] = set()
        for ks_file in sorted(APPS_ROOT.rglob("*ks.yaml")):
            for doc in load_yaml_docs(ks_file):
                if not isinstance(doc, dict) or doc.get("kind") != "Kustomization":
                    continue
                name, spec = doc["metadata"]["name"], doc["spec"]
                depends_on[name] = {dep["name"] for dep in spec.get("dependsOn") or []}
                manifests = (REPO_ROOT / spec["path"]).rglob("*.yaml")
                if any(_POSTGRES_HOST_RE.search(m.read_text(encoding="utf-8")) for m in manifests):
                    clients.add(name)

        def waits_for_cluster(name: str, seen: frozenset[str] = frozenset()) -> bool:
            deps = depends_on.get(name, set()) - seen
            return POSTGRES_CLUSTER in deps or any(waits_for_cluster(d, seen | {name}) for d in deps)

        self.assertTrue(clients, "no Postgres clients found")
        missing = sorted(c for c in clients if c != POSTGRES_CLUSTER and not waits_for_cluster(c))
        self.assertEqual(missing, [], f"add {POSTGRES_CLUSTER} to spec.dependsOn")


if __name__ == "__main__":
    unittest.main()
