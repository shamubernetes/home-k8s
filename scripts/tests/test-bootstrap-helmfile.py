#!/usr/bin/env python3
"""Deterministic tests proving the Talos bootstrap Helmfile derives sources from GitOps manifests."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from lib.test_helpers import REPO_ROOT, load_yaml, load_yaml_docs

RENDER_SCRIPT = REPO_ROOT / "scripts" / "talos-render-helmfile"
BOOTSTRAP_SPEC = REPO_ROOT / "talos" / "bootstrap-releases.yaml"
HELMFILE_TEMPLATE = REPO_ROOT / "talos" / "helmfile.yaml.gotmpl"


def _expected_release_from_gitops(repo_root: Path, app: str, relative_to: Path) -> dict[str, object]:
    app_root = repo_root / "kubernetes" / "apps" / app
    app_dir = app_root / "app"
    ks_docs = load_yaml_docs(app_root / "ks.yaml")
    target_path = f"kubernetes/apps/{app}/app"
    matching_ks = [
        doc
        for doc in ks_docs
        if isinstance(doc, dict)
        and doc.get("kind") == "Kustomization"
        and str((doc.get("spec") or {}).get("path") or "").lstrip("./").rstrip("/") == target_path
    ]
    if len(matching_ks) != 1:
        raise AssertionError(f"Expected 1 Kustomization for {target_path}, found {len(matching_ks)}")

    namespace = matching_ks[0]["spec"]["targetNamespace"]
    hr = load_yaml(app_dir / "helmrelease.yaml")
    chart_ref = hr["spec"]["chartRef"]
    if chart_ref["kind"] != "OCIRepository":
        raise AssertionError(f"{app}: expected OCIRepository chartRef, got {chart_ref!r}")

    oci = load_yaml(app_dir / "ocirepository.yaml")
    if oci["metadata"]["name"] != chart_ref["name"]:
        raise AssertionError(f"{app}: OCIRepository name mismatch")

    kust = load_yaml(app_dir / "kustomization.yaml")
    generators = {
        entry["name"]: entry.get("files") or []
        for entry in (kust.get("configMapGenerator") or [])
    }
    values: list[str] = []
    for source in hr["spec"].get("valuesFrom") or []:
        if source.get("kind") != "ConfigMap":
            raise AssertionError(f"{app}: unsupported valuesFrom kind {source!r}")
        for raw_file in generators[source["name"]]:
            rel_file = raw_file.split("=", 1)[1] if "=" in raw_file else raw_file
            values_path = (app_dir / rel_file).resolve()
            values.append(
                Path(
                    values_path.relative_to(repo_root.resolve())
                ).as_posix()
            )
    rel_values = [
        Path(os.path.relpath((repo_root / val).resolve(), relative_to.resolve())).as_posix()
        for val in values
    ]
    return {
        "name": hr["spec"].get("releaseName") or hr["metadata"]["name"],
        "namespace": namespace,
        "chart": oci["spec"]["url"],
        "version": str(oci["spec"]["ref"]["tag"]),
        "values": rel_values,
    }


def _run_renderer(
    *,
    repo_root: Path = REPO_ROOT,
    spec: Path | None = None,
    relative_to: Path | None = None,
    extra_args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        str(RENDER_SCRIPT),
        "--repo-root",
        str(repo_root),
        "--spec",
        str(spec or (repo_root / "talos" / "bootstrap-releases.yaml")),
        "--relative-to",
        str(relative_to or (repo_root / "talos")),
        *(extra_args or []),
    ]
    return subprocess.run(cmd, text=True, capture_output=True, check=False)


class BootstrapHelmfileSyncTests(unittest.TestCase):
    def test_repository_bootstrap_helmfile_derives_every_release_from_gitops(self) -> None:
        self.assertTrue(
            RENDER_SCRIPT.is_file(),
            "scripts/talos-render-helmfile must exist to derive bootstrap releases from kubernetes/apps/",
        )
        self.assertTrue(
            BOOTSTRAP_SPEC.is_file(),
            "talos/bootstrap-releases.yaml must declare the bootstrap release topology",
        )
        self.assertTrue(
            HELMFILE_TEMPLATE.is_file(),
            "talos/helmfile.yaml.gotmpl must render bootstrap releases via scripts/talos-render-helmfile",
        )

        # Neither bootstrap-releases.yaml nor helmfile.yaml.gotmpl may hardcode chart URLs or versions.
        spec = load_yaml(BOOTSTRAP_SPEC)
        for rel in spec["releases"]:
            with self.subTest(spec_release=rel["name"]):
                self.assertNotIn("chart", rel)
                self.assertNotIn("version", rel)
                self.assertNotIn("values", rel)

        gotmpl_text = HELMFILE_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("../scripts/talos-render-helmfile", gotmpl_text)
        self.assertNotIn("oci://", gotmpl_text)

        result = _run_renderer()
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = load_yaml(text=result.stdout)

        self.assertEqual(rendered["helmDefaults"], spec["helmDefaults"])
        self.assertNotIn("repositories", rendered)
        self.assertEqual(len(rendered["releases"]), len(spec["releases"]))

        talos_dir = REPO_ROOT / "talos"
        for spec_rel, rendered_rel in zip(spec["releases"], rendered["releases"], strict=True):
            with self.subTest(release=spec_rel["name"]):
                expected = _expected_release_from_gitops(REPO_ROOT, spec_rel["app"], talos_dir)
                self.assertEqual(rendered_rel["name"], expected["name"])
                self.assertEqual(rendered_rel["namespace"], expected["namespace"])
                self.assertEqual(rendered_rel["chart"], expected["chart"])
                self.assertEqual(str(rendered_rel["version"]), expected["version"])
                self.assertEqual(rendered_rel.get("values", []), expected["values"])
                for rel_values in rendered_rel.get("values", []):
                    values_path = (talos_dir / rel_values).resolve()
                    self.assertTrue(values_path.is_file(), f"missing values file {values_path}")

        # --releases-only must produce the exact same releases list for talos/helmfile.yaml.gotmpl.
        releases_only = _run_renderer(extra_args=["--releases-only"])
        self.assertEqual(releases_only.returncode, 0, releases_only.stderr)
        self.assertEqual(load_yaml(text=releases_only.stdout), rendered["releases"])

    def test_upstream_oci_update_propagates_without_editing_bootstrap_spec(self) -> None:
        self.assertTrue(RENDER_SCRIPT.is_file(), "scripts/talos-render-helmfile is required")
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            (tmp / "talos").mkdir()
            shutil.copy(BOOTSTRAP_SPEC, tmp / "talos" / "bootstrap-releases.yaml")

            spec = load_yaml(BOOTSTRAP_SPEC)
            for rel in spec["releases"]:
                src = REPO_ROOT / "kubernetes" / "apps" / rel["app"]
                dst = tmp / "kubernetes" / "apps" / rel["app"]
                shutil.copytree(src, dst)

            cilium_oci = tmp / "kubernetes/apps/kube-system/cilium/app/ocirepository.yaml"
            original = cilium_oci.read_text(encoding="utf-8")
            updated = original.replace(
                "url: oci://quay.io/cilium/charts/cilium",
                "url: oci://ghcr.io/example/charts/cilium",
                1,
            ).replace("tag: 1.20.6", "tag: 9.99.0", 1)
            self.assertNotEqual(original, updated)
            cilium_oci.write_text(updated, encoding="utf-8")

            result = _run_renderer(repo_root=tmp)
            self.assertEqual(result.returncode, 0, result.stderr)
            rendered = load_yaml(text=result.stdout)
            cilium = next(r for r in rendered["releases"] if r["name"] == "cilium")
            self.assertEqual(cilium["chart"], "oci://ghcr.io/example/charts/cilium")
            self.assertEqual(str(cilium["version"]), "9.99.0")

    def test_renderer_fails_closed_on_drift_placeholders_and_invalid_specs(self) -> None:
        self.assertTrue(RENDER_SCRIPT.is_file(), "scripts/talos-render-helmfile is required")
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)

            def make_fixture(name: str) -> Path:
                root = base / name
                (root / "talos").mkdir(parents=True)
                (root / "talos" / "bootstrap-releases.yaml").write_text(
                    "helmDefaults:\n"
                    "  wait: true\n"
                    "  waitForJobs: true\n"
                    "  timeout: 600\n"
                    "  force: true\n"
                    "releases:\n"
                    "- name: demo\n"
                    "  namespace: kube-system\n"
                    "  app: kube-system/demo\n",
                    encoding="utf-8",
                )
                app_dir = root / "kubernetes/apps/kube-system/demo/app"
                app_dir.mkdir(parents=True)
                (root / "kubernetes/apps/kube-system/demo/ks.yaml").write_text(
                    "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                    "kind: Kustomization\n"
                    "metadata:\n"
                    "  name: demo\n"
                    "spec:\n"
                    "  targetNamespace: kube-system\n"
                    "  path: ./kubernetes/apps/kube-system/demo/app\n",
                    encoding="utf-8",
                )
                (app_dir / "ocirepository.yaml").write_text(
                    "apiVersion: source.toolkit.fluxcd.io/v1\n"
                    "kind: OCIRepository\n"
                    "metadata:\n"
                    "  name: demo\n"
                    "spec:\n"
                    "  url: oci://ghcr.io/example/charts/demo\n"
                    "  ref:\n"
                    "    tag: 1.2.3\n",
                    encoding="utf-8",
                )
                (app_dir / "helmrelease.yaml").write_text(
                    "apiVersion: helm.toolkit.fluxcd.io/v2\n"
                    "kind: HelmRelease\n"
                    "metadata:\n"
                    "  name: demo\n"
                    "spec:\n"
                    "  chartRef:\n"
                    "    kind: OCIRepository\n"
                    "    name: demo\n"
                    "  valuesFrom:\n"
                    "  - kind: ConfigMap\n"
                    "    name: demo-helm-values\n",
                    encoding="utf-8",
                )
                (app_dir / "kustomization.yaml").write_text(
                    "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                    "kind: Kustomization\n"
                    "resources:\n"
                    "- ./ocirepository.yaml\n"
                    "- ./helmrelease.yaml\n"
                    "configMapGenerator:\n"
                    "- name: demo-helm-values\n"
                    "  files:\n"
                    "  - values.yaml=./helm-values.yaml\n",
                    encoding="utf-8",
                )
                (app_dir / "helm-values.yaml").write_text("replicaCount: 1\n", encoding="utf-8")
                return root

            # Sanity check: valid fixture renders cleanly.
            valid_root = make_fixture("valid")
            ok = _run_renderer(repo_root=valid_root)
            self.assertEqual(ok.returncode, 0, ok.stderr)

            # 1. Unknown key in bootstrap-releases.yaml (e.g., hardcoded version).
            hardcoded = make_fixture("hardcoded-version")
            spec_path = hardcoded / "talos/bootstrap-releases.yaml"
            spec_path.write_text(
                spec_path.read_text(encoding="utf-8") + "  version: 1.2.3\n",
                encoding="utf-8",
            )
            res = _run_renderer(repo_root=hardcoded)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("version", res.stderr)

            # 2. Unexpanded Flux placeholder in shared helm-values.yaml.
            placeholder = make_fixture("flux-placeholder")
            (placeholder / "kubernetes/apps/kube-system/demo/app/helm-values.yaml").write_text(
                "host: app.${HOME_DOMAIN}\n",
                encoding="utf-8",
            )
            res = _run_renderer(repo_root=placeholder)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Flux placeholder", res.stderr)

            # 3. HelmRelease chartRef mismatch against OCIRepository name.
            mismatch = make_fixture("chartref-mismatch")
            oci_path = mismatch / "kubernetes/apps/kube-system/demo/app/ocirepository.yaml"
            oci_path.write_text(
                oci_path.read_text(encoding="utf-8").replace("name: demo", "name: other", 1),
                encoding="utf-8",
            )
            res = _run_renderer(repo_root=mismatch)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("OCIRepository", res.stderr)

            # 4. Undefined `needs` dependency.
            bad_needs = make_fixture("bad-needs")
            spec_path = bad_needs / "talos/bootstrap-releases.yaml"
            spec_path.write_text(
                spec_path.read_text(encoding="utf-8") + "  needs:\n  - kube-system/missing\n",
                encoding="utf-8",
            )
            res = _run_renderer(repo_root=bad_needs)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("kube-system/missing", res.stderr)

            # 5. Namespace mismatch against ks.yaml targetNamespace.
            bad_ns = make_fixture("bad-ns")
            ks_path = bad_ns / "kubernetes/apps/kube-system/demo/ks.yaml"
            ks_path.write_text(
                ks_path.read_text(encoding="utf-8").replace(
                    "targetNamespace: kube-system", "targetNamespace: observability", 1
                ),
                encoding="utf-8",
            )
            res = _run_renderer(repo_root=bad_ns)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("targetNamespace", res.stderr)


if __name__ == "__main__":
    unittest.main()
