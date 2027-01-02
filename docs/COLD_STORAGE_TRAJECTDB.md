# TrajectDB cold storage

TrajectDB v1.14.2 can keep the local write path durable while publishing
immutable manifests and blocks to GCS, S3 or a filesystem object store. Future
AGI uses this as an opt-in storage tier. The default Compose files and the Helm
chart leave it disabled, so a development install remains local and
zero-configuration.

## Architecture

The writer runs with an object-store URI and `--object-store-primary`. Primary
mode keeps the normal local WAL and evaluation, memory and plan data on the
`/data` volume. It also publishes immutable cold objects at the configured
interval. A restart therefore retains local memories and plans while cold
segments remain available from the object store. Do not substitute
`--stateless-s3` for primary mode. Stateless mode uses a fresh scratch area and
loses local memories and plans on restart.

The writer's remote-read path has two caches. `--block-cache-mb` is the RAM LRU
budget. `--nvme-cache-dir` and `--nvme-cache-gb` are a local disk block cache
for Range-GET reads. The Helm chart uses an `emptyDir` at
`/var/cache/trajectdb`. Production clusters should place that directory on a
node-local NVMe-backed storage class or replace the volume in a deployment
overlay. Cache contents are disposable and never replace the object store or
the `/data` PVC.

> [!WARNING]
> **Keep the writer's `/data` PVC intact for `custom_tables`.**
> In TrajectDB `v1.14.2` through `v1.14.16`, a writable
> `trajectdb serve --object-store-primary` node recovers built-in `spans`,
> `eval_lsm`, and `merkle` state from the object store on cold boot, but opens
> `custom_tables` from its local `/data` directory and marks its catalog
> unpublished. **Never** restart a writable `serve --object-store-primary` pod
> with a wiped `/data` volume pointed at an object-store prefix that already
> holds published `custom_tables`: its empty local catalog can overwrite the
> remote `custom_tables` manifest on the next publish cycle. Always retain the
> writer's persistent `/data` PVC (or restore `/data/custom_tables/` via
> `trajectdb restore` / Multi-Raft snapshot install before starting). Stateless
> read-only `trajectdb reader` pods do mount both `spans` and `custom_tables`
> directly from the object store without a `/data` PVC.

TrajectDB's optional `--auto-tenant-compaction` performs online tenant-
partitioned `0xB4 SCOL` compaction. It is enabled by the cold-storage Helm
overlay and Compose overlay defaults.

> [!NOTE]
> **`lww_unreconciled` readiness and reconcile behaviour.**
> In TrajectDB, `/data/lww_unreconciled` is normal operational state created by
> any write carrying `_version`/`is_deleted` or duplicate `(trace_id, span_id)`
> rewrite. `/healthz` and `/readyz` intentionally stay `200 OK` because
> read-time LWW deduplication stays active and accurate. All Docker healthchecks
> and Kubernetes readiness probes therefore gate on `/readyz` alone (without
> `test ! -e /data/lww_unreconciled`) in both primary and non-primary modes.
>
> For `--object-store-primary` writers in TrajectDB `v1.14.8+`,
> `reconcile_lww_full()` also intentionally returns without deleting
> `/data/lww_unreconciled` so fail-closed read-time LWW deduplication stays
> active across cold segments (`LwwWinnerView`). Accordingly, both the Helm
> chart (when `trajectdb.bundled.objectStore.enabled=true` and
> `objectStore.primary=true`) and `deploy/docker-compose.cold-storage.yml`
> (when `TRAJECTDB_OBJECT_STORE_PRIMARY=true`) skip the local
> `trajectdb-reconcile` `OPTIMIZE TABLE spans FINAL` loop. Non-primary local
> writers keep the `trajectdb-reconcile` sidecar so `/data/lww_unreconciled` is
> periodically compacted and cleared.

> [!NOTE]
> **Span pricing.** Each writer sets `TRAJECTDB_AUTO_COST_ESTIMATION=false`.
> On TrajectDB `v1.14.8+`, this disables fallback pricing so the explicit
> `0.0` costs that `fi-collector` sends for free models stay zero. The pinned
> `v1.14.2` ignores the variable and starts normally, but can still replace
> explicit zero costs with estimates, even on free models. The newer CLI
> flag would prevent `v1.14.2` from starting.

## GCS and S3 authentication

On GCP or GKE, use Workload Identity or the VM service account. Set
`trajectdb.bundled.objectStore.serviceAccountAnnotations` to an annotation such
as `iam.gke.io/gcp-service-account: trajectdb@PROJECT.iam.gserviceaccount.com`.
The pod ServiceAccount is created only when annotations are supplied.

