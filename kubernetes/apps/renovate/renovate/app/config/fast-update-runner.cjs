'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { createRequire } = require('node:module');

const REPOSITORY = 'shamubernetes/home-k8s';
const PREFIX = 'fast-update/';
const PRESET = 'kubernetes/apps/renovate/renovate/app/config/fast-updates.json';
const REQUIRED_CHECKS = ['Static Analysis - Success', 'Flate - Success', 'Talos Image Availability', 'Talos - Validate'];
const WORK = process.env.RENOVATE_BASE_DIR || '/tmp/renovate-fast';
const kubectl = process.env.KUBECTL_BIN || '/tools/kubectl';
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const report = event => console.log(JSON.stringify(event));

// Never serialize client/child-process errors, URLs, bodies or arbitrary codes.
const failures = new WeakMap();
const CAUSE_CODES = new Set(['ECONNRESET', 'ECONNREFUSED', 'ETIMEDOUT', 'ENETUNREACH', 'EHOSTUNREACH', 'EAI_AGAIN', 'ENOTFOUND', 'EPIPE', 'UND_ERR_CONNECT_TIMEOUT', 'UND_ERR_HEADERS_TIMEOUT', 'UND_ERR_BODY_TIMEOUT', 'UND_ERR_SOCKET', 'CERT_HAS_EXPIRED', 'UNABLE_TO_VERIFY_LEAF_SIGNATURE', 'DEPTH_ZERO_SELF_SIGNED_CERT', 'ERR_TLS_CERT_ALTNAME_INVALID', 'ENOENT', 'ENOBUFS']);
const ERROR_TYPES = new Set(['Error', 'TypeError', 'SyntaxError', 'AssertionError', 'TimeoutError', 'AbortError', 'AggregateError', 'RolloutVerificationTimeout']);
function failureDetails(error) {
  const codes = new Set(), seen = new Set();
  const visit = (value, depth) => {
    if (!value || typeof value !== 'object' || seen.has(value) || depth > 4) return;
    seen.add(value);
    if (CAUSE_CODES.has(value.code)) codes.add(value.code);
    visit(value.cause, depth + 1);
    if (Array.isArray(value.errors)) for (const child of value.errors.slice(0, 8)) visit(child, depth + 1);
  };
  visit(error, 0);
  return { errorType: ERROR_TYPES.has(error?.name) ? error.name : 'Error', causeCodes: [...codes].sort(), ...(failures.get(error) || {}) };
}
function noteFailure(error, operation, httpStatus) {
  if (error && typeof error === 'object' && !failures.has(error)) {
    failures.set(error, { operation, ...(Number.isInteger(httpStatus) ? { httpStatus } : {}) });
  }
  return error;
}
async function operation(name, action) {
  try { return await action(); }
  catch (error) { throw noteFailure(error, name); }
}
function githubOperation(url, method) {
  const route = url.split('?')[0].replace(/^\/repos\/shamubernetes\/home-k8s/, '');
  if (method === 'PUT' && /^\/pulls\/\d+\/merge$/.test(route)) return 'github-merge-pull';
  if (route === '/pulls') return 'github-list-pulls';
  if (/^\/pulls\/\d+\/files$/.test(route)) return 'github-read-pull-files';
  if (/^\/pulls\/\d+$/.test(route)) return 'github-read-pull';
  if (/^\/commits\/[a-f0-9]{40}\/check-runs$/.test(route)) return 'github-read-checks';
  if (route.startsWith('/contents/')) return 'github-read-content';
  if (route.startsWith('/compare/')) return 'github-compare-revisions';
  if (route === '/commits/main') return 'github-read-main';
  if (route === '/app') return 'github-app-identity';
  if (route === '/installation') return 'github-read-installation';
  if (/^\/app\/installations\/\d+\/access_tokens$/.test(route)) return 'github-installation-token';
  return 'github-request';
}

