# Declarative OIDC Clients with `pocket-id-operator`

`pocket-id-operator` runs in the `security` namespace (`kubernetes/apps/security/pocket-id-operator/`) and reconciles `PocketIDOIDCClient` custom resources across cluster namespaces against our existing Pocket ID instance (`PocketIDInstance/pocket-id`).

## Architecture

- **Operator release (`pocket-id-operator`)**: Deploys `ghcr.io/aclerici38/pocket-id-operator` with `workloads.enabled: false` (it does not deploy or own the Pocket ID pod/PVC), `createSecrets: true`, and `autoGenerateLogos: false` so adopting existing clients preserves uploaded logos.
- **External instance (`pocket-id-operator-config`)**: Declares `PocketIDInstance/pocket-id` pointing `spec.external.url` at `https://sso.${HOME_DOMAIN}` (issuer/endpoints) and `spec.external.apiUrl` at `http://pocket-id.security.svc.cluster.local:1411` using `STATIC_API_KEY` from `pocket-id-secret`.
- **Network policy**: `kubernetes/apps/security/pocket-id/app/networkpolicy.yaml` permits in-namespace ingress on TCP `1411` from `pocket-id-operator` (`app.kubernetes.io/name: pocket-id-operator`, `control-plane: controller-manager`).

## Declaring a New Internal OIDC Client

1. Add `pocket-id-operator-config` to the app's `ks.yaml` `spec.dependsOn`.
2. Add a `PocketIDOIDCClient` manifest in the app's `app/` directory:

```yaml
apiVersion: pocketid.internal/v1alpha1
kind: PocketIDOIDCClient
metadata:
  name: my-app-oidc
spec:
  name: My App
  callbackUrls:
  - "https://my-app.${HOME_DOMAIN}/oauth2/callback"
  launchUrl: "https://my-app.${HOME_DOMAIN}/"
  allowedUserGroups:
  - groupName: "${POCKETID_GROUP:-protected-apps}"
  isPublic: false
  pkceEnabled: true
  skipConsent: true
  secret:
    name: my-app-oidc-credentials
    keys:
      clientID: client-id
      clientSecret: client-secret
```

3. For apps using `kubernetes/components/envoy-oidc-protected`:
   - Set `OIDC_SECRET_NAME: <app>-oidc-credentials` in `ks.yaml` `postBuild.substitute`.
   - Delete the legacy `ExternalSecret` from the component via a `$patch: delete` entry in `app/kustomization.yaml` (see `kubernetes/apps/arrs/listenarr/app/kustomization.yaml`).
4. For apps reading OIDC credentials natively in their `HelmRelease`, map `spec.secret.keys.clientID` / `spec.secret.keys.clientSecret` to the env var names the app expects and reference `<app>-oidc-credentials` directly.

## Zero-Downtime Migration Pattern for Existing Clients

Pocket ID v2.14+ supports multiple active client secrets per OIDC client. When `pocket-id-operator` adopts an existing client by `spec.clientID`, it appends a new operator-managed secret and keeps any superseded secret valid for `spec.clientSecretOverlap` before retiring it.

To migrate an existing 1Password/`ExternalSecret`-backed client without breaking live sign-in:

1. **Inspect the live Pocket ID client** to record its exact `clientID`, `name`, `callbackURLs`, `logoutCallbackURLs`, `launchURL`, `pkceEnabled`, `skipConsent`, and `allowedUserGroups`.
2. **Use a distinct Secret name** (`<app>-oidc-credentials`) rather than reusing the `ExternalSecret`-owned `<app>-oidc-secret`, so External Secrets and `pocket-id-operator` never contend over the same Secret.
3. **Set `spec.clientID` and `spec.clientSecretOverlap: 1h`** (or longer, up to `168h`, if the consumer rolls slowly).
   - For Envoy Gateway `envoy-oidc-protected` apps (pilot: `kubernetes/apps/arrs/listenarr/`), switching `OIDC_SECRET_NAME` to `<app>-oidc-credentials`, deleting the legacy `ExternalSecret` (`deletionPolicy: Retain`), and setting `clientSecretOverlap: 1h` lets Envoy reload the new SDS secret live while any in-flight OAuth callbacks complete against the previous secret.
   - For apps that restart pods to pick up new env vars or cannot change Secret names in one step, do a two-PR cutover:
     1. PR 1: Add `PocketIDOIDCClient` with `spec.clientID`, `spec.secret.storeClientSecret: false` (or `spec.clientSecretOverlap: 24h` targeting `<app>-oidc-credentials`) to adopt metadata and mint the new Secret while the app still uses `<app>-oidc-secret`.
     2. PR 2: Point the app at `<app>-oidc-credentials`, remove the legacy `ExternalSecret`, verify live sign-in, and let `clientSecretOverlap` expire to retire the old secret automatically.
4. **Optional 1Password backup via `PushSecret`**: Internal-only cluster clients (such as Envoy Gateway `SecurityPolicy` clients) do not need a copy in 1Password. If an out-of-cluster consumer or break-glass runbook needs the generated secret in 1Password, add an External Secrets `PushSecret` referencing `ClusterSecretStore/op-secret-store` to push `client-id` and `client-secret` from `<app>-oidc-credentials` to 1Password.
5. **Verify after rollout**:
   - `kubectl -n <ns> get pocketidoidcclient <name>` reports `Ready=True` and `status.clientID` matches the expected client.
   - `kubectl -n <ns> get secret <app>-oidc-credentials` exists with the expected keys.
   - For Envoy Gateway apps, `kubectl -n <ns> get securitypolicy <app>-oidc` reports `Accepted=True` and an unauthenticated request returns `302` to `https://sso.${HOME_DOMAIN}/authorize` with `groups` in the `scope` parameter.