Compose and non-GCP hosts can use GCS HMAC credentials
(`GCS_HMAC_ACCESS_KEY_ID` and `GCS_HMAC_SECRET_ACCESS_KEY`) or S3 credentials
(`S3_ACCESS_KEY_ID` and `S3_SECRET_ACCESS_KEY`). Helm reads the GCS HMAC pair
from `objectStore.hmacExistingSecret`. Use a provider-specific secret manager
for production credentials.

`src/storage/gcs_store.rs` does not parse a
`GOOGLE_APPLICATION_CREDENTIALS` JSON keyfile directly. A mounted JSON keyfile
is not a valid substitute for the HMAC variables in Compose. GKE deployments
should use Workload Identity. Rehearsal VMs may use `GCS_USE_GCLOUD_AUTH=1`
when gcloud authentication is deliberately available.

## Compose

The base files remain unchanged when the cold-storage overlay is omitted. Opt
in with an object-store URI and layer the overlay after the Distributed and
production files.

```bash
export TRAJECTDB_OBJECT_STORE_URI=gs://my-bucket/futureagi/trajectdb
export TRAJECTDB_OBJECT_STORE_PRIMARY=true
export TRAJECTDB_OBJECT_STORE_PUBLISH_INTERVAL_MS=1000
export TRAJECTDB_NVME_CACHE_GB=20
export TRAJECTDB_BLOCK_CACHE_MB=1024

docker compose \
  -f docker-compose.distributed.yml \
  -f deploy/docker-compose.production.yml \
  -f deploy/docker-compose.cold-storage.yml up -d --wait
```

For S3, set the S3 credential variables (`S3_ACCESS_KEY_ID` and
`S3_SECRET_ACCESS_KEY`, or `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`) and
optional `TRAJECTDB_S3_ENDPOINT`, `TRAJECTDB_S3_REGION`, and
`TRAJECTDB_S3_CA_CERT`. For a local rehearsal, use a URI such as
`file:///var/lib/trajectdb/objects` and mount that directory into the
`trajectdb` service. `TRAJECTDB_GCS_ENDPOINT` is an optional GCS-compatible API
override. `TRAJECTDB_GCS_CA_CERT` and `TRAJECTDB_S3_CA_CERT` take a **file path**
inside the container (`--gcs-ca-cert` / `--s3-ca-cert`) pointing to a root CA
PEM bundle.

> [!IMPORTANT]
> **Minimal container images and HTTPS root CA bundles (`v1.14.2` vs `v1.14.8+`).**
> The `ghcr.io/future-agi/trajectdb:v1.14.2` image predates `ca-certificates` and
> omits `/etc/ssl/certs/ca-certificates.crt` (`v1.14.8+` images install
> `ca-certificates` in the Dockerfile). On `v1.14.2` (or any minimal image
> without system CA roots), both `trajectdb serve --object-store gs://...` (or
> HTTPS `s3://...`) and `trajectdb reader --object-store gs://...` exit
> immediately with `Error: Invalid argument: no system root CA bundle found; pass --ca-cert / --s3-ca-cert explicitly`
> unless an explicit CA bundle path is passed via `--gcs-ca-cert`
> (`TRAJECTDB_GCS_CA_CERT`) or `--s3-ca-cert` (`TRAJECTDB_S3_CA_CERT`). Use a
> `v1.14.8+` image or mount a root CA bundle explicitly:
> - **Compose:** bind-mount the host CA bundle (for example
>   `/etc/ssl/certs/ca-certificates.crt:/run/trajectdb/object-store-ca.crt:ro`)
>   and set `TRAJECTDB_GCS_CA_CERT=/run/trajectdb/object-store-ca.crt` (or
>   `TRAJECTDB_S3_CA_CERT=/run/trajectdb/object-store-ca.crt`).
> - **Helm:** mount a ConfigMap or Secret via `trajectdb.bundled.objectStore.caBundle`
>   (or `global.caBundle`) as shown below.

The tier variables are consumed by the management command rather than by the
TrajectDB process itself. Because the command is allowlisted as an operator
command under Future AGI's startup DB mutation guard, invoke it with the
operator mode variables set:

```bash
SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator \
  python manage.py apply_trajectdb_retention_policy --dry-run
SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator \
  python manage.py apply_trajectdb_retention_policy
```

The command validates `warm <= cold <= tape <= expire`, converts days to
seconds, and posts the resulting JSON to
`POST /api/v1/admin/retention/policy` using `TRAJECTDB_ADMIN_API_KEY` (falling
back to `TRAJECTDB_API_KEY`) and `TRAJECTDB_CA_CERT` for a private TLS CA.

