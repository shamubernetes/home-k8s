'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const root = path.resolve(__dirname, '../..');
const Module = require('node:module');
const sourcePath = path.join(root, 'kubernetes/apps/renovate/renovate/app/config/fast-update-runner.cjs');
const compiled = new Module(sourcePath);
compiled.filename = sourcePath;
// Match Flux's literal-dollar rendering before exercising runtime paths.
compiled._compile(fs.readFileSync(sourcePath, 'utf8').replaceAll('$${', '${'), sourcePath);
const runner = compiled.exports;
const preset = JSON.parse(fs.readFileSync(path.join(root, 'kubernetes/apps/renovate/renovate/app/config/fast-updates.json')));

test('GitHub transport failures identify the operation without exposing credentials', async () => {
  const original = global.fetch;
  const secret = 'synthetic-credential-never-log';
  const cause = new AggregateError([Object.assign(new Error(secret), { code: 'ECONNRESET' }), Object.assign(new Error(secret), { code: secret })], secret);
  const error = new TypeError(secret, { cause });
  error.headers = { Authorization: secret }; error.body = secret;
  global.fetch = async () => { throw error; };
  try {
    await assert.rejects(runner.github('/repos/shamubernetes/home-k8s/pulls?secret=' + secret, secret, 'GET', undefined, { pause: async () => {} }), actual => {
      assert.equal(actual, error);
      const diagnostic = runner.failureDetails(actual);
      assert.deepEqual(diagnostic, { errorType: 'TypeError', causeCodes: ['ECONNRESET'], operation: 'github-list-pulls' });
      assert(!JSON.stringify(diagnostic).includes(secret));
      return true;
    });
  } finally { global.fetch = original; }
});

test('PR listing retries one observed socket failure, without retrying writes or HTTP rejections', async t => {
  const listing = '/repos/shamubernetes/home-k8s/pulls?state=open&base=main&page=1';
  const socket = code => new TypeError('fetch failed', { cause: Object.assign(new Error('socket closed'), { code }) });
  let calls = 0, responses = [], delays = [];
  const options = { pause: async ms => { delays.push(ms); } };
  t.mock.method(global, 'fetch', async () => {
    const response = responses[calls++];
    if (response instanceof Error) throw response;
    return response;
  });
  const configure = (...values) => { calls = 0; responses = values; delays = []; };
  for (const code of ['UND_ERR_SOCKET', 'EPIPE', 'ECONNRESET', 'ETIMEDOUT']) {
    await t.test(`${code} gets one retry on listing only`, async () => {
      configure(socket(code), { ok: true, status: 200, json: async () => [] });
      assert.deepEqual(await runner.github(listing, 'synthetic-token', 'GET', undefined, options), []);
      assert.equal(calls, 2);
      assert.deepEqual(delays, [250]);

      const final = socket(code);
      configure(socket(code), final);
      await assert.rejects(runner.github(listing, 'synthetic-token', 'GET', undefined, options), error => error === final);
      assert.equal(calls, 2);
      assert.deepEqual(delays, [250]);

      for (const [route, method] of [
        ['/repos/shamubernetes/home-k8s/commits/main', 'GET'],
        ['/repos/shamubernetes/home-k8s/pulls/123', 'GET'],
        ['/repos/shamubernetes/home-k8s/pulls/123/merge', 'PUT'],
      ]) {
        configure(socket(code));
        await assert.rejects(runner.github(route, 'synthetic-token', method, undefined, options));
        assert.equal(calls, 1);
        assert.deepEqual(delays, []);
      }
    });
  }
  for (const rejected of [
    { ok: false, status: 429 },
    { ok: true, status: 200, json: async () => { throw socket('ETIMEDOUT'); } },
    new SyntaxError('invalid JSON'),
    socket('EAI_AGAIN'),
  ]) {
    configure(rejected);
    await assert.rejects(runner.github(listing, 'synthetic-token', 'GET', undefined, options));
    assert.equal(calls, 1);
    assert.deepEqual(delays, []);
  }
});

test('read-main retries one pre-response connection timeout and no other failure', async t => {
  const branch = '/repos/shamubernetes/home-k8s/commits/main';
  const failure = code => new TypeError('fetch failed', { cause: Object.assign(new Error('transport failure'), { code }) });
  const timeout = () => failure('UND_ERR_CONNECT_TIMEOUT');
  const sha = 'b'.repeat(40);
  const ok = { ok: true, status: 200, json: async () => ({ sha }) };
  const responses = [timeout(), ok];
  const delays = [];
  const options = { pause: async ms => { delays.push(ms); } };
  const fetch = t.mock.method(global, 'fetch', async () => {
    const response = responses.shift();
    if (response instanceof Error) throw response;
    return response;
  });
  assert.deepEqual(await runner.github(branch, 'synthetic-token', 'GET', undefined, options), { sha });
  assert.equal(fetch.mock.callCount(), 2);
  assert.deepEqual(delays, [250]);

  const final = timeout();
  responses.push(timeout(), final);
  await assert.rejects(runner.github(branch, 'synthetic-token', 'GET', undefined, options), error => error === final);
  assert.equal(fetch.mock.callCount(), 4);
  assert.deepEqual(delays, [250, 250]);

  for (const [route, method, response] of [
    [branch, 'GET', failure('ECONNRESET')],
    [branch, 'GET', { ok: false, status: 503 }],
    [branch, 'GET', { ok: true, status: 200, json: async () => { throw timeout(); } }],
    [branch, 'POST', timeout()],
    ['/repos/shamubernetes/home-k8s/pulls?state=open', 'GET', timeout()],
    ['/repos/shamubernetes/home-k8s/pulls/123/merge', 'PUT', timeout()],
  ]) {
    const count = fetch.mock.callCount();
    responses.push(response);
    await assert.rejects(runner.github(route, 'synthetic-token', method, undefined, options));
    assert.equal(fetch.mock.callCount(), count + 1);
  }
  assert.deepEqual(delays, [250, 250]);
});