function targetsFromPreset(preset) {
  assert(Array.isArray(preset.packageRules) && preset.packageRules.length > 0, 'Empty fast-update allowlist');
  const seen = new Set();
  return preset.packageRules.map(rule => {
    const experimental = rule.allowedVersions === '/^experimental$/' && rule.versioning === 'docker';
    assert.deepEqual(Object.keys(rule).sort(), ['description', 'enabled', 'matchDatasources', 'matchFileNames', 'matchPackageNames', ...(experimental ? ['allowedVersions', 'versioning'] : [])].sort());
    assert.equal(rule.enabled, false, 'Regular Renovate must exclude every fast target');
    assert.deepEqual(rule.matchDatasources, ['docker']);
    assert.equal(rule.matchFileNames.length, 1);
    assert.equal(rule.matchPackageNames.length, 1);
    const file = rule.matchFileNames[0], image = rule.matchPackageNames[0];
    assert(/^kubernetes\/apps\/[a-z0-9-]+\/[a-z0-9-]+\/app\/helmrelease\.yaml$/.test(file), 'Expected an exact application HelmRelease path');
    assert(/^ghcr\.io\/[a-z0-9._/-]+$/.test(image) && !image.includes('..'), 'Expected an exact public GHCR image');
    assert(!seen.has(file), 'One fast-update image per manifest');
    seen.add(file);
    return { file, image, ...(experimental ? { channel: 'experimental' } : {}) };
  });
}

function buildConfig(targets) {
  return {
    platform: 'github', repositories: [REPOSITORY], autodiscover: false,
    onboarding: false, requireConfig: 'ignored', inheritConfig: false, extends: [],
    enabledManagers: ['helm-values'], includePaths: targets.map(t => t.file),
    'helm-values': { managerFilePatterns: targets.map(t => t.file) },
    packageRules: [
      { matchPackageNames: ['*'], enabled: false },
      // One branch per application: a pull request that changes two manifests is never merged.
      ...targets.map(t => ({ matchManagers: ['helm-values'], matchDatasources: ['docker'], matchFileNames: [t.file], matchPackageNames: [t.image], enabled: true, additionalBranchPrefix: t.file.split('/')[3] + '-', allowedVersions: t.channel === 'experimental' ? '/^experimental$/' : '/^\\d+\\.\\d+\\.\\d+$/', versioning: t.channel === 'experimental' ? 'docker' : 'semver' }))
    ],
    minimumReleaseAge: null, ignoreUnstable: true, pinDigests: true,
    separateMajorMinor: false, separateMinorPatch: false,
    vulnerabilityAlerts: { enabled: false },
    dependencyDashboard: false, dependencyDashboardTitle: 'Fast-update lane (dashboard disabled)',
    branchPrefix: PREFIX, branchPrefixOld: PREFIX,
    prCreation: 'immediate',
    pruneStaleBranches: true, prHourlyLimit: 0, prConcurrentLimit: 0,
    branchConcurrentLimit: 0, schedule: [], rebaseWhen: 'conflicted',
    automerge: false, platformAutomerge: false,
    reviewers: [], assignees: [], reviewersFromCodeOwners: false,
    assigneesFromCodeOwners: false, labels: ['fast-update'],
    semanticCommits: 'enabled', commitMessagePrefix: 'chore(fast-update):',
    gitAuthor: 'ShamuBot <148669015+shamubot[bot]@users.noreply.github.com>',
    baseDir: WORK, cacheDir: path.join(WORK, 'cache'), repositoryCache: 'disabled',
    cachePrivatePackages: false,
    cacheTtlOverride: { 'datasource-docker-releases-v2': 0, 'datasource-docker-tags': 0, 'datasource-docker-digest': 0 },
    cacheHardTtlMinutes: 0,
    allowedCommands: [], allowedEnv: [], allowScripts: false, allowPlugins: false,
    allowedUnsafeExecutions: []
  };
}

