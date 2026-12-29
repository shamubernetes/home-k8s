# Flux Dependency Flow Diagram

```mermaid
graph TB
    %% Sources Layer
    subgraph Sources["📦 Sources"]
        GitRepo["`**GitRepository**
        home-kubernetes
        (GitHub)`"]
        OCIRepos["`**App-local OCIRepositories**
        Helm charts via chartRef
        (app-template, flux-operator, etc.)`"]
        HelmRepos["`**Shared HelmRepositories**
        (bjw-s, minecraft-server-charts)`"]
    end

    %% Root Kustomizations Layer
    subgraph Root["🔧 Root Kustomizations"]
        Cluster["`**cluster**
        Manages flux config`"]
        ClusterApps["`**cluster-apps**
        Manages all apps`"]
    end

    %% Infrastructure Foundation Layer
    subgraph Foundation["🏗️ Infrastructure Foundation"]
        OPConnect["`**onepassword-connect**
        Secret management`"]
        ExternalSecrets["`**external-secrets**
        Secret operator`"]
        SecretStore["`**external-secrets-secret-store**
        ClusterSecretStore`"]
        CertManager["`**cert-manager**
        Certificate management`"]
        CertIssuers["`**cert-manager-issuers**
        ClusterIssuers`"]
    end

    %% Core Infrastructure Layer
    subgraph CoreInfra["⚙️ Core Infrastructure"]
        Cilium["`**cilium**
        CNI`"]
        CiliumConfig["`**cilium-config**
        BGP/L2 policies`"]
        NFD["`**node-feature-discovery**
        Node features`"]
        NFDRules["`**node-feature-discovery-rules**
        Feature rules`"]
        ExternalDNS["`**external-dns-cloudflare**
        DNS management`"]
        ExternalDNSUnifi["`**external-dns-unifi**
        DNS management`"]
    end

    %% Storage Layer
    subgraph Storage["💾 Storage"]
        RookCeph["`**rook-ceph**
        Ceph operator`"]
        RookCluster["`**rook-ceph-cluster**
        Ceph cluster`"]
        KopiurCRDs["`**kopiur-crds**
        Backup CRDs`"]
        Kopiur["`**kopiur**
        PVC backup & snapshot operator`"]
        SnapshotCtrl["`**snapshot-controller**
        CSI snapshots`"]
    end

    %% Database Layer
    subgraph Database["🗄️ Database"]
        CNPG["`**cloudnative-pg**
        PostgreSQL operator`"]
        CNPGCluster["`**cloudnative-pg-cluster**
        Postgres cluster`"]
        Dragonfly["`**dragonfly**
        Redis operator`"]
        DragonflyCluster["`**dragonfly-cluster**
        Redis cluster`"]
    end

    %% Networking Layer
    subgraph Networking["🌐 Networking"]
        EnvoyCerts["`**envoy-gateway-certificates**
        TLS certs`"]
        EnvoyGateway["`**envoy-gateway**
        Gateway controller`"]
        EnvoyConfig["`**envoy-gateway-config**
        envoy-internal / envoy-external`"]
        Cloudflared["`**cloudflared**
        Tunnel`"]
    end

    %% CI/CD Layer
    subgraph CICD["🔄 CI/CD"]
        GHARController["`**ghar-controller**
        Actions runner`"]
        GHARZoo["`**ghar-zoo**
        Runner scale set`"]
    end

    %% Observability Layer
    subgraph Observability["📊 Observability"]
        PromOpCRDs["`**prometheus-operator-crds**
        CRDs`"]
        KubePromStack["`**kube-prometheus-stack**
        Prometheus/Alertmanager`"]
        VictoriaLogs["`**victoria-logs**
        Log storage & ingestion`"]
        VictoriaTraces["`**victoria-traces**
        Trace storage & query`"]
        Gatus["`**gatus**
        Status page`"]
        Grafana["`**grafana**
        Dashboards`"]
    end

    %% Application Layer (Sample)
    subgraph Apps["📱 Applications"]
        AdGuard["`**adguard-home**
        DNS filtering`"]
        Plex["`**plex**
        Media server`"]
        Radarr["`**radarr**
        Movie manager`"]
        Sonarr["`**sonarr**
        TV manager`"]
        HomeAssistant["`**home-assistant**
        Home automation`"]
    end

    %% Flux System Layer
    subgraph FluxSystem["🔵 Flux System"]
        FluxOperator["`**flux-operator**
        Manages Flux lifecycle`"]
        FluxInstance["`**flux-instance**
        Flux controllers`"]
        FluxMonitoring["`**flux-monitoring**
        PrometheusRules`"]
        FluxWebhooks["`**flux-webhooks**
        Receivers`"]
    end

    %% Source Connections
    GitRepo --> Cluster
    GitRepo --> ClusterApps
    OCIRepos --> ClusterApps
    HelmRepos --> ClusterApps

    %% Root to Foundation
    Cluster --> OPConnect
    ClusterApps --> ExternalSecrets
    ClusterApps --> CertManager

    %% Foundation Dependencies
    OPConnect --> ExternalSecrets
    ExternalSecrets --> SecretStore
    CertManager --> CertIssuers

    %% Core Infrastructure Dependencies
    ClusterApps --> Cilium
    Cilium --> CiliumConfig
    ClusterApps --> NFD
    NFD --> NFDRules
    SecretStore --> ExternalDNS
    SecretStore --> ExternalDNSUnifi

    %% Storage Dependencies
    SecretStore --> RookCeph
    RookCeph --> RookCluster
    ClusterApps --> KopiurCRDs
    KopiurCRDs --> Kopiur
    ClusterApps --> SnapshotCtrl

    %% Database Dependencies
    SecretStore --> CNPG
    CNPG --> CNPGCluster
    SecretStore --> Dragonfly
    Dragonfly --> DragonflyCluster

    %% Networking Dependencies
    Cilium --> EnvoyGateway
    EnvoyGateway --> EnvoyConfig
    CertIssuers --> EnvoyCerts
    EnvoyCerts --> EnvoyConfig
    ExternalDNS --> Cloudflared

    %% CI/CD Dependencies
    SecretStore --> GHARController
    GHARController --> GHARZoo

    %% Observability Dependencies
    ClusterApps --> PromOpCRDs
    SecretStore --> KubePromStack
    KubePromStack --> VictoriaLogs
    RookCluster --> VictoriaLogs
    KubePromStack --> VictoriaTraces
    RookCluster --> VictoriaTraces
    CNPGCluster --> Gatus
    SecretStore --> Gatus
    CNPGCluster --> Grafana
    SecretStore --> Grafana

    %% Application Dependencies
    RookCluster --> AdGuard
    SecretStore --> AdGuard
    SecretStore --> Plex
    CNPGCluster --> Radarr
    SecretStore --> Radarr
    CNPGCluster --> Sonarr
    SecretStore --> Sonarr
    SecretStore --> HomeAssistant

    %% Flux System Dependencies
    ClusterApps --> FluxOperator
    FluxOperator --> FluxInstance
    ClusterApps --> FluxMonitoring
    SecretStore --> FluxWebhooks

    %% Styling
    classDef sourceStyle fill:#e1f5ff,stroke:#01579b,stroke-width:2px
    classDef rootStyle fill:#fff3e0,stroke:#e65100,stroke-width:2px
    classDef infraStyle fill:#f3e5f5,stroke:#4a148c,stroke-width:2px
    classDef appStyle fill:#e8f5e9,stroke:#1b5e20,stroke-width:2px

    class GitRepo,OCIRepos,HelmRepos sourceStyle
    class Cluster,ClusterApps rootStyle
    class OPConnect,ExternalSecrets,SecretStore,CertManager,CertIssuers,Cilium,CiliumConfig,NFD,NFDRules,ExternalDNS,ExternalDNSUnifi,RookCeph,RookCluster,KopiurCRDs,Kopiur,SnapshotCtrl,CNPG,CNPGCluster,Dragonfly,DragonflyCluster,EnvoyCerts,EnvoyGateway,EnvoyConfig,Cloudflared,FluxOperator,FluxInstance infraStyle
    class AdGuard,Plex,Radarr,Sonarr,HomeAssistant,GHARController,GHARZoo,KubePromStack,VictoriaLogs,VictoriaTraces,Gatus,Grafana,FluxMonitoring,FluxWebhooks appStyle
```