test('HTTP and response-body failures retain only safe operation and status', async () => {
  const original = global.fetch;
  try {
    for (const status of [401, 403, 429, 500, 502, 503]) {
      global.fetch = async () => ({ ok: false, status });
      await assert.rejects(runner.github('/repos/shamubernetes/home-k8s/pulls/123/merge', 'synthetic-token', 'PUT', { sha: 'a'.repeat(40) }), error => {
        assert.deepEqual(runner.failureDetails(error), { errorType: 'Error', causeCodes: [], operation: 'github-merge-pull', httpStatus: status });
        return true;
      });
    }
    global.fetch = async () => ({ ok: true, status: 200, json: async () => { throw new SyntaxError('synthetic-private-response'); } });
    await assert.rejects(runner.github('/repos/shamubernetes/home-k8s/contents/private?ref=secret', 'synthetic-token'), error => {
      assert.deepEqual(runner.failureDetails(error), { errorType: 'SyntaxError', causeCodes: [], operation: 'github-read-content', httpStatus: 200 });
      return true;
    });
  } finally { global.fetch = original; }
});

test('diagnostic traversal is bounded and rejects arbitrary names, codes and stderr', () => {
  const error = Object.assign(new Error('synthetic-secret'), { name: 'synthetic-secret', code: 'synthetic-secret', stderr: 'synthetic-secret' });
  error.cause = error;
  assert.deepEqual(runner.failureDetails(error), { errorType: 'Error', causeCodes: [] });
  assert.deepEqual(runner.failureDetails(null), { errorType: 'Error', causeCodes: [] });
});

test('preset parsing preserves exact stable and rolling target identities', () => {
  const rule = (name, extra = {}) => ({
    description: name, matchDatasources: ['docker'],
    matchFileNames: [`kubernetes/apps/tools/${name}/app/helmrelease.yaml`],
    matchPackageNames: [`ghcr.io/example/${name}`], enabled: false, ...extra
  });
  assert.deepEqual(runner.targetsFromPreset({ packageRules: [
    rule('stable'), rule('rolling', { allowedVersions: '/^experimental$/', versioning: 'docker' })
  ] }), [
    { file: 'kubernetes/apps/tools/stable/app/helmrelease.yaml', image: 'ghcr.io/example/stable' },
    { file: 'kubernetes/apps/tools/rolling/app/helmrelease.yaml', image: 'ghcr.io/example/rolling', channel: 'experimental' }
  ]);
});

test('regular Renovate imports the canonical fast-update exclusions', () => {
  const source = fs.readFileSync(path.join(root, '.github/renovate.json5'), 'utf8');
  assert(source.includes('github>shamubernetes/home-k8s//kubernetes/apps/renovate/renovate/app/config/fast-updates.json'));
});

test('fast configuration ignores repository presets and denies unselected dependencies', () => {
  const targets = runner.targetsFromPreset(preset), config = runner.buildConfig(targets);
  assert.deepEqual(config.repositories, ['shamubernetes/home-k8s']);
  assert.equal(config.requireConfig, 'ignored');
  assert.equal(config.inheritConfig, false);
  assert.deepEqual(config.enabledManagers, ['helm-values']);
  assert.deepEqual(config.includePaths, targets.map(t => t.file));
  assert.deepEqual(config.packageRules[0], { matchPackageNames: ['*'], enabled: false });
  assert.equal(config.packageRules[1].enabled, true);
  assert.equal(config.packageRules[1].allowedVersions, '/^experimental$/');
  assert.equal(config.packageRules[1].versioning, 'docker');
  assert.deepEqual(config.packageRules[1].matchPackageNames, [targets[0].image]);
  assert.deepEqual(config.packageRules[1].matchFileNames, [targets[0].file]);
  // The bridge follows stable semver releases.
  assert.equal(config.packageRules[2].allowedVersions, '/^\\d+\\.\\d+\\.\\d+$/');
  assert.equal(config.packageRules[2].versioning, 'semver');
  assert.deepEqual(config.packageRules[2].matchPackageNames, [targets[1].image]);
  assert.equal(config.automerge, false, 'Only the maintenance-guarded worker may merge');
  assert.equal(config.platformAutomerge, false);
  assert.equal(config.branchPrefix, 'fast-update/');
  // Two applications on one image must not share a branch: only one-file pull requests merge.
  const branches = config.packageRules.slice(1).map(rule => rule.additionalBranchPrefix);
  assert.equal(new Set(branches).size, targets.length);
  assert.equal(config.minimumReleaseAge, null);
  assert.equal(config.branchPrefixOld, config.branchPrefix);
  assert.equal(config.cachePrivatePackages, false);
  assert.equal(config.cacheHardTtlMinutes, 0);
  assert.deepEqual(config.cacheTtlOverride, {
    'datasource-docker-releases-v2': 0,
    'datasource-docker-tags': 0,
    'datasource-docker-digest': 0
  });
  assert.deepEqual(config.allowedUnsafeExecutions, []);
});

