# Pipeline gateway switch

All three owners select `relay`. Keep the original public routes and
provider settings until both Pipeline peers have verified the cache and
the failover checks have passed. Keep Cowtail disconnected during these
checks so an induced outage cannot notify the operator.

PIPE-196 owns the release, activation, switch, retirement and live evidence.
Get explicit approval in that job before each uncovered
production action, including a deploying merge. Use protected PRs and the
repository maintenance lifecycle for live changes.

## Repeat the isolated checks

Run at the home-k8s root with its Mise tools, OpenSSL, Bun 1.4.4, Docker and
local Git objects for both upstream revisions. The script extracts committed
source into scratch space. No checkout edits, kubeconfig, provider credentials,
real deliveries or device notifications are needed.

```sh
scripts/validate-app --offline network/tailscale-operator/relay tailscale
scripts/validate-app --offline services/feedback-updates/relay feedback-updates
scripts/validate-app --offline tools/github-scheduler/relay tools
scripts/check-pipeline-relay
scripts/pipeline-relay/rehearse "$PIPELINE_CHECKOUT" "$FEEDBACK_INTAKE_CHECKOUT"
```

The render check compares each overlay with its base, renders the chart and
post-renderers and applies [the retirement diff](../../scripts/pipeline-relay/retire.patch)
only to a temporary copy. Update its owner path and inventory assertions in
the activation and retirement PRs.

The rehearsal pins Pipeline `948a2edae3f281c4180bb337f54f39494d8f1758` and
feedback-intake `0af745c4db5c2bf96da82700e14593dc07370ef6`. Recheck the
selected release revisions against them. The installer builds Caddy's real
matchers with placeholder files. The pinned Caddy container has no network,
local certificates and a loopback responder for allowed paths. In a separate
transport check two Node gateway processes share disposable SQLite WAL and two
Bun app instances share a disposable PostgreSQL 17 database. TLS terminates on
loopback with ephemeral ports and private trust. Pipeline's synthetic GitHub
and Apple peers, local workflow issuer and in-memory Cowtail sink exercise the
real handlers. The test app ID is 123. The Caddy inventory uses the actual
Xenon App Store ID.

Pass criteria include four authenticated delivery paths, live builds on both
gateways, recovery after stopping each of the four instances separately, and
a lost reservation response recovered from the other gateway by the same run.
With both Pipeline copies down, builds return 503, the cache still serves the
same bytes and ETag, and signed duplicates survive killing and restarting both
gateways. Reconnection must produce two receipts and one committed change per
provider, including direct GitHub overlap. Signing skew exhausts eight claims.
After correction the same failure replays once, its old generation gets 409,
and the test sink sees a single failure and recovery plus connection recovery.
These checks do not establish live DNS, tailnet enforcement, provider delivery
or production notification health.

## Public inventory

Keep the path and method on the dedicated HTTPS `GATEWAY_HOST` for every
existing operation. Keep the private Pipeline origin and Actions OIDC audience
unchanged. Use a distinct gateway hostname that resolves publicly from the
cluster as well as from runners. Never repoint the split-DNS UI hostname.

| Method | Path | Check on Relay |
| --- | --- | --- |
| POST | `/webhooks/github` | Original GitHub App HMAC, event and delivery ID, durable 202 |
| GET | `/api/builds/v1/preview` | Only optional query is `sha` with 40 lowercase hex digits |
| GET | `/api/builds/v1/snapshot` | Original run's frozen selection |
| POST | `/api/builds/v1/reserve` | Same run and inputs return the same snapshot |
| POST | `/api/builds/v1/receipt` | Matching verified product, idempotent retry |
| GET | `/api/builds/v1/notes` | Current edit |
| POST | `/api/builds/v1/notes` | Same request ID on retry |
| GET | `/api/builds/v1/notes/history` | Matching audit entry |
| GET | `/changelog/v1/xenon` | Anonymous bytes, history, anchors and quoted ETag, conditional 304 |
| POST | `/webhooks/apple/6841615652` | New on Relay only, Apple HMAC, distribution events only |

All seven build operations require the original trusted Actions identity and
return no-store. Check unauthenticated requests fail. Reject other methods,
queries, upgrades, private UI, APIs, streams, health and peer routes on the
gateway hostname. Keep the separate device subscription origin, existing App
Store **feedback** subscription and APNs credentials intact.

## Before directing traffic

1. Save the main and Flux revisions, selected release tags and image digests,
   installer state, provider destinations, consumer origins and DNS answers
   from inside and outside. Record the working direct paths above, public feed
   bytes and ETag, private sign-in including the old hostname, both ready pods,
   existing PostgreSQL session pool, notification metrics and backup state.
   Check Flux, Git Mirror, Konflate and feedback delivery separately. Keep
   secrets out of evidence. Require owner-approved isolation before sending a
   canary, replay or notification. Never create synthetic production state.
