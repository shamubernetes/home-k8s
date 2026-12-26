# Feedback updates

The private feedback publisher for Xenon (MaudeCode/feedback-intake,
`docs/feedback-feed.md`). It reconciles the encrypted feed at start and whenever a
signed webhook arrives. Nothing here runs on a schedule.

## Pod

* `checkout` (init) clones xenonbrowser/browser with full history and installs its
  pinned dependencies without scripts.
* `evidence` (sidecar) runs `node scripts/feedback-evidence.mjs serve` on
  127.0.0.1:8787. Each POST fetches main and builds one Evidence snapshot. It
  holds only a read-only XEN Kanvil key.
* `publisher` runs `node publisher/main.ts` from the bridge image on 8080:
  `POST /v1/triggers/github`, `POST /v1/triggers/kanvil`, `GET /metrics` and
  `GET /healthz`.

One replica only, because generations must stay ordered.

The fast-update lane (`docs/renovate-fast-updates.md`) moves the publisher to each
new bridge image. A feedback-intake release publishes that image only after its
intake deploy succeeded.

## Traffic

| From | To | Why |
| --- | --- | --- |
| GitHub via `envoy-external` | publisher 8080 | Only `POST /v1/triggers/github` on `feedback-hooks.${HOME_DOMAIN}`. Its payloads are public repository data. |
| Kanvil (`services`) | publisher 8080 | XEN project-destination webhook. Kanvil runs with `KANVIL_DELIVERY_ALLOW_PRIVATE`. |
| `observability` | publisher 8080 | `/metrics`: last success and failure times, failure count. |
| `renovate` | publisher 8080 | `/healthz`: the fast-update lane's rollout check. |
| `observability` | `feedback-relay:10443` | `/release`: the relay's installed version. `/metrics/a` and `/metrics/b`: whether each relay answers. Both through the same egress. |
| publisher | `feedback-relay:9443` | Tailscale egress (operator proxy in `tailscale`) to the off-cluster relay's tailnet-only signal listener. TLS is verified against the relay host's Caddy root, `ca.crt`. |
| publisher, evidence | `envoy-internal` 10443 | Kanvil's public hostname, which resolves to the internal gateway. |
| publisher, evidence | public 443 | Convex intake, GitHub and, at checkout, the npm registry. |

The APNs relay itself runs on its own host (feedback-intake `relay/deploy`,
`https://push.xenonbrowser.com`). It installs each release by itself and can't reach
the cluster, so `FeedbackVersionMismatch` fires when the bridge, sanitizer or
publisher runs another version than the relay for 30 minutes. The cause is either a
failed install on the relay host or a blocked fast-update pull request.

The host repairs hung or missing parts by itself every minute. `FeedbackRelayDown` fires
when one of the two relays stays down or keeps restarting anyway.

## Secrets (1Password, Kubernetes vault)

* `feedback-publisher`:
  * `config`: the PUBLISHER_CONFIG JSON (feedback-intake `docs/feedback-feed.md`).
  * `ca`: the relay host's Caddy root.
  * `publisher-token`: its SHA-256 is set as `FEEDBACK_PUBLISHER_XENON` on intake.
  * `github-webhook-secret` and `kanvil-webhook-secret`, also stored in `config`.
* `feedback-kanvil`: the feedback-only outcome key (its ID is the credential in
  Kanvil's `KANVIL_FEEDBACK_ROUTES`) and the read-only XEN evidence key.
* `feedback-evidence-github-app`: the private key of the "Xenon Feedback
  Evidence" GitHub App, which has no permissions. External Secrets'
  `GithubAccessToken` generator mints an installation token from it every 30
  minutes into `feedback-evidence-github-token`. The evidence sidecar rereads that
  file for every build, so its release reads get the app's 5,000-an-hour limit
  instead of sharing the anonymous 60 with the rest of the egress IP. Reloader
  watches only the two config secrets, so rotation never restarts the pod.

## Stop and roll back

* Stop publishing: scale the `feedback-publisher-feed` Deployment to zero, or remove
  `FEEDBACK_PUBLISHER_XENON` from intake.
* Stop wakes without stopping feedback: set `WAKE_ENABLED=false` on the relay
  host. The feed keeps updating; clients just aren't woken.
* Stop new enrollment: set `allowFollowing` false for xenon in intake's
  `INTAKE_APPS_JSON`.