function pinOnlyPatch(file, patch, channel = 'stable') {
  if (!patch || !file.endsWith('/helmrelease.yaml')) return false;
  const changed = patch.split('\n').filter(line => /^[+-]/.test(line) && !/^(---|\+\+\+)/.test(line));
  const pin = channel === 'experimental' ? /^[+-]\s+tag: ['"]?experimental@sha256:[a-f0-9]{64}['"]?\s*$/ : /^[+-]\s+tag: ['"]?\d+\.\d+\.\d+@sha256:[a-f0-9]{64}['"]?\s*$/;
  return changed.length === 2 && changed[0].startsWith('-') && changed[1].startsWith('+') && changed.every(line => pin.test(line));
}

function imageOnlyChange(before, after, image, channel = 'stable') {
  const find = (value, paths = [], prefix = []) => {
    if (!value || typeof value !== 'object') return paths;
    if (value.repository === image && typeof value.tag === 'string') paths.push(prefix);
    for (const [key, child] of Object.entries(value)) if (child && typeof child === 'object') find(child, paths, [...prefix, key]);
    return paths;
  };
  const positions = find(before);
  if (positions.length !== 1) return false;
  const keys = positions[0];
  const at = object => keys.reduce((value, key) => value?.[key], object);
  const oldImage = at(before), newImage = at(after);
  if (!newImage || newImage.repository !== image || oldImage.tag === newImage.tag) return false;
  const pin = channel === 'experimental' ? /^experimental@sha256:[a-f0-9]{64}$/ : /^(\d+)\.(\d+)\.(\d+)@sha256:[a-f0-9]{64}$/;
  const oldPin = pin.exec(oldImage.tag), newPin = pin.exec(newImage.tag);
  if (!oldPin || !newPin) return false;
  for (let i = 1; channel !== 'experimental' && i <= 3; i++) {
    const previous = Number(oldPin[i]), next = Number(newPin[i]);
    if (!Number.isSafeInteger(previous) || !Number.isSafeInteger(next) || next < previous) return false;
    if (next > previous) break;
  }
  const expected = structuredClone(before);
  at(expected).tag = newImage.tag;
  try { assert.deepEqual(expected, after); return true; } catch { return false; }
}

function checksPass(checks, sha) {
  return REQUIRED_CHECKS.every(name => checks.some(c => c.name === name && c.head_sha === sha && c.app?.id === 15368 && c.status === 'completed' && c.conclusion === 'success'));
}

function inClusterConfig(host = process.env.KUBERNETES_SERVICE_HOST || 'kubernetes.default.svc', port = process.env.KUBERNETES_SERVICE_PORT_HTTPS || process.env.KUBERNETES_SERVICE_PORT || '443') {
  const endpoint = host.includes(':') && !host.startsWith('[') ? '[' + host + ']' : host;
  return {
    apiVersion: 'v1', kind: 'Config',
    clusters: [{ name: 'in-cluster', cluster: { server: 'https://' + endpoint + ':' + port, 'certificate-authority': '/var/run/secrets/kubernetes.io/serviceaccount/ca.crt' } }],
    users: [{ name: 'service-account', user: { tokenFile: '/var/run/secrets/kubernetes.io/serviceaccount/token' } }],
    contexts: [{ name: 'in-cluster', context: { cluster: 'in-cluster', user: 'service-account' } }],
    'current-context': 'in-cluster'
  };
}

function kget(kind, namespace, name, selector) {
  const configPath = path.join(WORK, 'in-cluster-kubeconfig.json');
  if (!fs.existsSync(configPath)) {
    assert(fs.existsSync('/var/run/secrets/kubernetes.io/serviceaccount/token'), 'Projected service-account token is missing');
    fs.mkdirSync(WORK, { recursive: true, mode: 0o700 });
    // Reference the rotating projected token; never copy it or pass it in argv.
    fs.writeFileSync(configPath, JSON.stringify(inClusterConfig()), { mode: 0o600 });
  }
  return JSON.parse(execFileSync(kubectl, ['--kubeconfig', configPath, '--cache-dir', path.join(WORK, 'kube-cache'), '--request-timeout=15s', '-n', namespace, 'get', kind, ...(name ? [name] : []), ...(selector ? ['--selector', selector] : []), '-o', 'json'], { timeout: 30000, maxBuffer: 4 * 1024 * 1024, encoding: 'utf8' }));
}

async function github(url, token, method = 'GET', body, options = {}) {
  try { return await githubRequest(url, token, method, body); }
  catch (error) {
    const { operation, httpStatus, causeCodes } = failureDetails(error);
    // Retry only the transport failures observed on these two reads.
    if (method !== 'GET' || httpStatus !== undefined) throw error;
    const allowed = operation === 'github-list-pulls'
      ? ['UND_ERR_SOCKET', 'EPIPE', 'ECONNRESET', 'ETIMEDOUT']
      : operation === 'github-read-main' ? ['UND_ERR_CONNECT_TIMEOUT'] : [];
    const retryCodes = causeCodes.filter(code => allowed.includes(code));
    if (!retryCodes.length) throw error;
    report({ phase: operation + '-retry', operation, causeCodes: retryCodes });
    await (options.pause || sleep)(250);
    return githubRequest(url, token, method, body);
  }
}

async function githubRequest(url, token, method, body) {
  let status;
  try {
    const response = await fetch(`https://api.github.com$${url}`, {
      method, headers: { Authorization: `Bearer $${token}`, Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28', 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body), signal: AbortSignal.timeout(30000)
    });
    status = response.status;
    if (!response.ok) throw new Error('GitHub request rejected');
    return response.status === 204 ? null : await response.json();
  } catch (error) { throw noteFailure(error, githubOperation(url, method), status); }
}

async function pages(url, token, field) {
  const result = [];
  for (let page = 1; ; page++) {
    const data = await github(`$${url}$${url.includes('?') ? '&' : '?'}per_page=100&page=$${page}`, token);
    const rows = field ? data[field] : data;
    assert(Array.isArray(rows)); result.push(...rows);
    if (rows.length < 100) {
      if (field && Number.isInteger(data.total_count)) assert.equal(result.length, data.total_count, 'Incomplete GitHub pagination');
      return result;
    }
  }
}

async function installationToken() {
  const appId = process.env.MEND_RNV_GITHUB_APP_ID;
  const key = process.env.MEND_RNV_GITHUB_APP_KEY;
  assert(appId && key, 'Renovate GitHub App identity is missing');
  const now = Math.floor(Date.now() / 1000);
  const encode = value => Buffer.from(JSON.stringify(value)).toString('base64url');
  const unsigned = `$${encode({ alg: 'RS256', typ: 'JWT' })}.$${encode({ iat: now - 60, exp: now + 540, iss: appId })}`;
  const jwt = `$${unsigned}.$${crypto.sign('RSA-SHA256', Buffer.from(unsigned), key).toString('base64url')}`;
  const app = await github('/app', jwt);
  const installation = await github(`/repos/$${REPOSITORY}/installation`, jwt);
  const issued = await github(`/app/installations/$${installation.id}/access_tokens`, jwt, 'POST', {
    repositories: ['home-k8s'], permissions: { contents: 'write', pull_requests: 'write', issues: 'write', checks: 'read' }
  });
  assert(issued.token && issued.repositories?.every(r => r.full_name === REPOSITORY));
  return { token: issued.token, author: `$${app.slug}[bot]` };
}

async function readFileAt(file, revision, token) {
  const record = await github(`/repos/$${REPOSITORY}/contents/$${file}?ref=$${encodeURIComponent(revision)}`, token);
  assert.equal(record.type, 'file'); assert.equal(record.encoding, 'base64');
  return Buffer.from(record.content, 'base64').toString('utf8');
}

async function readyPull(targets, token, author, yaml) {
  const pulls = await pages(`/repos/$${REPOSITORY}/pulls?state=open&base=main`, token);
  for (const summary of pulls.filter(p => p.head.ref.startsWith(PREFIX) && p.user.login === author && p.head.repo?.full_name === REPOSITORY)) {
    const pr = await github(`/repos/$${REPOSITORY}/pulls/$${summary.number}`, token);
    if (pr.draft || pr.mergeable !== true || pr.mergeable_state !== 'clean') continue;
    const files = await pages(`/repos/$${REPOSITORY}/pulls/$${pr.number}/files`, token);
    if (files.length !== 1) continue;
    const target = targets.find(t => t.file === files[0].filename);
    if (!target || files[0].status !== 'modified' || !pinOnlyPatch(target.file, files[0].patch, target.channel)) continue;
    const before = yaml.parse(await readFileAt(target.file, pr.base.sha, token));
    const after = yaml.parse(await readFileAt(target.file, pr.head.sha, token));
    if (!imageOnlyChange(before, after, target.image, target.channel)) continue;
    const checks = await pages(`/repos/$${REPOSITORY}/commits/$${pr.head.sha}/check-runs?filter=latest`, token, 'check_runs');
    if (checksPass(checks, pr.head.sha)) return { pr, target };
  }
  return null;
}

function ownsTargetPath(ksPath, targetFile) {
  if (typeof ksPath !== 'string') return false;
  const appDir = path.posix.dirname(targetFile);
  if (ksPath === './' + appDir) return true;
  const prefix = './' + path.posix.dirname(appDir) + '/';
  return ksPath.startsWith(prefix) && /^[a-z0-9][a-z0-9-]*$/.test(ksPath.slice(prefix.length));
}

function targetKustomization(target) {
  return path.posix.basename(path.posix.dirname(path.posix.dirname(target.file)));
}

function maintenanceScope(target, kustomizations) {
  // Only ordinary workload categories can be independent. Every platform
  // namespace remains protected, including dependencies not expressed in Flux
  // ordering, such as DNS, Envoy, Pocket ID and storage controllers.
  const workloads = new Set(['arrs', 'games', 'home-assistant', 'iot', 'media', 'services', 'tools']);
  const protectedNamespaces = new Set(['kube-system', 'flux-system', 'default']);
  const workloadNamespaces = new Set();
  const byName = new Map();
  const namespaces = ks => [...new Set([ks.spec?.targetNamespace, ...(ks.spec?.healthChecks || []).map(h => h.namespace)].filter(Boolean))];
  for (const ks of kustomizations) {
    assert.equal(ks.metadata?.namespace, 'flux-system', 'Unsupported Flux dependency namespace');
    assert(!byName.has(ks.metadata.name), 'Duplicate Flux Kustomization');
    byName.set(ks.metadata.name, ks);
    const category = ks.spec?.path?.match(/^\.\/kubernetes\/apps\/([a-z0-9-]+)\//)?.[1];
    for (const ns of namespaces(ks)) (workloads.has(category) ? workloadNamespaces : protectedNamespaces).add(ns);
  }
  const root = targetKustomization(target);
  assert(ownsTargetPath(byName.get(root)?.spec?.path, target.file), 'Target Flux owner missing or changed');
  const visited = new Set();
  const visit = name => {
    if (visited.has(name)) return;
    visited.add(name);
    const ks = byName.get(name);
    assert(ks && namespaces(ks).length, 'Unresolved Flux dependency scope: ' + name);
    for (const ns of namespaces(ks)) protectedNamespaces.add(ns);
    for (const dep of ks.spec.dependsOn || []) {
      assert(!dep.namespace || dep.namespace === 'flux-system', 'Unsupported cross-namespace dependency');
      visit(dep.name);
    }
  };
  visit(root);
  return {
    namespaces: [...protectedNamespaces].sort(),
    unrelatedNamespaces: [...workloadNamespaces].filter(ns => !protectedNamespaces.has(ns)).sort()
  };
}

function maintenance(helper, action, args = []) {
  const kubeconfig = path.join(WORK, 'in-cluster-kubeconfig.json');
  const env = {
    PATH: process.env.PATH || '',
    HOME: WORK,
    TMPDIR: WORK,
    KUBECTL_BIN: kubectl,
    ...(process.env.ALERTMANAGER_URLS !== undefined ? { ALERTMANAGER_URLS: process.env.ALERTMANAGER_URLS } : {}),
    ...(fs.existsSync(kubeconfig) ? { MAINTENANCE_KUBECONFIG: kubeconfig } : {}),
    MAINTENANCE_STATE_FILE: path.join(WORK, 'maintenance.json')
  };
  try {
    const raw = execFileSync('python3', [helper, action, ...args], { env, encoding: 'utf8', timeout: 120000, stdio: ['ignore', 'pipe', 'pipe'] });
    return JSON.parse(raw);
  } catch (error) { throw noteFailure(error, 'maintenance-' + action); }
}

async function verifyRollout(target, mergeSha, token, yaml, options = {}) {
  const observe = options.observe || kget;
  const read = options.read || readFileAt;
  const api = options.api || github;
  const request = options.request || fetch;
  const pause = options.pause || sleep;
  const now = options.now || Date.now;
  const deadline = now() + (options.timeoutMs ?? 480000);
  let lastObservation = 'waiting for merged manifest', text;
  while (text === undefined && now() < deadline) {
    try { text = await read(target.file, mergeSha, token); }
    catch (error) { lastObservation = 'observe-manifest: ' + error.name; await pause(options.intervalMs ?? 5000); }
  }
  if (text === undefined) {
    const error = new Error('Rollout verification timed out (' + lastObservation + ')');
    error.name = 'RolloutVerificationTimeout'; throw error;
  }
  const hr = yaml.parse(text);
  assert(hr.spec?.values?.controllers && hr.metadata?.name, 'Fast targets require an app-template HelmRelease');
  const release = hr.spec.releaseName || hr.metadata.name;
  const ownerName = targetKustomization(target);
  const matches = Object.values(hr.spec.values.controllers).flatMap(c => Object.values(c.containers || {})).filter(c => c.image?.repository === target.image);
  assert.equal(matches.length, 1, 'Expected exactly one allowlisted container');
  const container = matches[0];
  assert(container.image.tag, 'Allowlisted image pin missing');
  const expected = `$${target.image}:$${container.image.tag}`;
  const probe = container.probes?.readiness?.spec?.httpGet;
  assert(probe && Number.isInteger(probe.port) && probe.path.startsWith('/') && (!probe.scheme || probe.scheme === 'HTTP'), 'Fast targets require an explicit HTTP readiness probe');
  const revisionCache = new Map();
  const containsChange = async revision => {
    const sha = revision?.match(/(?:^|:)([a-f0-9]{40})$/)?.[1];
    if (sha === mergeSha) return true;
    if (!sha) return false;
    if (revisionCache.has(sha)) return revisionCache.get(sha);
    const comparison = await api(`/repos/$${REPOSITORY}/compare/$${mergeSha}...$${sha}`, token);
    let accepted = comparison.status === 'ahead' && comparison.merge_base_commit?.sha === mergeSha;
    if (accepted) {
      const later = yaml.parse(await read(target.file, sha, token));
      const pins = Object.values(later.spec?.values?.controllers || {}).flatMap(c => Object.values(c.containers || {})).filter(c => c.image?.repository === target.image).map(c => c.image.tag);
      accepted = pins.length === 1 && pins[0] === container.image.tag;
    }
    revisionCache.set(sha, accepted);
    return accepted;
  };
  const ready = object => object?.status?.conditions?.some(c => c.type === 'Ready' && c.status === 'True' && c.observedGeneration === object.metadata.generation);
  let stage = 'observe-source';
  lastObservation = 'waiting for Flux';
  while (now() < deadline) {
    try {
      stage = 'observe-source';
      const source = await observe('gitrepositories.source.toolkit.fluxcd.io', 'flux-system', 'home-kubernetes');
      stage = 'observe-kustomization';
      const ks = await observe('kustomizations.kustomize.toolkit.fluxcd.io', 'flux-system', ownerName);
      let appliedMatches = false;
      if (ks?.spec?.sourceRef?.kind === 'ExternalArtifact') {
        stage = 'observe-externalartifact';
        const eaName = ks.spec.sourceRef.name;
        const eaNamespace = ks.spec.sourceRef.namespace || 'flux-system';
        const ea = eaName ? await observe('externalartifacts.source.toolkit.fluxcd.io', eaNamespace, eaName) : null;
        const eaRev = ea?.status?.artifact?.revision;
        const eaOrigin = ea?.status?.artifact?.metadata?.['org.opencontainers.image.revision'] || eaRev;
        stage = 'verify-ancestry';
        appliedMatches = Boolean(ready(ea) && eaRev && ks.status?.lastAppliedRevision === eaRev && await containsChange(eaOrigin));
      } else {
        stage = 'verify-ancestry';
        appliedMatches = await containsChange(ks.status?.lastAppliedRevision);
      }
      if (ownsTargetPath(ks?.spec?.path, target.file) && ready(ks) && await containsChange(source.status?.artifact?.revision) && appliedMatches) {
        const namespace = ks.spec.targetNamespace;
        stage = 'observe-helmrelease';
        const live = await observe('helmreleases.helm.toolkit.fluxcd.io', namespace, hr.metadata.name);
        stage = 'observe-deployment';
        const deployments = (await observe('deployments', namespace, undefined, 'app.kubernetes.io/instance=' + release)).items.filter(d => d.spec.template.spec.containers.some(c => c.image === expected));
        const deployed = deployments.length > 0 && deployments.every(d => d.status.observedGeneration === d.metadata.generation && (d.status.availableReplicas || 0) === d.spec.replicas && (d.status.updatedReplicas || 0) === d.spec.replicas);
        if (ready(live) && deployed) {
          stage = 'observe-health';
          const health = await request(`http://$${release}.$${namespace}.svc.cluster.local:$${probe.port}$${probe.path}`, { signal: AbortSignal.timeout(10000) });
          if (health.ok) return { revision: mergeSha, sourceRevision: source.status.artifact.revision, appliedRevision: ks.status.lastAppliedRevision, release, namespace, image: expected, health: health.status };
          lastObservation = `observe-health: HTTP $${health.status}`;
        } else lastObservation = 'waiting for ready HelmRelease and expected Deployment image';
      } else lastObservation = 'waiting for Flux revisions containing the intended unchanged image pin';
    } catch (error) {
      // Observe again within the deadline. Never emit HTTP/client error objects.
      const code = error.code || error.cause?.code;
      lastObservation = `$${stage}: $${error.name}$${typeof code === 'string' && /^[A-Z_]+$/.test(code) ? ' ' + code : ''}`;
    }
    await pause(options.intervalMs ?? 5000);
  }
  const error = new Error(`Rollout verification timed out ($${lastObservation})`);
  error.name = 'RolloutVerificationTimeout';
  throw error;
}

async function main() {
  fs.mkdirSync(WORK, { recursive: true, mode: 0o700 });
  const { token, author } = await installationToken();
  const base = await github(`/repos/$${REPOSITORY}/commits/main`, token);
  const preset = JSON.parse(await readFileAt(PRESET, base.sha, token));
  const targets = targetsFromPreset(preset);
  const config = buildConfig(targets);
  const configPath = path.join(WORK, 'config.json');
  fs.writeFileSync(configPath, JSON.stringify(config), { mode: 0o600 });
  const requireRenovate = createRequire('/usr/local/renovate/package.json');
  const yaml = requireRenovate('yaml');
  report({ phase: 'scan', targets, repository: REPOSITORY });
  const log = path.join(WORK, 'scan.jsonl');
  // Full debug output stays inside the private, short-lived Pod filesystem.
  execFileSync('/usr/local/renovate/node', ['/usr/local/renovate/dist/renovate.js'], {
    env: { PATH: process.env.PATH, HOME: WORK, TMPDIR: WORK, RENOVATE_CONFIG_FILE: configPath, RENOVATE_TOKEN: token, LOG_LEVEL: 'debug', LOG_FORMAT: 'json' },
    stdio: ['ignore', fs.openSync(log, 'w', 0o600), fs.openSync(path.join(WORK, 'scan-errors.log'), 'w', 0o600)], timeout: 180000
  });
  const records = fs.readFileSync(log, 'utf8').split('\n').flatMap(line => { try { return [JSON.parse(line)]; } catch { return []; } });
  const finished = records.find(record => record.msg === 'Repository finished');
  const extraction = records.find(record => record.msg === 'Dependency extraction complete');
  assert.equal(finished?.result, 'done', 'Renovate did not finish repository processing');
  assert.equal(extraction?.stats?.total?.fileCount, targets.length, 'Expected exact allowlisted manifest extraction');
  report({ phase: 'scan-complete', targets: targets.length, stats: extraction.stats });
  const candidate = await operation('select-ready-pull', () => readyPull(targets, token, author, yaml));
  if (!candidate) { report({ phase: 'complete', result: 'no merge-ready fast update' }); return; }
  // The window is forced open over other windows and active alerts. If it still
  // cannot open (Alertmanager down, the lock held), the fast update merges anyway
  // and its rollout is still verified.
  const window = await openWindow(candidate, base.sha, token);
  let merged = false;
  try {
    const result = await github(`/repos/$${REPOSITORY}/pulls/$${candidate.pr.number}/merge`, token, 'PUT', { merge_method: 'squash', sha: candidate.pr.head.sha });
    assert(result.merged && result.sha, 'Protected merge rejected'); merged = true;
    report({ phase: 'merged', pull: candidate.pr.number, revision: result.sha });
    const evidence = await verifyRollout(candidate.target, result.sha, token, yaml);
    report({ phase: 'healthy', ...evidence });
  } catch (error) {
    // Never roll an old binary back across an unknown database migration. After a
    // failed rollout the window is left to expire; an unused one is released.
    if (window && merged) report({ phase: 'rollout-verification-failed', silenceId: window.silenceId, expiresAt: window.endsAt });
    if (window && !merged) closeWindow(window);
    throw error;
  }
  if (window) closeWindow(window);
  report({ phase: 'complete', result: 'deployed and verified', ...(window ? { silenceId: window.silenceId } : {}) });
}

async function stageMaintenanceHelper(baseSha, token, options = {}) {
  const workDir = options.workDir || WORK;
  const api = options.api || github;
  const read = options.read || readFileAt;
  const stageDir = path.join(workDir, 'maintenance-helper');
  const scriptsDir = path.join(stageDir, 'scripts');
  const libDir = path.join(scriptsDir, 'lib');
  const maintenanceDir = path.join(libDir, 'maintenance');
  fs.rmSync(stageDir, { recursive: true, force: true });
  fs.mkdirSync(maintenanceDir, { recursive: true, mode: 0o700 });
  const helper = path.join(scriptsDir, 'cluster-maintenance');
  fs.writeFileSync(helper, await read('scripts/cluster-maintenance', baseSha, token), { mode: 0o700 });
  fs.writeFileSync(path.join(libDir, '__init__.py'), await read('scripts/lib/__init__.py', baseSha, token), { mode: 0o600 });
  fs.writeFileSync(path.join(libDir, 'rollout_scope.py'), await read('scripts/lib/rollout_scope.py', baseSha, token), { mode: 0o600 });
  const entries = await api(`/repos/$${REPOSITORY}/contents/scripts/lib/maintenance?ref=$${encodeURIComponent(baseSha)}`, token);
  assert(Array.isArray(entries), 'Maintenance package directory listing must be an array');
  const pyEntries = entries.filter(entry => entry && typeof entry.name === 'string' && entry.name.endsWith('.py'));
  assert(pyEntries.some(entry => entry.name === '__init__.py'), 'Maintenance package is missing __init__.py');
  for (const entry of pyEntries) {
    assert.equal(entry.type, 'file', 'Maintenance module entry must be a file');
    assert(/^[A-Za-z0-9_]+\.py$/.test(entry.name), 'Invalid maintenance module name');
    const expectedPath = `scripts/lib/maintenance/$${entry.name}`;
    assert.equal(entry.path, expectedPath, 'Unexpected maintenance module path');
    fs.writeFileSync(path.join(maintenanceDir, entry.name), await read(expectedPath, baseSha, token), { mode: 0o600 });
  }
  return helper;
}

function maintenanceBeginArgs(candidate, scopeFile) {
  return [
    '--reason', `fast-update PR $${candidate.pr.number}: $${candidate.target.image}`,
    '--duration', '30m',
    '--scope-file', scopeFile,
    '--kustomization', targetKustomization(candidate.target),
    '--force'
  ];
}

async function openWindow(candidate, baseSha, token) {
  try {
    const helper = await stageMaintenanceHelper(baseSha, token);
    const scope = await operation('resolve-maintenance-scope', () => maintenanceScope(candidate.target, kget('kustomizations.kustomize.toolkit.fluxcd.io', 'flux-system').items));
    const scopeFile = path.join(WORK, 'maintenance-scope.json');
    fs.writeFileSync(scopeFile, JSON.stringify(scope), { mode: 0o600 });
    report({ phase: 'maintenance-scope', ...scope });
    const args = maintenanceBeginArgs(candidate, scopeFile);
    const window = maintenance(helper, 'begin', args);
    assert(window.silenceId && window.state === 'active');
    window.helper = helper;
    report({ phase: 'maintenance', pull: candidate.pr.number, silenceId: window.silenceId });
    return window;
  } catch (error) {
    report({ phase: 'maintenance-skipped', pull: candidate.pr.number, ...failureDetails(error), ...refusal(error) });
    return null;
  }
}

function closeWindow(window) {
  try { maintenance(window.helper, 'end', ['--id', window.silenceId]); }
  catch (error) { report({ phase: 'maintenance-expiry-required', silenceId: window.silenceId, expiresAt: window.endsAt, ...refusal(error) }); }
}

// The helper's own refusal line names what blocked it (an alert, another window);
// keep only that line, never other child-process output.
function refusal(error) {
  const line = String(error?.stderr || '').split('\n').find(text => text.startsWith('cluster-maintenance: '));
  return line ? { refusal: line.slice(0, 500) } : {};
}

module.exports = { targetsFromPreset, buildConfig, pinOnlyPatch, imageOnlyChange, checksPass, REQUIRED_CHECKS, installationToken, ownsTargetPath, targetKustomization, maintenanceScope, maintenanceBeginArgs, maintenance, stageMaintenanceHelper, verifyRollout, inClusterConfig, failureDetails, github, readyPull };
if (require.main === module) main().catch(error => {
  // Error objects from HTTP clients or child processes can contain credentials.
  report({ phase: 'failed', ...failureDetails(error), message: 'Fast-update run failed; inspect operation and cause codes' });
  process.exitCode = 1;
});