test('another application is enabled by adding one allowlist rule', () => {
  const second = { description: 'Another app', matchDatasources: ['docker'], matchFileNames: ['kubernetes/apps/tools/example/app/helmrelease.yaml'], matchPackageNames: ['ghcr.io/example/app'], enabled: false };
  const targets = runner.targetsFromPreset({ packageRules: [...preset.packageRules, second] });
  const config = runner.buildConfig(targets);
  const existing = preset.packageRules.length;
  assert.equal(targets.length, existing + 1);
  // One deny-all rule, then one enable rule per target in allowlist order.
  assert.equal(config.packageRules.length, existing + 2);
  assert.equal(config.packageRules.at(-1).versioning, 'semver');
  assert.equal(config.packageRules.at(-1).allowedVersions, '/^\\d+\\.\\d+\\.\\d+$/');
  assert.deepEqual(config.includePaths, [...preset.packageRules.map(rule => rule.matchFileNames[0]), second.matchFileNames[0]]);
});

test('a feedback bridge pin update also rolls the isolated sanitizer', t => {
  const scratch = fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'feedback-render-'));
  t.after(() => fs.rmSync(scratch, { recursive: true, force: true }));
  const app = path.join(scratch, 'kubernetes/apps/services/feedback-bridge/app');
  fs.cpSync(path.join(root, 'kubernetes/apps/services/feedback-bridge/app'), app, { recursive: true });
  fs.cpSync(path.join(root, 'kubernetes/components'), path.join(scratch, 'kubernetes/components'), { recursive: true });
  const pin = '9.8.7@sha256:' + 'a'.repeat(64);
  execFileSync('yq', ['-i', `.spec.values.controllers.watch.containers.app.image.tag = "${pin}"`, path.join(app, 'helmrelease.yaml')]);
  const rendered = execFileSync('kubectl', ['kustomize', app]);
  const image = execFileSync('yq', ['-rN', 'select(.kind == "Deployment" and .metadata.name == "feedback-sanitizer") | .spec.template.spec.containers[] | select(.name == "sanitizer") | .image', '-'], { input: rendered });
  assert.equal(image.toString().trim(), 'ghcr.io/maudecode/feedback-bridge:' + pin);
});

test('wildcard, duplicate, enabled, non-image and out-of-scope targets fail closed', () => {
  for (const changed of [
    { matchFileNames: ['kubernetes/**'] },
    { matchPackageNames: ['*'] },
    { matchFileNames: ['../../other/helmrelease.yaml'] },
    { enabled: true },
    { matchDatasources: ['npm'] },
    { matchPackageNames: ['ghcr.io/../private'] },
    { matchFileNames: [...preset.packageRules[0].matchFileNames, 'another.yaml'] },
    { unexpected: 'field' },
    { allowedVersions: '/.*/' },
    { versioning: 'semver' },
    { allowedVersions: '/^latest$/' }
  ]) assert.throws(() => runner.targetsFromPreset({ packageRules: [{ ...preset.packageRules[0], ...changed }] }));
  assert.throws(() => runner.targetsFromPreset({ packageRules: [] }));
  assert.throws(() => runner.targetsFromPreset({ packageRules: [...preset.packageRules, ...preset.packageRules] }));
});

const oldPin = `-              tag: 0.1.2@sha256:${'a'.repeat(64)}`;
const newPin = `+              tag: 0.1.3@sha256:${'b'.repeat(64)}`;
test('only a stable tag-and-digest replacement can pass the merge boundary', () => {
  const file = preset.packageRules[0].matchFileNames[0];
  assert(runner.pinOnlyPatch(file, `@@ -1,3 +1,3 @@\n image:\n${oldPin}\n${newPin}`));
  for (const patch of [null, oldPin, `${oldPin}\n${newPin}\n+  evil: true`, `${oldPin}\n+              tag: latest`, `${oldPin}\n+              tag: 0.1.3-rc.1@sha256:${'b'.repeat(64)}`]) assert.equal(runner.pinOnlyPatch(file, patch), false);
  assert.equal(runner.pinOnlyPatch('README.md', `${oldPin}\n${newPin}`), false);
});

test('semantic merge guard rejects other images, config edits and downgrades', () => {
  const image = 'ghcr.io/maudecode/kanvil';
  const before = { spec: { values: { image: { repository: image, tag: '0.1.2@sha256:' + 'a'.repeat(64) }, sidecar: { repository: 'ghcr.io/example/sidecar', tag: '1.0.0@sha256:' + 'c'.repeat(64) }, env: { MODE: 'production' } } } };
  const after = structuredClone(before);
  after.spec.values.image.tag = '0.1.3@sha256:' + 'b'.repeat(64);
  assert(runner.imageOnlyChange(before, after, image));
  const repin = structuredClone(before);
  repin.spec.values.image.tag = '0.1.2@sha256:' + 'b'.repeat(64);
  assert(runner.imageOnlyChange(before, repin, image));
  const other = structuredClone(before);
  other.spec.values.sidecar.tag = '1.0.1@sha256:' + 'd'.repeat(64);
  assert.equal(runner.imageOnlyChange(before, other, image), false);
  const config = structuredClone(after);
  config.spec.values.env.MODE = 'test';
  assert.equal(runner.imageOnlyChange(before, config, image), false);
  for (const pin of ['0.1.1@sha256:' + 'b'.repeat(64), 'latest', '0.1.3-rc.1@sha256:' + 'b'.repeat(64)]) {
    const bad = structuredClone(before); bad.spec.values.image.tag = pin;
    assert.equal(runner.imageOnlyChange(before, bad, image), false);
  }
  assert.equal(runner.imageOnlyChange(before, before, image), false);
});