## Helm

Enable the writer under `trajectdb.bundled.objectStore`.

```yaml
trajectdb:
  mode: bundled
  bundled:
    objectStore:
      enabled: true
      uri: gs://my-bucket/futureagi/trajectdb
      primary: true
      publishIntervalMs: 1000
      nvmeCacheGb: 20
      blockCacheMb: 1024
      autoTenantCompaction: true
      caBundle:
        configMap: trajectdb-object-store-ca
      serviceAccountAnnotations:
        iam.gke.io/gcp-service-account: trajectdb@my-project.iam.gserviceaccount.com
```

Create the CA bundle ConfigMap in the release namespace (compatible with Pod
Security `restricted`, no `hostPath` required):

```bash
kubectl -n futureagi create configmap trajectdb-object-store-ca \
  --from-file=ca.crt=/etc/ssl/certs/ca-certificates.crt
```

`objectStore.enabled` requires a non-empty `gs://`, `s3://` or `file:///` URI.
The chart mounts an NVMe cache `emptyDir`, passes the writer flags, wires the
optional HMAC Secret, and—when `objectStore.caBundle` (or `global.caBundle`) is
configured—mounts the CA PEM bundle read-only and passes `--gcs-ca-cert` (for
`gs://`) or `--s3-ca-cert` (for `s3://`) to **both** the writer StatefulSet and
the `trajectdb-readers` Deployment. Explicit container file paths can also be
set directly via `objectStore.gcsCaCert` / `objectStore.s3CaCert`.
`bundled.tiering` stores the monotonic policy values used by the management
command. The chart refuses a non-monotonic sequence.

Set `bundled.readers.enabled` to run read-only `trajectdb reader` replicas.
Readers mount the same object-store URI, use their own NVMe and RAM cache
budgets, and are allowed only when the object-store writer is enabled and
primary. They do not receive a writable `/data` PVC; instead, each reader pod
mounts a dedicated `reader-data` `emptyDir` at `/var/lib/trajectdb-reader` and
passes `--data /var/lib/trajectdb-reader` (supported on both `v1.14.2` and
`v1.14.8+`) so TrajectDB has an explicit scratch and audit ledger location
without failing startup on `reader has no durable audit location`. Set
`trajectdb.bundled.readers.auditLogPath` if you ship reader audit logs to a
separate persistent or sidecar-collected path.

When `trajectdb.bundled.tls.enabled=true`, the server certificate in
`trajectdb.bundled.tls.existingSecret` must include Subject Alternative Names
(SANs) for both the in-cluster Service names (`DNS:<release>-trajectdb`,
`DNS:<release>-trajectdb.<namespace>.svc`,
`DNS:<release>-trajectdb.<namespace>.svc.cluster.local`) and pod loopback
(`DNS:localhost`, `IP:127.0.0.1`). The co-located `trajectdb-reconcile` sidecar
connects directly over `https://localhost:4318` so `lww_unreconciled` compaction
still reaches the local server even if Kubernetes removes a temporarily unready
pod from its Service endpoints (for example during startup or shutdown).

## Lifecycle policy

The native policy (`POST /api/v1/admin/retention/policy`) moves built-in
`spans` `.tseg` segments through Hot, Warm, Cold and Tape states, then expires
eligible data. `keep_eval_scores_forever` preserves evaluation scores when
traces expire. Custom tables are tiered into cold object storage as remote
`.ctseg`/`.ctidx`/`.pgm` objects via `--object-store-primary` and served
through the writer/reader NVMe and RAM Range-GET caches. The Future AGI
defaults are 7, 30, 90 and 365 days. The management command sends seconds
because that is the TrajectDB API contract. Always run the dry run and review
the response before applying a destructive expiration policy.

## Verification

The live test uses a real v1.14.2 binary and isolated ports. Run it from the
repository with the binary supplied by the TrajectDB release checkout.

```bash
TRAJECTDB_TEST_BINARY=/path/to/trajectdb \
  futureagi/.venv/bin/pytest -q \
  futureagi/tracer/services/trajectdb/tests/test_w9_cold_storage_live.py
```

Static deployment checks include the Compose contract, Helm smoke tests,
`values_docs.py --check`, `helm lint --strict`, and
`deploy/helm/futureagi/hack/rendered_checks.py`. To inspect rendered cold
storage manifests directly, render the `ci/trajectdb-cold-storage.yaml`
overlay and confirm the writer has `--object-store-primary`, the cache mount and
the HMAC references, while the reader uses `trajectdb reader`.