## Dependency Flow Summary

### Level 1: Sources

- **GitRepository** (`home-kubernetes`) - Main GitOps repository
- **App-local OCIRepositories** - Per-app OCI Helm chart sources referenced by `HelmRelease.spec.chartRef`
- **Shared HelmRepositories** - Remaining HTTP Helm chart sources (`bjw-s`, `minecraft-server-charts`)

### Level 2: Root Kustomizations & Flux Self-Management

- **cluster** - Manages Flux configuration and cluster variables (`kubernetes/flux/`)
- **cluster-apps** - Manages all application kustomizations (`kubernetes/apps/`)
- **flux-operator** → **flux-instance** - Self-manages the Flux controllers in `flux-system`

### Level 3: Foundation Layer

1. **onepassword-connect** → Provides secret backend
2. **external-secrets** → Depends on `onepassword-connect`
3. **external-secrets-secret-store** → Depends on `external-secrets`
4. **cert-manager** → Certificate management
5. **cert-manager-issuers** → Depends on `cert-manager`

### Level 4: Core Infrastructure

- **cilium** → CNI networking
- **cilium-config** → Depends on `cilium`
- **node-feature-discovery** → Node feature detection
- **node-feature-discovery-rules** → Depends on `node-feature-discovery`
- **external-dns-cloudflare** / **external-dns-unifi** → DNS management