test('experimental merge guards accept only digest refreshes on the exact rolling channel', () => {
  const target = runner.targetsFromPreset(preset)[0];
  const oldTag = 'experimental@sha256:' + 'a'.repeat(64);
  const newTag = 'experimental@sha256:' + 'b'.repeat(64);
  const patch = '-              tag: ' + oldTag + '\n+              tag: ' + newTag;
  const before = { image: { repository: target.image, tag: oldTag }, env: { MODE: 'production' } };
  const after = structuredClone(before); after.image.tag = newTag;
  assert(runner.pinOnlyPatch(target.file, patch, target.channel));
  assert(runner.imageOnlyChange(before, after, target.image, target.channel));
  assert.equal(runner.pinOnlyPatch(target.file, patch), false);
  assert.equal(runner.imageOnlyChange(before, after, target.image), false);
  assert.equal(runner.imageOnlyChange(before, before, target.image, target.channel), false);
  const configEdit = structuredClone(after); configEdit.env.MODE = 'test';
  assert.equal(runner.imageOnlyChange(before, configEdit, target.image, target.channel), false);
  assert.equal(runner.pinOnlyPatch(target.file, patch + '\n+  evil: true', target.channel), false);
  for (const tag of ['latest', '0.5.0', 'experimental-amd64', 'experimental-' + 'c'.repeat(40), 'experimental']) {
    const pin = tag === 'experimental' ? tag : tag + '@sha256:' + 'b'.repeat(64);
    const bad = structuredClone(before); bad.image.tag = pin;
    assert.equal(runner.imageOnlyChange(before, bad, target.image, target.channel), false);
    assert.equal(runner.imageOnlyChange(bad, after, target.image, target.channel), false);
    assert.equal(runner.pinOnlyPatch(target.file, '-  tag: ' + oldTag + '\n+  tag: ' + pin, target.channel), false);
  }
});

test('runtime Kubernetes client references the projected identity, never localhost or a copied token', () => {
  const config = runner.inClusterConfig('10.96.0.1', '443');
  assert.equal(config.clusters[0].cluster.server, 'https://10.96.0.1:443');
  assert.equal(config.clusters[0].cluster['certificate-authority'], '/var/run/secrets/kubernetes.io/serviceaccount/ca.crt');
  assert.deepEqual(config.users[0].user, { tokenFile: '/var/run/secrets/kubernetes.io/serviceaccount/token' });
  assert.equal(config['current-context'], config.contexts[0].name);
  assert.equal(runner.inClusterConfig('fd00::1', '443').clusters[0].cluster.server, 'https://[fd00::1]:443');
  const cron = fs.readFileSync(path.join(root, 'kubernetes/apps/renovate/renovate/app/fast-update-cronjob.yaml'), 'utf8');
  assert(cron.includes('preferredDuringSchedulingIgnoredDuringExecution:'));
  assert(!cron.includes('requiredDuringSchedulingIgnoredDuringExecution:'));
  assert(cron.includes('imagePullPolicy: IfNotPresent'));
});

function scopeFixture() {
  const ks = (name, category, namespace, dependencies = []) => ({
    metadata: { name, namespace: 'flux-system' },
    spec: { path: './kubernetes/apps/' + category + '/' + name + '/app', targetNamespace: namespace,
      dependsOn: dependencies.map(name => ({ name })) }
  });
  return [ks('kanvil', 'services', 'services', ['kanvil-prereqs', 'rabbitmq-cluster', 'elasticsearch', 'rook-ceph-cluster']),
    ks('kanvil-prereqs', 'services', 'services', ['cloudnative-pg-cluster', 'external-secrets-secret-store']),
    ks('cloudnative-pg-cluster', 'database', 'database'), ks('rabbitmq-cluster', 'database', 'database'),
    ks('elasticsearch', 'database', 'database'), ks('rook-ceph-cluster', 'rook-ceph', 'rook-ceph'),
    ks('external-secrets-secret-store', 'external-secrets', 'external-secrets'),
    ks('pocket-id', 'security', 'security'), ks('envoy-gateway', 'network', 'network'),
    ks('home-assistant', 'home-assistant', 'home-assistant'), ks('searxng', 'tools', 'tools')];
}

test('maintenance dependency scope protects app, transitive data and implicit platform dependencies', () => {
  const target = runner.targetsFromPreset(preset)[0];
  const scope = runner.maintenanceScope(target, scopeFixture());
  assert.deepEqual(scope.namespaces, ['database', 'default', 'external-secrets', 'flux-system', 'kube-system', 'network', 'rook-ceph', 'security', 'services']);
  assert.deepEqual(scope.unrelatedNamespaces, ['home-assistant', 'tools']);
  const changed = scopeFixture();
  changed[1].spec.dependsOn.push({ name: 'searxng' });
  assert(runner.maintenanceScope(target, changed).namespaces.includes('tools'));
  assert(!runner.maintenanceScope(target, changed).unrelatedNamespaces.includes('tools'));
});

test('health-check namespaces resolve operator dependencies without targetNamespace', () => {
  const resources = scopeFixture();
  resources[3].spec.dependsOn.push({ name: 'rabbitmq-operator' });
  resources.push({ metadata: { name: 'rabbitmq-operator', namespace: 'flux-system' }, spec: {
    path: './kubernetes/apps/database/rabbitmq/operator/cluster', healthChecks: [{ namespace: 'rabbitmq-system' }]
  } });
  assert(runner.maintenanceScope(runner.targetsFromPreset(preset)[0], resources).namespaces.includes('rabbitmq-system'));
});