2. Install the approved Relay release per `relay/deploy/README.md`. Keep the
   APNs data and gateway data separate. Require local persistent SQLite WAL,
   exclude gateway data from snapshots, and preserve the PostgreSQL receipts.
   Mount only `github`, `apple-6841615652`, `peer-a` and `peer-b` on both
   gateway copies. Match the existing GitHub signing configuration and the
   Pipeline Apple webhook secret for the single app. Never copy provider API
   keys to Relay. Verify health and serial replacement of both gateways.
3. Verify the existing `feedback-relay` Service in `feedback-updates` targets
   the intended tailnet IP and its FQDN matches Caddy's `SIGNAL_HOST` and
   certificate SAN. Keep the Relay host tagged without any outbound tailnet
   grant. Check effective policy, including broader grants. Allow the exact
   egress proxy identity to that destination on TCP 11443 and 12443 only in
   addition to the existing 9443 signal and 10443 metrics access. Never grant
   the entire cluster tag or add a reverse path. If broader inbound grants
   already exist, enforce the source address on the host before opening the
   listeners. The `pipeline-relay-ports` service loads its own nftables table.
   After proxy replacement, verify the identity and update that address before
   reloading the service. Check the allow and drop counters on the host.
4. Use the Kubernetes vault and `op-secret-store`. Reuse `feedback-publisher/ca`
   for the Caddy root. Supply `pipeline-relay` fields `peer-a` and `peer-b`
   (distinct 32-byte random values encoded as hex, matching Relay),
   and `public-url` (the HTTPS gateway origin). Keep `cowtail-token` in the
   vault only until failover checks finish. Then enable the Pipeline source
   in a separate change and verify the delivery scope. Its base URL needs
   the `/actions` prefix and network access to the external Envoy listener.
   It also handles ordinary scheduler failures. Verify that the approved
   Pipeline image includes all gateway changes before enabling it. The
   overlays inherit the current image pin.
5. In order, change only the corresponding owner's `spec.path` suffix from
   `/app` to `/relay` in each `ks.yaml` below. Wait for each protected revision
   to converge before the next. Keep other documents in the same file intact.

   | Root under kubernetes/apps | Owner | Verify before proceeding |
   | --- | --- | --- |
   | network/tailscale-operator | tailscale-operator | Cilium restriction targets only the feedback proxy and the two new ports |
   | services/feedback-updates | feedback-updates | Both gateway ports reach the intended listeners, other clients denied, signal and metrics healthy |
   | tools/github-scheduler | github-scheduler | ExternalSecret Ready, both peer Deployments available and selected by one Service and one disruption budget |

   Each controller has one replica and a distinct token reference. The second
   copies the first controller and database mount, so image changes and probes
   stay aligned. Check rolling updates retain a ready endpoint. Check both
   `/healthz` and `/readyz`, private login, four connected peers in operator
   `GET /api/relay`, live capacity on each copy, no growing backlog or failures,
   and verified public cache parity. Keep direct home ingress usable throughout.

## Switch, prove and retire

Move only the Pipeline GitHub App webhook and Xenon Apple distribution webhook.
Prove valid signatures, durable acceptance, duplicate suppression and outage
recovery. An Apple delivery wakes a fresh availability read. Verify a confirmed
public change updates the cache and triggers the existing website job once.
Do not publish a build for this check. Inspect failures in Webhooks or the
scoped health API. Correct the cause, replay the observed delivery ID and
generation once, verify its receipt, the empty queue and Cowtail recovery.

Switch `PIPELINE_BUILDS`, protected `XENON_PUBLIC_FEED` and the production
Vercel consumer together. Verify the actual trusted runner and public website,
including historical links, then individual replica loss and recovery. Preserve
flags, releases, APNs, feedback, Flux, Git Mirror, Konflate and private access.
Stop on any discrepancy or missing delivery evidence.

Only after those checks, in a separate protected home-k8s PR, apply the
reviewable diff and remove the two unreferenced files from the base.

```sh
git apply --directory=kubernetes/apps/tools/github-scheduler scripts/pipeline-relay/retire.patch
git rm kubernetes/apps/tools/github-scheduler/app/httproute-webhook-external.yaml \
       kubernetes/apps/tools/github-scheduler/app/httproutefilter-not-public.yaml
scripts/validate-app --offline tools/github-scheduler/relay tools
```

Verify the merged Flux revision and removal of both objects. Probe each old
method/path against the home external gateway directly with the original Host
and TLS name, bypassing cached DNS. Expect no Pipeline backend, even for a
request that would normally get 401. Confirm the new origin works, the private
UI still works, and unrelated routes and notifications match the baseline.

## Rollback

Restore the old home route and filter first if already retired via a protected
revert. Verify direct service before returning consumers, DNS and the GitHub
App to saved values. Restore the prior Apple distribution configuration or
disable the new subscription if absent before. Never send Apple distribution
events to a nonexistent public home route. Keep Relay connected until all
accepted work is acknowledged or recovered. Retain the SQLite database, WAL,
cache and PostgreSQL receipts. Restore the three Flux paths in reverse order,
check both original replicas, probes, private access and notifications,
then remove only the new tailnet permission and disable the optional gateway
with the installer. Recheck the saved baseline before ending maintenance.
