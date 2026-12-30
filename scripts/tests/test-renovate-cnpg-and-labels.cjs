#!/usr/bin/env node
// Verify CNPG digest extraction, version/pin rules, label preservation, and migrated matchers
// through Renovate's real extraction, package-rule, version-filter, and label modules.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { loadRenovate } = require("./lib/renovate_loader.cjs");

async function main() {
  const { load, repo, parseJson5 } = await loadRenovate();
  const rootConfig = parseJson5(".github/renovate.json5");
  const customDatasourcesConfig = parseJson5(".github/renovate/customDatasources.json5");
  const customManagersConfig = parseJson5(".github/renovate/customManagers.json5");
  const noPinConfig = parseJson5(".github/renovate/noPin.json5");
  const commitMessagesConfig = parseJson5(".github/renovate/commitmessages.json5");
  const packageRulesConfig = parseJson5(".github/renovate/packageRules.json5");
  const fileMatchConfig = parseJson5(".github/renovate/fileMatch.json5");

  const combinedPackageRules = [
    ...(noPinConfig.packageRules ?? []),
    ...(commitMessagesConfig.packageRules ?? []),
    ...(packageRulesConfig.packageRules ?? []),
    ...(rootConfig.packageRules ?? []),
  ];

  const { setPlatformApi } = await load("modules/platform/index.js");
  setPlatformApi("github");
  const { extractPackageFile } = await load("modules/manager/custom/regex/index.js");
  const { applyPackageRules } = await load("util/package-rules/index.js");
  const { filterVersions } = await load("workers/repository/process/lookup/filter.js");
  const { api: redhatVersioning } = await load("modules/versioning/redhat/index.js");
  const { api: semverVersioning } = await load("modules/versioning/semver/index.js");
  const { getExpression } = await load("util/jsonata.js");
  const { ReleaseResultZod } = await load("modules/datasource/custom/schema.js");
  const { prepareLabels } = await load("workers/repository/update/pr/labels.js");
  const { matchRegexOrGlobList } = await load("util/string-match.js");

  const failures = [];
  async function check(name, fn) {
    try {
      await fn();
      console.log(`PASS: ${name}`);
    } catch (err) {
      failures.push({ name, message: err.message });
      console.error(`FAIL: ${name}\n  ${err.message}`);
    }
  }

  const cnpgManager = customManagersConfig.customManagers.find((m) =>
    Array.isArray(m.description)
      ? m.description.some((d) => d.includes("CloudnativePG"))
      : String(m.description ?? "").includes("CloudnativePG"),
  );
  assert.ok(cnpgManager, "CNPG custom regex manager must exist");

  const cluster17File = "kubernetes/apps/database/cloudnative-pg/cluster/cluster17.yaml";
  const timescale18File = "kubernetes/apps/database/cloudnative-pg/cluster/timescaledb18.yaml";

  const resolveDep = (packageFile, depName, datasource = "docker", manager = "custom.regex") =>
    applyPackageRules({
      packageFile,
      depName,
      packageName: depName,
      datasource,
      manager,
      pinDigests: true,
      packageRules: combinedPackageRules,
    });

  // 1. CNPG custom regex extraction for synthetic fixtures and live cluster manifests
  await check("CNPG customManager extracts separate currentValue and currentDigest", async () => {
    const syntheticCases = [
      {
        file: cluster17File,
        content:
          "spec:\n  imageName: ghcr.io/cloudnative-pg/postgresql:17.11@sha256:" +
          "a".repeat(64) +
          "\n",
        expectedTag: "17.11",
        expectedDigest: `sha256:${"a".repeat(64)}`,
      },
      {
        file: timescale18File,
        content:
          "spec:\n  imageName: ghcr.io/cloudnative-pg/postgresql:18-system-trixie@sha256:" +
          "b".repeat(64) +
          "\n",
        expectedTag: "18-system-trixie",
        expectedDigest: `sha256:${"b".repeat(64)}`,
      },
    ];
    for (const { file, content, expectedTag, expectedDigest } of syntheticCases) {
      const extracted = extractPackageFile(content, file, cnpgManager);
      assert.ok(extracted && extracted.deps.length === 1, `extract 1 CNPG dep from fixture ${file}`);
      const dep = extracted.deps[0];
      assert.equal(dep.depName, "ghcr.io/cloudnative-pg/postgresql");
      assert.equal(dep.datasource, "docker");
      assert.equal(dep.versioning, "redhat");
      assert.equal(dep.currentValue, expectedTag);
      assert.equal(dep.currentDigest, expectedDigest);
    }

    for (const [file, majorPrefix] of [
      [cluster17File, /^17(?:\.\d+)?(?:-[a-z0-9-]+)?$/],
      [timescale18File, /^18(?:\.\d+)?(?:-[a-z0-9-]+)?$/],
    ]) {
      assert.equal(
        matchRegexOrGlobList(file, cnpgManager.managerFilePatterns),
        true,
        `CNPG managerFilePatterns must match ${file}`,
      );
      const content = fs.readFileSync(path.join(repo, file), "utf8");
      const extracted = extractPackageFile(content, file, cnpgManager);
      assert.ok(extracted && extracted.deps.length === 1, `extract 1 CNPG dep from ${file}`);
      const dep = extracted.deps[0];
      assert.equal(dep.depName, "ghcr.io/cloudnative-pg/postgresql");
      assert.equal(dep.datasource, "docker");
      assert.equal(dep.versioning, "redhat");
      assert.match(
        dep.currentValue ?? "",
        majorPrefix,
        `${file}: currentValue must be a tag without @sha256 digest`,
      );
      assert.match(
        dep.currentDigest ?? "",
        /^sha256:[a-f0-9]{64}$/,
        `${file}: currentDigest must hold the immutable sha256 digest`,
      );
      assert.ok(
        content.includes(`imageName: ${dep.depName}:${dep.currentValue}@${dep.currentDigest}`),
        `${file}: extracted parts must reassemble to the live imageName reference`,
      );
    }
  });

  // 2. CNPG clusters retain digest pinning
  await check("CNPG clusters retain immutable digest pinning", async () => {
    for (const file of [cluster17File, timescale18File]) {
      const resolved = await resolveDep(file, "ghcr.io/cloudnative-pg/postgresql");
      assert.equal(resolved.pinDigests, true, `${file} must retain pinDigests: true`);
    }
  });

  // 3. PostgreSQL <18 cap applies to PG 17 manifests without blocking timescaledb18.yaml
  await check("PostgreSQL <18 cap scopes to PG 17 manifests and does not block timescaledb18.yaml", async () => {
    const pg17Resolved = await resolveDep(cluster17File, "ghcr.io/cloudnative-pg/postgresql");
    assert.equal(pg17Resolved.allowedVersions, "<18", "cluster17.yaml must stay capped at <18");
    const pg17Releases = ["17.11", "17.12", "18.0", "18-system-trixie"].map((version) => ({ version }));
    const pg17Filtered = filterVersions(
      { ...pg17Resolved, ignoreUnstable: false, respectLatest: false },
      "17.11",
      undefined,
      pg17Releases,
      redhatVersioning,
    );
    assert.deepEqual(
      pg17Filtered.map((r) => r.version),
      ["17.12"],
      "cluster17.yaml allows PG 17 updates and rejects PG 18",
    );

    const ts18Resolved = await resolveDep(timescale18File, "ghcr.io/cloudnative-pg/postgresql");
    assert.equal(
      ts18Resolved.allowedVersions,
      undefined,
      "timescaledb18.yaml must not be capped by PostgreSQL 17 allowedVersions",
    );
    const pg18Releases = ["18-system-trixie", "18.1", "18.2"].map((version) => ({ version }));
    const pg18Filtered = filterVersions(
      { ...ts18Resolved, ignoreUnstable: false, respectLatest: false },
      "18-system-trixie",
      undefined,
      pg18Releases,
      redhatVersioning,
    );
    assert.deepEqual(
      pg18Filtered.map((r) => r.version),
      ["18.1", "18.2"],
      "timescaledb18.yaml permits PG 18 updates",
    );

    for (const [file, pkg] of [
      ["kubernetes/apps/games/romm/app/kopiur-policy.yaml", "docker.io/library/postgres"],
      ["kubernetes/apps/games/romm/app/helmrelease.yaml", "ghcr.io/home-operations/postgres-init"],
    ]) {
      const helperResolved = await resolveDep(file, pkg, "docker", "kubernetes");
      assert.equal(helperResolved.allowedVersions, "<18", `${pkg} in ${file} must stay capped at <18`);
    }
  });

  // 4. commitmessages.json5 preserves base labels: ["renovate"] alongside type/<updateType>
  await check("commitmessages.json5 addLabels preserves base renovate label on all update types", async () => {
    for (const updateType of ["major", "minor", "patch", "digest"]) {
      const resolved = await applyPackageRules({
        depName: "ghcr.io/example/app",
        packageName: "ghcr.io/example/app",
        datasource: "docker",
        manager: "helm-values",
        packageFile: "kubernetes/apps/tools/example/app/helmrelease.yaml",
        updateType,
        labels: [...rootConfig.labels],
        packageRules: commitMessagesConfig.packageRules,
      });
      const labels = prepareLabels(resolved);
      assert.ok(
        labels.includes("renovate"),
        `${updateType}: base "renovate" label must not be clobbered (got ${JSON.stringify(labels)})`,
      );
      assert.ok(
        labels.includes(`type/${updateType}`),
        `${updateType}: expected "type/${updateType}" label (got ${JSON.stringify(labels)})`,
      );
    }
  });

  // 5. Migrated fileMatch.json5 managerFilePatterns match real repo paths
  await check("fileMatch.json5 uses managerFilePatterns matching repo paths", async () => {
    const cases = [
      ["pip_requirements", "requirements.txt", "README.md"],
      ["kustomize", "kubernetes/apps/kustomization.yaml", "kubernetes/apps/namespace.yaml"],
      ["kubernetes", ".taskfiles/Kubernetes/Taskfile.yaml", "README.md"],
      ["kubernetes", cluster17File, "README.md"],
      ["helm-values", "kubernetes/apps/games/romm/app/helmrelease.yaml", "README.md"],
      ["flux", "kubernetes/apps/games/romm/app/ocirepository.yaml", "README.md"],
    ];
    for (const [manager, shouldMatch, shouldNotMatch] of cases) {
      const entry = fileMatchConfig[manager];
      assert.ok(entry, `fileMatch.json5 must define ${manager}`);
      assert.equal(entry.fileMatch, undefined, `${manager} must use managerFilePatterns, not deprecated fileMatch`);
      assert.ok(Array.isArray(entry.managerFilePatterns), `${manager} must define managerFilePatterns array`);
      assert.equal(
        matchRegexOrGlobList(shouldMatch, entry.managerFilePatterns),
        true,
        `${manager}.managerFilePatterns must match ${shouldMatch}`,
      );
      assert.equal(
        matchRegexOrGlobList(shouldNotMatch, entry.managerFilePatterns),
        false,
        `${manager}.managerFilePatterns must not match ${shouldNotMatch}`,
      );
    }
  });

  // 6. Migrated noPin.json5 & cilium matchPackageNames rules still match
  await check("noPin.json5 and cilium migrated matchPackageNames preserve expected rules", async () => {
    for (const rule of noPinConfig.packageRules) {
      assert.equal(rule.matchDepNames, undefined, "noPin.json5 must not use deprecated matchDepNames");
      assert.equal(rule.matchPackagePatterns, undefined, "noPin.json5 must not use deprecated matchPackagePatterns");
    }
    const ciliumRule = packageRulesConfig.packageRules.find((r) => r.groupName === "cilium");
    assert.ok(ciliumRule, "cilium group rule must exist");
    assert.equal(ciliumRule.matchDepNames, undefined, "cilium rule must use matchPackageNames, not matchDepNames");

    const spegel = await applyPackageRules({
      depName: "ghcr.io/spegel-org/helm-charts/spegel",
      packageName: "ghcr.io/spegel-org/helm-charts/spegel",
      datasource: "docker",
      manager: "flux",
      pinDigests: true,
      packageRules: noPinConfig.packageRules,
    });
    assert.equal(spegel.pinDigests, false, "spegel chart must keep pinDigests: false");

    const cilium = await applyPackageRules({
      depName: "quay.io/cilium/cilium",
      packageName: "quay.io/cilium/cilium",
      datasource: "docker",
      manager: "helm-values",
      packageFile: "kubernetes/apps/kube-system/cilium/app/helmrelease.yaml",
      packageRules: packageRulesConfig.packageRules,
    });
    assert.equal(cilium.groupName, "cilium", "cilium group rule must match via matchPackageNames");
  });

  // 7. Core infrastructure OCIRepository sources maintain pinDigests: true while ordinary OCI sources stay tag-only
  await check("Core infrastructure OCIRepository sources maintain digest pinning in Renovate", async () => {
    const coreOciSources = [
      ["kubernetes/apps/kube-system/cilium/app/ocirepository.yaml", "quay.io/cilium/charts/cilium"],
      ["kubernetes/apps/kyverno/kyverno/app/ocirepository.yaml", "ghcr.io/kyverno/charts/kyverno"],
      ["kubernetes/apps/external-secrets/external-secrets/app/ocirepository.yaml", "ghcr.io/external-secrets/charts/external-secrets"],
      ["kubernetes/apps/network/envoy-gateway/controller/ocirepository.yaml", "docker.io/envoyproxy/gateway-helm"],
      ["kubernetes/apps/actions-runner-system/ghar-controller/app/ocirepository.yaml", "ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set-controller"],
      ["kubernetes/apps/actions-runner-system/ghar-scale-set/arc-zoo/ocirepository.yaml", "ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set"],
      ["kubernetes/apps/actions-runner-system/ghar-scale-set/arc-maudecode/ocirepository.yaml", "ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set"],
      ["kubernetes/apps/op/onepassword-connect/app/ocirepository.yaml", "ghcr.io/1password/connect"],
      ["kubernetes/apps/system-upgrade/tuppr/app/ocirepository.yaml", "ghcr.io/home-operations/charts/tuppr"],
      ["kubernetes/apps/rook-ceph/rook-ceph/app/ocirepository.yaml", "ghcr.io/rook/rook-ceph"],
      ["kubernetes/apps/rook-ceph/rook-ceph/cluster/ocirepository.yaml", "ghcr.io/rook/rook-ceph-cluster"],
    ];
    for (const [file, depName] of coreOciSources) {
      const resolved = await resolveDep(file, depName, "docker", "flux");
      assert.equal(resolved.pinDigests, true, `${file} must maintain pinDigests: true`);
    }

    const ordinaryOci = await resolveDep(
      "kubernetes/apps/games/romm/app/ocirepository.yaml",
      "ghcr.io/bjw-s-labs/helm/app-template",
      "docker",
      "flux",
    );
    assert.equal(ordinaryOci.pinDigests, false, "non-core OCIRepository sources must keep pinDigests: false");
  });

  // 8. siderolabs/talos tracks Talos Image Factory via custom.talos-factory with preserved group and non-stalling age
  await check("Talos Factory custom datasource extracts, transforms, and groups siderolabs/talos", async () => {
    const talosFactory = customDatasourcesConfig.customDatasources?.["talos-factory"];
    assert.ok(talosFactory, "customDatasources.json5 must define talos-factory");
    assert.equal(talosFactory.defaultRegistryUrlTemplate, "https://factory.talos.dev/versions");
    assert.equal(talosFactory.format, "json");
    assert.ok(Array.isArray(talosFactory.transformTemplates) && talosFactory.transformTemplates.length > 0);

    let transformed = ["v1.14.8", "v1.14.9", "v1.15.0"];
    for (const template of talosFactory.transformTemplates) {
      const expr = getExpression(template);
      assert.equal(expr instanceof Error, false, `invalid JSONata template: ${expr.message}`);
      transformed = await expr.evaluate(transformed);
    }
    const parsed = ReleaseResultZod.parse(transformed);
    assert.deepEqual(
      parsed.releases.map((r) => r.version),
      ["v1.14.8", "v1.14.9", "v1.15.0"],
    );
    assert.equal(parsed.sourceUrl, "https://github.com/siderolabs/talos");

    const annotatedManager = customManagersConfig.customManagers.find((m) =>
      String(m.description ?? "").includes("annotated dependencies"),
    );
    assert.ok(annotatedManager, "annotated dependencies custom manager must exist");

    for (const file of [
      "talos/cluster.yaml",
      "kubernetes/apps/system-upgrade/tuppr/upgrades/talosupgrade.yaml",
    ]) {
      const content = fs.readFileSync(path.join(repo, file), "utf8");
      const extracted = extractPackageFile(content, file, annotatedManager);
      const talosDep = extracted?.deps.find((d) => d.depName === "siderolabs/talos");
      assert.ok(talosDep, `${file} must extract siderolabs/talos`);
      assert.equal(talosDep.datasource, "custom.talos-factory", `${file} must use custom.talos-factory`);

      const resolved = await applyPackageRules({
        packageFile: file,
        depName: talosDep.depName,
        packageName: talosDep.depName,
        datasource: talosDep.datasource,
        manager: "custom.regex",
        minimumReleaseAge: rootConfig.minimumReleaseAge,
        packageRules: combinedPackageRules,
      });
      assert.equal(resolved.groupName, "Talos", `${file}: siderolabs/talos must stay in Talos group`);
      assert.equal(resolved.semanticCommitScope, "group", `${file}: Talos group must keep group scope`);
      assert.equal(resolved.separateMinorPatch, true, `${file}: Talos group must keep separateMinorPatch`);
      assert.equal(resolved.automerge, false, `${file}: siderolabs/talos must never automerge`);
      assert.equal(
        resolved.minimumReleaseAge,
        "0 days",
        `${file}: custom.talos-factory has no timestamps and must not stall under minimumReleaseAge`,
      );

      const filtered = filterVersions(
        { ...resolved, ignoreUnstable: false, respectLatest: false },
        "v1.14.8",
        undefined,
        parsed.releases,
        semverVersioning,
      );
      assert.deepEqual(
        filtered.map((r) => r.version),
        ["v1.14.9", "v1.15.0"],
        `${file}: filterVersions must accept newer Talos Factory releases without timestamp stalls`,
      );
    }
  });

  if (failures.length > 0) {
    process.exitCode = 1;
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