test('unresolved owners and dependencies fail closed; platform namespace classification wins', () => {
  const target = runner.targetsFromPreset(preset)[0];
  for (const mutate of [
    rows => rows.shift(), rows => rows[0].spec.dependsOn.push({ name: 'missing' }),
    rows => rows[0].spec.dependsOn.push({ name: 'searxng', namespace: 'foreign' }),
    rows => rows[1].spec.targetNamespace = undefined
  ]) {
    const rows = scopeFixture(); mutate(rows);
    assert.throws(() => runner.maintenanceScope(target, rows));
  }
  const rows = scopeFixture();
  rows.push({ metadata: { name: 'shared-controller', namespace: 'flux-system' }, spec: {
    path: './kubernetes/apps/new-platform/controller/app', targetNamespace: 'tools'
  } });
  assert(!runner.maintenanceScope(target, rows).unrelatedNamespaces.includes('tools'));
});

function rolloutFixture(revision = 'a'.repeat(40)) {
  const merge = 'a'.repeat(40), image = 'ghcr.io/maudecode/kanvil', pin = '0.1.3@sha256:' + 'b'.repeat(64);
  const target = { file: 'kubernetes/apps/services/kanvil/app/helmrelease.yaml', image };
  const hr = { metadata: { name: 'kanvil' }, spec: { values: { controllers: { kanvil: { containers: { app: { image: { repository: image, tag: pin }, probes: { readiness: { spec: { httpGet: { port: 5180, path: '/healthz' } } } } } } } } } } };
  const ready = { metadata: { generation: 1 }, status: { conditions: [{ type: 'Ready', status: 'True', observedGeneration: 1 }] } };
  let clock = 0, apiCalls = 0, healthCalls = 0;
  const options = {
    read: async () => JSON.stringify(hr),
    observe: async kind => {
      if (kind.startsWith('gitrepositories')) return { status: { artifact: { revision: 'main@sha1:' + revision } } };
      if (kind.startsWith('kustomizations')) return { ...ready, spec: { path: './kubernetes/apps/services/kanvil/app', targetNamespace: 'services' }, status: { ...ready.status, lastAppliedRevision: 'main@sha1:' + revision } };
      if (kind.startsWith('helmreleases')) return ready;
      if (kind === 'deployments') return { items: [{ metadata: { generation: 1 }, spec: { replicas: 1, template: { spec: { containers: [{ image: image + ':' + pin }] } } }, status: { observedGeneration: 1, availableReplicas: 1, updatedReplicas: 1 } }] };
      throw new Error('Unexpected resource');
    },
    api: async () => { apiCalls++; return { status: 'ahead', merge_base_commit: { sha: merge } }; },
    request: async url => { healthCalls++; assert.equal(url, 'http://kanvil.services.svc.cluster.local:5180/healthz'); return { ok: true, status: 200 }; },
    now: () => clock, pause: async ms => { clock += ms; }, timeoutMs: 20, intervalMs: 5
  };
  return { hr, target, merge, options, run: () => runner.verifyRollout(target, merge, 'synthetic-unit-token', { parse: JSON.parse }, options), apiCalls: () => apiCalls, healthCalls: () => healthCalls };
}

test('same-app overlay Kustomization paths pass scope and rollout checks while unrelated paths fail closed', async () => {
  const target = { file: 'kubernetes/apps/tools/github-scheduler/app/helmrelease.yaml', image: 'ghcr.io/maudecode/pipeline' };
  assert(runner.ownsTargetPath('./kubernetes/apps/tools/github-scheduler/app', target.file));
  assert(runner.ownsTargetPath('./kubernetes/apps/tools/github-scheduler/relay', target.file));
  for (const bad of [
    undefined,
    './kubernetes/apps/tools/other/app',
    './kubernetes/apps/tools/github-scheduler',
    './kubernetes/apps/tools/github-scheduler/relay/nested',
    './kubernetes/apps/tools/github-scheduler/../other/app',
    './kubernetes/apps/services/github-scheduler/relay',
  ]) assert.equal(runner.ownsTargetPath(bad, target.file), false);

  const rows = scopeFixture();
  rows.push({
    metadata: { name: 'github-scheduler', namespace: 'flux-system' },
    spec: { path: './kubernetes/apps/tools/github-scheduler/relay', targetNamespace: 'tools', dependsOn: [{ name: 'cloudnative-pg-cluster' }] }
  });
  const scope = runner.maintenanceScope(target, rows);
  assert(scope.namespaces.includes('tools'));
  assert(scope.namespaces.includes('database'));
  assert(!scope.unrelatedNamespaces.includes('tools'));

  const f = rolloutFixture(), observe = f.options.observe;
  f.options.observe = async (...args) => {
    const res = await observe(...args);
    if (args[0].startsWith('kustomizations')) return { ...res, spec: { ...res.spec, path: './kubernetes/apps/services/kanvil/relay' } };
    return res;
  };
  const result = await f.run();
  assert.equal(result.health, 200);

  const badRollout = rolloutFixture(), badObserve = badRollout.options.observe;
  badRollout.options.observe = async (...args) => {
    const res = await badObserve(...args);
    if (args[0].startsWith('kustomizations')) return { ...res, spec: { ...res.spec, path: './kubernetes/apps/services/other/relay' } };
    return res;
  };
  await assert.rejects(badRollout.run(), err => err.name === 'RolloutVerificationTimeout');
});

