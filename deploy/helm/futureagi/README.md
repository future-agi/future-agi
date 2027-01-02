# Future AGI Helm chart

Future AGI on Kubernetes. The chart runs the **Distributed** setup: one
Deployment per service, so each one scales on its own. The same chart
installs the open-source and the Enterprise edition.

<!-- Artifact Hub badge, once the repository is registered
     (deploy/helm/artifacthub-repo.yml holds its repositoryID):
[![Artifact Hub](https://img.shields.io/endpoint?url=https://artifacthub.io/badge/repository/futureagi)](https://artifacthub.io/packages/helm/futureagi/futureagi)
-->

- [What it runs](#what-it-runs)
- [Install](#install)
- [Verify](#verify)
- [Choose a setup](#choose-a-setup)
- [Requirements](#requirements)
- [External datastores](#external-datastores)
- [Sizing presets](#sizing-presets)
- [Exposing it](#exposing-it)
- [Enterprise](#enterprise)
- [Secrets](#secrets)
- [Upgrading](#upgrading)
- [Backup and restore](#backup-and-restore)
- [Observability](#observability)
- [GitOps: Argo CD and Flux](#gitops-argo-cd-and-flux)
- [Security](#security)
- [Troubleshooting and support bundle](#troubleshooting-and-support-bundle)
- [Developing from a git checkout](#developing-from-a-git-checkout)
- [Values](#values)

## What it runs

| Component | Workload | Image |
| --- | --- | --- |
| API (Django on Granian, REST and WebSockets) | `<release>-backend` Deployment | `futureagi/future-agi` |
| Temporal workers: every generic queue, plus the single-slot exact-aggregation queue and optional per-queue workers | `<release>-worker*` Deployments | `futureagi/future-agi` |
| UI | `<release>-frontend` Deployment | `futureagi/frontend` |
| OTLP collector (traces into ClickHouse) | `<release>-fi-collector` Deployment | `futureagi/fi-collector` |
| LLM gateway | `<release>-agentcc-gateway` Deployment | `futureagi/agentcc-gateway` |
| Embedding model server (optional) | `<release>-serving` Deployment | `futureagi/serving` |
| Code eval sandbox (optional, non-privileged) | `<release>-code-executor` Deployment | `futureagi/code-executor` |
| Schema, seeds, ClickHouse schema, CDC, Temporal schedules | `<release>-bootstrap` Job (Helm `pre-install`/`pre-upgrade` hook) | `futureagi/future-agi` |
| Post-rollout data reconciliation (encrypts legacy monitor webhook URLs) | `<release>-post-upgrade` Job (Helm `post-upgrade` / Argo `PostSync` hook) | `futureagi/future-agi` |

Every Future AGI image takes one tag, `image.tag`, which defaults to the
chart's `appVersion`. A published chart also pins each of them to the digest
its release built (`image.digests`); a digest applies only while the image's
tag is the chart's `appVersion` and its repository is the published one, so
`--set image.tag=...` runs that tag as usual.

The datastores are **external** by default: PostgreSQL, ClickHouse, Redis,
Temporal and S3-compatible object storage that you run and back up. For an
evaluation, the chart can run each of them itself (**bundled**: one replica
each, not highly available, no backups).

Postgres changes reach ClickHouse through the outbox change data capture
(`FI_CDC_MODE=outbox`: triggers plus a drain in the Temporal workers). There
is no PeerDB and no RabbitMQ; live updates use Redis. The chart has no
subcharts.

To run everything on one machine with Docker instead, use the Standalone
install (`./bin/install`); `./bin/install --distributed` runs this same
topology with Docker Compose.

## Install

The chart is published as an OCI artifact on GitHub Container Registry, one
version per platform release:

```sh
VERSION=X.Y.Z   # a platform release, without the "v"
helm install futureagi oci://ghcr.io/future-agi/charts/futureagi --version "$VERSION" \
  -n futureagi --create-namespace -f my-values.yaml --timeout 20m
```

- The chart's version is the platform version (`X.Y.Z`), and its
  `appVersion` (`vX.Y.Z`) is the image tag it runs. There is no `latest`
  tag: always pass `--version`. A published version is never overwritten.
- The examples ship inside the chart. `helm pull
  oci://ghcr.io/future-agi/charts/futureagi --version "$VERSION" --untar`
  puts them in `futureagi/examples/`; or pass one by its tag-pinned URL,
  `-f https://raw.githubusercontent.com/future-agi/future-agi/v$VERSION/deploy/helm/futureagi/examples/bundled.yaml`.
- Helm 4 can also install by digest:
  `helm install futureagi oci://ghcr.io/future-agi/charts/futureagi@sha256:<digest> ...`.
- The packaged chart is also attached to the GitHub Release `vX.Y.Z` (see
  [Verify](#verify)), for registries that cannot proxy GHCR.

> **Published versions.** The registry has no chart for 1.68.0, 1.68.1 and
> 1.68.2. To run a version without a chart, install from a git checkout:
> `helm install futureagi deploy/helm/futureagi ...` in place of
> `oci://... --version "$VERSION"` (see
> [Developing from a git checkout](#developing-from-a-git-checkout)), and point
> `image.tag` (and `image.registry`) at images built from the same branch and
> pushed where your cluster can pull them.

Helm waits for the bootstrap job (migrations and schema, a few minutes on
the first install), then prints the next steps. If Helm times out first,
the job keeps running: wait for it to finish
(`kubectl -n futureagi get job futureagi-bootstrap`) before you run Helm
again, since a new run replaces the job mid-way.

### Uninstall

```sh
helm uninstall futureagi --namespace futureagi
```

Kept on purpose, delete them when you mean it:

- `futureagi-secrets`: the generated keys. `INTEGRATION_ENCRYPTION_KEY`
  decrypts the integration credentials stored in Postgres; a reinstall reuses it.
- The bootstrap ServiceAccount (Helm hooks are not deleted by `uninstall`).
- Secrets created by `externalSecrets` (their ExternalSecrets are hooks with
  `creationPolicy: Orphan`).
- The bundled datastores' PersistentVolumeClaims (`data-futureagi-postgres-0`, ...).
- With `fiCollector.persistence`, the collector's dead-letter claim
  (`futureagi-fi-collector-data`).

```sh
kubectl -n futureagi delete secret futureagi-secrets
kubectl -n futureagi delete serviceaccount futureagi-bootstrap
kubectl -n futureagi delete pvc -l app.kubernetes.io/instance=futureagi
```

## Verify

Each published chart is signed keylessly with cosign by the release workflow
(GitHub OIDC, no key to manage) and carries a build provenance attestation.
Both name the workflow and the tag that built it:

```sh
VERSION=X.Y.Z
cosign verify --new-bundle-format=false ghcr.io/future-agi/charts/futureagi:$VERSION \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/future-agi/future-agi/.github/workflows/helm-release.yml@refs/tags/v$VERSION
gh attestation verify oci://ghcr.io/future-agi/charts/futureagi:$VERSION --repo future-agi/future-agi \
  --signer-workflow future-agi/future-agi/.github/workflows/helm-release.yml
```

`--new-bundle-format=false` makes cosign check the chart's signature, as the
release workflow does. Without it, cosign checks the provenance attestation
instead, and passes even if the signature is missing.

The GitHub Release `vX.Y.Z` carries the same package and what you need to
mirror it:

| Asset | What it is |
| --- | --- |
| `futureagi-X.Y.Z.tgz` | the chart, byte for byte the registry copy |
| `futureagi-X.Y.Z.tgz.sigstore.json` | its cosign signature bundle |
| `futureagi-X.Y.Z.sha256` | checksums |
| `futureagi-images-X.Y.Z.txt` | every image the chart can pull, one `repository:tag@sha256:...` per line |
| `futureagi-hauler-X.Y.Z.yaml` | the same images plus the chart, as a Hauler manifest (`hauler store sync --filename ...`) |
| `support-bundle.sh` | the [support bundle](#troubleshooting-and-support-bundle) script |

```sh
gh release download v$VERSION -R future-agi/future-agi -p "futureagi-$VERSION.tgz*"
cosign verify-blob futureagi-$VERSION.tgz --bundle futureagi-$VERSION.tgz.sigstore.json \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/future-agi/future-agi/.github/workflows/helm-release.yml@refs/tags/v$VERSION
```

The chart pins every Future AGI image to its digest, so a verified chart
also fixes the exact images it runs. The images themselves are not signed
yet: see [Verifying an image](https://docs.futureagi.com/docs/self-hosting/images#verifying-an-image).
Flux can check the signature before every install and upgrade: see
[GitOps](#gitops-argo-cd-and-flux).

## Choose a setup

| Setup | Values | Datastores | For |
| --- | --- | --- | --- |
| Evaluation | [`examples/bundled.yaml`](examples/bundled.yaml) | bundled, reached through port-forwards | trying it on any cluster |
| Local cluster | [`examples/local.yaml`](examples/local.yaml) | bundled, LoadBalancer Services on localhost | Docker Desktop, k3s, OrbStack, Rancher Desktop |
| Production | [`examples/external.yaml`](examples/external.yaml) (or [`examples/cloud/`](examples/cloud)) plus [`examples/sizes/`](examples/sizes) and an exposure example | yours | teams and production |
| Enterprise | the production files plus [`examples/enterprise.yaml`](examples/enterprise.yaml) | yours | a licensed install, SSO, proxies, air-gap |

Values files layer: later `-f` files win. The other examples:
[`gateway-api.yaml`](examples/gateway-api.yaml),
[`ingress-traefik.yaml`](examples/ingress-traefik.yaml) and
[`ingress.yaml`](examples/ingress.yaml) (legacy ingress-nginx) expose the
install; [`external-secrets.yaml`](examples/external-secrets.yaml) and
[`airgap.yaml`](examples/airgap.yaml) are for Enterprise-style operations;
[`gitops/`](examples/gitops) holds an Argo CD Application and a Flux
HelmRelease (not values files).

### Evaluation

Every datastore in the cluster, reached through port-forwards:

```sh
helm install futureagi oci://ghcr.io/future-agi/charts/futureagi --version "$VERSION" \
  -n futureagi --create-namespace --timeout 20m \
  -f https://raw.githubusercontent.com/future-agi/future-agi/v$VERSION/deploy/helm/futureagi/examples/bundled.yaml
```

```sh
kubectl -n futureagi port-forward svc/futureagi-frontend 3000:80 &
kubectl -n futureagi port-forward svc/futureagi-backend 8000:8000 &   # API: FI_BASE_URL=http://localhost:8000
kubectl -n futureagi port-forward svc/futureagi-fi-collector 4318:4318 &   # traces: FI_TRACES_URL=http://localhost:4318
kubectl -n futureagi port-forward svc/futureagi-minio 9005:9000 &   # file downloads
kubectl -n futureagi exec -it deploy/futureagi-backend -c backend -- python manage.py create_user
open http://localhost:3000
```

Add an LLM provider key for the built-in evals, at install or later (same
version, so reusing the values is safe):

```sh
helm upgrade futureagi oci://ghcr.io/future-agi/charts/futureagi --version "$VERSION" \
  -n futureagi --reset-then-reuse-values --set secrets.llm.openaiApiKey=sk-... --wait --timeout 20m
```

This restarts the application pods, not the bundled datastores.

### Local cluster

[`examples/local.yaml`](examples/local.yaml) bundles every datastore and
publishes the UI (3000), API (8000), OTLP (4317, 4318) and file downloads
(9005) as LoadBalancer Services on localhost, which Docker Desktop,
OrbStack, Rancher Desktop and k3s provide: no port-forwards. Elsewhere a
LoadBalancer needs `minikube tunnel`, cloud-provider-kind or MetalLB. For
evaluation only: it exposes the bundled bucket.

### Production

1. Create the Secrets for your datastores (or put the passwords in your
   values file; the chart then stores them in its own Secret):

   ```sh
   kubectl create namespace futureagi
   kubectl -n futureagi create secret generic futureagi-postgres --from-literal=password='...'
   kubectl -n futureagi create secret generic futureagi-s3 \
     --from-literal=access-key='...' --from-literal=secret-key='...'
   ```

2. Start `my-values.yaml` from [`examples/external.yaml`](examples/external.yaml)
   (or [`examples/cloud/gke.yaml`](examples/cloud/gke.yaml),
   [`eks.yaml`](examples/cloud/eks.yaml), [`aks.yaml`](examples/cloud/aks.yaml)),
   replace the example hosts, check the
   [external datastore contract](#external-datastores), and pick a size and
   a way in:

   ```sh
   helm pull oci://ghcr.io/future-agi/charts/futureagi --version "$VERSION" --untar
   helm install futureagi oci://ghcr.io/future-agi/charts/futureagi --version "$VERSION" \
     -n futureagi -f my-values.yaml \
     -f futureagi/examples/sizes/medium.yaml -f futureagi/examples/gateway-api.yaml \
     --timeout 20m
   ```

With only external datastores, the bootstrap job runs **before** anything
else is created (a `pre-install` hook), so the API starts on a ready schema.
A values file that leaves out a required setting fails at once with a
message that names it, before anything is created. Keep `my-values.yaml` in
version control: every upgrade passes it again.

### Enterprise

The same chart and the same public image, plus a license from a Secret:

```sh
kubectl -n futureagi create secret generic futureagi-license --from-literal=EE_LICENSE_KEY='...'
helm install futureagi oci://ghcr.io/future-agi/charts/futureagi --version "$VERSION" \
  -n futureagi -f my-values.yaml \
  --set edition=ee --set license.existingSecret=futureagi-license --timeout 20m
```

[`examples/enterprise.yaml`](examples/enterprise.yaml) adds SSO, a
declarative first admin, email, a corporate proxy and CA, and a private
registry mirror. See [Enterprise](#enterprise).

### First account and traces

```sh
# Interactive:
kubectl -n futureagi exec -it deploy/futureagi-backend -c backend -- python manage.py create_user
# Scripted:
kubectl -n futureagi exec deploy/futureagi-backend -c backend -- python manage.py create_user \
  --email admin@example.com --name "Admin" --password '<password>'
```

The password must pass the sign-up rules: 8+ characters, not a common
password, not all digits. Or let the bootstrap job create the first admin
from a Secret (`bootstrap.admin.existingSecret`), which suits GitOps.

Traces go to fi-collector over OpenTelemetry, with the API keys from the UI;
[OTLP](#otlp) lists the endpoints. `helm test futureagi -n futureagi`
checks that the API, UI, collector and gateway answer.

fi-collector also fills the observed-attribute index: the span attributes and
values that trace filters, dashboard widgets and tasks suggest. It writes the
index itself, as its `observed_catalog_writer` user
(`FI_OBSERVED_CATALOG_MODE=direct`); no Kafka is involved. With
`bootstrap.propertyCatalog=false`, create the index and that user before
sending traces. To publish to your own Kafka and `fi-property-catalog-consumer`
instead, set `FI_OBSERVED_CATALOG_KAFKA_BROKERS` in `fiCollector.extraEnv`;
`FI_OBSERVED_CATALOG_MODE: disabled` there turns suggestions off.

## Requirements

- Kubernetes 1.27 or newer.
- Helm 3.10 or newer, or Helm 4. Every chart change is linted and rendered
  with Helm 3.22 and 4.3, validated against the Kubernetes 1.27 and 1.37
  schemas, and installed and upgraded on kind.
- For an evaluation: about 4 CPUs and 8 GiB of memory free, and a default
  StorageClass (bundled datastores use PersistentVolumeClaims).
- For production: the datastores in [External datastores](#external-datastores),
  reachable from the cluster, and metrics-server for the autoscalers.
- For the [Gateway API](#gateway-api-recommended) routes: the Gateway API
  CRDs v1.2 or newer (route `timeouts` are in the Standard channel from
  v1.2) and a Gateway controller.

### Supported configurations

| | Supported: tested in CI, fixed in patch releases | Community: expected to work, not tested in CI | Not supported today |
| --- | --- | --- | --- |
| Cluster | Kubernetes 1.27 to 1.37; kind | GKE, EKS, AKS ([`examples/cloud/`](examples/cloud)); OpenShift (`global.compatibility.openshift`); k3s, Docker Desktop, OrbStack | the code sandbox in a `baseline` or `restricted` Pod Security namespace (`NET_ADMIN` cap on init and `allowPrivilegeEscalation` for init file capabilities) |
| Helm and GitOps | Helm 3.22, Helm 4.3; Argo CD 3.6.1 and Flux 2.10.0 controller acceptance (scope below) | older Helm 3 from 3.10; other Argo CD / Flux versions | |
| PostgreSQL | 16 (11 or newer works), direct connection, password auth | PgBouncer in transaction mode (`postgres.pooler`); a read replica | IAM database authentication |
| ClickHouse | 25.3 or newer, single node, with the `tiered` storage policy | an operator-managed single-node server (Altinity) | TLS-only endpoints (ClickHouse Cloud); replicated clusters |
| Redis | 6 or newer, databases 0 to 4, plain or TLS for the app | managed Redis (ElastiCache, Memorystore, Azure Cache) | TLS for the LLM gateway (it has no Redis TLS) and for fi-collector |
| Temporal | self-hosted 1.2x, plain gRPC | the temporalio/temporal chart | Temporal Cloud (TLS, API keys) |
| Object storage | AWS S3, S3-compatible (MinIO) with access keys | GCS through HMAC keys | IAM roles for service accounts, Workload Identity, Entra ID; Azure Blob |
| Exposure | Gateway API, Ingress, LoadBalancer | Envoy Gateway, Traefik, GKE Gateway, AWS Load Balancer Controller | |
| Bundled datastores | evaluation | | production use: one replica each, no backups |

## External datastores

Each datastore has `mode: external` (default) or `mode: bundled`, and they
mix freely (for example bundled Temporal with your own PostgreSQL). The
contract an external datastore has to meet:

### PostgreSQL

- PostgreSQL 16 (11 or newer works). Logical decoding is **not** needed: CDC
  uses triggers and an outbox table.
- The `pg_trgm` extension: a migration runs `CREATE EXTENSION pg_trgm`, so
  the user needs the right to create it, or an administrator creates it in
  the database first.
- `postgres.external.sslMode`: `require`, or `verify-full` with the server's
  CA (below).
- `PG_HOST` (`postgres.external.host`) must reach PostgreSQL **directly**: the
  outbox CDC holds a session advisory lock and migrations set session
  options, which a transaction-mode pooler breaks. Django's own connections
  can go through PgBouncer with `postgres.pooler` (`pool_mode=transaction`,
  `server_reset_query_always=1`,
  `ignore_startup_parameters=extra_float_digits,search_path`); the bootstrap
  job always connects directly. `postgres.readReplica` routes opted-in reads
  to a replica (see [Read replica](#read-replica)).
- Connections: every backend thread and every worker activity slot may hold
  one. Keep `max_connections` above
  `backend pods × backend.granian.workers × backend.granian.threads` plus,
  for each worker Deployment, `pods × queues it polls × maxConcurrentActivities`,
  plus about 20 for the bootstrap job, the collector and your own tools.
  With live Topics on (`TOPICS_LIVE`), add `backend pods ×
  backend.granian.workers × TOPICS_READER_CONNECTIONS`: the default is 8 per
  process. Deployments with four workers use 4 per process, while a single
  worker can be explicitly sized up to 32. A worker pod reading Topics pages
  ahead may hold up to 8 more by default. Set it lower in
  `config.extraEnv` if PostgreSQL cannot spare them.
  Put a pooler in front before raising `maxReplicas`.
- Backups with point-in-time recovery: see [Backup and restore](#backup-and-restore).

With `sslMode` `verify-ca` or `verify-full`, the pods need the server's CA.
The simplest way is `global.caBundle` (a full bundle, public roots
included): the chart then mounts it and sets `PGSSLROOTCERT` on every pod
that connects to PostgreSQL. To trust the database's CA only, mount it
yourself (the bootstrap job reuses `backend.extraVolumes` unless you set its
own):

```yaml
config:
  extraEnv:
    PGSSLROOTCERT: /etc/pg-ca/ca.crt
backend:
  extraVolumes: &pgCaVolume
    - name: pg-ca
      secret: {secretName: pg-ca}
  extraVolumeMounts: &pgCaMount
    - {name: pg-ca, mountPath: /etc/pg-ca, readOnly: true}
worker:
  extraVolumes: *pgCaVolume
  extraVolumeMounts: *pgCaMount
fiCollector:
  extraEnv:
    PGSSLROOTCERT: /etc/pg-ca/ca.crt
  extraVolumes: *pgCaVolume
  extraVolumeMounts: *pgCaMount
```

#### Read replica

`postgres.readReplica` adds a streaming replica, or a pooler in front of one,
as a second database for the backend and workers. Nothing reads from it until
`optIn` (`READ_REPLICA_OPT_IN`) names something:

- A `feature:` key moves one listing (projects, dashboards, datasets, saved
  views and the like; each app's `db_routing.py` declares its keys) to the
  replica.
- A model class name moves every read the app does not pin for that model,
  including a re-read of a row written a moment ago. A `transaction.atomic()`
  block does not keep reads on the primary, and an `on_commit` callback can run
  before the replica has the commit, so code that reads its own write of an
  opted-in model has to read the primary (`.using("default")`). Only list
  models whose code has been checked for that.

The models checked and tested this way (TH-3119), with the feature keys, are
the rollout candidate below. Try it in staging before production. Watch the
error tracker, and also check that a new eval task and an Instant eval run
produce results: a read that misses a fresh write can finish work with
nothing to do and raise no error. List and detail pages can show data a few
seconds old while the replica catches up. Reads that must see a fresh write
stay on the primary, so they shed no load. This is not a complete list; the
main eval paths are: the eval-task logs, the eval-task engine, the span
evaluation scan and the experiment eval runner it starts, an eval config
opened, edited, deleted or re-run (and the evaluation that re-run starts), the
SDK's eval config check, a task's eval list on its detail page, the Ask page's
list of a project's eval configs, an Instant eval task's questions when the
run is started or read, feedback on an eval result and its recalculate, and
the config check in front of an eval result's details, and the error
localizer's write-back onto an eval result. Span and trace ingestion, tag and
annotation writes (including the SDK's bulk annotation update), monitors,
project versions, demo trace publication and the dataset copy of eval results
also read their fresh rows from the primary.

```yaml
postgres:
  readReplica:
    enabled: true
    host: pgbouncer-read
    optIn: [ObservationSpan, Trace, EvalLogger, EndUser, CustomEvalConfig,
      ErrorMemory, TraceAnnotation, EvalTaskLogger, TraceErrorAnalysisTask,
      "feature:project_list", "feature:org_config_bulk",
      "feature:eval_group_list", "feature:dashboard_list",
      "feature:saved_view_list", "feature:dataset_list",
      "feature:replay_session_list", "feature:custom_eval_config_list",
      "feature:project_version_ids"]
```

Pods read the value when they start, so a change takes effect as the backend
and worker pods restart. To roll back, set `optIn` to the previous list (the
feature keys only), or to `[]` (or `enabled: false`) to read everything from
the primary again. Other model names, and the user, organization and
membership models in particular, need the same review first.

### ClickHouse

- ClickHouse 25.3 or newer, **single node**, over plain HTTP (8123) and the
  native protocol (9000): the schema installer and fi-collector do not speak
  TLS to ClickHouse, and the schema uses non-replicated engines.
- The spans table needs a storage policy named `tiered` with a `cold`
  volume: parts move to `cold` after 7 days and are deleted after 90. The
  bootstrap job stops with `native tiered storage policy required` without
  it. A server config file such as:

  ```xml
  <clickhouse>
    <storage_configuration>
      <disks>
        <cold_local><path>/var/lib/clickhouse/cold/</path></cold_local>
        <!-- or an object-storage disk:
        <cold_s3>
          <type>s3</type>
          <endpoint>https://s3.us-east-1.amazonaws.com/my-bucket/clickhouse-cold/</endpoint>
          <use_environment_credentials>true</use_environment_credentials>
        </cold_s3> -->
      </disks>
      <policies>
        <tiered>
          <volumes>
            <hot><disk>default</disk></hot>
            <cold><disk>cold_local</disk></cold>
          </volumes>
          <move_factor>0.05</move_factor>
        </tiered>
      </policies>
    </storage_configuration>
  </clickhouse>
  ```

  The bundled ClickHouse ships the same policy
  ([`files/clickhouse/config.d/storage-policy.xml`](files/clickhouse/config.d/storage-policy.xml)).
- The configured user (`clickhouse.user`) is the application's ClickHouse
  user and the bootstrap job's. It keeps read and write access to the
  database: the application uses it, and with `config.cdcMode=outbox` (the
  default) the bootstrap job also creates, reads and writes the
  change-data-capture landing tables with it. The job's native schema step
  also needs the privileges below. It reads the storage policy, the
  database's table and column metadata and `spans`, and on an existing
  install it adds any new tables and upgrades pre-028 `spans` tables (see
  [UPGRADING.md](UPGRADING.md#external-clickhouse-privileges-for-upgrades)).

  ```sql
  GRANT SELECT ON system.storage_policies TO <user>;
  GRANT SHOW COLUMNS ON <database>.* TO <user>;
  GRANT SELECT ON <database>.spans TO <user>;
  GRANT CREATE TABLE ON <database>.* TO <user>;
  GRANT ALTER ADD COLUMN ON <database>.spans TO <user>;
  -- Change data capture adds this release's new columns to three tables:
  GRANT ALTER ADD COLUMN ON <database>.model_hub_dataset TO <user>;
  GRANT ALTER ADD COLUMN ON <database>.model_hub_score TO <user>;
  GRANT ALTER ADD COLUMN ON <database>.simulate_agent_version TO <user>;
  -- With a password set, the trace, end-user and session dictionaries
  -- read their source tables as this user:
  GRANT SELECT ON <database>.traces TO <user>;
  GRANT SELECT ON <database>.end_users TO <user>;
  GRANT SELECT ON <database>.trace_sessions TO <user>;
  ```

  `system.tables`, `system.columns` and `system.settings` need no grant; the
  `SHOW COLUMNS` grant (which includes `SHOW TABLES`) decides which tables
  and columns they list.

  With a password set, each dictionary keeps the user and password it was
  created with. When `clickhouse.user` or the password differs from those (a
  new user, a changed password, or a password set for the first time), the
  job re-creates the dictionaries with `CREATE OR REPLACE DICTIONARY`.
  ClickHouse builds each one under a temporary name, swaps it in and drops
  the old one, so for that run the user also needs:

  ```sql
  GRANT CREATE DICTIONARY, DROP DICTIONARY, DROP TABLE, SELECT, INSERT ON <database>.* TO <user>;
  ```

  A fresh install creates every table, materialized view and dictionary and
  reads back what it created, so for the first install the user needs full
  rights on the database, for example `GRANT ALL ON <database>.* TO <user>`,
  together with `SELECT` on `system.storage_policies`, which a grant on the
  database does not include. For the observed-attribute index it also needs
  CREATE DATABASE, CREATE USER and GRANT (or set
  `bootstrap.propertyCatalog=false` and create them yourself). The bundled
  ClickHouse has only the `default` user, so `clickhouse.user` stays
  `default` with it.
- The bundled stacks run the app and the collector as the `default` user
  defined in the server's XML configuration. An external ClickHouse with a
  narrower SQL user (`clickhouse.user`) must give it read access to the
  system tables the app reads, for example:

  ```sql
  GRANT SELECT ON system.parts TO <user>;
  GRANT SELECT ON system.query_log TO <user>;
  GRANT SELECT ON system.processes TO <user>;
  GRANT SELECT ON system.merges TO <user>;
  GRANT SELECT ON system.mutations TO <user>;
  GRANT SELECT ON system.clusters TO <user>;
  GRANT SELECT ON system.grants TO <user>;
  GRANT SELECT ON system.role_grants TO <user>;
  GRANT SELECT ON system.storage_policies TO <user>;
  GRANT SELECT ON system.data_skipping_indices TO <user>;
  ```
- Keep `access_control_improvements.select_from_system_db_requires_grant`
  at its default, `true`. With it, system tables other than the few
  ClickHouse always allows (such as `system.one` and `system.settings`),
  including `system.query_log` and `system.processes`, need an explicit
  grant; the SQL workbench's ClickHouse users must not read them. The bundled
  ClickHouse sets this explicitly
  ([`files/clickhouse/config.d/zz-access-control.xml`](files/clickhouse/config.d/zz-access-control.xml)).

### Redis

Redis 6 or newer. The app uses databases 0 to 3 and the LLM gateway
database 4 (`agentccGateway.redis.db`) whenever it runs more than one
replica. `redis.external.tls` turns on TLS for the app; the gateway and
fi-collector have no Redis TLS, so with TLS on, run the gateway with one
replica or point it at a plain Redis (`AGENTCC_REDIS_ADDRESS` in
`agentccGateway.extraEnv`). `sizes/medium.yaml` and `large.yaml` autoscale
the gateway, so they need the plain Redis:
[`examples/cloud/aks.yaml`](examples/cloud/aks.yaml) (Azure Cache for Redis
is TLS-only) sets one. No backups needed: Redis holds cache, locks and
live-update state.

### Temporal

A self-hosted Temporal server (1.2x, the temporalio/temporal chart for
example) over plain gRPC, with the namespace (`temporal.namespace`, default
`default`) created in advance. Temporal Cloud (TLS, API keys) is not
supported yet.

### Object storage

AWS S3, Google Cloud Storage (HMAC keys) or any S3-compatible service, with
an access key and secret key: IAM roles for service accounts, Workload
Identity and Entra ID are not supported. Browsers download stored files by
plain object URLs, so the bucket's endpoint must be reachable from your users'
browsers.

On S3 and S3-compatible services, the app creates the bucket on the first
upload with a policy that lets anyone read an object by its URL, except what
the app reads only with its own keys or serves through short-lived signed
links: agent code under `agent-fix/`, `harness-sources/`, `code-archives/`,
`harness-conversations/` and `agent-contracts/`; Falcon attachments under
`falcon-ai/`; the harness archives and records under `harness-environments/`,
`harness-suites/`, `harness-authoring/`, `harness-sealed/`,
`harness-assembled/`, `harness-bundles/`, `harness-bundle-uploads/`,
`harness-releases/` and `harness-diagnostics/`; environment source files and
design documents under `environment-source-imports/`,
`environment-source-snapshots/` and `harness-design-documents/`; trial
screenshots and replay videos under `harness-trial-media/`; knowledge base
files under `knowledge-base/`; RL training logs and environment contracts under
`rl-logs/` and `environment-contracts/`; and dataset comparison snapshots under
`compare/`. Those stay private to the app's own
credentials: models read knowledge base files through short-lived signed
links, and users download them through the app. Nobody can list or write
without the app's keys.

With `objectStorage.mode=bundled`, the app also keeps the policy of an
existing bucket current. Each backend and worker process checks it once, on
its first upload that checks the bucket (a dataset file, agent source and
most other uploads), and again after a failed attempt. To apply it right
after an upgrade, upload a file to a dataset, then check the policy as below.

The app does not add to the policy of an existing bucket you run yourself
(`objectStorage.mode=external`). Add this statement to its `Statement` list,
with your bucket's name in place of `futureagi`. If it already has a
`PrivateObjectsNotAnonymous` statement, replace it with this one:

```json
{
  "Sid": "PrivateObjectsNotAnonymous",
  "Effect": "Deny",
  "Principal": {"AWS": ["*"]},
  "Action": ["s3:GetObject"],
  "Resource": [
    "arn:aws:s3:::futureagi/agent-fix/*",
    "arn:aws:s3:::futureagi/harness-sources/*",
    "arn:aws:s3:::futureagi/code-archives/*",
    "arn:aws:s3:::futureagi/harness-conversations/*",
    "arn:aws:s3:::futureagi/falcon-ai/*",
    "arn:aws:s3:::futureagi/agent-contracts/*",
    "arn:aws:s3:::futureagi/harness-environments/*",
    "arn:aws:s3:::futureagi/harness-suites/*",
    "arn:aws:s3:::futureagi/harness-authoring/*",
    "arn:aws:s3:::futureagi/harness-sealed/*",
    "arn:aws:s3:::futureagi/harness-assembled/*",
    "arn:aws:s3:::futureagi/harness-bundles/*",
    "arn:aws:s3:::futureagi/harness-bundle-uploads/*",
    "arn:aws:s3:::futureagi/harness-releases/*",
    "arn:aws:s3:::futureagi/harness-diagnostics/*",
    "arn:aws:s3:::futureagi/environment-source-imports/*",
    "arn:aws:s3:::futureagi/environment-source-snapshots/*",
    "arn:aws:s3:::futureagi/harness-design-documents/*",
    "arn:aws:s3:::futureagi/harness-trial-media/*",
    "arn:aws:s3:::futureagi/knowledge-base/*",
    "arn:aws:s3:::futureagi/rl-logs/*",
    "arn:aws:s3:::futureagi/environment-contracts/*",
    "arn:aws:s3:::futureagi/compare/*"
  ],
  "Condition": {"StringEquals": {"aws:principaltype": ["Anonymous"]}}
}
```

Keep the condition key in lowercase: MinIO refuses `aws:PrincipalType`.

To check a bucket, read its policy and look for the
`PrivateObjectsNotAnonymous` statement: `mc anonymous get-json <alias>/<bucket>`
on MinIO, `aws s3api get-bucket-policy --bucket <bucket>` on S3.

A GCS bucket (`objectStorage.bucket`) must be created in advance.

On GCS, bucket policies can't restrict anonymous reads by prefix: a bucket
with public read serves every object in it, including agent source archives.
The app serves stored files by plain object URLs, so a private bucket breaks
those downloads; until source archives move to a bucket of their own, choose
between them.

### Bundled datastores

| Datastore | External: set | Bundled: runs | Bundled image |
| --- | --- | --- | --- |
| PostgreSQL | `postgres.external.host`, `postgres.password` or `postgres.existingSecret` | StatefulSet, 20 GiB volume | `postgres:16.15-trixie`, pinned by digest |
| ClickHouse | `clickhouse.external.host` (password optional) | StatefulSet, 50 GiB volume, the Standalone install's low-memory settings | `clickhouse/clickhouse-server:25.3-alpine` |
| Redis | `redis.external.host` (password optional) | StatefulSet with a password, append-only file on 2 GiB | `redis:7.4.11-alpine`, pinned by digest |
| Temporal | `temporal.external.address` | the single-binary dev server, SQLite on a 5 GiB volume | `temporalio/temporal:1.9.1` |
| Object storage | `objectStorage.backend`, keys, `objectStorage.external.endpoint` | one MinIO server, 20 GiB volume | the last community MinIO release (as in Docker Compose), pinned by digest |

Bundled datastores are for evaluation: one replica each, no replication,
no backups, and upgrades of their images are yours to plan. PostgreSQL,
Redis and MinIO are pinned by digest on their default tags only: another
`<datastore>.bundled.image.tag`, or `image.pinDigests=false`, runs by tag
unless you also set that image's `digest`. Moving from bundled to external
means migrating the data yourself (`pg_dump`, `clickhouse-backup`,
`mc mirror`).

When any datastore is bundled, the bootstrap job runs after the release's
resources (`post-install`) because it has to reach them. Pod Ready and
`/health/` mean process health, not installation completion. The Helm API's
`STARTUP_SCHEMA_GUARD_ENABLED=true` makes Django application requests return a
retryable HTTP 503 with `Retry-After` until this image's migrations are applied
on the default database; health probes and OPTIONS preflight remain available.
The check is read-only and does not cover replica lag or non-Django routes
(MCP and WebSockets). Database connection errors pass through to existing
diagnostics, including setup-checks. The guard defaults off outside Helm and,
with a ready schema, stays ready even when newer-image migrations are present.
Temporal workers also wait for migrations.
Installation is complete only when bootstrap finishes, including ClickHouse,
seeding and first-admin creation; Helm waits for that job to finish.

### Install-time settings

A bundled datastore's volume comes from its StatefulSet's
`volumeClaimTemplates`, which Kubernetes does not let an upgrade change. These
keys are therefore fixed at install:

- `<datastore>.bundled.persistence.size` and `.storageClass` (and
  `global.storageClass`, which they default to), for `postgres`,
  `clickhouse`, `redis`, `temporal` and `objectStorage`;
- `redis.bundled.persistence.enabled`.

`helm upgrade` refuses a change to them and names the key (it compares with
the live StatefulSet; `helm template` cannot see one, so it does not check).
To grow a volume whose StorageClass allows expansion, resize the claim, drop
the StatefulSet without its pod, and upgrade with the new size in your
values file, which re-creates it:

```sh
kubectl -n futureagi patch pvc data-futureagi-postgres-0 \
  -p '{"spec":{"resources":{"requests":{"storage":"40Gi"}}}}'
kubectl -n futureagi delete statefulset futureagi-postgres --cascade=orphan
# my-values.yaml now has postgres.bundled.persistence.size: 40Gi
helm upgrade futureagi oci://ghcr.io/future-agi/charts/futureagi --version "$VERSION" \
  -n futureagi -f my-values.yaml --wait --timeout 20m
```

Turning Redis persistence on or off works the same way, without the patch.
A different StorageClass needs a new volume: move the data yourself.

## Sizing presets

Layer one of [`examples/sizes/`](examples/sizes) over your datastore values.
They follow how the hosted service runs, scaled down:

| Preset | For | Replicas | Also |
| --- | --- | --- | --- |
| Evaluation ([`bundled.yaml`](examples/bundled.yaml)) | trying it | 1 of each, datastores included | about 2.5 CPUs and 5 GiB requested |
| [`small.yaml`](examples/sizes/small.yaml) | a team, up to a few million spans a day | 1 of each, default resources | about 3 CPUs and 8 GiB requested, datastores not included |
| [`medium.yaml`](examples/sizes/medium.yaml) | production for one organisation | autoscaled on CPU and memory: backend 2 to 6, all-queues worker 2 to 6, UI 2 to 4, collector 2 to 6, gateway 2 to 6 (sharing state in Redis) | soft zone and node spread, disruption budgets, 300 s worker drain; at least two nodes |
| [`large.yaml`](examples/sizes/large.yaml) | many teams, heavy evaluation or simulation load | backend 3 to 12; a worker Deployment per queue: `default` 2 to 6, `tasks_s` 2 to 8, `tasks_l` 2 to 6, `tasks_xl` 1 to 4, `agent_compass` 1 to 4; gateway 2 to 8 | drains of 300 to 900 s per queue, hard node spread, Guaranteed-QoS collector, PgBouncer; three nodes across zones |

Scaling notes:

- `backend.autoscaling`, `worker.allQueues.autoscaling`, each
  `worker.queues[].autoscaling`, `fiCollector.autoscaling`,
  `agentccGateway.autoscaling` and `frontend.autoscaling` add
  HorizontalPodAutoscalers (CPU and memory targets, optional `behavior`).
- `worker.queues` gives a busy queue its own Deployment, with its own drain
  time (`gracefulShutdownSeconds`), preStop, disruption budget and
  placement; the all-queues worker then stops polling it.
- The exact-aggregation worker stays at one replica with one slot: it is the
  admission boundary for expensive exact analytics.
- `topologySpread.preset` (`soft` by default, `hard`, `none`) spreads every
  component that can run more than one replica over zones and nodes.
- More replicas mean more PostgreSQL connections: see the
  [connection budget](#postgresql).

## Exposing it

Without URLs the install is reachable through port-forwards only: the UI
calls the API on `http://localhost:8000`. For access from other machines,
use the Gateway API, an Ingress, LoadBalancer Services, or your own proxy
with `urls.app` and `urls.api` set.

The URLs follow from the hosts (https for TLS hosts) and set `BASE_URL`,
`FRONTEND_URL`, `APP_URL` (the UI's URL: invite and password-reset links
point there), the CSRF origins, the UI's API URL and
`FI_COLLECTOR_PUBLIC_URL`. Without them they are `http://localhost:8000`,
`http://localhost:3000` and `http://localhost:4318`, the port-forwards.
`ALLOWED_HOSTS` is the API host plus localhost, the in-cluster names and the
pod's own IP (which load balancers that health-check pods directly send as
the Host: an AWS ALB with `target-type: ip`, GKE), and `CORS_ALLOWED_ORIGINS`
the UI's origin (`http://localhost:3000` while it is port-forwarded, and
`https://localhost:3000` with `frontend.tls.enabled`): never
`*` by default. List any additional hostnames in `config.allowedHosts` or
browser origins in `config.corsAllowedOrigins` explicitly. Only an install
without public URLs may set either to `"*"` for the old allow-all behaviour;
with a public URL, an Ingress or a Gateway API route the chart refuses it.
A production install on an external PostgreSQL needs public URLs (or
explicit `config.allowedHosts` and `config.corsAllowedOrigins`).

### Gateway API (recommended)

[`examples/gateway-api.yaml`](examples/gateway-api.yaml) attaches routes to
a Gateway you run (Envoy Gateway, GKE Gateway, Istio, Cilium, ...), with the
Gateway API CRDs v1.2 or newer:

- an HTTPRoute for the UI;
- an HTTPRoute for the API, sending `/v1/traces` and `/tracer/v1/traces` to
  the collector's OTLP/HTTP port, `/ws/` with a long timeout
  (`gatewayApi.timeouts.websocket`, 24 h), and the rest with
  `gatewayApi.timeouts.request` (300 s: many Gateways cut at 15 s by default);
- optionally a GRPCRoute for OTLP/gRPC on its own host
  (`gatewayApi.otlpGrpc`), and a route to the LLM gateway
  (`gatewayApi.llmGateway`) for applications outside the cluster.

**GKE Gateway** health-checks every pod itself and ignores the readiness
probes: by default `GET /` on the serving port, with the pod's IP as the
Host. The API answers `/` with a redirect and the collector's OTLP port has
no `/`, so both would be marked unhealthy (`no healthy upstream`).
`gatewayApi.gke.healthChecks.enabled`, on in
[`examples/cloud/gke.yaml`](examples/cloud/gke.yaml), adds a
`HealthCheckPolicy` (`networking.gke.io/v1`) for each Service the routes use,
probing what its readiness probe probes:

| Service | Load balancer health check |
| --- | --- |
| backend | `GET /health/` with Host `localhost`, on the serving port |
| fi-collector | `GET /healthz` on the Pod's admin port (default 9464) |
| agentcc-gateway (with `gatewayApi.llmGateway`) | `GET /readyz` on the serving port |
| frontend | `GET /` on the serving port |

The probes come from `35.191.0.0/16` and `130.211.0.0/22`: include them in
`networkPolicy.ingressFrom` when you set it. Envoy-based Gateway classes
(`gke-l7-regional-external-managed`, `gke-l7-rilb`) also send the traffic
itself from the region's proxy-only subnet, so add that range too. GKE opens
its own firewall for these ranges, except in a Shared VPC, where the host
project's admin must. On EKS, [`examples/cloud/eks.yaml`](examples/cloud/eks.yaml) does the
same for the ALB with `alb.ingress.kubernetes.io/healthcheck-*` annotations
on the backend and collector Services.

### Ingress

- Traefik: [`examples/ingress-traefik.yaml`](examples/ingress-traefik.yaml).
  Traefik sets timeouts per entrypoint: raise its 60 s read timeout for
  large uploads in Traefik's own values.
- ingress-nginx (retired upstream; kept as legacy):
  [`examples/ingress.yaml`](examples/ingress.yaml), with
  `ingress.websocket` for a second Ingress that gives `/ws/` its own long
  timeouts.
- The API host must differ from the UI host. `ingress.otlp.enabled` routes
  `/v1/traces` on the API host to the collector. With bundled object
  storage, `ingress.objects.host` publishes file downloads (evaluation only).

### LoadBalancer

`<component>.service.type: LoadBalancer` publishes a component directly;
[`examples/local.yaml`](examples/local.yaml) does it for everything on a
laptop cluster. `fiCollector.service.type=LoadBalancer` is the simplest way
to take OTLP/gRPC from outside without a Gateway.

### Native HTTPS (no proxy)

The gateway and dashboard can serve HTTPS directly on separate ports. Supply
**two** `kubernetes.io/tls` Secrets (full chain in `tls.crt`, matching private
key in `tls.key`), for example from cert-manager. The gateway certificate
must cover its in-cluster Service names because the API and workers call it:

```yaml
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: futureagi-gateway
  namespace: futureagi
spec:
  secretName: gateway-tls
  issuerRef:
    name: your-ca-issuer
    kind: ClusterIssuer
  dnsNames:
    - futureagi-agentcc-gateway
    - futureagi-agentcc-gateway.futureagi
    - futureagi-agentcc-gateway.futureagi.svc
    - futureagi-agentcc-gateway.futureagi.svc.cluster.local
    - gateway.example.com
---
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: futureagi-dashboard
  namespace: futureagi
spec:
  secretName: frontend-tls
  issuerRef:
    name: your-ca-issuer
    kind: ClusterIssuer
  dnsNames:
    - futureagi-frontend
    - futureagi-frontend.futureagi
    - futureagi-frontend.futureagi.svc
    - futureagi-frontend.futureagi.svc.cluster.local
    - app.example.com
```

These names are for release `futureagi` in namespace `futureagi`. The
Services are `<prefix>-agentcc-gateway` and `<prefix>-frontend` in the
release namespace, where `<prefix>` is:

- `fullnameOverride`, when set;
- otherwise the release name, when it already contains the chart name
  (`futureagi`, or `nameOverride` when set);
- otherwise `<release>-futureagi` (`<release>-<nameOverride>` with
  `nameOverride`);

cut to 40 characters, then one trailing `-` removed. So the prefix is not
simply the release name:

| Release | Namespace | Values | Gateway Service | Dashboard Service |
|---|---|---|---|---|
| `futureagi` | `futureagi` | | `futureagi-agentcc-gateway` | `futureagi-frontend` |
| `futureagi-prod` | `prod` | | `futureagi-prod-agentcc-gateway` | `futureagi-prod-frontend` |
| `demo` | `team-a` | | `demo-futureagi-agentcc-gateway` | `demo-futureagi-frontend` |
| `demo` | `team-b` | | `demo-futureagi-agentcc-gateway` | `demo-futureagi-frontend` |
| `demo` | `demo` | `nameOverride: fagi` | `demo-fagi-agentcc-gateway` | `demo-fagi-frontend` |
| `futureagi` | `futureagi` | `nameOverride: fagi` | `futureagi-fagi-agentcc-gateway` | `futureagi-fagi-frontend` |
| `demo` | `demo` | `fullnameOverride: fagi` | `fagi-agentcc-gateway` | `fagi-frontend` |
| `customer-analytics-platform-production-eu1` | `analytics` | | `customer-analytics-platform-production-e-agentcc-gateway` | `customer-analytics-platform-production-e-frontend` |
| `observability-platform-staging-eu-west1` | `observability` | | `observability-platform-staging-eu-west1-agentcc-gateway` | `observability-platform-staging-eu-west1-frontend` |

The certificate's names are then `<service>`, `<service>.<namespace>`,
`<service>.<namespace>.svc` and `<service>.<namespace>.svc.cluster.local`;
the same release in two namespaces gets the same Service names and different
namespace-qualified ones. Read the exact names from your own values before
issuing the certificates:

```bash
helm template <release> oci://ghcr.io/future-agi/charts/futureagi --version "$VERSION" \
  -n <namespace> -f values.yaml --set secrets.apiSecretPepper=render-only-never-applied-000000 \
  --show-only templates/agentcc-gateway/service.yaml \
  --show-only templates/frontend/service.yaml | grep -E '^  (name|namespace):'
```

or, once installed, `kubectl get svc -n <namespace> -l app.kubernetes.io/instance=<release>`.
Use a trusted issuer or distribute the gateway CA through `global.caBundle`.
Configure the Service addresses in your DNS (or set the Service types to
`LoadBalancer`):

```yaml
agentccGateway:
  tls:
    enabled: true
    existingSecret: gateway-tls
    # port: 8443, servicePort: 8443, certKey: tls.crt, keyKey: tls.key
    # minVersion: "1.2", reloadInterval: 30s
    httpEnabled: true
frontend:
  tls:
    enabled: true
    existingSecret: frontend-tls
    # port: 8443, servicePort: 443, certKey: tls.crt, keyKey: tls.key
    # reloadInterval: 30 (seconds)
    httpEnabled: true
urls:
  app: https://app.example.com
  api: https://api.example.com
  gateway: https://gateway.example.com
config:
  # Only while frontend.tls.httpEnabled is true, for users still on HTTP.
  extraCsrfOrigins: http://app.example.com
```

Start with **both** listeners enabled; move clients to HTTPS and verify the
SPA's `/config.js` points to `urls.api` over HTTPS. Set `urls.app` to the
HTTPS dashboard URL: the API allows browser calls (CORS and CSRF) from that
one origin, and the chart refuses frontend TLS with a non-local `http://`
`urls.app`. While users still open the HTTP listener, add its origin to
`config.extraCsrfOrigins` (for example `extraCsrfOrigins: http://app.example.com`),
and remove it when HTTP goes off.

Then set `agentccGateway.tls.httpEnabled: false` and
`frontend.tls.httpEnabled: false`, and provide `global.caBundle.secret` (or
`.configMap`) for the backend and worker pods. The bundle **replaces** their
trust store (it becomes `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE`), so it must
hold the public roots as well as the gateway CA; a bundle with only the
gateway CA breaks every public HTTPS call from those pods (LLM providers,
webhooks, object storage, the license check). Build it from the system
bundle, for example
`cat /etc/ssl/certs/ca-certificates.crt gateway-ca.pem > ca.crt`, and see
**Custom CA** under [Enterprise](#enterprise). With gateway HTTP disabled their internal
`AGENTCC_INTERNAL_URL` / `AGENTCC_GATEWAY_INTERNAL_URL` switch to the HTTPS
Service port. The chart refuses HTTP-only Ingress or Gateway API routes after
you disable the listener they target; remove those routes or keep HTTP on.
`helm test` probes the active listeners (its TLS smoke checks skip identity
verification; application clients must trust the CA).

Mounted Secret contents update without restarting the pods. The gateway
polls every 30s by default, and the frontend polls every 30 seconds; new
connections get the rotated chain while in-flight requests stay connected,
and a bad renewal preserves the last good certificate. Both services refuse
an expired certificate: at startup they exit with the file named, and on
rotation they log it and keep serving the previous one. Kubernetes kubelet Secret
propagation may add about 60-90 seconds on top of the poll interval; measure
from the time files change *inside the pod*, not merely when cert-manager
updates the Secret. Do not configure stakater Reloader to watch these TLS
Secrets: it restarts pods on changes, defeating zero-restart hot reload.
Keep `reloader.enabled: false` (its default auto-watch annotation includes
mounted TLS Secrets), or explicitly exclude those Secrets in your Reloader
configuration. The chart does not checksum the TLS Secret (the frontend
ConfigMap checksum is unrelated to certificate rotation). The frontend nginx key needs to be
readable by uid/fsGroup 101.

When the pod has an `fsGroup`, as it does by default (65532 for the gateway,
101 for the frontend), the chart mounts the gateway's and the frontend's
private keys with mode 0440: owned by root and readable by that group, not by
other users. Both images log a warning with the key's path and mode, never its
contents, when the key is accessible to other users or writable by its group,
and keep serving; neither refuses a key for its mode. When no `fsGroup` is
rendered, because OpenShift security-context adaptation leaves the pod's
groups to the SCC or `agentccGateway.podSecurityContext` /
`frontend.podSecurityContext` removes it, the chart keeps the Secret default
0644 so the key stays readable, and that image's warning is expected.

`urls.gateway` sets `AGENTCC_GATEWAY_PUBLIC_URL` on the API and workers so
the dashboard shows a reachable HTTPS gateway rather than localhost. The
browser also calls the API directly: `urls.api` must resolve to HTTPS for any
non-local HTTPS dashboard or requests become mixed content (the chart rejects
such a setup). **The API itself must be served over HTTPS by the operator**,
for example through a separate existing proxy. Native backend TLS and an API
reverse proxy in nginx are out of scope pending an owner decision.

### OTLP

| From | OTLP/gRPC | OTLP/HTTP |
| --- | --- | --- |
| Inside the cluster | `<release>-fi-collector.<namespace>.svc:4317` | `http://<release>-fi-collector.<namespace>.svc:4318/v1/traces` |
| Through the Gateway API | `gatewayApi.otlpGrpc.host:443` | `https://<api or otlp host>/v1/traces` |
| Through the Ingress (`ingress.otlp.enabled`) | not routed | `https://<api host>/v1/traces` |
| Outside, without either | `fiCollector.service.type=LoadBalancer` | the same load balancer, port 4318 |
| Through a port-forward | `kubectl -n futureagi port-forward svc/futureagi-fi-collector 4317:4317` | `kubectl -n futureagi port-forward svc/futureagi-fi-collector 4318:4318`, then `http://localhost:4318/v1/traces` |

Future AGI SDKs take the OTLP/HTTP base URL as `FI_TRACES_URL` and the API
URL as `FI_BASE_URL`. The app shows both in its SDK snippet: `FI_BASE_URL` is
`BASE_URL` (`urls.api`, else `http://localhost:8000`), and `FI_TRACES_URL`,
also on the setup screen, is `FI_COLLECTOR_PUBLIC_URL`: `urls.otlp`, else the
Gateway API or Ingress OTLP host, else `http://localhost:4318`. Set
`urls.otlp` when you expose the collector another way. `FI_TRACES_URL` needs
fi-instrumentation-otel 1.5.0+ (`pip install -U "fi-instrumentation-otel>=1.5.0"`)
or @traceai/fi-core 1.4.0+ (`npm install "@traceai/fi-core@^1.4.0"`); with an
older SDK, set `FI_BASE_URL` to the collector URL instead.

### Timeouts and WebSockets

The API holds WebSockets open for live updates and serves long requests
(dataset uploads, LLM calls). Whatever sits in front must allow both:

| In front | Where to set it |
| --- | --- |
| Gateway API route | `gatewayApi.timeouts.request` and `.websocket` (route `timeouts`) |
| Envoy Gateway | also a `ClientTrafficPolicy` (client idle timeout) and a `BackendTrafficPolicy` (backend timeouts) on the Gateway |
| GKE Gateway | a `GCPBackendPolicy` with `timeoutSec` on the backend Service |
| AWS ALB (Load Balancer Controller) | `alb.ingress.kubernetes.io/load-balancer-attributes: idle_timeout.timeout_seconds=3600` |
| ingress-nginx | `proxy-read-timeout` and `proxy-send-timeout` annotations on the WebSocket Ingress (`ingress.websocket.annotations`) |
| Traefik | the entrypoint's `respondingTimeouts` |

## Enterprise

One chart and one image for both editions: `edition: ee` plus a license
turns on the Enterprise features in the public `futureagi/future-agi` image.

- **License.** `license.existingSecret` (key `EE_LICENSE_KEY`) or
  `license.key`; `edition: ee` refuses to render without one. The backend,
  every worker and the bootstrap job read it. Check it with
  `kubectl -n futureagi logs deploy/futureagi-backend -c backend | grep license_startup`.
  `secrets.eeLicenseKey` still works but is deprecated. `license.heartbeat`
  and `license.url` control the license check-in.
- **A private image.** If you were given one, set `image.registry` and
  `backend.image.repository` (or `global.imageRegistry`) and
  `global.imagePullSecrets`; the chart never switches images by edition.
  The published chart pins each image's digest on the release tag whatever
  the registry, so also set `image.pinDigests=false` (or the image's own
  `backend.image.digest`) unless the registry is a mirror made with
  `crane copy` or `oras copy -r`, which keep the digests: a different build
  under the same repository path fails with `ImagePullBackOff`.
- **SSO.** `auth.google`, `auth.github` and `auth.microsoft` take a client ID
  and secret, inline or from `existingSecret` (Google's settings are named
  `AUTH0_CLIENT_ID` and `AUTH0_CLIENT_SECRET`; Microsoft signs in through the
  multi-tenant `common` endpoint). The install notes print the redirect URIs
  to register, `<api>/saml2_auth/{auth,github,microsoft}/callback/`. SAML is
  configured per organization in the app; its ACS URL is
  `<api>/saml2_auth/acs/` and its entity ID `https://<app host>`.
- **First admin.** `bootstrap.admin.existingSecret` (keys `email`, `name`,
  `password`) makes the bootstrap job create the first account if it does
  not exist, in place of the `kubectl exec ... create_user` step. A password
  the sign-up rules reject fails the job, which says why.
- **Corporate proxy.** `global.proxy.httpProxy`, `httpsProxy` and `noProxy`
  set `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY` on every application pod.
  `NO_PROXY` always includes the cluster's names, the release's Services and
  the datastore hosts; add an S3 or MinIO endpoint to `noProxy` when it is
  reachable directly. Object storage goes through the proxy too, unless the
  host it connects to matches `noProxy` (for AWS S3 with no endpoint set,
  `<bucket>.s3.<region>.amazonaws.com`). The LLM gateway uses the proxy for
  every decision call (System One and OpenAI-format models, from
  `config.yaml` providers, organization providers and calls made with the
  caller's own key) and its speech relay. An organization's own base URL is
  still checked for internal addresses first. Its chat providers connect
  directly: allow that egress.
- **Custom CA.** `global.caBundle.configMap` (or `.secret`) mounts a PEM
  bundle at `/etc/futureagi/ca/ca.crt` and points `SSL_CERT_FILE`,
  `REQUESTS_CA_BUNDLE` and friends at it. It replaces the pods' trust store,
  so it must include the public roots:
  `cat /etc/ssl/certs/ca-certificates.crt corp.pem > bundle.pem`.
- **Air-gap.** `global.airgap` turns off telemetry, the license heartbeat
  and model downloads. Telemetry sends nothing, not even a registration.
  Mirror the chart and its images with the release's
  `futureagi-images-X.Y.Z.txt` or Hauler manifest, or with
  `hack/list-images.sh` for your own values (add
  `--set global.imageRegistry=` if they already name the mirror, so that it
  lists the upstream images); `crane copy` and
  `oras copy -r` keep the digests, and a mirror that re-pushes images needs
  `image.pinDigests=false`. Then set `global.imageRegistry` (it rewrites
  every image, datastores included, whichever registry they come from) and
  `global.imagePullSecrets`. A pull-through cache of Docker Hub alone goes
  in `image.registry` and each Docker Hub `<datastore>.bundled.image.registry`
  instead: the bundled MinIO comes from ghcr.io.
  [`examples/airgap.yaml`](examples/airgap.yaml) covers pre-seeding the
  embedding models.
- **OpenShift.** `global.compatibility.openshift.adaptSecurityContext: auto`
  drops the fixed user, group and seccomp settings on OpenShift so the
  restricted SCC assigns them; `<datastore>.bundled.podSecurityContext` and
  `containerSecurityContext` override the bundled datastores. The code
  sandbox needs an SCC allowing init-time `NET_ADMIN` and
  `allowPrivilegeEscalation` (non-privileged; `codeExecutor.localFallback` does not replace it).
- **Secrets from a store** and rollouts on rotation: see [Secrets](#secrets).

## Secrets

The chart generates these once and keeps them in `<release>-secrets` (a
Helm hook, so it exists before the bootstrap job runs, and `helm rollback`
puts back the target revision's copy), reading them back on every upgrade:

| Key | What it is | If it changes |
| --- | --- | --- |
| `SECRET_KEY` | signs logins, tokens and links | everyone is signed out |
| `INTEGRATION_ENCRYPTION_KEY` | Fernet key of stored integration credentials | stored credentials cannot be decrypted |
| `AGENTCC_INTERNAL_API_KEY` | the backend's key on the LLM gateway | the pods pick up the new one on restart |
| `AGENTCC_MCP_STATE_KEYS` | persistent keys sealing gateway MCP state; required when `agentccConnectors.enabled=true` | changing it invalidates sealed MCP sessions |
| `AGENTCC_ADMIN_TOKEN` | the gateway's admin API and control-plane sync | as above |
| `PROPERTY_CATALOG_API_PASSWORD`, `PROPERTY_CATALOG_CONSUMER_PASSWORD` | ClickHouse users of the observed-attribute index (the API reads it, fi-collector writes it) | the bootstrap job resets them |
| `AGENTCC_WEBHOOK_SECRET` | the gateway sends its request logs to the backend with it | the gateway's request logs are refused until it and the backend restart |
| `CODE_EXECUTOR_API_TOKEN` | bearer token code-executor requires on every run; the backend and workers send it | code evals are refused until code-executor and the pods that call it restart |
| `GATEWAY_POOL_MASTER_KEY` | encrypts the gateway's Connected Accounts vault | stored gateway vault entries cannot be decrypted until rehydrated or reconnected |
| `FI_API_SECRET_PEPPER` | HMAC-SHA256 pepper (>= 32 chars) shared by Django and fi-collector for `OrgApiKey` secret verification | newly created/sealed `OrgApiKey` secret hashes fail verification until the previous pepper is kept in `FI_API_SECRET_PEPPERS_RETIRED` |
| `FI_API_SECRET_PEPPERS_RETIRED` | comma-separated retired `FI_API_SECRET_PEPPER` values accepted during pepper rotation (empty by default) | hashes written under a retired pepper stop verifying before rehash/backfill |

For an admin token rotation, set `AGENTCC_ADMIN_TOKEN_PREVIOUS` only in the
Secret named by `secrets.existingSecret`, or in `secrets.extra` when Helm
manages the app Secret. Keep it out of all `extraEnvFrom` sources. Remove or
empty the key and roll the backend and gateway Deployments to end the overlap.

Bundled datastores get generated passwords in the same Secret. A bundled
PostgreSQL keeps the password it was initialized with: set
`postgres.password` before the first install if you want a specific one.

To manage the application keys yourself (required with Argo CD),
create a Secret with all eight keys and set `secrets.existingSecret`
(`secrets.agentccWebhookSecret` and `secrets.gatewayPoolMasterKey`, when set,
take the place of `AGENTCC_WEBHOOK_SECRET` and `GATEWAY_POOL_MASTER_KEY`).
Add `CODE_EXECUTOR_API_TOKEN` to it too: the pods start without it, but
code-executor then refuses every code eval. Moving an existing install over?
Copy the values out of `<release>-secrets` first: new keys sign everyone out
and cannot decrypt stored credentials.

```sh
kubectl -n futureagi create secret generic futureagi-app \
  --from-literal=SECRET_KEY="$(openssl rand -hex 32)" \
  --from-literal=INTEGRATION_ENCRYPTION_KEY="$(python3 -c 'import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')" \
  --from-literal=AGENTCC_INTERNAL_API_KEY="$(openssl rand -hex 32)" \
  --from-literal=AGENTCC_ADMIN_TOKEN="$(openssl rand -hex 32)" \
  --from-literal=AGENTCC_MCP_STATE_KEYS="$(openssl rand -hex 32)" \
  --from-literal=PROPERTY_CATALOG_API_PASSWORD="$(openssl rand -hex 16)" \
  --from-literal=PROPERTY_CATALOG_CONSUMER_PASSWORD="$(openssl rand -hex 16)" \
  --from-literal=AGENTCC_WEBHOOK_SECRET="$(openssl rand -hex 24)" \
  --from-literal=GATEWAY_POOL_MASTER_KEY="$(python3 -c 'import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')" \
  --from-literal=FI_API_SECRET_PEPPER="$(openssl rand -hex 32)" \
  --from-literal=CODE_EXECUTOR_API_TOKEN="$(openssl rand -hex 32)"
```

Every other credential also takes an existing Secret: `postgres`,
`clickhouse`, `redis` and `objectStorage` (`existingSecret`),
`secrets.llm.existingSecret` (any of `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
`GOOGLE_API_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`),
`license.existingSecret`, `auth.*.existingSecret`,
`config.email.existingSecret` (`MAILGUN_API_KEY`) and
`bootstrap.admin.existingSecret`. Anything else: `secrets.extra` (stored in
the chart's Secret) or `config.extraEnvFrom`.

**From a secret store.** With the External Secrets Operator,
`externalSecrets.secrets.<group>` renders an ExternalSecret that fills the
Secret named by that group's `existingSecret`
([`examples/external-secrets.yaml`](examples/external-secrets.yaml), with
Vault). They are pre-install hooks, so the Secrets exist before the
bootstrap job, with `creationPolicy: Orphan`, so they survive upgrades and
uninstalls. Seed the seven application keys in the store once.

**Rotation.** Pods read Secrets at start. `reloader.enabled` annotates every
Deployment for Stakater Reloader, which restarts them when a Secret they use
changes.

### API key pepper (`FI_API_SECRET_PEPPER`)

`FI_API_SECRET_PEPPER` keys the stored hash of every API key, so it must stay
the same for the life of the install: a new pepper makes every existing API key
return 401. Where it comes from, in order:

1. `secrets.apiSecretPepper` (or `secrets.extra.FI_API_SECRET_PEPPER`), stored
   in `<release>-secrets`;
2. the Secret named by `secrets.existingSecret` (key `FI_API_SECRET_PEPPER`);
3. otherwise the chart generates one on the first install, or on the first
   upgrade to a chart that has it, and reads it back from `<release>-secrets`
   with `lookup` on every later upgrade.

The third way only works when Helm can read the cluster. `helm template`, which
Argo CD runs on every sync, and `helm install --dry-run=client` cannot, so
the chart refuses to render with neither of the first two set instead of
generating a new pepper on every render:

```text
secrets.apiSecretPepper or secrets.existingSecret is required when the chart is rendered without cluster access ...
```

For Argo CD and other `helm template` pipelines, put `FI_API_SECRET_PEPPER`
in the Secret named by `secrets.existingSecret` with the other application keys.
An inline `secrets.apiSecretPepper` alone keeps the pepper stable, but the
chart's other generated keys would still change on every render.
If the install already runs, copy the value out of `<release>-secrets` first
(never generate a new one):

```sh
kubectl -n futureagi get secret futureagi-secrets -o jsonpath='{.data.FI_API_SECRET_PEPPER}' | base64 -d
```

To only look at the rendered output, render against the cluster with
`--dry-run=server`, or pass a throwaway `--set secrets.apiSecretPepper=...`
that you never apply. To rotate the pepper, move the old value into
`FI_API_SECRET_PEPPERS_RETIRED` in the same change.

## Upgrading

Chart and platform versions move together: chart `X.Y.Z` runs images
`vX.Y.Z`.

Start with the [verified Kubernetes upgrade runbook](UPGRADING.md): authenticate
and pin the chart, review the exact migration path, and establish recovery before
changing the release. The chart does not inherit Compose's automatic-update
qualification.

- **Supported paths:** follow the release-specific migration and chart upgrade
  notes. A patch or adjacent minor version is not itself proof of compatibility.
- **Migrations:** existing pods can keep serving while the bootstrap job runs.
  Establish that old writers tolerate the target schema; otherwise use a planned
  maintenance outage. The chart cannot infer expand/contract safety for arbitrary
  Django or ClickHouse migrations.
- **Gateway stop time.** The gateway's default stop time is now 85 s, not 45 s.
  Your own value stays: keep it at least the preStop wait, if there is one, plus
  `shutdown_timeout` plus 45 s.
- **Renamed values** keep working for two minors with a `DEPRECATED` line in
  the install notes; a removed one fails the render and names its
  replacement. A change that alters a StatefulSet or a PersistentVolumeClaim
  is marked as breaking (`feat(helm)!`) and ships with migration steps.
- **Release notes** carry a migrations callout when a release has one; the
  chart's changelog on Artifact Hub lists the chart's own changes first.
  Read both before upgrading.

```sh
NEW=X.Y.Z
# First prepare and verify this exact release as described in UPGRADING.md.
helm upgrade futureagi "$HOME/futureagi-release-$NEW/futureagi-$NEW.tgz" \
  --kube-context CONTEXT -n futureagi -f my-values.yaml --wait --timeout 20m
```

**Always pass your values file; never `--reuse-values` across versions.**
`--reuse-values` keeps the previous release's merged values, so new keys
and changed defaults in the new chart are silently dropped. Within one
version, or when you do not have the file, `--reset-then-reuse-values`
(Helm 3.14 or newer, Helm 4) takes the new chart's defaults and applies your
previous overrides over them. Helm 4 renamed `--atomic` to
`--rollback-on-failure`; neither is a database restore. Enable automatic
image/configuration rollback only after establishing that the exact migration
path permits it. The documented default leaves a failed rollout for diagnosis.

The bootstrap job (`<release>-bootstrap`) runs first (`pre-upgrade`) with the new image:
migrations, seeds, ClickHouse schema, CDC and schedules, all idempotent.
Only then are the Deployments rolled. Generated secrets are read back and
never regenerated, except keys that a rollback to an older chart removed (see
[Restoring API key secrets before a rollback](UPGRADING.md#restoring-api-key-secrets-before-a-rollback)).

After the Deployments roll, the post-upgrade job (`<release>-post-upgrade`,
for example `futureagi-post-upgrade`) runs as a Helm `post-upgrade` / Argo CD
`PostSync` hook (sync wave `1`) executing `python manage.py reconcile_oss_upgrade_data --phase post-rollout`
to encrypt legacy plaintext monitor delivery webhook URLs at rest (`enc:v1:`).
It also encrypts the stored API keys, which releases up to `v1.68` cannot
read. So the Job first waits until no backend, worker or collector pod of the
earlier release is left, terminating ones included, with or without `--wait`.
If one is still there 300 seconds before `bootstrap.activeDeadlineSeconds`,
because the new pods do not become ready for example, the Job changes nothing
and succeeds: keys and credentials keep working as they are, its log names what
it waited for, and the next upgrade encrypts them. To do it before, see
[Post-rollout credential backfill](UPGRADING.md#post-rollout-credential-backfill).
`bootstrap.waitForRollout=false` turns the wait off. Pass `--wait` all the same,
so that Helm reports a rollout that does not finish.

A failed bootstrap (`<release>-bootstrap`) stops the upgrade before any Deployment is rolled:
`kubectl -n futureagi logs job/futureagi-bootstrap` says why.
By contrast, a failed `<release>-post-upgrade` Job (for example, from a database
error or malformed `INTEGRATION_ENCRYPTION_KEY`) fails **after** updated
Deployments become ready (when run with `--wait`): `helm upgrade` exits with
`post-upgrade hooks failed` and marks the release `failed`. Under `--atomic`
(Helm 3) or `--rollback-on-failure` (Helm 4), images and manifests roll back,
**but rows from already-completed encryption batches stay encrypted**. To
recover safely, check `kubectl -n futureagi logs job/futureagi-post-upgrade`,
fix the key or database issue, and re-run `helm upgrade` (`before-hook-creation`
replaces the failed Job and `reconcile_oss_upgrade_data --phase post-rollout` is
idempotent). The chart's
Secret is written before the job (the job reads it), so a changed password or
key is already in place, and a pod that restarts meanwhile starts with it.
Inspect the failure before retrying or choosing recovery. Where the schema is
known to remain compatible, `helm rollback futureagi -n futureagi` puts back the
previous revision's Deployments and chart-managed Secret; it does not restore
external Secrets or database state. For GitOps, pause the owning controller and
follow [the recovery procedure](UPGRADING.md#failed-rollout-and-recovery) first.
A job still running after Helm's `--timeout` must finish before you retry: a new
run replaces it mid-way.
`bootstrap.activeDeadlineSeconds` (18 minutes) stops it before the
documented `--timeout 20m`.

**Rollback is image-only.** `helm rollback` never reverts the database
schema or encrypted data. Once `<release>-post-upgrade` encrypts legacy
monitor webhook URLs (`enc:v1:`), rolling back to `v1.67.0` or earlier leaves
those webhooks unreadable to the older release and monitor alerts fail silently
(rolling back to `v1.68.0` or later keeps reading `enc:v1:`). A rollback across
an incompatible migration or data encryption means restoring the pre-upgrade
backup, so take one before every minor upgrade.

Some bundled datastore settings cannot change after install: see
[Install-time settings](#install-time-settings).

### Secure network defaults

Releases from this one on change three defaults. Check them before upgrading:

- **`networkPolicy.enabled` is `true`.** The datastores, the LLM gateway (on
  a ClusterIP Service), serving and the code sandbox accept traffic only from
  this release's pods. A client in another namespace that called them
  directly (a bundled PostgreSQL or Redis used by another app, say) is
  refused: move it into the release or set `networkPolicy.enabled: false`.
  Clusters whose network plugin does not enforce NetworkPolicies are
  unaffected.
- **`ALLOWED_HOSTS` is never `*` by default.** Without a public API URL it is
  localhost, the in-cluster names and the pod's IP. A request with any other
  Host (a LoadBalancer IP with no `urls.api`, say) gets `400 Bad Request`:
  set `urls.api` or list the names in `config.allowedHosts`.
- **`CORS_ALLOWED_ORIGINS` is never every origin by default.** Without a
  public UI URL it is `http://localhost:3000` (and `https://localhost:3000`
  with `frontend.tls.enabled`) plus `config.extraCsrfOrigins`.

A production install on an external PostgreSQL without public URLs, or one
with public URLs and `*` in `config.allowedHosts` or
`config.corsAllowedOrigins`, now fails the render and says what to set.

### Moving to the first published chart

From an install made with a git checkout of this chart:

- **`ALLOWED_HOSTS` is derived.** With `config.allowedHosts` empty (the
  default) and a public API URL (`urls.api`, `gatewayApi.api.host` or
  `ingress.api.host`), it is no longer `*` but the API host, localhost, the
  in-cluster names of the backend and the pod's IP (`$(POD_IP)`, from a new
  `POD_IP` variable, for load balancers that health-check pods by IP). A
  request with any other Host gets `400 Bad Request`: add the other names
  your clients or proxies use to `config.allowedHosts` (wildcard `"*"` is
  refused when a public URL is configured).
- **`CORS_ALLOWED_ORIGINS` is derived.** With `config.corsAllowedOrigins`
  empty and a public UI URL, only the UI's origin (plus
  `config.extraCsrfOrigins`) may call the API with credentials, not every
  origin: list other browser origins explicitly in `config.corsAllowedOrigins`
  (wildcard `"*"` is refused when a public URL is configured).
- The bundled PostgreSQL and Redis restart once, onto images pinned by
  digest (`postgres:16.15-trixie`, `redis:7.4.11-alpine`); their data stays.
  MinIO keeps the same pinned image, but an `objectStorage.bundled.image.tag`
  of your own now runs that tag (the default tag's digest used to win over
  it).
- Longer grace periods: backend 90 s, workers 15 s more for their preStop,
  collector and gateway 45 s.
- Components with more than one replica are spread over zones and nodes
  (`topologySpread.preset: soft`).
- The LLM gateway uses Redis database 4 when it runs more than one replica:
  keep it free.
- **External Redis over TLS with a scaled gateway is refused.** The gateway
  has no Redis TLS, so with `redis.external.tls` it gets no shared state, and
  the render now fails when it runs more than one replica
  (`agentccGateway.replicas` above 1 or `agentccGateway.autoscaling.enabled`,
  as in the medium and large presets). Either set `AGENTCC_REDIS_ADDRESS`
  in `agentccGateway.extraEnv` to a Redis without TLS (and
  `AGENTCC_REDIS_PASSWORD` if it has one), or set
  `agentccGateway.redis.enabled=false` with `agentccGateway.replicas: 1` and
  autoscaling off.
- **Code executor confinement and node prerequisites (`codeExecutor.enabled=true`).**
  `<release>-code-executor` no longer runs with `privileged: true` (`uid/gid 65534`,
  read-only root, init-only `CAP_NET_ADMIN`, unprivileged user namespaces). By default
  (`codeExecutor.confinement: profiles`), the pod requests seccomp
  `localhostProfile: futureagi/fa-code-executor.json` and AppArmor
  `localhost/fa-code-executor`. Install `files/seccomp/fa-code-executor.json` under the
  kubelet seccomp directory (`/var/lib/kubelet/seccomp/futureagi/fa-code-executor.json`)
  and load `deploy/apparmor/fa-code-executor` (or `-abi3` on AppArmor 3.x) on every node
  before running `helm upgrade`, or set `codeExecutor.confinement=relaxed`
  (`Unconfined` seccomp and `unconfined` AppArmor while staying non-privileged). Ensure
  nodes permit unprivileged user namespaces (`kernel.apparmor_restrict_unprivileged_userns=1`
  is handled by the loaded `fa-code-executor` / `-relaxed` profile).
  The pod gets ready only when an evaluation can run in it and it has its token. Until then
  the old pod goes on serving, and `helm upgrade --wait` ends with a time-out.
- `secrets.eeLicenseKey` is deprecated in favour of `license.*`.

## Backup and restore

What to back up, and how:

| Data | Holds | Back it up with |
| --- | --- | --- |
| PostgreSQL | accounts, projects, datasets, evals, the CDC outbox | managed point-in-time recovery, CloudNativePG backups, or `pg_dump` |
| ClickHouse | traces, spans and analytics | `BACKUP DATABASE ... TO S3(...)` (25.3 or newer) or `clickhouse-backup`, including the `cold` volume |
| Object storage | uploads, datasets and exports | bucket versioning and replication |
| Temporal | workflow state and schedules | its own database; bundled Temporal: a volume snapshot |
| `<release>-secrets` (or your `secrets.existingSecret`) | `SECRET_KEY`, `INTEGRATION_ENCRYPTION_KEY`, ... | export it and keep it offline, next to the database backups |
| Redis | cache, locks, live updates | nothing: it is rebuilt |

Without `INTEGRATION_ENCRYPTION_KEY`, the integration credentials in a
restored database cannot be decrypted. Export it once:

```sh
kubectl -n futureagi get secret futureagi-secrets -o yaml > futureagi-secrets.backup.yaml
```

Restore using the tested procedure for your actual datastore operators,
snapshots and storage layout; see [failed rollout and recovery](UPGRADING.md#failed-rollout-and-recovery):

1. Pause the deployment owner in its source of truth and wait for active
   operations and bootstrap Jobs to finish. Stop all application writers and
   prevent reconciliation or autoscaling from recreating them during recovery.
2. Restore PostgreSQL, ClickHouse, object storage, Temporal persistence and
   application keys to a coordinated recovery point. A later ClickHouse backup
   is not automatically consistent with an earlier PostgreSQL backup.
3. Choose the application/chart revision compatible with the restored data.
   Preserve the original encryption key and externally managed Secrets. Set
   that revision and the complete values files in the deployment owner's
   desired state before resuming it; do not bypass GitOps with direct Helm.
4. Verify bootstrap and rollouts, sign in, open a retained trace/evaluation and
   download a retained file. With direct Helm or Flux, check Helm test results
   too; Argo does not run those Helm test hooks.

For bundled datastores, use a tested PersistentVolumeClaim backup/restore
process such as Velero or storage snapshots. Snapshot creation alone does not
prove application-consistent recovery.

With `fiCollector.persistence`, each collector pod keeps its dead-letter file at
`<pod name>/dead_letter.jsonl` on the claim, and every rollout leaves the
previous pod's directory behind. The collector image has no shell: mount the
claim in a short-lived pod (with a ReadWriteOnce claim, while the collector is
scaled to 0), replay each file as the
[collector README](../../../fi-collector/README.md#replaying-the-dead-letter-file)
describes, then delete that pod's directory. A full volume makes new dead-letter
writes fail, which `/metrics` counts.

## Observability

- **Logs.** `config.envType: production` (the default) writes JSON logs;
  `config.logLevel` sets the level. Every component logs to stdout.
- **Health.** The API answers `/health/`, fi-collector `/healthz` on its
  Service port 9464 (minimal `{"status":...}` unauthenticated; insert counters,
  limits and diagnostics require `Authorization: Bearer
  <FI_COLLECTOR_ADMIN_TOKEN>`), the gateway `/healthz`.
  `helm test` checks them all. The app's first-run setup screen
  (`/api/setup-checks/`) checks every datastore.
- **Metrics.** The chart has no ServiceMonitor yet. fi-collector serves
  Prometheus metrics at `/metrics` on port 9464 when authenticated with
  `Authorization: Bearer <FI_COLLECTOR_ADMIN_TOKEN>` (`401` when unset or
  mismatched). The API serves its eval backlog at `/metrics` when
  authenticated with `Authorization: Bearer <METRICS_AUTH_TOKEN>` (set it in
  `secrets.extra`; `401` when unset or mismatched), and `worker.metricsPort`
  exposes the workers' Temporal metrics. A sample dashboard for all three is
  [`backend-eval-workers.json`](../../grafana/dashboards/backend-eval-workers.json).
  The [metrics runbook](../../../docs/runbooks/platform-metrics.md) has scrape
  settings, alert rules and what to check when one fires.
  The LLM gateway serves Prometheus metrics at `/-/metrics`
  (with the admin token) when `agentccGateway.config.prometheus.enabled` is
  true. Watch the datastores and Temporal with their own exporters.
- **The platform's own traces.** `config.otel` exports them over
  OpenTelemetry; set the `OTEL_*` variables in `config.extraEnv`.
- **Errors.** Set `SENTRY_DSN` in `secrets.extra`.

## GitOps: Argo CD and Flux

Follow the [verified GitOps upgrade runbook](UPGRADING.md), including the
release review, backup and failed-rollout procedures. [`examples/gitops/`](examples/gitops)
contains a digest-pinned Argo CD OCI Application with an AppProject boundary,
and a Flux OCIRepository/HelmRelease with namespace-scoped reconciler RBAC.
These controller resources are applied by the platform operator, not by the chart.

- **Argo CD** uses a native OCI source with `path: .` and a verified digest in
  `targetRevision`. Verify the exact release-tag cosign identity before approving
  the digest in Git: Argo does not perform that signature check itself. Use
  existing Secrets, because `helm template` cannot preserve generated keys via
  `lookup`: without `secrets.existingSecret` (or `secrets.apiSecretPepper`) the
  chart refuses to render (see [API key pepper](#api-key-pepper-fi_api_secret_pepper)). Bootstrap is PreSync for external stores, or Sync wave -1 after
  bundled datastores in wave -2. Existing old pods are not quiesced by this ordering.
  Automatic pruning, self-heal and failed-sync retries are off in the example;
  never use selective sync to bypass bootstrap hooks.
- **Flux** pins `OCIRepository.spec.ref.digest` and verifies cosign against the
  exact release-tag identity before exposing the chart artifact. Its HelmRelease
  runs under the dedicated namespace-scoped reconciler and enables Helm tests.
  Install/upgrade remediation has zero retries and no last-failure remediation:
  a failed migration is not an instruction to uninstall or blindly roll back.

`hack/prepare-release.py` authenticates the chart and produces both controllers'
source fields. Replace digest and identity together in a reviewed change. Never
use a floating semver range, skip verification, or treat image rollback as data
restoration. Status must describe the current desired/observed digest and
operation, not a stale Ready condition.

**Controller acceptance scope.** CI installs pinned Argo CD 3.6.1 and Flux 2.10.0
controllers on separate disposable kind clusters, using four source-built product
images and bundled datastores. It checks digest immutability, missing-artifact and
wrong-key refusals (external verification for Argo, native verification for Flux),
failed bootstrap, explicit forward repair and reviewed image/configuration rollback.
Synthetic PostgreSQL/ClickHouse rows, an S3 object, migration inventory, application
keys and PVC identities must survive. A real Chromium login/profile check runs
after install, repair and rollback. The fixture uses test signing keys and the
same application source across synthetic chart versions: it does **not** qualify
arbitrary cross-version migrations, production-volume restore, optional serving or
code-executor, external-store operators, or the full trace/evaluation browser flows.
See [Testing](../../../TESTING.md#helm-gitops-controller-acceptance) to reproduce it.

## Security

- Every pod runs as a non-root user with `RuntimeDefault` seccomp, no
  privilege escalation and all capabilities dropped: the settings the Pod
  Security Admission `restricted` level asks for (with the code sandbox
  off; OpenShift: see [Enterprise](#enterprise)). The application
  pods have read-only root filesystems (writable emptyDirs for /tmp, logs and
  static files). Override per component with `podSecurityContext` and
  `containerSecurityContext`.
- The code sandbox (`codeExecutor.enabled`) runs with `privileged: false`,
  UID/GID `65534`, read-only root filesystem, init-only `NET_ADMIN`, and the
  seccomp/AppArmor profiles configured by `codeExecutor.confinement`. Pod Security
  Admission `baseline` and `restricted` namespaces still refuse it (`NET_ADMIN`
  and `allowPrivilegeEscalation: true` for init file capabilities). With the sandbox
  off, code evals are refused, including built-in code-backed evals (`is_json`,
  `equals`, `regex`, `bleu_score`, etc.): eval code never runs inside worker
  pods, and `codeExecutor.localFallback=true` without a sandbox is refused.
- `networkPolicy.enabled` (on by default) limits the datastores, gateway,
  serving and the sandbox to this release's pods, lets
  `networkPolicy.ingressFrom` (or anyone) reach the UI, API and collector,
  and blocks the sandbox from every private,
  link-local and metadata address. A component whose Service is a
  `LoadBalancer` or `NodePort` accepts any source on its Service ports, since
  its clients arrive from outside the cluster.
- `ALLOWED_HOSTS` and `CORS_ALLOWED_ORIGINS` are limited to your hosts, or
  to localhost while the install is port-forwarded, never `*` by default (see
  [Exposing it](#exposing-it)).
- Stored files are downloaded by plain object URLs, so the bucket lets
  anyone who can reach its endpoint read an object whose URL they know
  (never list or write). Keep that endpoint inside the network your users
  reach it from, and never publish the bundled bucket beyond an evaluation.
- reCAPTCHA (`config.recaptcha`) is off by default. On, it guards sign-up,
  login and token refresh for every host but localhost, and needs
  `secrets.extra.RECAPTCHA_SECRET_KEY` plus a frontend site key,
  `VITE_GOOGLE_SITE_KEY`, either built into the image or set in the frontend
  container's environment, which writes it to the runtime config at start
  (the published image has none built in): without both, every login is
  refused.
- No pod mounts a service account token, unless
  `serviceAccount.automountServiceAccountToken` is on (for a sidecar that
  needs one): then the backend, worker, UI, collector, gateway and serving
  pods do. The code sandbox never does.
- Supply chain: the chart is signed and attested ([Verify](#verify)), has
  no subcharts, and pins the Future AGI images and the bundled PostgreSQL,
  Redis and MinIO images by digest (the datastores on their default tags
  only).
- Deployment telemetry (`config.telemetry`) sends an instance id, the
  version, usage counts every 6 hours and content-free journey events, such
  as sign-ins, API key creation and one per request made with a sign-in, an
  API key, or an agent or MCP client header (including the route template,
  method, status, duration, auth method, a pseudonymous actor id, and
  organization and workspace ids). Recording an event starts a best-effort
  send; events not yet sent are retried every 60 seconds by default. Admin
  emails are not sent by default unless `config.telemetryShareAdminEmails:
  true` (`FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS=true`). It never sends
  traces, prompts or other content. HubSpot, Slack,
  PostHog and Sentry stay off unless you set their keys. `global.airgap`
  turns off the calls the platform makes on its own (telemetry, the license
  heartbeat, price-list and model downloads); with telemetry off, nothing is
  sent, not even a registration.

## Troubleshooting and support bundle

| Symptom | Look at |
| --- | --- |
| `helm install` fails at once with "fix these values" | the listed keys |
| `helm install` times out | `kubectl logs job/<release>-bootstrap`; let a running job finish before retrying; raise `--timeout` together with `bootstrap.activeDeadlineSeconds` (the first bootstrap migrates an empty database) |
| bootstrap: `... is not reachable after 600s` | the host and port in the values, NetworkPolicies, DNS, `global.proxy.noProxy` |
| bootstrap: `native tiered storage policy required` | the ClickHouse [storage policy](#clickhouse) |
| bootstrap: `Unknown command: 'bootstrap_install'` | the backend image predates this chart (every image published before this chart does): set `image.tag` to images built from the chart's checkout |
| bootstrap or fi-collector: certificate verify failed | `global.caBundle`, or `PGSSLROOTCERT` and the CA mount (see [PostgreSQL](#postgresql)) |
| `helm upgrade`: `... cannot change` (StatefulSet ...) | [Install-time settings](#install-time-settings) |
| Workers log `waiting for the database migrations` | the bootstrap job: `kubectl logs job/<release>-bootstrap` |
| UI loads but every call fails, or CORS errors | `urls.api` / the API host; `config.corsAllowedOrigins`; with port-forwards, forward the backend to localhost:8000 |
| API answers 400 Bad Request | `config.allowedHosts`: the Host header is not an allowed host |
| The load balancer marks the API or collector unhealthy (`no healthy upstream`, 502, 503) | its own health checks, which skip the readiness probes: GKE `gatewayApi.gke.healthChecks`, EKS the `alb.ingress.kubernetes.io/healthcheck-*` Service annotations ([Gateway API](#gateway-api-recommended)) |
| WebSockets drop, or long uploads fail after 15 to 60 s | [Timeouts and WebSockets](#timeouts-and-websockets) |
| Code evals, including built-in function evals such as `is_json`, fail with "Code executor unavailable: the code-executor service could not be reached" | The workers cannot reach `code-executor`. With `codeExecutor.enabled=false` (the default) there is none and every code eval fails closed (`codeExecutor.localFallback` is ignored and never falls back to worker pods). Set `codeExecutor.enabled=true` (non-privileged; prepare node seccomp/AppArmor profiles or set `codeExecutor.confinement=relaxed`, see [Security](#security) and [Upgrading](#upgrading)), then check `kubectl get pods` and the `code-executor` pod's logs |
| The `code-executor` pod runs and does not get ready, and `helm upgrade --wait` times out | `kubectl logs deploy/<release>-code-executor`: `sandbox_unavailable` names what the node refuses (see [Upgrading](#upgrading)); `CODE_EXECUTOR_API_TOKEN` in the line means that the Secret lacks that key ([Secrets](#secrets)). To upgrade without code evals, set `codeExecutor.enabled=false` |
| The first-run setup screen marks a service down | `kubectl get pods`, then that service's logs |
| Filters and widgets suggest no attributes, fi-collector logs `observed catalog replay failed` | the observed-attribute index and its `observed_catalog_writer` user (created by the bootstrap job unless `bootstrap.propertyCatalog=false`) |

When you ask for help, attach a support bundle. It collects the release's
status and values (with passwords, keys, tokens, proxy URLs and the logins
in any URL redacted), its workloads, events, logs and the setup checks, and
never reads a Secret:

```sh
curl -fsSLO https://github.com/future-agi/future-agi/releases/download/v$VERSION/support-bundle.sh
bash support-bundle.sh -n futureagi -r futureagi   # writes futureagi-support-<release>-<time>.tar.gz
```

From a git checkout, run `deploy/helm/futureagi/hack/support-bundle.sh` with
the same options (`--help` lists them).

Open an issue at <https://github.com/future-agi/future-agi/issues>, or ask
on Discord.

## Developing from a git checkout

The chart lives in `deploy/helm/futureagi`. Install from the checkout with
the path in place of the OCI reference, and images built from the same
branch:

```sh
helm install futureagi deploy/helm/futureagi -n futureagi --create-namespace \
  -f deploy/helm/futureagi/examples/bundled.yaml \
  --set image.registry=<your registry> --set image.tag=<your tag> --timeout 20m
```

```sh
deploy/helm/futureagi/hack/check.sh             # lint, template, kubeconform, invariants, docs and schema
python3 deploy/helm/futureagi/hack/values_docs.py  # after editing values.yaml
TAG=local deploy/helm/futureagi/hack/kind-smoke.sh # install, check, upgrade and roll back on kind
deploy/helm/futureagi/hack/package.sh --no-digests --destination dist   # the release package, without digests
deploy/helm/futureagi/hack/list-images.sh -- -f my-values.yaml           # every image those values pull
```

Document every new key in `values.yaml` with a `# -- ` comment on the line
above it, naming the environment variable it sets in brackets;
`values_docs.py` regenerates `values.schema.json` and the table below, and
`check.sh` (run by `.github/workflows/helm-ci.yml` with Helm 3 and Helm 4,
on the source and on the packaged chart) fails when they are stale. Keep
existing keys working: a rename gets a shim and a `DEPRECATED` note.
Scope chart commits as `(helm)`, e.g. `fix(helm): ...`, so they lead the
chart's changelog.

## Values

Every key, generated from `values.yaml` by `hack/values_docs.py`.
Bracketed names are the environment variables a key sets;
the [configuration reference](https://docs.futureagi.com/docs/self-hosting/configuration/reference) explains each one.

<!-- values-table:start -->
| Key | Default | Description |
| --- | --- | --- |
| `nameOverride` | `""` | Override the chart name used in resource names. |
| `fullnameOverride` | `""` | Override the resource name prefix. Default: the release name, plus "-futureagi" unless the release name already contains it. |
| `global.imageRegistry` | `""` | Registry that replaces every image's own, Future AGI and third-party alike (docker.io, and ghcr.io for the bundled MinIO): a mirror holding every image `hack/list-images.sh` lists, e.g. `registry.example.com/futureagi-mirror`. Not a pull-through cache of one upstream: for Docker Hub alone set `image.registry` and each Docker Hub `<datastore>.bundled.image.registry` to it instead, and leave `objectStorage.bundled.image.registry` on ghcr.io (or a ghcr.io cache). Empty keeps each image's own registry. |
| `global.imagePullSecrets` | `[]` | Pull secrets added to every pod, e.g. `[{name: regcred}]`. |
| `global.storageClass` | `""` | StorageClass of every PersistentVolumeClaim the chart creates. Empty uses the cluster default. Install-time only for the bundled datastores (see "Install-time settings" in README.md). |
| `global.airgap` | `false` | Air-gapped install: turns off the platform's own calls to the internet. Turns telemetry off [FUTURE_AGI_TELEMETRY_DISABLED=true] (nothing is sent, not even a registration), the license heartbeat off unless `license.heartbeat` is `true` [FUTURE_AGI_ENTERPRISE_HEARTBEAT_DISABLED=true], sets [LITELLM_LOCAL_MODEL_COST_MAP=True] on the Python pods and serving, and [HF_HUB_OFFLINE=1, TRANSFORMERS_OFFLINE=1] on serving, whose models must then be pre-seeded on `serving.persistence` (examples/airgap.yaml). Mirror the images first (`hack/list-images.sh`) and set `global.imageRegistry` and `global.imagePullSecrets`. |
| `global.proxy.httpProxy` | `""` | [HTTP_PROXY, http_proxy] e.g. `http://proxy.example.com:3128`. Empty: no proxy. |
| `global.proxy.httpsProxy` | `""` | [HTTPS_PROXY, https_proxy] e.g. `http://proxy.example.com:3128`. Empty: no proxy. |
| `global.proxy.existingSecret` | `""` | Secret holding proxy URLs (`httpProxy` and/or `httpsProxy` keys), referenced via `secretKeyRef` on outbound workloads instead of plaintext pod env values. |
| `global.proxy.noProxy` | `""` | [NO_PROXY, no_proxy] extra hosts, domains or CIDRs that bypass the proxy, comma-separated. The chart always adds localhost, 127.0.0.1, the release's Services, `.<namespace>`, `.svc`, `.cluster.local` and the PostgreSQL, ClickHouse, Redis and Temporal hosts; add an external object-storage endpoint here when it is reachable without the proxy (MinIO in your network, an S3 VPC endpoint). Object storage requests match against the host they go to: with `objectStorage.external.endpoint` empty (AWS S3), that is `<bucket>.s3.<region>.amazonaws.com`, so list `.s3.<region>.amazonaws.com`, not `s3.amazonaws.com`. Set only with `httpProxy` or `httpsProxy`. |
| `global.caBundle.configMap` | `""` | ConfigMap holding the PEM bundle. Use `configMap` or `secret`, not both. |
| `global.caBundle.secret` | `""` | Secret holding the PEM bundle. |
| `global.caBundle.key` | `"ca.crt"` | Key of the PEM bundle in the ConfigMap or Secret. It must contain every CA the pods need, public roots included when the pods also reach the internet: it replaces the image's trust store [SSL_CERT_FILE, REQUESTS_CA_BUNDLE, CURL_CA_BUNDLE, NODE_EXTRA_CA_CERTS; PGSSLROOTCERT when `postgres.external.sslMode` is verify-ca or verify-full]. |
| `global.compatibility.openshift.adaptSecurityContext` | `"auto"` | `auto`: on OpenShift (the security.openshift.io/v1 API exists) leave runAsUser, runAsGroup, fsGroup and seccompProfile out of every pod and container security context, so the restricted-v2 SCC assigns them. `force`: always. `disabled`: never. |
| `image.registry` | `"docker.io"` | Registry of the Future AGI images. |
| `image.tag` | `""` | Tag of every Future AGI image (backend, workers, frontend, fi-collector, agentcc-gateway, serving, code-executor). Empty uses the chart's appVersion. A component's own `image.tag` wins. |
| `image.pullPolicy` | `"IfNotPresent"` | Pull policy of every image unless a component sets its own. |
| `image.pinDigests` | `true` | Pin each Future AGI image to the digest in `image.digests`, but only while its tag is the chart's appVersion and its repository path the published one: `--set image.tag=...` or another repository path runs that image by tag. Another registry (`image.registry`, `global.imageRegistry`) keeps the digest, which suits a mirror that copies the images with `crane copy` or `oras copy -r` (they keep the digests). Set `false` for a mirror that re-pushes images, or for your own build under the same repository path (or give that component its own `image.digest`): the published digest does not exist there and the pull fails. The bundled PostgreSQL, Redis and MinIO images are pinned the same way, on their default tags only. |
| `image.digests` | `{}` | Digests (`sha256:...`) of the release's images, by component: backend (also the workers and the bootstrap job), frontend, fiCollector, agentccGateway, serving, codeExecutor. Empty in git; the published chart carries the digests of its own release. A component's own `image.digest` wins. |
| `urls.app` | `""` | Public URL of the UI, e.g. `https://futureagi.example.com` [FRONTEND_URL, APP_URL, EXTRA_CSRF_ORIGINS]. Invite and password-reset links and app emails point here, with its scheme. Empty: derived from `ingress.app.host` with `ingress.enabled`, else from `gatewayApi.app.host` with `gatewayApi.enabled` (https unless `gatewayApi.tls` is false), else `http://localhost:3000`. |
| `urls.api` | `""` | Public URL of the API, e.g. `https://api.futureagi.example.com` [BASE_URL, and the UI's VITE_HOST_API]. Empty: derived from `ingress.api.host` with `ingress.enabled`, else from `gatewayApi.api.host` with `gatewayApi.enabled`, else `http://localhost:8000`. |
| `urls.gateway` | `""` | [AGENTCC_GATEWAY_PUBLIC_URL] Public HTTPS base URL shown in the dashboard's gateway configuration, e.g. `https://gateway.example.com`. Empty: the backend's default URL (http://localhost:8090). |
| `urls.otlp` | `""` | [FI_COLLECTOR_PUBLIC_URL] Public OTLP/HTTP base URL of fi-collector, e.g. `https://otlp.example.com`: what SDKs outside the cluster set as FI_TRACES_URL (their FI_BASE_URL is `urls.api`), shown in the install notes, the in-app SDK snippet and the setup screen. Set it when the collector is exposed another way (e.g. `fiCollector.service.type=LoadBalancer`). Empty: derived from `ingress.otlp` with `ingress.enabled`, else from `gatewayApi.otlp` with `gatewayApi.enabled`, else `http://localhost:4318` (the port-forward in the install notes). |
| `urls.objects` | `""` | Public URL browsers download stored files from [MINIO_URL]; used when `objectStorage.backend` is `minio`. Empty: derived from `ingress.objects.host` with `ingress.enabled`, else the external endpoint, else `http://localhost:<objectStorage.bundled.service.downloadPort>` (9005). |
| `config.envType` | `"production"` | [ENV_TYPE] `production`: JSON logs, DEBUG off, refuses published default secrets. `local`: colored console logs. |
| `config.logLevel` | `"INFO"` | [LOG_LEVEL] of the backend, workers and bootstrap job. |
| `config.allowedHosts` | `""` | [ALLOWED_HOSTS], comma-separated. `*` accepts any Host header. A list also gets localhost and the in-cluster service names, which the probes and the workers use, and the pod's own IP (`$(POD_IP)`), which load balancers that health-check pods directly send as the Host. Empty: those names plus the API host (`urls.api`, `gatewayApi.api.host` or `ingress.api.host`, else localhost), never `*`. |
| `config.corsAllowedOrigins` | `""` | [CORS_ALLOWED_ORIGINS] browser origins allowed to call the API with credentials, comma-separated. `*`: every origin. Empty: the UI's origin (`urls.app`, `gatewayApi.app.host` or `ingress.app.host`, else the port-forwarded `http://localhost:3000`, and `https://localhost:3000` too with `frontend.tls.enabled`) plus `extraCsrfOrigins`, never every origin. |
| `config.extraCsrfOrigins` | `""` | [EXTRA_CSRF_ORIGINS] in addition to the UI URL, comma-separated. |
| `config.telemetry` | `false` | Opt-in deployment telemetry (default `false`): when `true` (and not air-gapped), sets FUTURE_AGI_ANALYTICS=true and FUTURE_AGI_TELEMETRY_DISABLED=false to send an instance id, the version, usage counts every 6 hours and content-free journey events, such as sign-ins, API key creation and one per request made with a sign-in, an API key, or an agent or MCP client header (including the route template, method, status, duration, auth method, and pseudonymous actor, organization and workspace ids); recording an event starts a best-effort send, and events not yet sent are retried every 60 seconds by default. Admin emails are not sent by default unless `config.telemetryShareAdminEmails: true` (`FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS=true`). Never traces, prompts or other content. `false` sets FUTURE_AGI_TELEMETRY_DISABLED=true: no telemetry registration, heartbeats or journey events are sent. The telemetry opt-outs do not cover licensing: using a managed model (Turing, Falcon AI or Protect) sends the instance id and version, plus a hash of the license key when one is set, for license activation, and an install with an Enterprise license key sends a daily license heartbeat with its instance id, license id, version, deployment type and usage counts unless `license.heartbeat: false` or `global.airgap` turns it off. |
| `config.telemetryShareAdminEmails` | `false` | [FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS] opt-in: `true` adds owner/admin/staff emails and domains (`users[]`) to deployment telemetry registration (off by default). |
| `config.recaptcha` | `false` | [RECAPTCHA_ENABLED] reCAPTCHA on sign-up, login and token refresh, for every Host but localhost. Needs `secrets.extra.RECAPTCHA_SECRET_KEY` (without it every such login is refused) and a frontend site key, VITE_GOOGLE_SITE_KEY, built into the image or set in the frontend container environment (the published image has none built in, so without one its logins fail). |
| `config.otel` | `false` | [OTEL_ENABLED] export the platform's own traces over OpenTelemetry (configure OTEL_* in `config.extraEnv`). |
| `config.usageEvents` | `false` | [USAGE_EVENTS_ENABLED] billing usage events on the Redis stream usage:events, from the backend, workers and fi-collector. Only for installs that run the usage consumer (Future AGI Cloud): anywhere else nothing drains the stream and it fills Redis. Also points the gateway at the backend's Redis for usage pauses and free limits [AGENTCC_QUOTA_REDIS_URL]. A variable that an own REDIS_URL refers to reaches the gateway only from the extraEnv of config, backend or worker; give one from another source to agentccGateway as well, or the gateway stops at its start. |
| `config.cdcMode` | `"outbox"` | [FI_CDC_MODE] Postgres to ClickHouse change data capture. `outbox`: triggers plus a drain in the Temporal workers (no PeerDB). `off` removes it (Observe views then miss relational data). |
| `config.hostedSandboxMaxConcurrent` | `80` | [ALK_HOSTED_SANDBOX_MAX_CONCURRENT] platform-wide concurrent hosted sandbox limit across all backend and worker pods (backed by shared Redis leases). `0` disables the cap. |
| `config.adminEnabled` | `false` | [ADMIN_ENABLED] Django `/admin/` support portal. Off by default (`false`) so admin paths answer 404 until enabled; keep `false` while preparing `adminRequire2fa`. |
| `config.adminRequire2fa` | `true` | [ADMIN_REQUIRE_2FA] require a confirmed authenticator-app code after password sign-in on Django `/admin/`. |
| `config.agentEngineChat` | `"python"` | [AGENT_ENGINE_CHAT] chat loop profile. `python` preserves the legacy loop; changes need a rolling restart. |
| `config.agentEngineEval` | `"python"` | [AGENT_ENGINE_EVAL] evaluation loop profile. `python` preserves the legacy loop; changes need a rolling restart. |
| `config.agentEngineOrgs` | `""` | [AGENT_ENGINE_ORGS] optional organization profiles, for example `<org uuid>=omega,<org uuid>:eval=python_v2`; an entry with a typing error puts its organization on `python`. |
| `config.agentEngineSecondLook` | `false` | [AGENT_ENGINE_SECOND_LOOK] enable the optional Omega judge second look. It is off by default and applies only to Omega judges. |
| `config.omegaEngineNode` | `""` | [OMEGA_ENGINE_NODE] Node executable used by the Omega engine. Empty keeps Omega unavailable and resolves to `python_v2`. |
| `config.omegaEngineBundle` | `""` | [OMEGA_ENGINE_BUNDLE] Omega engine bundle path. Empty keeps Omega unavailable and resolves to `python_v2`. |
| `config.omegaEngineMemory` | `false` | [OMEGA_ENGINE_MEMORY] let Omega rank chat memories in a second Node process, for `omega` only. Off by default: they are ranked by their words in Python, which finds more. |
| `config.omegaEeInternalUrl` | `""` | [OMEGA_EE_INTERNAL_URL] internal HTTP(S) base URL of Omega EE for workspace deployment ownership verification. Empty leaves ownership checks unconfigured (503 fail-closed unless `omega.gateway.ee.url`, `OMEGA_REMOTE_BASE_URL`, or `config.extraEnv` sets one). |
| `config.email.mailgunSenderDomain` | `""` | [MAILGUN_SENDER_DOMAIN]. Email stays off until `secrets.mailgunApiKey` is set too; invites then return a link to share yourself. |
| `config.email.fromEmail` | `""` | [DEFAULT_FROM_EMAIL] sender of every app email (invites, password resets). Empty: `Future AGI <noreply@<mailgunSenderDomain>>`. |
| `config.email.replyTo` | `""` | [DEFAULT_REPLY_TO_EMAIL] Reply-To of app emails. Empty: no Reply-To header, so replies go to the sender. |
| `config.email.serverEmail` | `""` | [SERVER_EMAIL] sender of error emails. |
| `config.email.existingSecret` | `""` | Existing Secret with the Mailgun API key [MAILGUN_API_KEY] (wins over `secrets.mailgunApiKey`). |
| `config.email.existingSecretKey` | `"MAILGUN_API_KEY"` | Key of the Mailgun API key in `existingSecret`. |
| `config.extraEnv` | `{}` | Extra environment variables for the backend, workers and bootstrap job, as `NAME: value`. Every supported key: https://docs.futureagi.com/docs/self-hosting/configuration/reference (rows marked H). |
| `config.extraEnvFrom` | `[]` | Extra `envFrom` sources for the backend, workers and bootstrap job, e.g. `[{secretRef: {name: my-env}}]`. |
| `secrets.existingSecret` | `""` | Existing Secret with the application keys: SECRET_KEY, INTEGRATION_ENCRYPTION_KEY, AGENTCC_INTERNAL_API_KEY, AGENTCC_ADMIN_TOKEN, PROPERTY_CATALOG_API_PASSWORD, PROPERTY_CATALOG_CONSUMER_PASSWORD, AGENTCC_WEBHOOK_SECRET (unless agentccWebhookSecret is set) and GATEWAY_POOL_MASTER_KEY (unless gatewayPoolMasterKey is set). When agentccConnectors.enabled is true it must also contain AGENTCC_MCP_STATE_KEYS (at least 32 bytes). Empty: generated. Required with Argo CD, which cannot lookup the generated Secret. |
| `secrets.llm.existingSecret` | `""` | Existing Secret with any of OPENAI_API_KEY, ANTHROPIC_API_KEY, GOOGLE_API_KEY, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY (missing keys are fine). Overrides the values below. |
| `secrets.llm.openaiApiKey` | `""` | [OPENAI_API_KEY] server-wide key for built-in evals and the gateway. Workspaces can also add their own in the UI. |
| `secrets.llm.anthropicApiKey` | `""` | [ANTHROPIC_API_KEY] |
| `secrets.llm.googleApiKey` | `""` | [GOOGLE_API_KEY] Gemini (Google AI Studio); the gateway gets it as GEMINI_API_KEY. |
| `secrets.llm.awsAccessKeyId` | `""` | [AWS_ACCESS_KEY_ID] AWS Bedrock. |
| `secrets.llm.awsSecretAccessKey` | `""` | [AWS_SECRET_ACCESS_KEY] AWS Bedrock. |
| `secrets.llm.awsRegion` | `"us-east-1"` | [AWS_REGION] AWS Bedrock region (not secret). |
| `secrets.eeLicenseKey` | `""` | Deprecated: use `license.key` or `license.existingSecret`. [EE_LICENSE_KEY] Enterprise Edition license, still honoured when `license.*` is empty. |
| `secrets.mailgunApiKey` | `""` | [MAILGUN_API_KEY] turns email on, with `config.email`. `config.email.existingSecret` wins. |
| `secrets.agentccWebhookSecret` | `""` | [AGENTCC_WEBHOOK_SECRET] shared secret the gateway sends its request logs to the backend with. Empty: read from `existingSecret` when that is set, else generated. |
| `secrets.gatewayPoolMasterKey` | `""` | [GATEWAY_POOL_MASTER_KEY] encryption key for the gateway's Connected Accounts vault (32 random bytes, URL-safe base64). Empty: read from `existingSecret` when that is set, else generated. |
| `secrets.apiSecretPepper` | `""` | [FI_API_SECRET_PEPPER] server-side HMAC-SHA256 pepper (at least 32 characters) shared by Django and `fi-collector` to hash and verify `OrgApiKey` secrets; once API keys exist it must never change. Empty: read from `existingSecret` (optional on upgrade) when that is set, else generated once and read back with `lookup` on every upgrade. A render without cluster access (`helm template`, Argo CD, `--dry-run=client`) cannot read it back, so it refuses to render with neither this nor `existingSecret` set instead of generating a new pepper every time. |
| `secrets.apiSecretPeppersRetired` | `""` | [FI_API_SECRET_PEPPERS_RETIRED] comma-separated retired `FI_API_SECRET_PEPPER` values still accepted while rotating peppers. Empty: read from `existingSecret` (optional) when that is set, else empty. |
| `secrets.omegaEeInternalToken` | `""` | [OMEGA_EE_INTERNAL_TOKEN] shared service token authenticating internal ownership verification requests with Omega EE. Empty leaves service authentication unconfigured. |
| `secrets.omegaOsApiKey` | `""` | [OMEGA_OS_API_KEY] operator API key authenticating connector-trigger dispatch requests to Omega EE (takes precedence over OMEGA_EE_INTERNAL_TOKEN when set). Empty leaves it unset. |
| `secrets.omegaTriggerAssertionSecret` | `""` | [OMEGA_TRIGGER_ASSERTION_SECRET] dedicated HMAC-SHA256 signing secret for X-Omega-Tenant-Assertion headers on operator-authenticated connector-trigger dispatch requests to Omega EE. Empty falls back to the configured operator token. |
| `secrets.extra` | `{}` | Any other secret environment variables for the backend, workers and bootstrap job, as `NAME: value` (e.g. SENTRY_DSN, DAYTONA_API_KEY). Stored in <fullname>-secrets. |
| `edition` | `"oss"` | `oss` or `ee`. `ee` requires a license (`license.key` or `license.existingSecret`) and shows the license and SSO settings in the install notes. It never changes the image. |
| `license.key` | `""` | [EE_LICENSE_KEY] Enterprise license key, stored in <fullname>-secrets. Prefer `existingSecret`. Setting a license also turns on the Enterprise apps, whose migrations the bootstrap job runs. |
| `license.existingSecret` | `""` | Existing Secret with the license key (wins over `key`). The backend, the workers and the bootstrap job read it. |
| `license.existingSecretKey` | `"EE_LICENSE_KEY"` | Key of the license in `existingSecret`. |
| `license.url` | `""` | [FUTURE_AGI_LICENSE_URL] license activation and heartbeat server. Empty: the application default (Future AGI's license service). |
| `license.heartbeat` | `null` | License heartbeat [FUTURE_AGI_ENTERPRISE_HEARTBEAT_DISABLED, inverted]. Empty (null): on, off with `global.airgap`. `true` or `false` wins. |
| `license.publicKey` | `""` | [EE_LICENSE_PUBLIC_KEY] PEM public key that verifies the license. Honoured only by images without a built-in license key (pre-GA builds); leave empty unless Future AGI gave you one. |
| `license.clockSkewSeconds` | `300` | [EE_LICENSE_CLOCK_SKEW_SECONDS] tolerance when checking the license's validity window; set only while a license is configured. |
| `auth.google.clientId` | `""` | [AUTH0_CLIENT_ID] OAuth client ID of a Google Cloud "Web application" client (the app names Google's settings AUTH0_*). |
| `auth.google.clientSecret` | `""` | [AUTH0_CLIENT_SECRET] stored in <fullname>-secrets. Prefer `existingSecret`. |
| `auth.google.existingSecret` | `""` | Existing Secret with the client ID and secret (wins over the values above). |
| `auth.google.clientIdKey` | `"AUTH0_CLIENT_ID"` | Key of the client ID in `existingSecret`. |
| `auth.google.clientSecretKey` | `"AUTH0_CLIENT_SECRET"` | Key of the client secret in `existingSecret`. |
| `auth.github.clientId` | `""` | [GITHUB_CLIENT_ID] of a GitHub OAuth app. |
| `auth.github.clientSecret` | `""` | [GITHUB_CLIENT_SECRET] stored in <fullname>-secrets. Prefer `existingSecret`. |
| `auth.github.existingSecret` | `""` | Existing Secret with the client ID and secret (wins over the values above). |
| `auth.github.clientIdKey` | `"GITHUB_CLIENT_ID"` | Key of the client ID in `existingSecret`. |
| `auth.github.clientSecretKey` | `"GITHUB_CLIENT_SECRET"` | Key of the client secret in `existingSecret`. |
| `auth.microsoft.clientId` | `""` | [MICROSOFT_CLIENT_ID] of a Microsoft Entra app registration (multi-tenant: the app signs in through the `common` endpoint). |
| `auth.microsoft.clientSecret` | `""` | [MICROSOFT_CLIENT_SECRET] stored in <fullname>-secrets. Prefer `existingSecret`. |
| `auth.microsoft.existingSecret` | `""` | Existing Secret with the client ID and secret (wins over the values above). |
| `auth.microsoft.clientIdKey` | `"MICROSOFT_CLIENT_ID"` | Key of the client ID in `existingSecret`. |
| `auth.microsoft.clientSecretKey` | `"MICROSOFT_CLIENT_SECRET"` | Key of the client secret in `existingSecret`. |
| `externalSecrets.enabled` | `false` | Render the ExternalSecrets below (needs the External Secrets Operator and its CRDs). |
| `externalSecrets.apiVersion` | `"external-secrets.io/v1"` | API version of the ExternalSecret objects. |
| `externalSecrets.secretStoreRef` | `{"name": "", "kind": "ClusterSecretStore"}` | SecretStore or ClusterSecretStore every ExternalSecret reads from, e.g. `{name: vault, kind: ClusterSecretStore}`. An entry's own `secretStoreRef` wins. |
| `externalSecrets.refreshInterval` | `"1h"` | How often the operator re-reads the store. |
| `externalSecrets.secrets` | `{}` | One ExternalSecret per entry, as `<group>: {data: {<SECRET_KEY>: {key, property}}, dataFrom: [...], secretStoreRef: {...}}`. Groups and the Secret each creates: `app` (secrets.existingSecret), `llm` (secrets.llm.existingSecret), `license` (license.existingSecret), `email` (config.email.existingSecret), `google`, `github`, `microsoft` (auth.*.existingSecret), `admin` (bootstrap.admin.existingSecret), `postgres`, `clickhouse`, `redis`, `objectStorage` (<store>.existingSecret). That existingSecret value must be set. See examples/external-secrets.yaml. |
| `reloader.enabled` | `false` | Add `reloader.annotations` to every Future AGI Deployment (needs Stakater Reloader, or a tool that reads the same annotations). |
| `reloader.annotations` | `{"reloader.stakater.com/auto": "true"}` | Annotations added to the Deployments' metadata. |
| `postgres.mode` | `"external"` | `external` or `bundled`. |
| `postgres.database` | `"futureagi"` | [PG_DB] database name. |
| `postgres.user` | `"futureagi"` | [PG_USER] |
| `postgres.password` | `""` | [PG_PASSWORD]. External: required unless `existingSecret`. Bundled: empty generates one. |
| `postgres.existingSecret` | `""` | Existing Secret holding the password. |
| `postgres.existingSecretPasswordKey` | `"password"` | Key of the password in `existingSecret`. |
| `postgres.external.host` | `""` | [PG_HOST] PostgreSQL 16 server (11 or newer works), reached directly: the outbox CDC holds a session advisory lock and migrations set session options. Put a pooler in `postgres.pooler`, not here. |
| `postgres.external.port` | `5432` | [PG_PORT] |
| `postgres.external.sslMode` | `"prefer"` | [PGSSLMODE] disable, allow, prefer, require, verify-ca or verify-full. verify-ca and verify-full need the server's CA: mount it with `backend`, `worker`, `bootstrap` and `fiCollector` `extraVolumes`/`extraVolumeMounts`, and point PGSSLROOTCERT at it in `config.extraEnv` and `fiCollector.extraEnv`. |
| `postgres.pooler.enabled` | `false` | Send the backend's and workers' Django connections through a transaction-mode pooler such as PgBouncer [PGBOUNCER_HOST, PGBOUNCER_PORT], for many API and worker pods. `PG_HOST` stays the direct server (outbox CDC, migrations), and the bootstrap job always connects directly [PG_DIRECT_HOST]. PgBouncer settings the app needs: `pool_mode = transaction`, `server_reset_query_always = 1`, `ignore_startup_parameters = extra_float_digits,search_path`. |
| `postgres.pooler.host` | `""` | [PGBOUNCER_HOST] host of the pooler. |
| `postgres.pooler.port` | `6432` | [PGBOUNCER_PORT] port of the pooler. |
| `postgres.readReplica.enabled` | `false` | Register a read replica (or a pooler in front of one) for the backend and workers [PGBOUNCER_READ_HOST, PGBOUNCER_READ_PORT, PG_READ_DB]. Only the models and features in `optIn` read from it; everything else stays on the primary. |
| `postgres.readReplica.host` | `""` | [PGBOUNCER_READ_HOST] host of the replica, or of its pooler. Same user and password as the primary. |
| `postgres.readReplica.port` | `5432` | [PGBOUNCER_READ_PORT] |
| `postgres.readReplica.database` | `""` | [PG_READ_DB] database on the replica. Empty: `postgres.database`. |
| `postgres.readReplica.optIn` | `[]` | [READ_REPLICA_OPT_IN] `feature:` keys and model class names routed to the replica. Empty: nothing reads from it. A model name sends every ordinary read of that model there, so list only models whose read-after-write paths read the primary; the chart README's "Read replica" section has the tested list. |
| `postgres.bundled.image.registry` | `"docker.io"` | Registry of the bundled PostgreSQL image. |
| `postgres.bundled.image.repository` | `"library/postgres"` | Repository of the bundled PostgreSQL image. Debian-based, like the compose setups, so data directories are interchangeable. |
| `postgres.bundled.image.tag` | `"16.15-trixie"` | Tag of the bundled PostgreSQL image: an exact 16.x release on Debian (the compose setups run `postgres:16`, also Debian). |
| `postgres.bundled.image.digest` | `""` | Digest pinned after the tag; wins over the chart's own pin. Empty: the default tag above runs pinned to the digest the chart was tested with (while `image.pinDigests` is on), and any other tag or repository runs by tag. |
| `postgres.bundled.parameters` | `{"max_connections": "300", "shared_buffers": "256MB"}` | Server settings passed as `-c name=value`; changing one restarts the bundled PostgreSQL. `idle_in_transaction_session_timeout` is 60s without being listed: the bootstrap job sets it on the database, which needs no restart. Set it here to choose your own value (`0`: no limit). |
| `postgres.bundled.persistence.size` | `"20Gi"` | Size of the data volume. Install-time only (see "Install-time settings" in README.md). |
| `postgres.bundled.persistence.storageClass` | `""` | StorageClass of the data volume. Empty: `global.storageClass`, else the cluster default. Install-time only. |
| `postgres.bundled.resources` | see values.yaml | Resources of the bundled PostgreSQL. |
| `postgres.bundled.nodeSelector` | `{}` | Node selector of the bundled PostgreSQL. Empty: the top-level `nodeSelector`. |
| `postgres.bundled.tolerations` | `[]` | Tolerations of the bundled PostgreSQL. Empty: the top-level `tolerations`. |
| `postgres.bundled.affinity` | `{}` | Affinity of the bundled PostgreSQL. Empty: the top-level `affinity`. |
| `postgres.bundled.podSecurityContext` | `{}` | Pod securityContext merged over the chart's (runAsNonRoot, the image's user and group, fsGroup, RuntimeDefault seccomp). `global.compatibility.openshift.adaptSecurityContext` drops the fixed IDs. |
| `postgres.bundled.containerSecurityContext` | `{}` | Container securityContext merged over the chart's (no privilege escalation, all capabilities dropped). |
| `clickhouse.mode` | `"external"` | `external` or `bundled`. ClickHouse 25.3 or newer. |
| `clickhouse.database` | `"default"` | [CH_DATABASE, CH25_DATABASE] database of traces and analytics. |
| `clickhouse.user` | `"default"` | [CH_USERNAME] the app's ClickHouse user, also used by the bootstrap job. External: besides read and write access to the database, it needs SELECT on `system.storage_policies` and `spans`, SHOW COLUMNS and CREATE TABLE on the database and ALTER ADD COLUMN on `spans`, `model_hub_dataset`, `model_hub_score` and `simulate_agent_version`, and with a password SELECT on `traces`, `end_users` and `trace_sessions`; a fresh install, or a changed user or password, needs more (statements in the ClickHouse section of this README). The bootstrap also creates the observed-attribute index (CREATE DATABASE, CREATE USER, GRANT) unless `bootstrap.propertyCatalog` is false. Bundled: `default`, the bundled server's only user. |
| `clickhouse.password` | `""` | [CH_PASSWORD]. External: may be empty. Bundled: empty generates one. |
| `clickhouse.existingSecret` | `""` | Existing Secret holding the password. |
| `clickhouse.existingSecretPasswordKey` | `"password"` | Key of the password in `existingSecret`. |
| `clickhouse.propertyCatalogDatabase` | `"property_catalog"` | [PROPERTY_CATALOG_DATABASE] database of the observed-attribute index; must differ from `database`. |
| `clickhouse.external.host` | `""` | [CH_HOST] ClickHouse host. Plain HTTP and native protocol: the schema installer and fi-collector do not speak TLS to ClickHouse. |
| `clickhouse.external.httpPort` | `8123` | [CH_HTTP_PORT] |
| `clickhouse.external.nativePort` | `9000` | [CH_PORT] native protocol port. |
| `clickhouse.bundled.image.registry` | `"docker.io"` | Registry of the bundled ClickHouse image. |
| `clickhouse.bundled.image.repository` | `"clickhouse/clickhouse-server"` | Repository of the bundled ClickHouse image. |
| `clickhouse.bundled.image.tag` | `"25.3-alpine"` | Tag of the bundled ClickHouse image. 25.3 is the floor for the v2 spans schema. |
| `clickhouse.bundled.image.digest` | `""` | Optional digest (`sha256:...`) pinned after the tag. |
| `clickhouse.bundled.lowMemory` | `true` | Small caches and merge pools and no system log tables (deploy/standalone/clickhouse), as in the Standalone install. Turn off on nodes with 8 GiB or more for ClickHouse. |
| `clickhouse.bundled.persistence.size` | `"50Gi"` | Size of the data volume. Install-time only (see "Install-time settings" in README.md). |
| `clickhouse.bundled.persistence.storageClass` | `""` | StorageClass of the data volume. Empty: `global.storageClass`, else the cluster default. Install-time only. |
| `clickhouse.bundled.resources` | see values.yaml | Resources of the bundled ClickHouse. |
| `clickhouse.bundled.nodeSelector` | `{}` | Node selector of the bundled ClickHouse. Empty: the top-level `nodeSelector`. |
| `clickhouse.bundled.tolerations` | `[]` | Tolerations of the bundled ClickHouse. Empty: the top-level `tolerations`. |
| `clickhouse.bundled.affinity` | `{}` | Affinity of the bundled ClickHouse. Empty: the top-level `affinity`. |
| `clickhouse.bundled.podSecurityContext` | `{}` | Pod securityContext merged over the chart's (runAsNonRoot, the image's user and group, fsGroup, RuntimeDefault seccomp). `global.compatibility.openshift.adaptSecurityContext` drops the fixed IDs. |
| `clickhouse.bundled.containerSecurityContext` | `{}` | Container securityContext merged over the chart's (no privilege escalation, all capabilities dropped). |
| `redis.mode` | `"external"` | `external` or `bundled`. Cache, locks and the live-update channel layer. |
| `redis.password` | `""` | [REDIS_PASSWORD] Must be URL-safe (letters, digits, `-._~`): it is part of the Redis URLs. External: empty means no AUTH. Bundled: empty generates one. |
| `redis.existingSecret` | `""` | Existing Secret holding the password. |
| `redis.existingSecretPasswordKey` | `"password"` | Key of the password in `existingSecret`. |
| `redis.external.host` | `""` | [REDIS_HOST] Redis 6 or newer with databases 0-4 (the app uses 0 to 3; the LLM gateway 4, see `agentccGateway.redis`). |
| `redis.external.port` | `6379` | [REDIS_PORT] |
| `redis.external.tls` | `false` | Connect the app over TLS (`rediss://`). fi-collector has no Redis TLS: with TLS on it runs without Redis (key revocation then reaches it through its 5-minute auth cache). |
| `redis.bundled.image.registry` | `"docker.io"` | Registry of the bundled Redis image. |
| `redis.bundled.image.repository` | `"library/redis"` | Repository of the bundled Redis image. |
| `redis.bundled.image.tag` | `"7.4.11-alpine"` | Tag of the bundled Redis image: an exact 7.x release. |
| `redis.bundled.image.digest` | `""` | Digest pinned after the tag; wins over the chart's own pin. Empty: the default tag above runs pinned to the digest the chart was tested with (while `image.pinDigests` is on), and any other tag or repository runs by tag. |
| `redis.bundled.maxmemory` | `"384mb"` | Redis `maxmemory`; keep it below the memory limit. |
| `redis.bundled.maxmemoryPolicy` | `"noeviction"` | Redis `maxmemory-policy`. noeviction preserves gateway auth, quota, and budget state under memory pressure. |
| `redis.bundled.persistence.enabled` | `true` | Keep an append-only file on a volume. Without it a restart drops cache, locks and in-flight state (the app recovers). Install-time only. |
| `redis.bundled.persistence.size` | `"2Gi"` | Size of the data volume. Install-time only (see "Install-time settings" in README.md). |
| `redis.bundled.persistence.storageClass` | `""` | StorageClass of the data volume. Empty: `global.storageClass`, else the cluster default. Install-time only. |
| `redis.bundled.resources` | see values.yaml | Resources of the bundled Redis. |
| `redis.bundled.nodeSelector` | `{}` | Node selector of the bundled Redis. Empty: the top-level `nodeSelector`. |
| `redis.bundled.tolerations` | `[]` | Tolerations of the bundled Redis. Empty: the top-level `tolerations`. |
| `redis.bundled.affinity` | `{}` | Affinity of the bundled Redis. Empty: the top-level `affinity`. |
| `redis.bundled.podSecurityContext` | `{}` | Pod securityContext merged over the chart's (runAsNonRoot, the image's user and group, fsGroup, RuntimeDefault seccomp). `global.compatibility.openshift.adaptSecurityContext` drops the fixed IDs. |
| `redis.bundled.containerSecurityContext` | `{}` | Container securityContext merged over the chart's (no privilege escalation, all capabilities dropped). |
| `temporal.mode` | `"external"` | `external` (a Temporal cluster, e.g. the temporalio/temporal Helm chart) or `bundled` (the single-binary dev server with SQLite on a volume). |
| `temporal.namespace` | `"default"` | [TEMPORAL_NAMESPACE] must exist on an external server (the bundled one creates it). |
| `temporal.external.address` | `""` | [TEMPORAL_HOST] frontend `host:port`, e.g. `temporal-frontend.temporal.svc:7233`. Plain gRPC: TLS and Temporal Cloud API keys are not supported yet. |
| `temporal.bundled.image.registry` | `"docker.io"` | Registry of the bundled Temporal image (the Temporal CLI, `temporal server start-dev`). |
| `temporal.bundled.image.repository` | `"temporalio/temporal"` | Repository of the bundled Temporal image. |
| `temporal.bundled.image.tag` | `"1.9.1"` | Tag of the bundled Temporal image; the version the Standalone install ships. |
| `temporal.bundled.image.digest` | `""` | Optional digest (`sha256:...`) pinned after the tag. |
| `temporal.bundled.ui` | `false` | Serve the Temporal Web UI on port 8233 of the temporal Service (`kubectl port-forward`). |
| `temporal.bundled.persistence.size` | `"5Gi"` | Size of the SQLite volume (schedules and workflow history). Install-time only (see "Install-time settings" in README.md). |
| `temporal.bundled.persistence.storageClass` | `""` | StorageClass of the volume. Empty: `global.storageClass`, else the cluster default. Install-time only. |
| `temporal.bundled.goMemLimit` | `"512MiB"` | [GOMEMLIMIT] soft memory limit of the server; keep it below the memory limit. |
| `temporal.bundled.resources` | see values.yaml | Resources of the bundled Temporal server. |
| `temporal.bundled.nodeSelector` | `{}` | Node selector of the bundled Temporal. Empty: the top-level `nodeSelector`. |
| `temporal.bundled.tolerations` | `[]` | Tolerations of the bundled Temporal. Empty: the top-level `tolerations`. |
| `temporal.bundled.affinity` | `{}` | Affinity of the bundled Temporal. Empty: the top-level `affinity`. |
| `temporal.bundled.podSecurityContext` | `{}` | Pod securityContext merged over the chart's (runAsNonRoot, the image's user and group, fsGroup, RuntimeDefault seccomp). `global.compatibility.openshift.adaptSecurityContext` drops the fixed IDs. |
| `temporal.bundled.containerSecurityContext` | `{}` | Container securityContext merged over the chart's (no privilege escalation, all capabilities dropped). |
| `objectStorage.mode` | `"external"` | `external` (AWS S3, GCS or any S3-compatible service) or `bundled` (one MinIO, for evaluation). |
| `objectStorage.backend` | `"s3"` | [STORAGE_BACKEND] `s3` (AWS), `gcs` (Google Cloud Storage with HMAC keys) or `minio` (any other S3-compatible endpoint). Bundled always uses `minio`. |
| `objectStorage.bucket` | `"futureagi"` | [UPLOAD_BUCKET_NAME] bucket for uploads, datasets and exports. Created on the first upload (not on GCS) with a public-read policy. |
| `objectStorage.privateBucket` | `""` | [PRIVATE_STORAGE_BUCKET] dedicated private bucket with no public/anonymous access for agent code, harness archives, knowledge bases, Falcon attachments and RL logs. Must differ from `bucket`. Bundled mode defaults to `futureagi-private` when empty; a first install on external `gcs` requires it. |
| `objectStorage.region` | `"us-east-1"` | [S3_REGION, AWS_DEFAULT_REGION] bucket region. |
| `objectStorage.accessKey` | `""` | [S3_ACCESS_KEY, or GCS_HMAC_ACCESS_KEY for gcs]. External: required unless `existingSecret`. Bundled: empty generates one. |
| `objectStorage.secretKey` | `""` | [S3_SECRET_KEY, or GCS_HMAC_SECRET_KEY for gcs]. External: required unless `existingSecret`. Bundled: empty generates one. |
| `objectStorage.existingSecret` | `""` | Existing Secret holding the access and secret keys. |
| `objectStorage.existingSecretAccessKeyKey` | `"access-key"` | Key of the access key in `existingSecret`. |
| `objectStorage.existingSecretSecretKeyKey` | `"secret-key"` | Key of the secret key in `existingSecret`. |
| `objectStorage.external.endpoint` | `""` | [S3_ENDPOINT_URL] e.g. `https://s3.us-east-1.amazonaws.com` or `http://minio.storage:9000`. Empty with `s3` uses s3.amazonaws.com. |
| `objectStorage.bundled.image.registry` | `"ghcr.io"` | Registry of the bundled object storage image. |
| `objectStorage.bundled.image.repository` | `"coollabsio/minio"` | Repository of the bundled object storage image: the last community MinIO release, as in the compose setups. |
| `objectStorage.bundled.image.tag` | `"RELEASE.2025-10-15T17-29-55Z"` | Tag of the bundled object storage image. |
| `objectStorage.bundled.image.digest` | `""` | Digest pinned after the tag; wins over the chart's own pin. Empty: the default tag above runs pinned to the digest the chart was tested with (while `image.pinDigests` is on), and any other tag or repository runs by tag. |
| `objectStorage.bundled.persistence.size` | `"20Gi"` | Size of the data volume. Install-time only (see "Install-time settings" in README.md). |
| `objectStorage.bundled.persistence.storageClass` | `""` | StorageClass of the data volume. Empty: `global.storageClass`, else the cluster default. Install-time only. |
| `objectStorage.bundled.goMemLimit` | `"384MiB"` | [GOMEMLIMIT] soft memory limit; keep it below the memory limit. |
| `objectStorage.bundled.service.type` | `"ClusterIP"` | Service type of the bundled object storage. `LoadBalancer` (examples/local.yaml) also publishes `downloadPort` for browser downloads. Evaluation only: it exposes the bucket. |
| `objectStorage.bundled.service.downloadPort` | `9005` | Local port of browser downloads [MINIO_URL `http://localhost:<port>`, unless `urls.objects` or `ingress.objects.host` is set]: the Service's download port with a `LoadBalancer` or `NodePort` type, else the local end of the install notes' port-forward. |
| `objectStorage.bundled.resources` | see values.yaml | Resources of the bundled object storage. |
| `objectStorage.bundled.nodeSelector` | `{}` | Node selector of the bundled object storage. Empty: the top-level `nodeSelector`. |
| `objectStorage.bundled.tolerations` | `[]` | Tolerations of the bundled object storage. Empty: the top-level `tolerations`. |
| `objectStorage.bundled.affinity` | `{}` | Affinity of the bundled object storage. Empty: the top-level `affinity`. |
| `objectStorage.bundled.podSecurityContext` | `{}` | Pod securityContext merged over the chart's (runAsNonRoot, the image's user and group, fsGroup, RuntimeDefault seccomp). `global.compatibility.openshift.adaptSecurityContext` drops the fixed IDs. |
| `objectStorage.bundled.containerSecurityContext` | `{}` | Container securityContext merged over the chart's (no privilege escalation, all capabilities dropped). |
| `backend.image.registry` | `""` | Registry. Empty: `image.registry`. |
| `backend.image.repository` | `"futureagi/future-agi"` | Repository of the backend image (also the workers' and the bootstrap job's). |
| `backend.image.tag` | `""` | Tag. Empty: `image.tag`, else the chart's appVersion. |
| `backend.image.digest` | `""` | Optional digest (`sha256:...`) pinned after the tag. |
| `backend.image.pullPolicy` | `""` | Pull policy. Empty: `image.pullPolicy`. |
| `backend.replicas` | `1` | Replicas when autoscaling is off. More than one needs the Redis channel layer, which this chart always configures. |
| `backend.preStopSleepSeconds` | `10` | Seconds each API pod sleeps before it stops (preStop), so Services and load balancers stop sending it requests first. 0: none. |
| `backend.terminationGracePeriodSeconds` | `90` | Seconds a stopping API pod gets: the preStop sleep, then in-flight requests. Raise it to at least your load balancer's read timeout for long requests. |
| `backend.granian.workers` | `1` | Granian worker processes per pod. |
| `backend.granian.threads` | `2` | Runtime threads per Granian worker. |
| `backend.granian.accessLog` | `false` | Log every request. |
| `backend.collectStatic` | `true` | Run collectstatic into an emptyDir before the API starts (static files of /admin and /docs). |
| `backend.service.type` | `"ClusterIP"` | Service type of the API. |
| `backend.service.port` | `8000` | Service port of the API. |
| `backend.service.annotations` | `{}` | Service annotations. |
| `backend.resources` | see values.yaml | Resources of each API pod. |
| `backend.autoscaling.enabled` | `false` | HorizontalPodAutoscaler for the API. |
| `backend.autoscaling.minReplicas` | `2` | Minimum replicas. |
| `backend.autoscaling.maxReplicas` | `6` | Maximum replicas. |
| `backend.autoscaling.targetCPUUtilizationPercentage` | `70` | Target average CPU utilization (percent of requests). |
| `backend.autoscaling.targetMemoryUtilizationPercentage` | `""` | Target average memory utilization (percent of requests). Empty: not used. |
| `backend.autoscaling.behavior` | `{}` | HorizontalPodAutoscaler `behavior` (autoscaling/v2), e.g. `{scaleDown: {stabilizationWindowSeconds: 300}}`. Empty: the Kubernetes defaults. |
| `backend.pdb.enabled` | `true` | PodDisruptionBudget for the API. |
| `backend.pdb.maxUnavailable` | `1` | At most this many API pods down during voluntary disruptions. |
| `backend.extraEnv` | `{}` | Extra environment variables for the API only, as `NAME: value`. |
| `backend.podAnnotations` | `{}` | Pod annotations. |
| `backend.podLabels` | `{}` | Extra pod labels. |
| `backend.podSecurityContext` | `{}` | Merged over the chart's pod security context (non-root uid 1000, fsGroup 1000, RuntimeDefault seccomp). |
| `backend.containerSecurityContext` | `{}` | Merged over the chart's container security context (read-only root filesystem, no privilege escalation, all capabilities dropped). |
| `backend.extraVolumes` | `[]` | Extra volumes. |
| `backend.extraVolumeMounts` | `[]` | Extra volume mounts. |
| `backend.nodeSelector` | `{}` | Node selector of the API pods, the bootstrap job and the `helm test` pod. Empty: the top-level `nodeSelector`. |
| `backend.tolerations` | `[]` | Tolerations of the API pods, the bootstrap job and the `helm test` pod. Empty: the top-level `tolerations`. |
| `backend.affinity` | `{}` | Affinity of the API pods, the bootstrap job and the `helm test` pod. Empty: the top-level `affinity`. |
| `backend.topologySpreadConstraints` | `[]` | Topology spread constraints. Empty: the top-level `topologySpreadConstraints`. |
| `backend.logsWebhook.enabled` | `false` | Run a dedicated backend Deployment and Service for gateway request-log ingestion (`/agentcc/webhook/logs/`), isolating log bursts from the main API pods and setting `AGENTCC_LOGS_WEBHOOK_URL` on `agentcc-gateway`. |
| `backend.logsWebhook.replicas` | `2` | Replicas of the dedicated logs-webhook pods when autoscaling is off. |
| `backend.logsWebhook.preStopSleepSeconds` | `10` | Seconds each logs-webhook pod sleeps before stopping (preStop). 0: none. |
| `backend.logsWebhook.terminationGracePeriodSeconds` | `60` | Seconds a stopping logs-webhook pod gets to drain in-flight webhook batches. |
| `backend.logsWebhook.granian.workers` | `1` | Granian worker processes per logs-webhook pod. |
| `backend.logsWebhook.granian.threads` | `2` | Runtime threads per Granian worker. |
| `backend.logsWebhook.granian.accessLog` | `false` | Log every request. |
| `backend.logsWebhook.service.type` | `"ClusterIP"` | Service type of the dedicated logs-webhook pods. |
| `backend.logsWebhook.service.port` | `8000` | Service port of the dedicated logs-webhook pods. |
| `backend.logsWebhook.service.annotations` | `{}` | Service annotations. |
| `backend.logsWebhook.resources` | see values.yaml | Resources of each logs-webhook pod. |
| `backend.logsWebhook.autoscaling.enabled` | `false` | HorizontalPodAutoscaler for the logs-webhook pods. |
| `backend.logsWebhook.autoscaling.minReplicas` | `2` | Minimum replicas. |
| `backend.logsWebhook.autoscaling.maxReplicas` | `6` | Maximum replicas. |
| `backend.logsWebhook.autoscaling.targetCPUUtilizationPercentage` | `70` | Target average CPU utilization (percent of requests). |
| `backend.logsWebhook.autoscaling.targetMemoryUtilizationPercentage` | `""` | Target average memory utilization (percent of requests). Empty: not used. |
| `backend.logsWebhook.autoscaling.behavior` | `{}` | HorizontalPodAutoscaler `behavior` (autoscaling/v2). Empty: the Kubernetes defaults. |
| `backend.logsWebhook.pdb.enabled` | `true` | PodDisruptionBudget for the logs-webhook pods. |
| `backend.logsWebhook.pdb.maxUnavailable` | `1` | At most this many logs-webhook pods down during voluntary disruptions. |
| `backend.logsWebhook.extraEnv` | `{}` | Extra environment variables for the logs-webhook pods only, as `NAME: value`. |
| `backend.logsWebhook.podAnnotations` | `{}` | Pod annotations. |
| `backend.logsWebhook.podLabels` | `{}` | Extra pod labels. |
| `backend.logsWebhook.podSecurityContext` | `{}` | Merged over the chart's pod security context (non-root uid 1000, fsGroup 1000, RuntimeDefault seccomp). |
| `backend.logsWebhook.containerSecurityContext` | `{}` | Merged over the chart's container security context (read-only root filesystem, no privilege escalation, all capabilities dropped). |
| `backend.logsWebhook.nodeSelector` | `{}` | Node selector of the logs-webhook pods. Empty: the top-level `nodeSelector`. |
| `backend.logsWebhook.tolerations` | `[]` | Tolerations of the logs-webhook pods. Empty: the top-level `tolerations`. |
| `backend.logsWebhook.affinity` | `{}` | Affinity of the logs-webhook pods. Empty: the top-level `affinity`. |
| `backend.logsWebhook.topologySpreadConstraints` | `[]` | Topology spread constraints of the logs-webhook pods. Empty: the top-level `topologySpreadConstraints`. |
| `worker.image.registry` | `""` | Registry. Empty: `backend.image.registry`, else `image.registry`. |
| `worker.image.repository` | `""` | Repository. Empty: `backend.image.repository` (workers run the backend image). |
| `worker.image.tag` | `""` | Tag. Empty: `backend.image.tag`, else `image.tag`, else the chart's appVersion. |
| `worker.image.digest` | `""` | Optional digest. Empty: `backend.image.digest`. |
| `worker.image.pullPolicy` | `""` | Pull policy. Empty: `backend.image.pullPolicy`, else `image.pullPolicy`. |
| `worker.gracefulShutdownSeconds` | `60` | [TEMPORAL_GRACEFUL_SHUTDOWN_TIMEOUT] seconds a stopping worker lets running activities finish. The pod's grace period is this plus `preStopSleepSeconds` plus 30 s. A `queues` entry can set its own. |
| `worker.preStopSleepSeconds` | `15` | Seconds each worker pod sleeps before it stops (preStop). 0: none. A `queues` entry can set its own. |
| `worker.priorityClassName` | `""` | PriorityClass of every worker pod. Empty: the top-level `priorityClassName`. A `queues` entry can set its own. |
| `worker.metricsPort` | `0` | Optional port (for example `9091`) exposing Temporal SDK Prometheus `/metrics` [TEMPORAL_METRICS_PROMETHEUS_BIND_ADDRESS]. `0`: disabled. |
| `worker.allQueues.enabled` | `true` | One Deployment polling every generic queue (default, tasks_s, tasks_l, tasks_xl, trace_ingestion, agent_compass). This worker also drains the outbox CDC. |
| `worker.allQueues.replicas` | `1` | Replicas when autoscaling is off. |
| `worker.allQueues.excludedQueues` | see values.yaml | [TEMPORAL_EXCLUDED_QUEUES] queues it does not poll. simulation_runner, simulation_runner_launch and simulation_runner_poll need the separate simulation-runner image (`queues` entries with their own image). |
| `worker.allQueues.excludeDedicatedQueues` | `true` | Also exclude every `queues` entry [TEMPORAL_EXCLUDED_QUEUES], so heavy queues run only on their own Deployments. `false`: the all-queues worker polls them too. |
| `worker.allQueues.maxConcurrentActivities` | `50` | [TEMPORAL_MAX_CONCURRENT_ACTIVITIES] activity slots per queue. |
| `worker.allQueues.maxConcurrentWorkflowTasks` | `50` | [TEMPORAL_MAX_CONCURRENT_WORKFLOW_TASKS] workflow-task slots per queue. |
| `worker.allQueues.resources` | see values.yaml | Resources of each all-queues worker pod. |
| `worker.allQueues.autoscaling.enabled` | `false` | HorizontalPodAutoscaler for the all-queues worker. |
| `worker.allQueues.autoscaling.minReplicas` | `1` | Minimum replicas. |
| `worker.allQueues.autoscaling.maxReplicas` | `4` | Maximum replicas. |
| `worker.allQueues.autoscaling.targetCPUUtilizationPercentage` | `70` | Target average CPU utilization (percent of requests). |
| `worker.allQueues.autoscaling.targetMemoryUtilizationPercentage` | `""` | Target average memory utilization (percent of requests). Empty: not used. |
| `worker.allQueues.autoscaling.behavior` | `{}` | HorizontalPodAutoscaler `behavior` (autoscaling/v2). Empty: the Kubernetes defaults. |
| `worker.exactAggregation.enabled` | `true` | A single-slot worker for the exact_aggregation queue, the admission boundary for expensive exact analytics [EXACT_AGGREGATION_TASK_QUEUE=exact_aggregation]. Off: that work runs on tasks_xl. |
| `worker.exactAggregation.resources` | see values.yaml | Resources of the exact-aggregation worker. |
| `worker.queues` | `[]` | Dedicated per-queue Deployments, added to the all-queues worker (which stops polling them, see `allQueues.excludeDedicatedQueues`), e.g. `[{name: tasks_s, replicas: 2, maxConcurrentActivities: 200}]`; examples/sizes/large.yaml has a full split. Each entry: name (required), replicas, maxConcurrentActivities, maxConcurrentWorkflowTasks, resources, image, extraEnv (wins over `worker.extraEnv` and the chart's own values), autoscaling {enabled, minReplicas, maxReplicas, targetCPUUtilizationPercentage, targetMemoryUtilizationPercentage, behavior} (gaps filled from `allQueues.autoscaling`), gracefulShutdownSeconds, preStopSleepSeconds, pdb {enabled, maxUnavailable}, and nodeSelector, tolerations, affinity, topologySpreadConstraints, priorityClassName, podAnnotations, podLabels (each falling back to the `worker` one). |
| `worker.pdb.enabled` | `true` | PodDisruptionBudget for every worker Deployment. |
| `worker.pdb.maxUnavailable` | `1` | At most this many pods of each worker Deployment down during voluntary disruptions. |
| `worker.extraEnv` | `{}` | Extra environment variables for the workers only, as `NAME: value`. |
| `worker.podAnnotations` | `{}` | Pod annotations. |
| `worker.podLabels` | `{}` | Extra pod labels. |
| `worker.podSecurityContext` | `{}` | Merged over the chart's pod security context (as for the backend). |
| `worker.containerSecurityContext` | `{}` | Merged over the chart's container security context (as for the backend). |
| `worker.extraVolumes` | `[]` | Extra volumes. |
| `worker.extraVolumeMounts` | `[]` | Extra volume mounts. |
| `worker.nodeSelector` | `{}` | Node selector. Empty: the top-level `nodeSelector`. |
| `worker.tolerations` | `[]` | Tolerations. Empty: the top-level `tolerations`. |
| `worker.affinity` | `{}` | Affinity. Empty: the top-level `affinity`. |
| `worker.topologySpreadConstraints` | `[]` | Topology spread constraints. Empty: the top-level `topologySpreadConstraints`. |
| `frontend.image.registry` | `""` | Registry. Empty: `image.registry`. |
| `frontend.image.repository` | `"futureagi/frontend"` | Repository of the UI image. |
| `frontend.image.tag` | `""` | Tag. Empty: `image.tag`, else the chart's appVersion. |
| `frontend.image.digest` | `""` | Optional digest (`sha256:...`) pinned after the tag. |
| `frontend.image.pullPolicy` | `""` | Pull policy. Empty: `image.pullPolicy`. |
| `frontend.replicas` | `1` | Replicas when autoscaling is off. |
| `frontend.helpLink` | `""` | [VITE_HELP_LINK] where the sidebar Help entry points. Empty: the community Discord. |
| `frontend.tls.enabled` | `false` | Serve native HTTPS on the dashboard [FRONTEND_TLS_ENABLED]. Requires existingSecret and an HTTPS API URL (except localhost). |
| `frontend.tls.existingSecret` | `""` | Existing kubernetes.io/tls Secret with the full certificate chain and private key; updated in place for hot reload. |
| `frontend.tls.certKey` | `"tls.crt"` | Certificate-chain key in the Secret [FRONTEND_TLS_CERT_FILE]. |
| `frontend.tls.keyKey` | `"tls.key"` | Private-key key in the Secret [FRONTEND_TLS_KEY_FILE]. |
| `frontend.tls.port` | `8443` | Dashboard HTTPS container port [FRONTEND_TLS_PORT]. |
| `frontend.tls.servicePort` | `443` | Dashboard HTTPS Service port. |
| `frontend.tls.httpEnabled` | `true` | Keep HTTP on port 8080 during migration [FRONTEND_HTTP_ENABLED]; requires enabled=true when false. |
| `frontend.tls.reloadInterval` | `30` | Certificate polling interval in seconds [FRONTEND_TLS_RELOAD_INTERVAL]; keep at most 60 for timely rotation. |
| `frontend.service.type` | `"ClusterIP"` | Service type of the UI. |
| `frontend.service.port` | `80` | Service port of the UI. |
| `frontend.service.annotations` | `{}` | Service annotations. |
| `frontend.resources` | see values.yaml | Resources of each UI pod. |
| `frontend.autoscaling.enabled` | `false` | HorizontalPodAutoscaler for the UI. |
| `frontend.autoscaling.minReplicas` | `2` | Minimum replicas. |
| `frontend.autoscaling.maxReplicas` | `4` | Maximum replicas. |
| `frontend.autoscaling.targetCPUUtilizationPercentage` | `70` | Target average CPU utilization (percent of requests). |
| `frontend.autoscaling.targetMemoryUtilizationPercentage` | `""` | Target average memory utilization (percent of requests). Empty: not used. |
| `frontend.autoscaling.behavior` | `{}` | HorizontalPodAutoscaler `behavior` (autoscaling/v2), e.g. `{scaleDown: {stabilizationWindowSeconds: 300}}`. Empty: the Kubernetes defaults. |
| `frontend.pdb.enabled` | `true` | PodDisruptionBudget for the UI. |
| `frontend.pdb.maxUnavailable` | `1` | At most this many UI pods down during voluntary disruptions. |
| `frontend.extraEnv` | `{}` | Extra environment variables for the UI (runtime VITE_* settings), as `NAME: value`. |
| `frontend.podAnnotations` | `{}` | Pod annotations. |
| `frontend.podLabels` | `{}` | Extra pod labels. |
| `frontend.podSecurityContext` | `{}` | Merged over the chart's pod security context (non-root uid 101, the image's nginx user). |
| `frontend.containerSecurityContext` | `{}` | Merged over the chart's container security context (read-only root filesystem). |
| `frontend.nodeSelector` | `{}` | Node selector. Empty: the top-level `nodeSelector`. |
| `frontend.tolerations` | `[]` | Tolerations. Empty: the top-level `tolerations`. |
| `frontend.affinity` | `{}` | Affinity. Empty: the top-level `affinity`. |
| `frontend.topologySpreadConstraints` | `[]` | Topology spread constraints. Empty: the top-level `topologySpreadConstraints`. |
| `fiCollector.image.registry` | `""` | Registry. Empty: `image.registry`. |
| `fiCollector.image.repository` | `"futureagi/fi-collector"` | Repository of the OTLP collector image. |
| `fiCollector.image.tag` | `""` | Tag. Empty: `image.tag`, else the chart's appVersion. |
| `fiCollector.image.digest` | `""` | Optional digest (`sha256:...`) pinned after the tag. |
| `fiCollector.image.pullPolicy` | `""` | Pull policy. Empty: `image.pullPolicy`. |
| `fiCollector.replicas` | `1` | Replicas when autoscaling is off. |
| `fiCollector.preStopSleepSeconds` | `10` | Seconds each collector pod waits before it stops (preStop, the kubelet's sleep action: Kubernetes 1.30 or newer, skipped on older clusters), so Services stop sending it spans first. 0: none. |
| `fiCollector.terminationGracePeriodSeconds` | `45` | Seconds a stopping collector gets: the preStop sleep, then it flushes its batches to ClickHouse. |
| `fiCollector.service.type` | `"ClusterIP"` | Service type. `LoadBalancer` exposes OTLP/gRPC (4317) outside the cluster; OTLP/HTTP can go through the ingress instead. |
| `fiCollector.service.grpcPort` | `4317` | OTLP/gRPC port. |
| `fiCollector.service.httpPort` | `4318` | OTLP/HTTP port (POST /v1/traces). |
| `fiCollector.service.separateAdminService` | `false` | Publish port 9464 (admin/metrics) only on a separate internal ClusterIP Service (`<collector>-admin`), keeping the main Service OTLP-only. Useful when `service.type` is `LoadBalancer` or `NodePort`. |
| `fiCollector.service.annotations` | `{}` | Service annotations (e.g. for a cloud load balancer). |
| `fiCollector.goMemLimit` | `"900MiB"` | [GOMEMLIMIT] soft memory limit; keep it below the memory limit. The ingest budget is derived from it. |
| `fiCollector.ingestBudgetMiB` | `0` | [FI_INGEST_BUDGET_MIB] memory, in MiB, that all OTLP requests may hold at once, from reading a body to storing its spans; past it, requests wait their turn (up to 2 s), then get 503 / UNAVAILABLE, which exporters retry. A request that could never fit gets 413 / INVALID_ARGUMENT. 0: derived from `goMemLimit` (about half of it, less a fixed allowance: 391 with the default). |
| `fiCollector.maxBodyMiB` | `0` | [FI_OTLP_MAX_BODY_MIB] largest OTLP/HTTP body, in MiB, as sent and after gzip decompression (413 above it). 0: 16, lowered when the ingest budget cannot hold a body that size. |
| `fiCollector.grpcMaxRecvMiB` | `0` | [FI_GRPC_MAX_RECV_MIB] largest OTLP/gRPC message, in MiB (INVALID_ARGUMENT above it). 0: the OTLP/HTTP body cap, lowered like it. |
| `fiCollector.maxConnections` | `0` | [FI_OTLP_MAX_CONNECTIONS] open connections each OTLP listener (gRPC and HTTP) accepts. 0: no cap. |
| `fiCollector.resources` | see values.yaml | Resources of each collector pod. |
| `fiCollector.autoscaling.enabled` | `false` | HorizontalPodAutoscaler for the collector. |
| `fiCollector.autoscaling.minReplicas` | `2` | Minimum replicas. |
| `fiCollector.autoscaling.maxReplicas` | `6` | Maximum replicas. |
| `fiCollector.autoscaling.targetCPUUtilizationPercentage` | `70` | Target average CPU utilization (percent of requests). |
| `fiCollector.autoscaling.targetMemoryUtilizationPercentage` | `""` | Target average memory utilization (percent of requests). Empty: not used. |
| `fiCollector.autoscaling.behavior` | `{}` | HorizontalPodAutoscaler `behavior` (autoscaling/v2), e.g. `{scaleDown: {stabilizationWindowSeconds: 300}}`. Empty: the Kubernetes defaults. |
| `fiCollector.pdb.enabled` | `true` | PodDisruptionBudget for the collector. |
| `fiCollector.pdb.maxUnavailable` | `1` | At most this many collector pods down during voluntary disruptions. |
| `fiCollector.extraEnv` | `{}` | Extra environment variables as `NAME: value`. `FI_ADMIN_ADDR: ":9500"` moves the Pod listener, readiness and GKE check; the Service still accepts 9464. See UPGRADING.md for supported binds. |
| `fiCollector.podAnnotations` | `{}` | Pod annotations. |
| `fiCollector.podLabels` | `{}` | Extra pod labels. |
| `fiCollector.podSecurityContext` | `{}` | Merged over the chart's pod security context (non-root uid 65532, distroless). |
| `fiCollector.containerSecurityContext` | `{}` | Merged over the chart's container security context (read-only root filesystem). |
| `fiCollector.extraVolumes` | `[]` | Extra volumes, e.g. the CA of `postgres.external.sslMode=verify-full`. |
| `fiCollector.extraVolumeMounts` | `[]` | Extra volume mounts. |
| `fiCollector.persistence.enabled` | `false` | Keep the dead-letter file and the observed-attribute spool on a volume, so rollouts, evictions and `helm uninstall` do not delete them. Each pod writes a directory named after itself; a rollout leaves the previous pod's directory, to replay and then delete (see Backup and restore). Off: a 1Gi emptyDir, deleted with the pod. |
| `fiCollector.persistence.accessMode` | `"ReadWriteOnce"` | `ReadWriteOnce`: one replica, which a rollout stops before it starts the new pod. `ReadWriteMany`: any number of replicas share the volume. |
| `fiCollector.persistence.size` | `"1Gi"` | Size of the volume. |
| `fiCollector.persistence.storageClass` | `""` | StorageClass of the volume. Empty: `global.storageClass`, else the cluster default. |
| `fiCollector.persistence.existingClaim` | `""` | An existing PersistentVolumeClaim to use instead of the chart's own; `accessMode` must describe it. |
| `fiCollector.nodeSelector` | `{}` | Node selector. Empty: the top-level `nodeSelector`. |
| `fiCollector.tolerations` | `[]` | Tolerations. Empty: the top-level `tolerations`. |
| `fiCollector.affinity` | `{}` | Affinity. Empty: the top-level `affinity`. |
| `fiCollector.topologySpreadConstraints` | `[]` | Topology spread constraints. Empty: the top-level `topologySpreadConstraints`. |
| `agentccConnectors.enabled` | `false` | Run the in-cluster K2 REST connector runtime and wire it to the gateway and backend. |
| `agentccConnectors.replicas` | `2` | Replicas of the stateless connector runtime. |
| `agentccConnectors.preStopSleepSeconds` | `10` | Seconds each runtime pod sleeps before stopping. |
| `agentccConnectors.terminationGracePeriodSeconds` | `40` | Runtime termination grace period. Must cover preStopSleepSeconds plus the runtime drain. |
| `agentccConnectors.allowInsecureRuntimeURL` | `true` | Allow the default private HTTP ClusterIP runtime URL. Set false only when runtime.url points at an HTTPS endpoint. |
| `agentccConnectors.runtime.url` | `""` | Optional complete HTTPS runtime base URL. Empty uses the chart's private HTTP ClusterIP Service. An explicit http:// URL is refused; use allowInsecureRuntimeURL only for the chart-owned Service. |
| `agentccConnectors.oauthClients.existingSecret` | `""` | Existing Secret containing the platform OAuth client document. Empty leaves AGENTCC_CONNECTOR_CLIENTS_FILE unset. The backend and worker pods copy it into private in-memory files; restart them after rotating this Secret. |
| `agentccConnectors.oauthClients.key` | `"oauth-clients.json"` | Key in oauthClients.existingSecret containing the JSON document. |
| `agentccConnectors.mcpFeatures.appRegistrationEnabled` | `false` | [AGENTCC_MCP_APP_REGISTRATION_ENABLED] Allow catalog vendors to register the deployment OAuth client. Off by default. |
| `agentccConnectors.mcpFeatures.dcrOneClickEnabled` | `false` | [AGENTCC_MCP_DCR_ONE_CLICK_ENABLED] Enable one-click dynamic client registration for supported MCP OAuth vendors. Effective only when appRegistrationEnabled is true. |
| `agentccConnectors.mcpFeatures.managedVendorEnabled` | `false` | [AGENTCC_MANAGED_VENDOR_ENABLED] Enable managed vendor credentials and standard-key fallback for managed connectors. Either this or managedVendorBridgeStandardKeys enables managed vendor resolution. |
| `agentccConnectors.mcpFeatures.managedVendorBridgeStandardKeys` | `false` | [AGENTCC_MANAGED_VENDOR_BRIDGE_STANDARD_KEYS] Also fall back to standard provider key variables (for example PERPLEXITY_API_KEY) for managed connectors. It is independently opt-in. |
| `agentccConnectors.resources` | see values.yaml | Resources of each connector runtime pod. |
| `agentccConnectors.podAnnotations` | `{}` | Pod annotations. |
| `agentccConnectors.podLabels` | `{}` | Extra pod labels. |
| `agentccConnectors.nodeSelector` | `{}` | Node selector. Empty: the top-level nodeSelector. |
| `agentccConnectors.tolerations` | `[]` | Tolerations. Empty: the top-level tolerations. |
| `agentccConnectors.affinity` | `{}` | Affinity. Empty: the top-level affinity. |
| `agentccConnectors.topologySpreadConstraints` | `[]` | Topology spread constraints. Empty: the top-level topologySpreadConstraints. |
| `agentccConnectors.pdb` | `{"enabled": true, "maxUnavailable": 1}` | PodDisruptionBudget for the connector runtime. |
| `agentccGateway.image.registry` | `""` | Registry. Empty: `image.registry`. |
| `agentccGateway.image.repository` | `"futureagi/agentcc-gateway"` | Repository of the LLM gateway image. |
| `agentccGateway.image.tag` | `""` | Tag. Empty: `image.tag`, else the chart's appVersion. |
| `agentccGateway.image.digest` | `""` | Optional digest (`sha256:...`) pinned after the tag. |
| `agentccGateway.image.pullPolicy` | `""` | Pull policy. Empty: `image.pullPolicy`. |
| `agentccGateway.replicas` | `1` | Replicas when autoscaling is off. |
| `agentccGateway.preStopSleepSeconds` | `10` | Seconds each gateway pod waits before it stops (preStop, the kubelet's sleep action: Kubernetes 1.30 or newer, skipped on older clusters), so Services stop sending it requests first. 0: none. |
| `agentccGateway.terminationGracePeriodSeconds` | `85` | Seconds a stopping gateway gets, at most: the pod ends as soon as the gateway is done. Keep it at least the preStop sleep + `config.server.shutdown_timeout` (30 s, for open requests) + 45 s: 10 + 30 + 45 = 85. The 45 s are up to 7 s to end the requests that are still open, up to 28 s to settle credits and send logs and traces, and 10 s of room. |
| `agentccGateway.existingConfigMap` | `""` | Existing ConfigMap with the gateway configuration under the key `config.yaml`. Empty: rendered from `config`. |
| `agentccGateway.tls.enabled` | `false` | Serve native HTTPS on the gateway [AGENTCC_TLS_ENABLED]. Requires existingSecret. |
| `agentccGateway.tls.existingSecret` | `""` | Existing kubernetes.io/tls Secret with the full certificate chain and private key; updated in place for hot reload. |
| `agentccGateway.tls.certKey` | `"tls.crt"` | Certificate-chain key in the Secret [AGENTCC_TLS_CERT_FILE]. |
| `agentccGateway.tls.keyKey` | `"tls.key"` | Private-key key in the Secret [AGENTCC_TLS_KEY_FILE]. |
| `agentccGateway.tls.port` | `8443` | Gateway HTTPS container port [AGENTCC_TLS_PORT]. |
| `agentccGateway.tls.servicePort` | `8443` | Gateway HTTPS Service port. |
| `agentccGateway.tls.httpEnabled` | `true` | Keep HTTP on the configured server port during migration [AGENTCC_HTTP_ENABLED]; requires enabled=true when false. |
| `agentccGateway.tls.minVersion` | `"1.2"` | Minimum TLS version [AGENTCC_TLS_MIN_VERSION]: 1.2 or 1.3. |
| `agentccGateway.tls.reloadInterval` | `"30s"` | Certificate polling interval, a Go duration [AGENTCC_TLS_RELOAD_INTERVAL]. Must be greater than zero and at most 1m, as the gateway requires. |
| `agentccGateway.config` | see values.yaml | Gateway configuration (agentcc-gateway/config.example.yaml documents every field). `${VAR}` expands from the environment: provider keys come from `secrets.llm`. `server.port` is also the container port: the chart pins it with the AGENTCC_PORT variable, which wins over an `existingConfigMap` too. |
| `agentccGateway.controlPlaneSync` | `true` | Pull keys and org settings from the backend on start [AGENTCC_CONTROL_PLANE_URL, AGENTCC_SYNC_ON_STARTUP], so every replica and a restarted pod serve the same keys. |
| `agentccGateway.allowPrivateProviderURLs` | `false` | Let org providers use base URLs on private networks, such as a local Ollama or vLLM [AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS], for the gateway and the backend. Loopback, link-local and cloud metadata addresses stay refused. Only when everyone who can add a provider is trusted: it puts every in-cluster service in reach of a provider URL. Gateway and backend images from before this setting ignore it and refuse every private URL. |
| `agentccGateway.hostedMcpQualification` | `""` | Optional 64-hex SHA-256 digest of a sealed security qualification record authorizing hosted MCP, managed servers, and connector triggers [AGENTCC_HOSTED_MCP_QUALIFICATION]. Empty keeps those hosted surfaces fail-closed. |
| `agentccGateway.hostedToolsQualification` | `""` | Optional 64-hex SHA-256 digest of a sealed security qualification record authorizing hosted gateway tools [AGENTCC_HOSTED_TOOLS_QUALIFICATION]. Empty keeps hosted tools fail-closed. |
| `agentccGateway.deploymentEnvironment` | `""` | Optional typed deployment environment (for example `staging` or `production`) paired with hosted qualification digests [AGENTCC_DEPLOYMENT_ENVIRONMENT]. Empty leaves it unset. |
| `agentccGateway.mcpFeatures.upstreamOAuth` | `true` | [AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED] Enable upstream OAuth sign-in for catalog connectors. Self-hosted default: `true`; hosted default: `false` until platform OAuth apps are registered and installed. |
| `agentccGateway.mcpFeatures.clientOAuth` | `true` | [AGENTCC_MCP_CLIENT_OAUTH_ENABLED] Enable MCP OAuth authorization server for MCP clients. Self-hosted default: `true`; hosted default: `false` until hosted OAuth issuer and consent rollout is enabled. |
| `agentccGateway.mcpFeatures.k2Apps` | `true` | [AGENTCC_MCP_K2_APPS_ENABLED] Enable K2 pilot REST OAuth connectors (Gmail, Google Calendar, Docs, Drive, Sheets, Slides). Self-hosted default: `true`; hosted default: `false` until Google vendor review completes. |
| `agentccGateway.redis.enabled` | `"auto"` | Keep Connected Accounts, rate limits, budgets and other shared gateway state in the release's Redis [AGENTCC_REDIS_ADDRESS, AGENTCC_REDIS_PASSWORD, AGENTCC_REDIS_DB]. `auto`: on whenever `redis.external.tls` is off (so single-replica and multi-replica deploys alike store Connected Accounts durably in Redis); with `redis.external.tls` (the gateway has no Redis TLS), point AGENTCC_REDIS_ADDRESS in `extraEnv` at a non-TLS Redis or enable `agentccGateway.poolStore.persistence` for single-replica PVC durability. |
| `agentccGateway.redis.db` | `4` | [AGENTCC_REDIS_DB] Redis database of the gateway, apart from the app's 0-3. |
| `agentccGateway.gcpCredentials.existingSecret` | `""` | Existing Secret with a GCP service-account JSON for Vertex AI, mounted read-only [GOOGLE_APPLICATION_CREDENTIALS]. |
| `agentccGateway.gcpCredentials.key` | `"credentials.json"` | Key of the JSON in `existingSecret`. |
| `agentccGateway.service.type` | `"ClusterIP"` | Service type of the gateway. Keep it internal unless your apps call the gateway directly. |
| `agentccGateway.service.port` | `8080` | Service port of the gateway. |
| `agentccGateway.service.annotations` | `{}` | Service annotations. |
| `agentccGateway.goMemLimit` | `"768MiB"` | [GOMEMLIMIT] soft memory limit; keep it below the memory limit. Sized for the embedded connector catalog working set. |
| `agentccGateway.resources` | see values.yaml | Resources of each gateway pod. |
| `agentccGateway.autoscaling.enabled` | `false` | HorizontalPodAutoscaler for the gateway. |
| `agentccGateway.autoscaling.minReplicas` | `2` | Minimum replicas. |
| `agentccGateway.autoscaling.maxReplicas` | `6` | Maximum replicas. |
| `agentccGateway.autoscaling.targetCPUUtilizationPercentage` | `70` | Target average CPU utilization (percent of requests). |
| `agentccGateway.autoscaling.targetMemoryUtilizationPercentage` | `""` | Target average memory utilization (percent of requests). Empty: not used. |
| `agentccGateway.autoscaling.behavior` | `{}` | HorizontalPodAutoscaler `behavior` (autoscaling/v2), e.g. `{scaleDown: {stabilizationWindowSeconds: 300}}`. Empty: the Kubernetes defaults. |
| `agentccGateway.pdb.enabled` | `true` | PodDisruptionBudget for the gateway. |
| `agentccGateway.pdb.maxUnavailable` | `1` | At most this many gateway pods down during voluntary disruptions. |
| `agentccGateway.poolStorePath` | `"/tmp/account-pools.json"` | [GATEWAY_POOL_STORE_PATH] path inside the gateway pod for the encrypted Connected Accounts file store when Redis is not used. When `poolStore.persistence.enabled` is true (or `existingClaim` is set) and this value is left at `/tmp/account-pools.json`, the chart points it at `<poolStore.persistence.mountPath>/account-pools.json`. |
| `agentccGateway.poolStore.persistence.enabled` | `false` | Mount a PersistentVolumeClaim for the gateway Connected Accounts file store (durable across pod restarts when Redis is unavailable). |
| `agentccGateway.poolStore.persistence.existingClaim` | `""` | Existing PersistentVolumeClaim name to mount for the Connected Accounts file store instead of creating one. |
| `agentccGateway.poolStore.persistence.storageClass` | `""` | StorageClass for the Connected Accounts file store PVC. Empty: cluster default. |
| `agentccGateway.poolStore.persistence.accessMode` | `"ReadWriteOnce"` | Access mode of the Connected Accounts file store PVC (`ReadWriteOnce` for one replica, `ReadWriteMany` for multiple replicas). |
| `agentccGateway.poolStore.persistence.size` | `"1Gi"` | Size of the Connected Accounts file store PVC. |
| `agentccGateway.poolStore.persistence.mountPath` | `"/var/lib/agentcc-gateway"` | Mount path of the durable Connected Accounts store inside the gateway container. |
| `agentccGateway.extraEnv` | `{}` | Extra environment variables (AGENTCC_* and provider keys referenced by `config`), as `NAME: value`. |
| `agentccGateway.extraEnvFrom` | `[]` | Extra `envFrom` sources, e.g. a Secret with more provider keys. |
| `agentccGateway.podAnnotations` | `{}` | Pod annotations. |
| `agentccGateway.podLabels` | `{}` | Extra pod labels. |
| `agentccGateway.podSecurityContext` | `{}` | Merged over the chart's pod security context (non-root uid 65532; the image is a static binary). |
| `agentccGateway.containerSecurityContext` | `{}` | Merged over the chart's container security context (read-only root filesystem). |
| `agentccGateway.nodeSelector` | `{}` | Node selector. Empty: the top-level `nodeSelector`. |
| `agentccGateway.tolerations` | `[]` | Tolerations. Empty: the top-level `tolerations`. |
| `agentccGateway.affinity` | `{}` | Affinity. Empty: the top-level `affinity`. |
| `agentccGateway.topologySpreadConstraints` | `[]` | Topology spread constraints. Empty: the top-level `topologySpreadConstraints`. |
| `serving.enabled` | `false` | Embedding model server for embedding-based evals, knowledge bases, Vector DB columns and (with an Enterprise Edition license) Error Feed clustering [MODEL_SERVING_URL]. Off: those features are unavailable and the setup screen marks them off. |
| `serving.image.registry` | `""` | Registry. Empty: `image.registry`. |
| `serving.image.repository` | `"futureagi/serving"` | Repository of the model server image. |
| `serving.image.tag` | `""` | Tag. Empty: `image.tag`, else the chart's appVersion. Append `-gpu` for the CUDA image (linux/amd64). |
| `serving.image.digest` | `""` | Optional digest (`sha256:...`) pinned after the tag. |
| `serving.image.pullPolicy` | `""` | Pull policy. Empty: `image.pullPolicy`. |
| `serving.replicas` | `1` | Replicas. |
| `serving.resources` | see values.yaml | Resources of each model server pod (add `nvidia.com/gpu` for the GPU image). |
| `serving.persistence.enabled` | `false` | Keep downloaded models on a volume (ReadWriteOnce: one replica). Off: an emptyDir, downloaded again after each restart. |
| `serving.persistence.size` | `"20Gi"` | Size of the model cache. |
| `serving.persistence.storageClass` | `""` | StorageClass of the model cache. Empty: `global.storageClass`, else the cluster default. |
| `serving.extraEnv` | `{}` | Extra environment variables (e.g. TEXT_EMBEDDING_MODEL), as `NAME: value`. |
| `serving.podAnnotations` | `{}` | Pod annotations. |
| `serving.podLabels` | `{}` | Extra pod labels. |
| `serving.podSecurityContext` | `{}` | Merged over the chart's pod security context (non-root uid 1000). |
| `serving.containerSecurityContext` | `{}` | Merged over the chart's container security context. |
| `serving.nodeSelector` | `{}` | Node selector. Empty: the top-level `nodeSelector`. |
| `serving.tolerations` | `[]` | Tolerations. Empty: the top-level `tolerations`. |
| `serving.affinity` | `{}` | Affinity. Empty: the top-level `affinity`. |
| `codeExecutor.enabled` | `false` | nsjail sandbox for custom code evals. Uses `privileged: false`, non-root UID/GID 65534 and a read-only root filesystem. Drops ALL capabilities, then adds NET_ADMIN; `allowPrivilegeEscalation: true` permits the fixed init launcher's file capabilities, dropped before the server starts. nsjail uses an unprivileged user namespace. Baseline and Restricted Pod Security are not supported (NET_ADMIN, seccomp/AppArmor). Use a privileged-level namespace label or equivalent exemption; the cluster must allow unprivileged user namespaces. |
| `codeExecutor.localFallback` | `false` | [CODE_EXECUTOR_LOCAL_FALLBACK] Leave `false`: eval code never runs inside the worker pods. `true` with the sandbox off is refused, unless `CODE_EXECUTOR_URL` in `config.extraEnv` (or in both `backend.extraEnv` and `worker.extraEnv`) names a sandbox of your own. Without a sandbox, code evals fail with "Code executor unavailable"; set `codeExecutor.enabled` to run them. |
| `codeExecutor.image.registry` | `""` | Registry. Empty: `image.registry`. |
| `codeExecutor.image.repository` | `"futureagi/code-executor"` | Repository of the code sandbox image. |
| `codeExecutor.image.tag` | `""` | Tag. Empty: `image.tag`, else the chart's appVersion. |
| `codeExecutor.image.digest` | `""` | Optional digest (`sha256:...`) pinned after the tag. |
| `codeExecutor.image.pullPolicy` | `""` | Pull policy. Empty: `image.pullPolicy`. |
| `codeExecutor.replicas` | `1` | Replicas. |
| `codeExecutor.resources` | see values.yaml | Resources of each sandbox pod. |
| `codeExecutor.allowInternetEgress` | `false` | Let eval code share the pod network and (with `networkPolicy.enabled`) reach the public internet (private, link-local and metadata ranges stay blocked). `false` (default) isolates each nsjail run in its own network namespace and blocks non-DNS egress. |
| `codeExecutor.confinement` | `"profiles"` | Container confinement profiles (`profiles`: named `futureagi/fa-code-executor.json` seccomp + `localhost/fa-code-executor` AppArmor; `relaxed`: `Unconfined`/`unconfined` opt-out). |
| `codeExecutor.extraEnv` | `{}` | Extra environment variables, as `NAME: value`. |
| `codeExecutor.podAnnotations` | `{}` | Pod annotations. |
| `codeExecutor.podLabels` | `{}` | Extra pod labels. |
| `codeExecutor.nodeSelector` | `{}` | Node selector. Empty: the top-level `nodeSelector`. |
| `codeExecutor.tolerations` | `[]` | Tolerations. Empty: the top-level `tolerations`. |
| `codeExecutor.affinity` | `{}` | Affinity. Empty: the top-level `affinity`. |
| `bootstrap.installHook` | `"auto"` | When the job runs on install. `auto`: pre-install when every datastore is external (the app starts on a ready schema), post-install when any is bundled (they must exist first). It always runs pre-upgrade. Argo CD runs a pre-install job in PreSync, a post-install one after the bundled datastores and before the rest of the release. |
| `bootstrap.propertyCatalog` | `true` | Create the observed-attribute index database and its two ClickHouse users (needs CREATE USER and GRANT). `false`: create them yourself. |
| `bootstrap.waitTimeoutSeconds` | `600` | Seconds to wait for each datastore to accept connections. |
| `bootstrap.clickhouseTimeoutSeconds` | `600` | Deadline of the ClickHouse schema step, in seconds. |
| `bootstrap.backoffLimit` | `5` | Retries of a failed job. During an upgrade a migration can lose a lock to the running release and pass on the next try. |
| `bootstrap.activeDeadlineSeconds` | `1080` | Deadline of the whole job, in seconds. Keep it below `helm install/upgrade --timeout` (20m in every documented command), so Helm reports how the job ended; raise both together for a long migration. |
| `bootstrap.waitForRollout` | `true` | After an upgrade, the post-upgrade job encrypts stored API keys and credentials only once no pod of the earlier release is left, which cannot read them encrypted. It waits until 300 seconds before its deadline, then changes nothing and says so. `false`: it starts at once, for example when a workload of the release is scaled to zero. |
| `bootstrap.ttlSecondsAfterFinished` | `86400` | Seconds a finished job (and its logs) is kept. `0`: deleted as soon as it finishes. Empty: kept until the next install or upgrade replaces it. |
| `bootstrap.resources` | see values.yaml | Resources of the bootstrap job. |
| `bootstrap.serviceAccount.create` | `true` | Create a dedicated ServiceAccount for the job (it exists before any other resource on install). |
| `bootstrap.serviceAccount.name` | `""` | Name of the job's ServiceAccount. Empty: <fullname>-bootstrap when created, else the namespace default. |
| `bootstrap.serviceAccount.annotations` | `{}` | Annotations, e.g. for cloud IAM database authentication. |
| `bootstrap.podAnnotations` | `{}` | Pod annotations. |
| `bootstrap.extraVolumes` | `[]` | Extra volumes, e.g. the CA of `postgres.external.sslMode=verify-full`. Empty: `backend.extraVolumes`. |
| `bootstrap.extraVolumeMounts` | `[]` | Extra volume mounts. Empty: `backend.extraVolumeMounts`. |
| `bootstrap.admin.existingSecret` | `""` | Existing Secret with the admin's email, name and password (the sign-up rules: 8+ characters, not a common password, not all digits). Empty: create the first account yourself (install notes, step 3). |
| `bootstrap.admin.emailKey` | `"email"` | Key of the email in `existingSecret`. |
| `bootstrap.admin.nameKey` | `"name"` | Key of the full name in `existingSecret`. |
| `bootstrap.admin.passwordKey` | `"password"` | Key of the password in `existingSecret`. |
| `ingress.enabled` | `false` | One Ingress for the UI, the API and OTLP/HTTP. |
| `ingress.className` | `""` | IngressClass, e.g. `nginx`. |
| `ingress.annotations` | `{}` | Ingress annotations (e.g. cert-manager, proxy body size and timeouts for uploads and WebSockets). |
| `ingress.tls` | `[]` | TLS entries, e.g. `[{secretName: futureagi-tls, hosts: [futureagi.example.com, api.futureagi.example.com]}]`. Hosts listed here get https URLs. |
| `ingress.app.host` | `""` | Host of the UI. |
| `ingress.api.host` | `""` | Host of the API. It must differ from the UI host: the API serves many top-level paths. |
| `ingress.otlp.enabled` | `true` | Route OTLP/HTTP (`/v1/traces`, `/tracer/v1/traces`) to fi-collector. |
| `ingress.otlp.host` | `""` | Host for OTLP/HTTP. Empty: the API host. |
| `ingress.objects.host` | `""` | Host of the bundled object storage (`objectStorage.mode=bundled`), for browser downloads [MINIO_URL]. Evaluation only, like the bundled storage itself: it publishes the bucket through the Ingress. Empty: not exposed. |
| `ingress.websocket.enabled` | `false` | A second Ingress for the API's WebSocket paths (`/ws/`) with its own annotations, so long-lived connections get long timeouts without raising them for every request. Same class, host and TLS as the main one. |
| `ingress.websocket.annotations` | `{}` | Annotations of the WebSocket Ingress, over `ingress.annotations`. ingress-nginx: `nginx.ingress.kubernetes.io/proxy-read-timeout: "3600"` and `proxy-send-timeout: "3600"`. Traefik has no per-Ingress timeout: raise the entrypoint's `respondingTimeouts` (examples/ingress-traefik.yaml). |
| `gatewayApi.enabled` | `false` | Render HTTPRoutes for the UI and the API (OTLP/HTTP on the exact paths `/v1/traces` and `/tracer/v1/traces` to fi-collector), plus the optional routes below. URLs (`urls.*`) are derived from these hosts unless the ingress is on. |
| `gatewayApi.parentRefs` | `[]` | Gateways (and listeners) the routes attach to, e.g. `[{name: public, namespace: gateway-system, sectionName: https}]`. |
| `gatewayApi.tls` | `true` | The Gateway terminates TLS for these hosts: derived URLs use https. `false`: http. |
| `gatewayApi.annotations` | `{}` | Annotations on every route. |
| `gatewayApi.app.host` | `""` | Hostname of the UI. Empty: `ingress.app.host`. |
| `gatewayApi.api.host` | `""` | Hostname of the API. It must differ from the UI host. Empty: `ingress.api.host`. |
| `gatewayApi.otlp.enabled` | `true` | Route OTLP/HTTP to fi-collector [FI_COLLECTOR_PUBLIC_URL]. |
| `gatewayApi.otlp.host` | `""` | Hostname for OTLP/HTTP. Empty: the API host. |
| `gatewayApi.otlpGrpc.enabled` | `false` | A GRPCRoute for OTLP/gRPC (the TraceService) to fi-collector's gRPC port. The listener must accept HTTP/2 (HTTPS). |
| `gatewayApi.otlpGrpc.host` | `""` | Hostname for OTLP/gRPC; it must differ from the HTTP route hosts. |
| `gatewayApi.llmGateway.enabled` | `false` | An HTTPRoute to the LLM gateway (agentcc-gateway), for applications outside the cluster; every call needs a virtual key. It also opens the gateway in the NetworkPolicies. |
| `gatewayApi.llmGateway.host` | `""` | Hostname of the LLM gateway. It must differ from the app and API hosts: each route sends `/` to its own service. |
| `gatewayApi.llmGateway.timeout` | `"310s"` | Route timeout (Gateway API duration) of LLM calls; keep it above the gateway's `config.server.write_timeout`. Empty: the Gateway's default. |
| `gatewayApi.timeouts.request` | `"300s"` | Route timeout of API requests (Gateway API duration, e.g. `300s`). Empty: the Gateway's default, often 15 s, which cuts long requests. |
| `gatewayApi.timeouts.websocket` | `"24h"` | Route timeout of the WebSocket paths (`/ws/`). `0s` disables it where the Gateway supports that; some also need a backend or client traffic policy for idle connections (README). |
| `gatewayApi.gke.healthChecks.enabled` | `false` | GKE Gateway only: a HealthCheckPolicy (networking.gke.io/v1) for each Service the routes use. GKE's load balancer ignores readiness probes and sends `GET /` with the pod's IP as the Host, which the API (a redirect) and the collector's OTLP port (no `/`) fail; these probe the API's `/health/` with Host `localhost`, the collector's `/healthz` on its configured Pod admin port, the LLM gateway's `/readyz` and the UI's `/`. Needs the GKE Gateway controller (its CRDs). |
| `networkPolicy.enabled` | `true` | NetworkPolicies: the datastores, the gateway, serving and the code sandbox accept traffic only from this release's pods; the UI, API and collector also from `ingressFrom`. A component whose Service is a LoadBalancer or NodePort accepts any source on its Service ports. Egress is open, except for the code sandbox. On by default; `false` only where the cluster enforces isolation another way. |
| `networkPolicy.ingressFrom` | `[]` | Peers (NetworkPolicy `from` entries) that may reach the UI, API and collector, e.g. your ingress controller's namespace: `[{namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: ingress-nginx}}}]`. Empty: any source. |
| `serviceAccount.create` | `true` | Create a ServiceAccount for the application pods. |
| `serviceAccount.name` | `""` | Name. Empty: <fullname> when created, else the namespace default. |
| `serviceAccount.annotations` | `{}` | Annotations of the application pods' ServiceAccount. Object storage does not use them: it always authenticates with `objectStorage` keys. |
| `serviceAccount.automountServiceAccountToken` | `false` | Mount the ServiceAccount's token in the pods that run as it: the backend, workers, UI, collector, gateway and serving (never the code sandbox). The application does not call the Kubernetes API; turn it on for a sidecar that needs the token (e.g. a Vault agent). |
| `nodeSelector` | `{}` | Default node selector. |
| `tolerations` | `[]` | Default tolerations. |
| `affinity` | `{}` | Default affinity. |
| `topologySpreadConstraints` | `[]` | Default topology spread constraints of the application Deployments. Entries without a `labelSelector` get each component's. |
| `topologySpread.preset` | `"soft"` | Spread of the backend, UI, collector, gateway and worker pods that can run more than one replica and set no `topologySpreadConstraints`: `soft` prefers other zones and nodes, `hard` never puts two replicas on one node while another is free (needs at least two nodes), `none` leaves placement to the scheduler. Bundled datastores are never spread. |
| `priorityClassName` | `""` | PriorityClass of every pod. |
| `commonLabels` | `{}` | Extra labels on every resource. |
| `omega.enabled` | `false` | Run the Omega gateway, route `/omega/api` on the UI host to it, and give the API the session exchange's signing key, and the API and workers the revocation channel to Omega EE. Needs `omega.issuer`, `omega.hostEvents`, `omega.gateway.image`, `omega.gateway.ee.url`, `omega.gateway.jwks` and `omega.gateway.rateLimitRedis`; the chart says which is missing. |
| `omega.issuer.url` | `""` | [OMEGA_SQUAD_DELEGATION_ISSUER, OMEGA_ASSERTION_ISSUER] Issuer URL the session exchange signs as (https). Omega EE trusts it through the matching public JWKS (omega-os `hostAssertions.issuer`). |
| `omega.issuer.keyId` | `""` | [OMEGA_SQUAD_DELEGATION_KEY_ID] `kid` of the signing key; the public JWKS needs a key with this id. |
| `omega.issuer.privateKey.existingSecret` | `""` | Existing Secret with the RSA private key (2048 bits or more, PEM), mounted read-only at /var/run/secrets/futureagi/omega-issuer with mode 0440: owned by root and readable through the pod's fsGroup, never by other users [OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE]. Only the API pods mount it. |
| `omega.issuer.privateKey.key` | `"private.pem"` | Key of the PEM in `existingSecret`. |
| `omega.hostEvents.url` | `""` | [OMEGA_HOST_EVENTS_URL] Omega EE's revocation receiver as the API and worker pods reach it inside the cluster, `https://<ee>/host/events` (a DNS name or IPv4 address, an optional port 1-65535, no user, query or fragment), e.g. `https://omega-os.omega.svc:8443/host/events`. Set it here only: an extraEnv or secrets.extra entry naming any OMEGA_HOST_EVENTS_* variable is refused. Required with `omega.enabled`: without it a member removed or downgraded here keeps their open Omega Console streams for up to 15 minutes. |
| `omega.hostEvents.keyId` | `""` | [OMEGA_HOST_EVENTS_KEY_ID] Id of the shared secret: the `keyId` Omega EE lists it under in its OMEGA_HOST_EVENTS_SECRETS_FILE (letters, digits, `.` `_` `-`, starting with a letter or digit; at most 64). Required with `omega.enabled`. |
| `omega.hostEvents.existingSecret` | `""` | Existing Secret with the raw shared secret (32 bytes or more), e.g. `omega-host-events`, mounted read-only at /var/run/secrets/futureagi/omega-host-events with mode 0440: owned by root and readable through the pod's fsGroup, never by other users [OMEGA_HOST_EVENTS_SECRET_FILE]. The API and every worker pod mount it. Required with `omega.enabled`. EE holds the same secret in its own format (README "Omega host events secret"). |
| `omega.hostEvents.secretKey` | `"secret"` | Key of the shared secret in `existingSecret`. |
| `omega.hostEvents.allowHttp` | `false` | [OMEGA_HOST_EVENTS_ALLOW_HTTP] Accept a plain `http` `url`, on a private network only: the events are signed, not encrypted. Off: the chart, and the pods, refuse it. |
| `omega.hostEvents.ca.existingSecret` | `""` | Existing Secret with the PEM CA that signed Omega EE's certificate at `url` (e.g. omega-internal-ca), mounted read-only at /etc/futureagi/omega-host-events-ca on the API and worker pods [OMEGA_HOST_EVENTS_CA_FILE]. The sender checks EE's certificate against it alone, and no other outbound call of those pods changes its trust. Empty, with `existingConfigMap` empty too: `omega.gateway.upstreamCa`, the CA the gateway trusts EE with; with neither, the pods' default trust (`global.caBundle` when set, else public roots). Use this or `existingConfigMap`. |
| `omega.hostEvents.ca.existingConfigMap` | `""` | Existing ConfigMap with it instead. |
| `omega.hostEvents.ca.key` | `"ca.crt"` | Key of the PEM CA. |
| `omega.internalToken.existingSecret` | `""` | [OMEGA_EE_INTERNAL_TOKEN] Existing Secret with the shared service token authenticating internal ownership verification requests with Omega EE when `omega.enabled` is true. Empty: falls back to `secrets.omegaEeInternalToken` when set. |
| `omega.internalToken.secretKey` | `"token"` | Key of the shared service token in `existingSecret`. |
| `omega.osApiKey.existingSecret` | `""` | [OMEGA_OS_API_KEY] Existing Secret with the operator API key authenticating connector-trigger dispatch requests to Omega EE when `omega.enabled` is true. Empty: falls back to `secrets.omegaOsApiKey` when set. |
| `omega.osApiKey.secretKey` | `"key"` | Key of the operator API key in `existingSecret`. |
| `omega.triggerAssertion.existingSecret` | `""` | [OMEGA_TRIGGER_ASSERTION_SECRET] Existing Secret with the dedicated HMAC-SHA256 signing secret for X-Omega-Tenant-Assertion headers on connector-trigger dispatch requests to Omega EE when `omega.enabled` is true. Empty: falls back to `secrets.omegaTriggerAssertionSecret` when set. |
| `omega.triggerAssertion.secretKey` | `"secret"` | Key of the tenant assertion signing secret in `existingSecret`. |
| `omega.internalTls.enabled` | `true` | A TLS listener on the API pods for the gateway and Omega EE (the session exchange and the observe-target lookup): a ghostunnel sidecar in front of the API's own port, added to the API Service as `https-internal`. Off: set `omega.gateway.sessionExchangeUrl` to another HTTPS URL of the API. |
| `omega.internalTls.port` | `8443` | Container and Service port of the internal TLS listener. |
| `omega.internalTls.existingSecret` | `""` | Existing `kubernetes.io/tls` Secret with the listener's certificate and key. Its SANs must cover the API Service's names: `<backend>`, `<backend>.<namespace>`, `<backend>.<namespace>.svc` and `<backend>.<namespace>.svc.cluster.local`. Empty: a cert-manager Certificate from `certManager.issuerRef`. |
| `omega.internalTls.certManager.issuerRef` | `{}` | cert-manager issuer of the listener's certificate when `existingSecret` is empty, e.g. `{kind: Issuer, name: omega-internal-ca}`: a CA issuer whose CA the gateway (`omega.gateway.upstreamCa`) and EE trust. |
| `omega.internalTls.certManager.duration` | `"2160h"` | Lifetime of the certificate. |
| `omega.internalTls.certManager.renewBefore` | `"360h"` | Renew it this long before it expires. The sidecar re-reads the files every `reloadInterval`. |
| `omega.internalTls.reloadInterval` | `"300s"` | How often the sidecar re-reads its certificate and key (ghostunnel `--timed-reload`). |
| `omega.internalTls.image.registry` | `"docker.io"` | Registry of the TLS sidecar image. |
| `omega.internalTls.image.repository` | `"ghostunnel/ghostunnel"` | Repository of the TLS sidecar image (ghostunnel: a TCP-level TLS proxy, so event streams and uploads pass unbuffered). |
| `omega.internalTls.image.tag` | `"v1.11.3"` | Tag. |
| `omega.internalTls.image.digest` | see values.yaml | Digest of that tag's multi-arch index; keep it pinned. |
| `omega.internalTls.image.pullPolicy` | `""` | Pull policy. Empty: `image.pullPolicy`. |
| `omega.internalTls.resources` | see values.yaml | Resources of the TLS sidecar. |
| `omega.internalTls.allowFrom` | `[]` | Peers (NetworkPolicy `from` entries) that may reach the listener besides this release's pods, with `networkPolicy.enabled`: Omega EE's pods, e.g. `[{namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: omega}}, podSelector: {matchLabels: {app.kubernetes.io/name: omega-os}}}]`. Empty: this release's pods only. |
| `omega.gateway.image.registry` | `""` | Registry. Empty: `image.registry`. |
| `omega.gateway.image.repository` | `"futureagi/omega-gateway"` | Repository of the gateway image (built from services/omega-gateway; not published with the platform yet). |
| `omega.gateway.image.tag` | `""` | Tag. Required with `omega.enabled` (or a digest): no gateway image is published under the chart's appVersion. |
| `omega.gateway.image.digest` | `""` | Optional digest (`sha256:...`) pinned after the tag. |
| `omega.gateway.image.pullPolicy` | `""` | Pull policy. Empty: `image.pullPolicy`. |
| `omega.gateway.replicas` | `2` | Replicas when autoscaling is off. Rate limits hold across replicas (they live in Redis). |
| `omega.gateway.preStopSleepSeconds` | `5` | Seconds each gateway pod waits before it stops (preStop, the kubelet's sleep action: Kubernetes 1.30 or newer), so Services stop sending it requests first. 0: none. |
| `omega.gateway.drainMs` | `10000` | [OMEGA_GATEWAY_DRAIN_MS] On SIGTERM the gateway ends open event streams at once (browsers reconnect to another replica) and gives other in-flight requests this long (0-30000). |
| `omega.gateway.terminationGracePeriodSeconds` | `25` | Seconds a stopping gateway gets: at least the preStop sleep + `drainMs` + 5 s (its last span flush). The chart refuses less. |
| `omega.gateway.serviceAccount.create` | `true` | Run the gateway, the internet-facing pod, as its own ServiceAccount instead of the API's, so a workload-identity grant made to the API's account (the issuer key's secret, a cloud role) never reaches it. The gateway calls no Kubernetes API, so its token is never mounted, whatever `serviceAccount.automountServiceAccountToken` says. |
| `omega.gateway.serviceAccount.name` | `""` | Name of the gateway's ServiceAccount. Empty: <fullname>-omega-gateway when created, else the API's (`serviceAccount.name`). Set it with `create: false` to use one made outside the chart, e.g. bound to a cloud identity before the install. |
| `omega.gateway.serviceAccount.annotations` | `{}` | Annotations of the gateway's ServiceAccount, e.g. a cloud identity binding. |
| `omega.gateway.ee.url` | `""` | [OMEGA_REMOTE_BASE_URL] HTTPS URL of Omega EE as the gateway reaches it inside the cluster, e.g. `https://omega-os.omega.svc:8443` (omega-os with `tls.enabled`). Required. Never route browsers to EE directly. |
| `omega.gateway.ee.readyPath` | `"/readyz"` | [OMEGA_GATEWAY_EE_READY_PATH] EE path probed by gateway `/readyz`; probes require HTTP 200, `application/json`, and a JSON object containing `status: "ready"` and `ready: true` in at most 64 KiB; redirects and other responses fail; results are cached. |
| `omega.gateway.sessionExchangeUrl` | `""` | [OMEGA_SESSION_EXCHANGE_URL] HTTPS URL of the session exchange. Empty: the API's internal TLS listener, `https://<backend>.<namespace>.svc:<omega.internalTls.port>/accounts/omega/session-exchange/`. |
| `omega.gateway.jwks.existingConfigMap` | `""` | Existing ConfigMap with the issuer's public JWKS (`{"keys": [...]}`, public keys only), mounted at /etc/omega-gateway/jwks [OMEGA_ASSERTION_JWKS_FILE]. The gateway checks every assertion's signature with it. Use this or `existingSecret`. |
| `omega.gateway.jwks.existingSecret` | `""` | Existing Secret with the JWKS instead of a ConfigMap. |
| `omega.gateway.jwks.key` | `"jwks.json"` | Key of the JWKS in the ConfigMap or Secret. |
| `omega.gateway.rateLimitRedis.existingSecret` | `""` | Existing Secret with the rate-limit store's URL, `redis://` or `rediss://` with a database 0-15 [OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL]. Required: limits must hold across replicas. If Redis fails, reads fall back to per-replica limits and writes and model starts are refused (owner decision OD-07). |
| `omega.gateway.rateLimitRedis.key` | `"url"` | Key of the URL in `existingSecret`. |
| `omega.gateway.authRevocationRedis.existingSecret` | `""` | Optional existing Secret with Django's revocation Redis URL, `rediss://` (or `redis://` when `omega.gateway.extraEnv.OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD=on`) [OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL]. Empty: defaults to the stack Redis DB 0 URL (`futureagi.redis.url`) so API-key assertion pooling is on by default (also setting `OMEGA_GATEWAY_ALLOW_INSECURE_REDIS_IN_CLOUD=on` when stack Redis is non-TLS unless explicitly set to `off`). Set `extraEnv.OMEGA_GATEWAY_AUTH_REVOCATION_REDIS_URL: ""` to disable assertion pooling explicitly. |
| `omega.gateway.authRevocationRedis.key` | `"url"` | Key of the URL in `existingSecret`. |
| `omega.gateway.allowedOrigins` | `[]` | [OMEGA_ALLOWED_ORIGINS] HTTPS browser origins allowed to call the gateway. Empty: the UI's URL (`urls.app`, else the ingress or Gateway API host). |
| `omega.gateway.trustedProxyHops` | `1` | [OMEGA_GATEWAY_TRUSTED_PROXY_HOPS] Proxies in front of the gateway whose X-Forwarded-For entries are believed, 0-5 (an ingress controller in front is 1; add one per load balancer that appends to it). |
| `omega.gateway.maxBodyBytes` | `1048576` | [OMEGA_MAX_BODY_BYTES] Largest JSON request body, in bytes. |
| `omega.gateway.maxBundleBytes` | `67108864` | [OMEGA_MAX_BUNDLE_BYTES] Largest deployment bundle or sandbox file upload, in bytes. Keep the ingress's body limit at least this (`omega.ingress.annotations`). |
| `omega.gateway.upstreamCa.existingSecret` | `""` | Existing Secret with the PEM CA that signed EE's and the internal TLS listener's certificates, added to Node's trust store [NODE_EXTRA_CA_CERTS]. Empty: `global.caBundle` when set, else public roots only. Use this or `existingConfigMap`. The API and worker pods check EE's certificate for `omega.hostEvents` against it too, unless `omega.hostEvents.ca` names another. |
| `omega.gateway.upstreamCa.existingConfigMap` | `""` | Existing ConfigMap with it instead. |
| `omega.gateway.upstreamCa.key` | `"ca.crt"` | Key of the PEM CA. |
| `omega.gateway.console.enabled` | `false` | Serve the Omega Console on its own origin from the gateway's second listener [OMEGA_CONSOLE_ORIGIN] (Console plan P6, D1): its own CSP with `frame-ancestors` the UI origin, pre-minted keys only. Needs `host`, and either a gateway image that holds the Console build (`staticDir`) or an opt-in `bundleImage.repository` (initContainer unpacking an `omega-console-static` bundle into a read-only emptyDir once published). |
| `omega.gateway.console.host` | `""` | Host of the Console origin, routed by the Omega Ingress or Gateway API route. It must differ from the UI and API hosts, and `ingress.tls` (or the Gateway listener) must cover it. |
| `omega.gateway.console.staticDir` | `""` | [OMEGA_CONSOLE_STATIC_DIR] Absolute path of the Console build inside the gateway container. Defaults to `/srv/omega-console` when `bundleImage.repository` is set; empty with no `bundleImage.repository` serves the Console origin API only. |
| `omega.gateway.console.trustedTypes` | `"report"` | [OMEGA_CONSOLE_TRUSTED_TYPES] `report` or `enforce`. |
| `omega.gateway.console.bundleImage.registry` | `"us-central1-docker.pkg.dev"` | Registry of the opt-in Omega Console static bundle image (once published by omega-ee's `publish-ee-registry` workflow). Empty: `image.registry`. |
| `omega.gateway.console.bundleImage.repository` | `""` | Opt-in repository of the prebuilt Omega Console static bundle image (empty by default so `omega.gateway.console.enabled=true` never pulls an unpublished image or shadows `staticDir`). Once published, set e.g. `futureagiprimary/omega-ee/omega-console-static` (and pin `digest`) to enable an initContainer that copies `sourceDir` into an emptyDir mounted read-only at `staticDir` (default `/srv/omega-console`). |
| `omega.gateway.console.bundleImage.tag` | `"1.0.0"` | Tag of the Console bundle image when `repository` is set (required with `repository` unless `digest` is set). |
| `omega.gateway.console.bundleImage.digest` | `""` | Digest of the Console bundle image (`sha256:...`; recommended once published). |
| `omega.gateway.console.bundleImage.pullPolicy` | `""` | Pull policy of the Console bundle image. Empty: `image.pullPolicy`. |
| `omega.gateway.console.bundleImage.sourceDir` | `"/srv/omega-console"` | Absolute path of the built Console files inside `bundleImage`. |
| `omega.gateway.otlp.tracesUrl` | `""` | [OMEGA_GATEWAY_OTLP_TRACES_URL] HTTPS OTLP/HTTP traces endpoint of a Future AGI Observe project for the gateway's request spans. Empty: no spans (the JSON access log on stdout stays). |
| `omega.gateway.otlp.project` | `"omega-console-ops"` | [OMEGA_GATEWAY_OTLP_PROJECT] Observe project of the spans. |
| `omega.gateway.otlp.credentials.existingSecret` | `""` | Existing Secret with `{"apiKey": ..., "secretKey": ...}` for that project, mounted read-only [OMEGA_GATEWAY_OTLP_CREDENTIALS_FILE]. |
| `omega.gateway.otlp.credentials.key` | `"credentials.json"` | Key of the JSON in `existingSecret`. |
| `omega.gateway.service.type` | `"ClusterIP"` | Service type of the gateway. Keep it ClusterIP: browsers reach it through the ingress. |
| `omega.gateway.service.port` | `8080` | Service port of the gateway's API listener. |
| `omega.gateway.service.consolePort` | `8081` | Service port of the Console-origin listener (`console.enabled`). |
| `omega.gateway.service.annotations` | `{}` | Service annotations. |
| `omega.gateway.resources` | see values.yaml | Resources of each gateway pod. Responses are piped, never buffered, so memory stays flat during large downloads. |
| `omega.gateway.autoscaling.enabled` | `false` | HorizontalPodAutoscaler for the gateway. |
| `omega.gateway.autoscaling.minReplicas` | `2` | Minimum replicas. |
| `omega.gateway.autoscaling.maxReplicas` | `6` | Maximum replicas. |
| `omega.gateway.autoscaling.targetCPUUtilizationPercentage` | `70` | Target average CPU utilization (percent of requests). |
| `omega.gateway.autoscaling.targetMemoryUtilizationPercentage` | `""` | Target average memory utilization (percent of requests). Empty: not used. |
| `omega.gateway.autoscaling.behavior` | `{}` | HorizontalPodAutoscaler `behavior` (autoscaling/v2). Empty: the Kubernetes defaults. |
| `omega.gateway.pdb.enabled` | `true` | PodDisruptionBudget for the gateway. |
| `omega.gateway.pdb.maxUnavailable` | `1` | At most this many gateway pods down during voluntary disruptions. |
| `omega.gateway.extraEnv` | `{}` | Extra environment variables of the gateway, as `NAME: value` (they win over the chart's). |
| `omega.gateway.podAnnotations` | `{}` | Pod annotations. |
| `omega.gateway.podLabels` | `{}` | Extra pod labels. |
| `omega.gateway.podSecurityContext` | `{}` | Merged over the chart's pod security context (non-root uid 1000, the image's `node` user). |
| `omega.gateway.containerSecurityContext` | `{}` | Merged over the chart's container security context (read-only root filesystem). |
| `omega.gateway.nodeSelector` | `{}` | Node selector. Empty: the top-level `nodeSelector`. |
| `omega.gateway.tolerations` | `[]` | Tolerations. Empty: the top-level `tolerations`. |
| `omega.gateway.affinity` | `{}` | Affinity. Empty: the top-level `affinity`. |
| `omega.gateway.topologySpreadConstraints` | `[]` | Topology spread constraints. Empty: the top-level `topologySpreadConstraints`. |
| `omega.ingress.annotations` | `{}` | Annotations of the Omega Ingress (`/omega/api` on the UI host, and the Console host), over `ingress.annotations`. Event streams need unbuffered responses and long read timeouts, uploads a body limit of at least `omega.gateway.maxBundleBytes`; ingress-nginx: `nginx.ingress.kubernetes.io/proxy-buffering: "off"`, `proxy-request-buffering: "off"`, `proxy-read-timeout: "3600"`, `proxy-send-timeout: "3600"`, `proxy-body-size: 64m`. |
| `omega.ingress.timeout` | `"1h"` | Gateway API only: timeout of the `/omega/api` route (event streams stay open for minutes). Empty: the Gateway's default. |
<!-- values-table:end -->
