# Feedback updates (inactive)

This directory is deliberately absent from the services parent. The Flux child
and publisher are suspended, the relay has zero replicas and delivery is off.
There is no DNS registration, external Service or shared gateway route. The
two `registry.invalid` digests are synthetic, non-pullable validation inputs.
Do not apply this directory directly. No bridge or sanitizer change is needed.

## Verify offline

From the repository root, run

```sh
stage=kubernetes/apps/services/feedback-updates
task kubernetes:validate-yaml path="$stage"
scripts/validate-yaml "$stage/ks.yaml" "$stage"/app/*.yaml
flux build kustomization feedback-updates --dry-run --strict-substitute \
  --path "$stage/app" --kustomization-file "$stage/ks.yaml"
python3 scripts/tests/test-feedback-updates.py
```

The first command uses the offline app validator. The schema check needs the
public schemas or a warm cache. Render only references, never Secret contents.
For a disposable TLS rehearsal use synthetic server certificates and a loopback
echo server on 8080. Check each method and original URI against all three ports
below. Reject queries, alternate case, encoded paths, health and cross-listener
requests. Check that only content type, bearer credentials and the body reach
the backend alongside proxy-generated transport headers. Confirm empty logs.

## Prerequisites for a separate approved rollout

* Require released `ghcr.io/maudecode/feedback-bridge` containing
  `node publisher/main.ts` and `ghcr.io/maudecode/feedback-relay` containing
  `node main.ts`. Verify the contracts in MaudeCode/feedback-intake at
  `bf90409e3ea44818ac665fb37fbfd40cd6fc9744` or a compatible descendant
  (docs/feedback-feed.md and docs/background-updates.md). Verify pullability,
  platform, entry points and non-root UID 1000. Replace the synthetic pins
  with verified release digests in this child only. Never reuse the bridge's
  live image pin, operator token, media mounts or service account.
* Provision a dedicated restricted `feedback-updates` namespace. Confirm
  Cilium DNS proxy and policy enforcement, no additive allow rules and no
  untrusted workload creation or label control. Apply the default deny before
  starting pods. Keep the evidence writer and all administrative access
  private. No publisher listener exists.
* Provision the three named items in the Kubernetes vault through the existing
  secret store. Match the properties in app/externalsecret.yaml. The publisher
  config holds one app's slug, pinned inbox, P-256 signing key and ID, intake
  publisher token, feedback-only outcome reader, topic, per-topic signal key
  and origins. Install the publisher token digest on intake. Supply the
  internal issuing CA separately. The relay receives only its app array
  (topic, same signal key and production-only scoped APNs provider) and an
  independent random 32-byte storage key encoded as lowercase hex. Only the
  TLS container mounts the edge certificate chains and keys.
* Supply a separate read-only `feedback-evidence` claim. A trusted writer must
  atomically publish a complete private `snapshot.json` per the Evidence
  contract, at most 8 MiB, verified within the previous hour. Replace old
  snapshots, never refresh timestamps on stale evidence. Feed state stays in
  intake. The relay alone owns the encrypted SQLite volume. Exclude it from
  snapshots, backups and restores that could resurrect revoked tokens or
  roll back generations. Retain it across ordinary GitOps removal.
* The shared Envoy proxy logs paths. Keep it out of these flows. Require
  dedicated no-log forwarding and exclude the namespace and these connections
  from flow export, Hubble retention, log collection, tracing, profiling,
  crash dumps and transport analytics before activation. Verify with synthetic
  traffic at every hop, including the private origin, collector and upstreams.
  Block activation if requests, headers, tokens, IPs, report IDs, per-device
  labels or correlation data appear. Apple still receives provider identity,
  topic, token and timing. Network observers can infer activity.

## Traffic and monitoring

Only the named peers below may connect. Enforce namespace and
`app.kubernetes.io/name` selectors on the dedicated peers. Use TLS 1.2 or
newer and verify hostnames and chains. No shared HTTP termination.