test('rollout accepts the exact merged revision with expected image and health', async () => {
  const f = rolloutFixture(), observe = f.options.observe, calls = [];
  f.options.observe = async (...args) => { calls.push(args); return observe(...args); };
  const result = await f.run();
  assert(calls.some(args => args[0].startsWith('kustomizations') && args[2] === 'kanvil'));
  assert(calls.some(args => args[0] === 'deployments' && args[3] === 'app.kubernetes.io/instance=kanvil'));
  assert.equal(result.revision, f.merge);
  assert.equal(result.health, 200);
  assert.equal(f.apiCalls(), 0);
  assert.equal(f.healthCalls(), 1);
});

test('rollout accepts a verified descendant only when its target pin is unchanged', async () => {
  const later = 'c'.repeat(40), f = rolloutFixture(later), result = await f.run();
  assert.equal(result.appliedRevision, 'main@sha1:' + later);
  assert.equal(result.revision, f.merge);
  assert.equal(f.apiCalls(), 1, 'Immutable ancestry proof is cached across source and Kustomization');
});

test('rollout verifies ExternalArtifact Kustomizations via originRevision and matching artifact revision', async () => {
  const eaRev = 'latest@sha256:' + 'e'.repeat(64);
  const oldRev = 'latest@sha256:' + '0'.repeat(64);
  const f = rolloutFixture(), observe = f.options.observe;
  let ksRev = eaRev, eaOrigin = 'main@sha1:' + f.merge;
  f.options.observe = async (kind, ns, name, selector) => {
    if (kind.startsWith('kustomizations')) {
      const ks = await observe(kind, ns, name, selector);
      return {
        ...ks,
        spec: { ...ks.spec, sourceRef: { kind: 'ExternalArtifact', name: 'services-kanvil' } },
        status: { ...ks.status, lastAppliedRevision: ksRev }
      };
    }
    if (kind.startsWith('externalartifacts')) {
      assert.equal(ns, 'flux-system');
      assert.equal(name, 'services-kanvil');
      return {
        metadata: { name: 'services-kanvil', generation: 1 },
        status: {
          artifact: { revision: eaRev, metadata: { 'org.opencontainers.image.revision': eaOrigin } },
          conditions: [{ type: 'Ready', status: 'True', observedGeneration: 1 }]
        }
      };
    }
    return observe(kind, ns, name, selector);
  };
  const ok = await f.run();
  assert.equal(ok.appliedRevision, eaRev);
  assert.equal(ok.health, 200);

  // Stale Kustomization revision fails closed even when ExternalArtifact originRevision matches.
  ksRev = oldRev;
  await assert.rejects(f.run(), /timed out.*Flux revisions/);

  // Stale ExternalArtifact originRevision fails closed even when Kustomization matches eaRev.
  ksRev = eaRev;
  eaOrigin = 'main@sha1:' + '9'.repeat(40);
  f.options.api = async () => ({ status: 'behind', merge_base_commit: { sha: '9'.repeat(40) } });
  await assert.rejects(f.run(), /timed out.*Flux revisions/);
});

test('rollout rejects divergent history and a descendant that changes the pin', async () => {
  const divergent = rolloutFixture('c'.repeat(40));
  divergent.options.api = async () => ({ status: 'diverged', merge_base_commit: { sha: 'd'.repeat(40) } });
  await assert.rejects(divergent.run(), /timed out.*Flux revisions/);
  assert.equal(divergent.healthCalls(), 0);
  const changed = rolloutFixture('c'.repeat(40)), later = structuredClone(changed.hr);
  later.spec.values.controllers.kanvil.containers.app.image.tag = '0.1.4@sha256:' + 'd'.repeat(64);
  changed.options.read = async (_file, sha) => JSON.stringify(sha === changed.merge ? changed.hr : later);
  await assert.rejects(changed.run(), /timed out.*Flux revisions/);
  assert.equal(changed.healthCalls(), 0);
});

test('rollout retries a transient Kubernetes read failure', async () => {
  const f = rolloutFixture(), observe = f.options.observe;
  let first = true;
  f.options.observe = async (...args) => { if (first) { first = false; const error = new Error('synthetic timeout'); error.code = 'ETIMEDOUT'; throw error; } return observe(...args); };
  assert.equal((await f.run()).health, 200);
});

test('rollout retries a transient merged-manifest read failure', async () => {
  const f = rolloutFixture(), read = f.options.read;
  let first = true;
  f.options.read = async (...args) => { if (first) { first = false; throw new Error('synthetic API timeout'); } return read(...args); };
  assert.equal((await f.run()).health, 200);
});

test('rollout retries HTTP transport and non-success observations', async () => {
  const f = rolloutFixture(); let attempts = 0;
  f.options.request = async () => {
    attempts++;
    if (attempts === 1) throw new TypeError('synthetic timeout');
    return attempts === 2 ? { ok: false, status: 503 } : { ok: true, status: 200 };
  };
  assert.equal((await f.run()).health, 200);
  assert.equal(attempts, 3);
});

test('rollout timeout retains safe last-observation diagnostics', async () => {
  const f = rolloutFixture();
  f.options.request = async () => ({ ok: false, status: 503 });
  await assert.rejects(f.run(), { name: 'RolloutVerificationTimeout', message: 'Rollout verification timed out (observe-health: HTTP 503)' });
});

test('unsupported health configuration fails before observation polling', async () => {
  const f = rolloutFixture();
  f.hr.spec.values.controllers.kanvil.containers.app.probes.readiness.spec.httpGet.port = 'http';
  f.options.observe = async () => assert.fail('must not poll malformed target');
  await assert.rejects(f.run(), /explicit HTTP readiness probe/);
});

