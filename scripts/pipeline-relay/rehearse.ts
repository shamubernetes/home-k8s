// Runs from a disposable Pipeline archive. Only the synthetic upstream fixtures know any provider data.
import { Database } from "bun:sqlite";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, renameSync, writeFileSync } from "node:fs";
import { generateKeyPair, exportJWK, SignJWT } from "jose";
import { createApp } from "./src/app";
import { loadConfig } from "./src/config";
import { Logger } from "./src/log";
import { harness, deliverBody, tickCopies, within, REPOS, POSTGRES } from "./test/harness";
import { app, applePeer, appleEvent } from "./test/apple-peer";
import build from "./docs/build-v1.json";
import fixtures from "./test/relay-v1.json";
const [github] = fixtures;

assert(POSTGRES && new URL(POSTGRES).hostname === "127.0.0.1" && process.env.POSTGRES_CONTAINER);
const [repo] = REPOS;
const observer = app(repo, build.reserve.appId, "us");
Object.assign(observer.config, { bundleId: build.reserve.bundleId, changelog: "xenon" });
observer.builds[0].number = build.reserve.number;
observer.version = build.reserve.version;
observer.live = "";
observer.group = [];
const apple = applePeer([observer], () => h.clock.now());
const issuer = "https://token.actions.githubusercontent.com";
const keys = await generateKeyPair("RS256");
const alerts: string[] = [];
const feed = "/changelog/v1/xenon";
const send = async (url, init) => {
  const request = new Request(url, init);
  if (request.url === issuer + "/.well-known/jwks")
    return Response.json({ keys: [{ ...await exportJWK(keys.publicKey), kid: "test" }] });
  if (request.url === "https://cowtail.invalid/api/items" && request.method === "POST" &&
      request.headers.get("authorization") === "Bearer synthetic-cowtail") {
    const item = await request.json();
    alerts.push(item.kind + ":" + item.dedupeKey.split(":")[2]);
    return Response.json({});
  }
  if (request.url === "https://gateway.invalid" + feed && !request.headers.has("authorization"))
    return fetch((gateways[0] ?? gateways[1]).origin + feed, init);
  return apple.fetchApple(request.url, { method: request.method, headers: request.headers });
};
const h = await harness({ env: { ...apple.env, BUILD_WORKFLOWS: JSON.stringify(build.trust) }, fetch: send });
const tokens = ["a".repeat(64), "b".repeat(64)];
const copies = [], gateways = [], ports = [];
const cert = execFileSync("openssl", ["req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
  "-nodes", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost", "-keyout", "key"],
  { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });
function clock(time) {
  writeFileSync("clock.tmp", String(time));
  renameSync("clock.tmp", "clock");
}
async function startGateway(i) {
  const process = Bun.spawn(["node", "../relay/gateway.mjs", String(ports[i] ?? 0)],
    { stdin: "pipe", stdout: "pipe", stderr: "inherit", env: { PATH: Bun.env.PATH } });
  gateways[i] = { process };
  const { value } = await within(process.stdout.getReader().read(), "gateway bind");
  const { tls, http } = JSON.parse(new TextDecoder().decode(value));
  ports[i] = tls;
  gateways[i].origin = "http://127.0.0.1:" + http;
}
async function startCopy(i) {
  const config = loadConfig({ ...h.env, RELAY_HOST: "localhost", RELAY_CA: cert, RELAY_TOKEN: tokens[i],
    RELAY_PUBLIC_URL: "https://gateway.invalid", COWTAIL_URL: "https://cowtail.invalid", COWTAIL_TOKEN: "synthetic-cowtail" });
  assert.deepEqual(config.relay.ports, [11443, 12443]);
  config.relay.ports = [...ports];
  copies[i] = await createApp({ config, log: new Logger(line => h.logs.push(line), h.clock.now), now: h.clock.now, fetch: send });
}
async function stopGateway(i) {
  const { process } = gateways[i];
  process.kill("SIGKILL");
  await process.exited;
  gateways[i] = null;
}
async function stopCopy(i) {
  copies[i].leave();
  await copies[i].close();
  copies[i] = null;
}
const current = () => h.at(copies[0] ?? copies[1]);
const health = async () => (await current().call("GET", "/api/relay")).body;
const deadline = AbortSignal.timeout(90000);
async function until(label, probe) {
  while (!deadline.aborted) {
    const value = await probe();
    if (value) return value;
    await Bun.sleep(50);
  }
  throw new Error("Missing " + label);
}
async function matrix() {
  await until("four delivery paths and two live listeners", async () =>
    (await health()).state === "healthy" && (await Promise.all(gateways.map(g => fetch(g.origin + "/livez")))).every(r => r.ok));
}
async function run() {
  mkdirSync("config");
  for (const [name, value] of Object.entries({ github: github.secret, ["apple-" + observer.config.appId]: observer.config.webhookSecret,
    "peer-a": tokens[0], "peer-b": tokens[1] })) writeFileSync("config/" + name, value);
  writeFileSync("cert", cert);
  clock(h.clock.t);
  await h.app.store.setWebhookSecret(github.secret, h.clock.t);
  await h.app.close();
  for (const i of [0, 1]) await startGateway(i);
  for (const i of [0, 1]) await startCopy(i);
  await matrix();
  console.log("Connected both Pipeline replicas to both Relay processes");
  await exercise();
}
try {
  await run();
} finally {
  for (const i of [0, 1]) if (gateways[i]) await stopGateway(i);
  for (const i of [0, 1]) if (copies[i]) await stopCopy(i);
  await h.cleanup();
}

async function builds() {
  const { call } = current();
  const sha = h.fake.commit(repo, "Declare flags");
  h.fake.flagManifests.set(sha, JSON.stringify({ version: 1, features: [
    { id: "reader", name: "Reader", owner: "Books", rationale: "Offline", activationTicket: "APP-1", prerequisites: [] },
  ] }));
  const change = { repository: repo, reason: "Rehearsal" };
  assert.equal((await call("POST", "/api/feature-flags/import", { ...change, sha, expectedRevision: 0,
    requestId: crypto.randomUUID() })).status, 200);
  assert.equal((await call("POST", "/api/feature-flags/decision", { ...change, expectedRevision: 1,
    action: "internal", featureId: "reader", requestId: crypto.randomUUID() })).status, 200);
  const dispatchSha = h.fake.commit(repo, "Dispatch");
  const jwt = await new SignJWT({ repository: repo, repository_id: "12345", run_id: "41", sha: dispatchSha,
    ref: "refs/heads/main", event_name: "workflow_dispatch", workflow_sha: dispatchSha,
    workflow_ref: repo + "/.github/workflows/release.yml@refs/heads/main" })
    .setProtectedHeader({ alg: "RS256", kid: "test" }).setIssuer(issuer).setAudience(build.trust.audience)
    .setIssuedAt(h.clock.t / 1000).setExpirationTime(h.clock.t / 1000 + 300).sign(keys.privateKey);
  const headers = { authorization: "Bearer " + jwt, "content-type": "application/json" };
  async function request(i, path, body?, drop = false) {
    const pending = fetch(gateways[i].origin + "/api/builds/v1/" + path, {
      method: body ? "POST" : "GET", headers: drop ? { ...headers, "x-drop-reply": "1" } : headers,
      body: JSON.stringify(body), redirect: "error",
    });
    if (drop) return assert.rejects(pending);
    const response = await pending;
    assert.equal(response.status, 200, path);
    assert.equal(response.headers.get("cache-control"), "no-store");
    return response.json();
  }
  assert.equal((await request(0, "preview?sha=" + sha)).build.sha, sha);
  const reservation = { ...build.reserve, sha, dispatchSha, variant: "distribution", included: [] };
  await request(0, "reserve", reservation, true);
  const original = await request(1, "snapshot");
  assert.deepEqual(await request(1, "reserve", reservation), original);
  const snapshotId = original.snapshot.id;
  const receipt = { ...build.receipt, snapshotId, sha, variant: "distribution", exportMethod: "app-store-connect", included: [] };
  assert.deepEqual(await request(0, "receipt", receipt), await request(1, "receipt", receipt));
  const write = { snapshotId, expectedRevision: 0, requestId: "run-41", reason: "Reviewed",
    entries: [{ sourceId: "fix", summary: "Faster search", approved: true }] };
  const { audit } = await request(1, "notes", write);
  assert.deepEqual((await request(0, "notes")).edit, audit);
  assert.deepEqual((await request(1, "notes/history")).edits, [audit]);
  console.log("Seven signed build operations, dropped reserve reply, identical retry and receipt");
}

async function exercise() {
  const snapshot = "/api/builds/v1/snapshot";
  for (const { origin } of gateways) {
    assert.equal((await fetch(origin + feed)).status, 503);
    assert.equal((await fetch(origin + snapshot)).status, 401);
    for (const path of ["/", "/v1/pipeline", "/api/relay", "/api/connections", "/api/events", feed + "/events",
      feed + "?private=1", snapshot + "?sha=1", "/api/builds/v1/reserve", "/api/builds/v1/preview?sha=bad"])
      assert.equal((await fetch(origin + path)).status, 404, path);
  }
  await builds();
  observer.group = ["old"];
  await tickCopies(...copies);
  await until("verified cache", async () => {
    const rows = await current().app.store.query("SELECT verified FROM relay_changelogs WHERE app = 'xenon'", []);
    return rows[0]?.verified === 1;
  });
  const direct = await current().call("GET", feed, undefined, { authorization: "" });
  assert.equal(direct.body.versions[0].notes[0].text, "Faster search");
  const etag = direct.headers.get("etag");
  assert(etag);
  async function cached(i) {
    const url = gateways[i].origin + feed;
    const r = await fetch(url);
    assert.equal(r.status, 200);
    assert.equal(await r.text(), direct.text);
    assert.equal(r.headers.get("etag"), etag);
    assert.equal((await fetch(url, { headers: { "if-none-match": etag } })).status, 304);
  }
  for (const i of [0, 1]) {
    await cached(i);
    await stopGateway(i);
    await until("gateway disconnect", async () => (await health()).state === "degraded");
    await cached(1 - i);
    assert.equal((await fetch(gateways[1 - i].origin + snapshot)).status, 401);
    await startGateway(i);
    await matrix();
  }
  for (const i of [0, 1]) {
    await stopCopy(i);
    await until("replica disconnect", async () => (await health()).state === "degraded");
    await tickCopies(copies[1 - i]);
    await startCopy(i);
    await matrix();
    await tickCopies(...copies);
  }
  assert(alerts.includes("failure:connections") && alerts.includes("fyi:connections"));
  console.log("All four individual stops recovered, byte-identical cache and 304, Cowtail connection recovery");
  await backlog(cached);
}
async function backlog(cached) {
  const { route, body, headers, id } = github.delivery;
  const bytes = Buffer.from(body, "base64");
  const submit = (i, overrides = {}) => fetch(gateways[i].origin + route, {
    method: "POST", body: bytes, headers: { "content-type": "application/json", ...headers, ...overrides },
  });
  const store = current().app.store;
  const before = await store.revision();
  for (const i of [0, 1]) await stopCopy(i);
  for (const i of [0, 1]) {
    await cached(i);
    assert.equal((await fetch(gateways[i].origin + "/api/builds/v1/snapshot")).status, 503);
    assert.equal((await submit(i, { "x-hub-signature-256": "sha256=" + "0".repeat(64) })).status, 401);
    assert.equal((await submit(i)).status, 202);
  }
  const applePost = (method, path, payload, headers) => fetch(gateways[1].origin + path,
    { method, body: JSON.stringify(payload), headers: { ...headers, "content-type": "application/json" } });
  assert.equal((await appleEvent(applePost, observer, "wake", "invalid")).status, 401);
  assert.equal((await appleEvent(applePost, observer, "wake")).status, 202);
  assert.equal((await appleEvent(applePost, observer, "wake")).status, 202);
  for (const i of [0, 1]) await stopGateway(i);
  for (const i of [0, 1]) {
    await startGateway(i);
    await cached(i);
  }
  for (const i of [0, 1]) await startCopy(i);
  await matrix();
  const drained = () => until("successful queue drain", async () => {
    const { queue } = await health();
    return queue?.depth === 0 && queue.lastSuccess;
  });
  await drained();
  assert.equal((await deliverBody(current(), github.secret, headers["x-github-event"], bytes.toString(),
    headers["x-github-delivery"])).status, 204);
  const active = current().app.store;
  const receipts = () => active.query("SELECT id FROM webhook_receipts", []);
  const rows = await receipts();
  assert.equal(rows.length, 2);
  assert(rows.some(row => row.id === id));
  // changesBetween coalesces identical events. Count the individual committed rows instead.
  const effects = async since => (await active.query("SELECT change FROM changes WHERE revision > ?", [since]))
    .map(row => JSON.parse(row.change).resource);
  const changes = await effects(before);
  for (const resource of ["webhook", "distribution"])
    assert.equal(changes.filter(value => value === resource).length, 1, resource);
  console.log("Both offline, signed GitHub and Apple backlog survived full restart, two receipts, one GitHub effect");

  // Introduce signing skew only on the disposable consumer. Drive the real retry policy to exhaustion.
  await active.setWebhookSecret("temporary-signing-mismatch", h.clock.t);
  const another = crypto.randomUUID();
  assert.equal((await submit(0, { "x-github-delivery": another })).status, 202);
  const queue = new Database("queue.sqlite", { readonly: true });
  let failure;
  try {
    // Move only to the next scheduled retry. Never expire a lease still being processed.
    const next = queue.query("SELECT attempts, due FROM deliveries WHERE payload IS NOT NULL AND lease IS NULL");
    await until("eight refused claims", async () => {
      const row = next.get();
      if (row?.attempts === 8) return true;
      if (row?.attempts) clock(row.due);
    });
    failure = (await health()).queue.failures[0];
  } finally {
    queue.close();
  }
  assert.equal(failure.generation, 0);
  await tickCopies(...copies);
  await tickCopies(...copies);
  assert.equal(alerts.filter(a => a === "failure:failed").length, 1);
  await active.setWebhookSecret(github.secret, h.clock.t);
  const cursor = await active.revision();
  const replay = i => h.at(copies[i]).call("POST", "/api/relay/replay",
    { deliveryId: failure.deliveryId, generation: failure.generation });
  assert.equal((await replay(0)).status, 202);
  assert.equal((await replay(1)).status, 409);
  await drained();
  const final = await receipts();
  assert.equal(final.length, 3);
  assert(final.some(row => row.id === failure.deliveryId));
  assert.equal((await effects(cursor)).filter(value => value === "webhook").length, 1);
  await tickCopies(...copies);
  assert.equal(alerts.filter(a => a === "fyi:failed").length, 1);
  console.log("Retained failure replayed once, stale replay refused, one Cowtail incident and recovery");
}