### Level 5: Storage, Backup & Database

- **rook-ceph** → Ceph storage operator
- **rook-ceph-cluster** → Depends on `rook-ceph`
- **kopiur-crds** → **kopiur** → Kopiur PVC backup, snapshot, and replication operator
- **snapshot-controller** → CSI VolumeSnapshot controller
- **cloudnative-pg** → PostgreSQL operator
- **cloudnative-pg-cluster** → Depends on `cloudnative-pg`
- **dragonfly** → Redis-compatible operator
- **dragonfly-cluster** → Depends on `dragonfly`

### Level 6: Networking

- **envoy-gateway** → Depends on `cilium`
- **envoy-gateway-certificates** → Depends on `cert-manager-issuers`
- **envoy-gateway-config** → Depends on `envoy-gateway` (exposes `envoy-internal` and `envoy-external` Gateways)
- **cloudflared** → Depends on `external-dns-cloudflare`

### Level 7: Applications

Most applications depend on:

- `external-secrets-secret-store` (for secrets)
- `rook-ceph-cluster` (for storage)
- `cloudnative-pg-cluster` (for databases)
- `kopiur` (for PVC backup and replication policies)

### Key Dependency Patterns

1. **Secret Management Chain**:
   `onepassword-connect` → `external-secrets` → `external-secrets-secret-store` → (most apps)

2. **Gateway & Certificate Chain**:
   `cert-manager` → `cert-manager-issuers` → `envoy-gateway-certificates` and `cilium` → `envoy-gateway` → `envoy-gateway-config`

3. **Storage & Backup Chain**:
   `rook-ceph` → `rook-ceph-cluster` and `kopiur-crds` → `kopiur` → (stateful apps)

4. **Database Chain**:
   `cloudnative-pg` → `cloudnative-pg-cluster` → (apps needing PostgreSQL)

5. **CI/CD Chain**:
   `ghar-controller` → `ghar-zoo`