test('every required exact-head GitHub Actions check must pass', () => {
  const sha = 'c'.repeat(40);
  const checks = runner.REQUIRED_CHECKS.map(name => ({ name, head_sha: sha, app: { id: 15368 }, status: 'completed', conclusion: 'success' }));
  assert(runner.checksPass(checks, sha));
  assert.equal(runner.checksPass(checks.slice(1), sha), false);
  assert.equal(runner.checksPass(checks, 'd'.repeat(40)), false);
  for (const changed of [{ app: { id: 1 } }, { conclusion: 'failure' }, { status: 'in_progress' }, { conclusion: 'skipped' }]) assert.equal(runner.checksPass([{ ...checks[0], ...changed }, ...checks.slice(1)], sha), false);
});

test('staging the maintenance helper fetches its package layout at the same revision and executes cleanly', async t => {
  const scratch = fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'maintenance-stage-'));
  t.after(() => fs.rmSync(scratch, { recursive: true, force: true }));
  const revision = 'a'.repeat(40);
  const staleFile = path.join(scratch, 'maintenance-helper/scripts/lib/maintenance/stale.py');
  fs.mkdirSync(path.dirname(staleFile), { recursive: true });
  fs.writeFileSync(staleFile, 'raise RuntimeError("stale")');

  const packageDir = path.join(root, 'scripts/lib/maintenance');
  const packageEntries = fs.readdirSync(packageDir).filter(name => name.endsWith('.py')).sort().map(name => ({
    name, path: `scripts/lib/maintenance/${name}`, type: 'file'
  }));
  const readCalls = [];
  const api = async url => {
    assert.equal(url, `/repos/shamubernetes/home-k8s/contents/scripts/lib/maintenance?ref=${revision}`);
    return packageEntries;
  };
  const read = async (file, sha) => {
    assert.equal(sha, revision);
    readCalls.push(file);
    return fs.readFileSync(path.join(root, file), 'utf8');
  };

  const helper = await runner.stageMaintenanceHelper(revision, 'synthetic-token', { workDir: scratch, api, read });
  assert.equal(fs.existsSync(staleFile), false);
  assert(readCalls.includes('scripts/cluster-maintenance'));
  assert(readCalls.includes('scripts/lib/__init__.py'));
  assert(readCalls.includes('scripts/lib/rollout_scope.py'));
  assert(readCalls.includes('scripts/lib/maintenance/__init__.py'));
  const help = execFileSync('python3', [helper, '--help'], { cwd: scratch, encoding: 'utf8' });
  assert(help.includes('usage:'));
  assert(help.includes('begin'));

  const target = runner.targetsFromPreset(preset)[0];
  const beginArgs = runner.maintenanceBeginArgs({ pr: { number: 42 }, target }, '/tmp/scope.json');
  assert.deepEqual(beginArgs, [
    '--reason', `fast-update PR 42: ${target.image}`,
    '--duration', '30m',
    '--scope-file', '/tmp/scope.json',
    '--kustomization', runner.targetKustomization(target),
    '--force',
  ]);

  for (const badEntries of [
    {},
    [{ name: 'state.py', path: 'scripts/lib/maintenance/state.py', type: 'file' }],
    [{ name: '__init__.py', path: 'scripts/lib/maintenance/__init__.py', type: 'file' }, { name: '../evil.py', path: 'scripts/lib/maintenance/../evil.py', type: 'file' }],
    [{ name: '__init__.py', path: 'scripts/lib/maintenance/__init__.py', type: 'file' }, { name: 'state.py', path: 'other/state.py', type: 'file' }],
    [{ name: '__init__.py', path: 'scripts/lib/maintenance/__init__.py', type: 'dir' }],
  ]) {
    await assert.rejects(
      runner.stageMaintenanceHelper(revision, 'synthetic-token', { workDir: scratch, api: async () => badEntries, read })
    );
  }
});

test('maintenance subprocess receives only the minimal environment allowlist and never GitHub App credentials', t => {
  const scratch = fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'maintenance-env-'));
  const helper = path.join(scratch, 'dump-env.py');
  fs.writeFileSync(helper, 'import json, os\nprint(json.dumps(dict(os.environ)))\n', { mode: 0o700 });
  const saved = {
    MEND_RNV_GITHUB_APP_ID: process.env.MEND_RNV_GITHUB_APP_ID,
    MEND_RNV_GITHUB_APP_KEY: process.env.MEND_RNV_GITHUB_APP_KEY,
    ALERTMANAGER_URLS: process.env.ALERTMANAGER_URLS,
    RENOVATE_UNRELATED_SECRET: process.env.RENOVATE_UNRELATED_SECRET,
  };
  t.after(() => {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    fs.rmSync(scratch, { recursive: true, force: true });
  });
  process.env.MEND_RNV_GITHUB_APP_ID = '999999';
  process.env.MEND_RNV_GITHUB_APP_KEY = '-----BEGIN PRIVATE KEY-----\nsynthetic\n-----END PRIVATE KEY-----';
  process.env.ALERTMANAGER_URLS = 'http://am-0.observability.svc.cluster.local:9093,http://am-1.observability.svc.cluster.local:9093';
  process.env.RENOVATE_UNRELATED_SECRET = 'must-not-leak';

  const observed = runner.maintenance(helper, 'begin', []);
  assert.equal(observed.MEND_RNV_GITHUB_APP_ID, undefined);
  assert.equal(observed.MEND_RNV_GITHUB_APP_KEY, undefined);
  assert.equal(observed.RENOVATE_UNRELATED_SECRET, undefined);
  assert.equal(observed.PATH, process.env.PATH);
  assert.equal(observed.HOME, '/tmp/renovate-fast');
  assert.equal(observed.TMPDIR, '/tmp/renovate-fast');
  assert.equal(observed.KUBECTL_BIN, '/tools/kubectl');
  assert.equal(observed.ALERTMANAGER_URLS, process.env.ALERTMANAGER_URLS);
  assert.equal(observed.MAINTENANCE_STATE_FILE, '/tmp/renovate-fast/maintenance.json');
  const allowedKeys = new Set(['PATH', 'HOME', 'TMPDIR', 'KUBECTL_BIN', 'ALERTMANAGER_URLS', 'MAINTENANCE_STATE_FILE', 'MAINTENANCE_KUBECONFIG', 'LC_CTYPE']);
  const unexpected = Object.keys(observed).filter(key => !allowedKeys.has(key) && !key.startsWith('__CF') && !key.startsWith('__PYVENV'));
  assert.deepEqual(unexpected, []);
});