| Caller | Destination | Allowed contract |
| --- | --- | --- |
| network/feedback-passthrough | feedback-relay 443 → 8443 | Dedicated public TCP passthrough, no PROXY header. HTTPS POST only to /v1/register, /v1/refresh and /v1/unsubscribe. Require the device-local bearer capability and bounded JSON. |
| feedback-updates/feedback-publisher | feedback-relay 9443 | HTTPS POST /v1/signal only. Per-topic authenticated app and generation, no targeted sends. |
| observability/feedback-collector | feedback-relay 10443 | HTTPS GET /metrics only. Process-wide JSON counters, never a public or direct Prometheus scrape. |
| feedback-updates/feedback-publisher | network/feedback-origin 8443 | Dedicated private HTTPS reverse proxy. Allow only POST /v1/publisher/{app}/{scan,commit,signalled} to intake and GET /api/v1/projects/{inbox}/tickets/{uuid}/feedback-outcome to the restricted lifecycle API. Pin the app and inbox. Deny all other requests. |
| feedback-updates/feedback-relay | api.push.apple.com 443 | Production APNs over TLS. No intake, database or lifecycle access. |

Set both publisher upstream origins to
`https://feedback-origin.network.svc.cluster.local:8443` and the signal origin
to `https://feedback-relay.feedback-updates.svc.cluster.local:9443`. Issue
private certificates for these service names and a separate public chain for
the registration hostname. The relay's 8080 is for loopback and kubelet
health probes only. Keep public feed serving at intake, separate from this
relay. Permit only HTTPS GET /v1/apps/{app}/updates and its common
/{generation}-{page} continuation there. Reject credentials, cookies and
queries before cache lookup. Revalidate within 60 seconds and never serve stale.

Require kube-state-metrics and a private aggregate collector before enabling.
Map relay JSON sent, invalid, retry and failed to label-free counters
`feedback_relay_<field>_total`. Export
`feedback_feed_valid_until_seconds` from trusted intake publication state
(verified evidence time plus one hour, Unix seconds), without exposing
receipt state to the collector. Omit stale samples on collection failure.
Check the staged alerts for missing replicas, overdue scheduled runs,
near-expiry or missing feed, and provider failures or missing counters.
Job exit and deadline measure publisher health. Schedule lag measures job
backlog, not device delivery. APNs acceptance cannot prove receipt.

## Enable, rotate and roll back

1. Obtain explicit rollout approval and follow repository maintenance and
   protected merge rules. Validate real pins and dry-run against the intended
   namespace. Register the suspended wrapper, then reconcile prerequisites
   and policies with workloads still off. Verify Secret synchronization and
   volume isolation without reading values into logs.
2. Start exactly one relay with delivery disabled. Verify health, TLS, denied
   destinations, disabled registration and signal responses, unsubscribe and
   aggregate collection. Exercise a disposable environment first. Verify
   publisher pins in clients and intake support before enabling delivery,
   scheduling the publisher, then opening only the client paths. Confirm
   fresh feed, private signal acknowledgment and aggregate counters.
3. Rotate TLS and provider credentials by replacing the corresponding item,
   verifying the recreated relay and revoking old credentials. Distribute
   new publisher public pins before rotating the private key and ID. Retain
   previous verification pins through expiry. Pause publishing to rotate the
   shared signal key on both ends. Keep generation watermarks monotonic.
4. To stop, suspend the publisher, let active jobs finish, revoke publisher
   access and disable following at intake. Restart the singleton with
   WAKE_ENABLED false to discard pending sends. Preserve unsubscribe and
   receipt revocation. Leases expire after 30 days. A revoked receipt leaves
   future publication, but downloaded ciphertext and submitted wakes cannot
   be recalled. Roll back only to compatible pins with current state. For
   storage key rotation, state loss or incompatible rollback, stop delivery,
   retire the old volume and key with separate approval, rotate all signal
   keys and require fresh enrollment on an empty volume. Never replay a backup.
