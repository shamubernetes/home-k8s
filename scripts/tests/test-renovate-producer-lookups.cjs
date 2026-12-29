#!/usr/bin/env node
// Exercise real Renovate extraction and active package-rule matching.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { loadRenovate } = require("./lib/renovate_loader.cjs");

async function main() {
  const { load, repo, parseJson5 } = await loadRenovate();
  const config = parseJson5(".github/renovate.json5");
  const { extractPackageFile: fluxExtract } = await load("modules/manager/flux/extract.js");
  const zooFile = "kubernetes/apps/services/zoo-operator/app/ocirepository.yaml";
  const zoo = fluxExtract(fs.readFileSync(path.join(repo, zooFile), "utf8"), zooFile, {}).deps;
  assert.equal(zoo.length, 1);
  assert.equal(zoo[0].currentValue, "0.6.8");
  assert.equal(zoo[0].currentDigest, "sha256:6642ab29243cc16cabd6b7d00b541b5dba980c029a75ea3fd34aa96a00a9b804");
  assert.equal(zoo[0].skipReason, undefined);
  assert.ok(zoo[0].autoReplaceStringTemplate.includes("{{newValue}}"));
  assert.ok(zoo[0].autoReplaceStringTemplate.includes("{{newDigest}}"));

  const extractors = {
    kubernetes: (await load("modules/manager/kubernetes/extract.js")).extractPackageFile,
    "helm-values": (await load("modules/manager/helm-values/extract.js")).extractPackageFile,
  };
  const { applyPackageRules } = await load("util/package-rules/index.js");
  const name = "ghcr.io/volcengine/openviking";
  const extract = async (file, manager) => (await extractors[manager](fs.readFileSync(path.join(repo, file), "utf8"), file, {})).deps.find((d) => d.depName === name);
  const apply = (dep, file, manager) => applyPackageRules({ ...dep, manager, packageFile: file, packageRules: config.packageRules });
  const policy = "kubernetes/apps/tools/openviking/backup-native/policy-data.yaml";
  let cases = 1;
  for (const manager of Object.keys(extractors)) {
    const active = await extract(policy, manager);
    assert.ok(active.currentValue);
    assert.match(active.currentDigest, /^sha256:[a-f0-9]{64}$/);
    assert.notEqual((await apply(active, policy, manager)).enabled, false);
    cases++;
  }
  const convexFile = "kubernetes/apps/services/convex/app/helmrelease.yaml";
  const convex = await extractors["helm-values"](fs.readFileSync(path.join(repo, convexFile), "utf8"), convexFile, {});
  const convexRules = parseJson5(".github/renovate/packageRules.json5").packageRules.filter((r) => r.description === "Convex runtime image digests");
  assert.equal(convexRules.length, 1);
  for (const [image, pin] of [
    ["backend", "sha256:1f2044e3eac463ac78973b136c0baf72d4ada602611d853d6f99f280e29e0a98"],
    ["dashboard", "sha256:284a2638e0c1a4ec0c2327d8219776f3a426ca5824b81686ae4d9454dc0ce8ed"],
  ]) {
    const dep = convex.deps.find((d) => d.depName === `ghcr.io/convex/convex-${image}`);
    assert.ok(dep);
    assert.equal(dep.currentValue, "latest");
    assert.equal(dep.currentDigest, pin);
    const effective = await applyPackageRules({ ...dep, datasource: "docker", updateType: "digest", packageRules: convexRules });
    assert.equal(effective.groupName, "convex-runtime");
    assert.equal(effective.minimumGroupSize, 2);
    assert.equal(effective.minimumReleaseAge, "7 days");
    cases++;
  }
  console.log(`PASS ${cases} real extractor/matcher cases: valid pins, active OpenViking extraction, canonical Convex namespace and unchanged digest-group policy`);
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