test('renovate-fast CronJob enforces readOnlyRootFilesystem and CiliumNetworkPolicy covers all fast-update targets', () => {
  const rendered = execFileSync('kubectl', ['kustomize', path.join(root, 'kubernetes/apps/renovate/renovate/app')], { encoding: 'utf8' });
  const docs = JSON.parse(execFileSync('yq', ['-o=json', '-N', 'eval-all', '[.]', '-'], { input: rendered, encoding: 'utf8' }));
  const cron = docs.find(d => d.kind === 'CronJob' && d.metadata?.name === 'renovate-fast');
  assert(cron, 'CronJob/renovate-fast missing');
  const container = cron.spec.jobTemplate.spec.template.spec.containers.find(c => c.name === 'renovate');
  assert.equal(container.securityContext?.readOnlyRootFilesystem, true);

  const policy = docs.find(d => d.kind === 'CiliumNetworkPolicy' && d.metadata?.name === 'renovate-fast');
  assert(policy, 'CiliumNetworkPolicy/renovate-fast missing');
  assert.deepEqual(policy.spec.endpointSelector?.matchLabels, { 'app.kubernetes.io/name': 'renovate-fast' });
  const egress = policy.spec.egress || [];
  const hasPort = (rule, port, protocol = 'TCP') => (rule.toPorts || []).some(tp => (tp.ports || []).some(p => String(p.port) === String(port) && p.protocol === protocol));
  assert(egress.some(r => (r.toEndpoints || []).some(e => e.matchLabels?.['k8s:io.kubernetes.pod.namespace'] === 'kube-system' && e.matchLabels?.['k8s-app'] === 'kube-dns') && hasPort(r, 53, 'UDP') && hasPort(r, 53, 'TCP')), 'DNS egress rule missing');
  assert(egress.some(r => (r.toEntities || []).includes('kube-apiserver') && hasPort(r, 6443, 'TCP')), 'kube-apiserver egress rule missing');
  assert(egress.some(r => (r.toEndpoints || []).some(e => e.matchLabels?.['k8s:io.kubernetes.pod.namespace'] === 'observability' && e.matchLabels?.['app.kubernetes.io/name'] === 'alertmanager') && hasPort(r, 9093, 'TCP')), 'Alertmanager egress rule missing');
  assert(egress.some(r => (r.toCIDRSet || []).some(c => c.cidr === '0.0.0.0/0' && (c.except || []).includes('10.0.0.0/8') && (c.except || []).includes('172.16.0.0/12') && (c.except || []).includes('192.168.0.0/16')) && hasPort(r, 443, 'TCP')), 'Public HTTPS 443 egress rule missing');

  // Every target in fast-updates.json must have a matching egress rule to its real namespace and readiness port.
  for (const target of runner.targetsFromPreset(preset)) {
    const appDir = path.dirname(target.file);
    const ownerDir = path.dirname(appDir);
    const ownerName = path.basename(ownerDir);
    const ksPath = path.join(root, ownerDir, 'ks.yaml');
    const ksDocs = JSON.parse(execFileSync('yq', ['-o=json', '-N', 'eval-all', '[.]', '-'], { input: fs.readFileSync(ksPath, 'utf8'), encoding: 'utf8' }));
    const ownerKs = ksDocs.find(d => d.kind === 'Kustomization' && d.metadata?.name === ownerName);
    assert(ownerKs?.spec?.targetNamespace, `Missing targetNamespace for ${target.file}`);
    assert(runner.ownsTargetPath(ownerKs?.spec?.path, target.file), `Kustomization path ${ownerKs?.spec?.path} does not own ${target.file}`);
    const hr = JSON.parse(execFileSync('yq', ['-o=json', '.', path.join(root, target.file)], { encoding: 'utf8' }));
    const release = hr.spec.releaseName || hr.metadata.name;
    const containers = Object.values(hr.spec.values.controllers).flatMap(c => Object.values(c.containers || {}));
    const port = containers.find(c => c.image?.repository === target.image).probes.readiness.spec.httpGet.port;
    const matched = egress.some(r => hasPort(r, port, 'TCP') && (r.toEndpoints || []).some(e => e.matchLabels?.['k8s:io.kubernetes.pod.namespace'] === ownerKs.spec.targetNamespace && e.matchLabels?.['app.kubernetes.io/name'] === release));
    assert(matched, `Missing renovate-fast egress rule for ${release} in ${ownerKs.spec.targetNamespace}:${port}`);
  }
});
