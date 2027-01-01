# Verified Kubernetes upgrades

This is the operator-controlled Helm, Argo CD and Flux update path. It reuses
Future AGI's published chart, image digests and bootstrap job. It does not install
an in-cluster updater or give the application cluster-administration credentials.
The Compose automatic updater and its compatibility proofs do not authorize a
Kubernetes transition: storage, controllers and recovery procedures differ.

## Before approving a release

1. Read the target release notes, migration requirements and chart value changes.
   Do not assume that a patch/minor number proves schema compatibility. Review
   the running old version's ability to use the schema during migration and after
   a failure. If that cannot be established, use an operator-controlled maintenance
   outage rather than a rolling deployment with old writers still running.
2. Identify a recoverable, coordinated backup of PostgreSQL, ClickHouse, object
   storage, Temporal persistence and the application's encryption keys and secrets.
   Have a tested restore procedure for the actual external services/PVCs you use.
   A successful snapshot request or a previous Helm revision alone is not proof
   that the application data can be recovered. Follow the chart's
   [backup guidance](README.md#backup-and-restore).
3. Keep one deployment owner: direct Helm **or** Argo CD **or** Flux. Do not run
   `helm upgrade` against a release while another controller manages it. Commit
   non-secret values and keep credentials in existing Kubernetes Secrets or your
   secret-management system. Preserve installed datastore/PVC identities.
4. Authenticate the exact chart before allowing it into the deployment repository.
   Pin the chart digest and the target release's signing identity together. Retain
   the verification record beside the reviewed change, without credentials.

### Idle transactions on the bundled PostgreSQL

With `postgres.mode=bundled`, PostgreSQL ends a session that sits idle inside a
transaction for 60 seconds, so a stuck client cannot hold its locks. The
bootstrap job sets this on the application's database
(`idle_in_transaction_session_timeout`), and new connections pick it up without
a restart: with unchanged `postgres.bundled` values, an upgrade from v1.68.0
leaves the PostgreSQL pod running. Migrations and the chart's other jobs may
keep a transaction open until `bootstrap.activeDeadlineSeconds`; only with
`postgres.pooler.enabled` do migrations keep the 60 seconds.

- **Your own limit:** set `idle_in_transaction_session_timeout` in
  `postgres.bundled.parameters` (`0` for none). It then replaces the 60 seconds,
  and like any change of these parameters it restarts the bundled PostgreSQL.
  A limit you set yourself with `ALTER DATABASE` is kept. One set with
  `ALTER SYSTEM` is not used on this database: PostgreSQL prefers the
  database's own setting. Move it to `postgres.bundled.parameters`.
- **External PostgreSQL:** the chart never sets a limit there.
- **Rollback:** the limit stays on the database. To remove it, run
  `ALTER DATABASE <database> RESET idle_in_transaction_session_timeout;` as the
  database's owner. Do this before you go back to v1.68.0 with Metrics on
  (`METRICS_ENABLED`): that release's Metrics jobs hold their locks in an open
  transaction and can need more than 60 seconds. Connections that are already
  open keep the limit; the pods of the rollback open new ones.

### Opt-in proxy Secret (`global.proxy.existingSecret`) and separate collector admin Service (`fiCollector.service.separateAdminService`)

- **`global.proxy.existingSecret`**: When using an authenticated corporate proxy, store `httpProxy` and/or `httpsProxy` in a Kubernetes Secret and set `global.proxy.existingSecret` so outbound workloads read them via `secretKeyRef` instead of plaintext pod env vars. Existing plaintext `global.proxy.httpProxy`/`httpsProxy` values continue to render (with a NOTES reminder when credentials are embedded).
- **`fiCollector.service.separateAdminService`**: Defaults to `false` (port `9464` remains on the collector Service for existing `ClusterIP`, `helm test`, and ALB health-check setups). Set to `true` when exposing `fiCollector.service.type` as `LoadBalancer` or `NodePort` so the external Service publishes OTLP ports (`4317`/`4318`) only and port `9464` moves to an internal `ClusterIP` `<collector>-admin` Service.

### External GCS installs: set `objectStorage.privateBucket`

An install with `objectStorage.mode=external` and `objectStorage.backend=gcs`
upgrades without a change and keeps its one bucket. The app then writes a
`private_storage_insecure_gcs_single_bucket` error to its log at every start,
and `helm upgrade` prints a warning, until `objectStorage.privateBucket` is set.

Set it soon. Google Cloud Storage cannot apply per-prefix anonymous Deny
policies on a public upload bucket, so sharing one leaves `agent-fix/`,
`harness-sources/`, `knowledge-base/`, `compare/`, `harness-build-checkpoints/`,
`harness-customizations/` and the other private prefixes readable without a
signature.

A first install on GCS needs the private bucket: the chart refuses it without
`objectStorage.privateBucket`, or `config.extraEnv.ALLOW_INSECURE_GCS_SINGLE_BUCKET:
"true"` as a temporary override. A render without cluster access
(`helm template`, Argo CD) cannot tell the two apart and is not refused.

To move an install with `objectStorage.mode=external` and
`objectStorage.backend=gcs` to a private bucket:

1. Provision a dedicated private GCS bucket with uniform bucket-level access
   and public access prevention enforced, and grant the existing HMAC
   credentials object admin access on it.
2. Set `objectStorage.privateBucket` to that bucket name (must differ from
   `objectStorage.bucket`). Existing objects continue to be served via
   dual-read fallback (`PRIVATE_STORAGE_LEGACY_FALLBACK=true`) until backfilled.

External S3 and external MinIO installs without `objectStorage.privateBucket`
continue to render and fall back to `objectStorage.bucket` for one release with
an error log on startup; bundled MinIO automatically creates `futureagi-private`.
On external AWS S3 installs with dual-read fallback enabled
(`PRIVATE_STORAGE_LEGACY_FALLBACK=true`), grant the app IAM principal
`s3:ListBucket` on both `objectStorage.privateBucket` and `objectStorage.bucket`
alongside `s3:GetObject`, `s3:PutObject`, and `s3:DeleteObject`; without
`s3:ListBucket`, S3 returns `403 AccessDenied` instead of `NoSuchKey` for
missing objects and breaks legacy fallback reads.

### Sealing `OrgApiKey.secret_key` at rest (`FI_API_SECRET_PEPPER` and rollback order)

- **Shared `FI_API_SECRET_PEPPER` and `FI_API_SECRET_PEPPERS_RETIRED`.** The chart now wires `FI_API_SECRET_PEPPER` and `FI_API_SECRET_PEPPERS_RETIRED` from the application Secret to the backend, workers, bootstrap/migration Jobs, and `fi-collector`. Chart-managed installs generate a persistent 64-character `FI_API_SECRET_PEPPER` in `<fullname>-secrets` (preserved across upgrades). Installs using `secrets.existingSecret` mark both keys `optional: true` when not overridden inline so existing Secrets upgrade without `CreateContainerConfigError`; add `FI_API_SECRET_PEPPER` (at least 32 characters) to your existing Secret (or set `secrets.apiSecretPepper`) before sealing keys.
- **GitOps renders (`helm template`, Argo CD).** `lookup` cannot read the generated pepper back there, so a new one would be generated on every sync and every API key would return 401. The chart now refuses such a render unless `secrets.existingSecret` or `secrets.apiSecretPepper` is set. If an Argo CD install was relying on the chart's generated keys, copy `FI_API_SECRET_PEPPER` (and the other generated keys) out of `<fullname>-secrets` into the Secret named by `secrets.existingSecret` before this upgrade; see [API key pepper](README.md#api-key-pepper-fi_api_secret_pepper).
- **Rolling upgrade order.** Every `backend`, worker and `fi-collector` runs this release first; this release authenticates both legacy plaintext rows and `hmac-sha256$` hashes. The chart's `<release>-post-upgrade` Job then seals the keys with `reconcile_oss_upgrade_data --phase post-rollout`. The Job first waits until no earlier-release pod of them is left, also without `--wait`; if one still runs near its deadline it seals nothing and the keys keep working (see [Post-rollout credential backfill](#post-rollout-credential-backfill)). Upgrade any collector the chart does not manage to this release before the upgrade.
- **Before rolling back to an earlier release.** Earlier releases compare `secret_key = <plaintext>` directly in SQL and cannot authenticate sealed `enc::` rows. Before a Helm or image rollback (and before reversing `accounts` migration `0044_orgapikey_seal_secret_key`), stop this release's writers (`backend`, workers, `fi-collector`), run `seal_org_api_keys --reverse` while `INTEGRATION_ENCRYPTION_KEY` is still configured, then roll back, as [Restoring API key secrets before a rollback](#restoring-api-key-secrets-before-a-rollback) shows. For Compose installs, see [update/README.md](../../update/README.md#roll-back).

### Code executor confinement (`codeExecutor.enabled=true`)

`<release>-code-executor` no longer runs with `privileged: true`. With the
default `codeExecutor.confinement: profiles`, its pod requests the seccomp
profile `localhostProfile: futureagi/fa-code-executor.json` and the AppArmor
profile `localhost/fa-code-executor`. A node without those files cannot start
the new pod (`CreateContainerError`, or blocked by AppArmor). The rolling
update then stalls with the previous pods still serving code evals, and `helm
upgrade --wait` (or Argo CD / Flux health) does not finish. Before upgrading
an install that sets `codeExecutor.enabled=true`, do one of these:

1. Install `files/seccomp/fa-code-executor.json` as
   `/var/lib/kubelet/seccomp/futureagi/fa-code-executor.json` on every node
   that can schedule the code executor. Load `deploy/apparmor/fa-code-executor`
   (`-abi3` on AppArmor 3.x) into AppArmor on the same nodes.
2. Or, on managed node pools where you cannot place node files (stock
   GKE/EKS/AKS), set `codeExecutor.confinement=relaxed`. The pod stays
   non-privileged, with `Unconfined` seccomp and `unconfined` AppArmor.

Nodes must also allow unprivileged user namespaces. See the
[chart README](README.md#upgrading). Installs with `codeExecutor.enabled=false`
and `codeExecutor.localFallback=false`, the defaults, are unaffected.

**`codeExecutor.localFallback=true` with the sandbox off.** Releases up to
v1.68 then ran code evals inside the worker pods. This release never does:
custom code evals, the built-in ones (`is_json`, `equals`, `regex`,
`bleu_score` and others) and Python-code dataset columns run only in the
sandbox. The chart refuses these values before it changes anything, so the
running release keeps serving. Set `codeExecutor.enabled=true` with one of the
two options above, or point `CODE_EXECUTOR_URL` in `config.extraEnv` (or in
both `backend.extraEnv` and `worker.extraEnv`) at a sandbox of your own, or set
`codeExecutor.localFallback=false` to accept that these evals fail with
`Code executor unavailable`. The sandbox needs
`NET_ADMIN` at start and unprivileged user namespaces; a cluster that refuses
either cannot run code evals on this release.

### Check network defaults

`networkPolicy.enabled` now defaults to `true`, and `ALLOWED_HOSTS` and
`CORS_ALLOWED_ORIGINS` are never `*` unless you ask for it. Before upgrading,
confirm that nothing outside the release namespace calls a bundled datastore
or a ClusterIP gateway directly, and that every Host your clients send is
`urls.api` or listed in `config.allowedHosts`. See
[Secure network defaults](README.md#secure-network-defaults).

### Upgrading from chart 1.67.0 or earlier: `GATEWAY_POOL_MASTER_KEY`, URL rules, and telemetry default

No chart was published for 1.68.0, 1.68.1 and 1.68.2, so an installed chart is
1.67.0 or earlier. Upgrade from it to this release directly. Items 4 and 5 also
apply to releases installed from a v1.68 checkout.

Review each of these release changes before upgrading an existing release:

1. **Eighth application secret key (`GATEWAY_POOL_MASTER_KEY`).** The gateway now
   supports an encrypted Connected Accounts vault keyed by `GATEWAY_POOL_MASTER_KEY`
   (32 random bytes, URL-safe base64). Chart-generated Secrets add and preserve this
   key automatically on upgrade. If you manage your own Secret via
   `secrets.existingSecret` (including Argo CD / Flux installs created with the
   earlier seven-key template), the chart marks `GATEWAY_POOL_MASTER_KEY` as
   `optional: true` for self-hosted installs so the gateway pod upgrades cleanly
   with a per-pod ephemeral key instead of stalling in `CreateContainerConfigError`.
   With that ephemeral key, Connected Accounts are lost on every gateway restart,
   and `helm install`/`helm upgrade` print a NOTE about it. Hosted/cloud mode
   (`CLOUD_DEPLOYMENT`) always requires the key. A later release will require it
   for self-hosted installs too, so add `GATEWAY_POOL_MASTER_KEY` to your
   `secrets.existingSecret` (or pass `secrets.gatewayPoolMasterKey`) now.
2. **Stricter `ALLOWED_HOSTS` and `CORS_ALLOWED_ORIGINS` rules.** The chart now
   refuses wildcard `config.allowedHosts: "*"` or `config.corsAllowedOrigins: "*"`
   whenever a public URL, Ingress, or Gateway API route is configured, and requires
   a public URL (or explicit non-wildcard hostnames/origins) for production installs
   with external PostgreSQL. When no public URLs are set, `ALLOWED_HOSTS` defaults
   to localhost, the pod IP, and in-cluster service names, and `CORS_ALLOWED_ORIGINS`
   defaults to `http://localhost:3000`; list any additional hostnames or origins
   explicitly instead of `"*"`.
3. **Telemetry default changed to `false`.** `config.telemetry` now defaults to
   `false` (previously `true`). Set `config.telemetry: true` explicitly if you want
   to keep anonymous telemetry enabled.
4. **Model Hub credential Fernet encryption (`FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET`, rolling upgrade and rollback).**
   Model Hub provider API keys (`ApiKey.key`, `ApiKey.config_json`), workspace
   secrets (`SecretModel.key`), and custom model credentials (`CustomAIModel.key_config`)
   are written as `enc::` Fernet ciphertext by default, sealed with the
   chart's persistent `INTEGRATION_ENCRYPTION_KEY`. New pods read both `enc::`
   and the legacy salted-base64 values. The pre-upgrade bootstrap job runs
   `reconcile_oss_upgrade_data` in `expand` phase, which never converts these
   credentials; the post-rollout step
   (`python manage.py reconcile_oss_upgrade_data --phase post-rollout`)
   converts the remaining legacy rows in per-row transactions, is idempotent
   and reports rows it could not convert in `failed_rows` without changing them.
   - **Upgrading from a release that cannot read `enc::`:** pods of that
     release cannot read keys that new pods save during the rollout. To avoid
     that window, set `FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=false` in
     `config.extraEnv` for the rollout (new pods then keep writing legacy
     salted-base64 and the post-rollout step skips the conversion), and remove
     it once every old pod has exited, then run the post-rollout step.
   - **No persistent key:** with the flag unset and no valid persistent
     `INTEGRATION_ENCRYPTION_KEY`, credentials keep the legacy encoding and the
     backend logs `model_hub_credential_fernet_default_unavailable`. Setting
     the flag to `true` instead refuses to save a credential without a key.
   - **Rollback and repair:** before rolling back to an earlier release that
     cannot read `enc::` (v1.68.0 and older), with the writers stopped, set
     `FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=false` and run
     `python manage.py encrypt_provider_credentials --reverse` so all `enc::`
     credentials are converted back to legacy salted-base64 readable by old
     pods. If an old writer accidentally salt-wrapped an `enc::` row, new pods
     unwrap it transparently on read and `encrypt_provider_credentials --repair`
     (or normal backfill) normalizes it to a single `enc::` ciphertext.
5. **Gateway webhook headers and signing secrets are stored encrypted.** New and
   edited webhooks keep them only in the encrypted columns. The post-rollout step
   encrypts webhooks saved earlier and reports counts under
   `webhook_credentials`; it needs a persistent `INTEGRATION_ENCRYPTION_KEY` and
   can be run again. v1.68.0 and earlier read and write only the plaintext
   columns. During the rollout, a pod of such a release sends a webhook that a new
   pod created or edited without its headers and signature, and a header or secret
   change saved by an old pod on that webhook is not used. To avoid the first,
   set `FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=false` for the rollout as in item 4:
   while it is set, webhooks created or edited also keep a plaintext copy, until
   the first change of their headers or secret after you remove it. Without it,
   avoid editing webhooks until every old pod has exited, and after a rollback to
   such a release enter the headers and secret of webhooks changed since the
   upgrade again. The same setting covers the cache, A2A agent, audit sink and
   alert channel credentials in gateway org configs. Without it, a connector or MCP
   credential change encrypts them, and those releases send the encrypted text to
   the gateway: after a rollback, enter the alert channel URLs and headers again.
   With it they stay in clear, also after you remove it, until the organization's
   next such change or `agentcc_encrypt_org_config_secrets --apply` (see below).

### The gateway keeps places for the other organizations

The chart used to set `agentccGateway.config.server.max_in_flight: 1024` and no share,
so one organization could hold every place of a gateway. An install that sets neither
limit now gets:

| Setting                           | Before | Now   |
| --------------------------------- | ------ | ----- |
| `server.max_in_flight`            | 1,024  | 1,536 |
| `server.max_in_flight_per_org`    | none   | 1,024 |
| `providers.openai.max_concurrent` | 1,024  | 1,536 |

One organization can hold as many places as before, and 512 stay free for the others.
This protects against one busy organization. With several of them, set a lower
`max_in_flight_per_org`.

- **Your own limits stay.** If you set one of the two limits, in
  `agentccGateway.config.server` or in `agentccGateway.extraEnv`, nothing changes: the
  chart adds no share, and `max_in_flight` is 1,024 where you do not set it.
- **A copied `max_in_flight: 1024` counts as your own limit.** The example files for
  medium and large installs had this line. Remove it to get the new numbers.
- **`agentccGateway.extraEnvFrom` counts as your own limit,** because the chart cannot
  see the variables in it. To get the new numbers, set all three in
  `agentccGateway.config`.
- **A `max_concurrent` that you set stays,** also for OpenAI, and a provider that you
  added has 1,024 by default if it is a remote one. Raise it if several organizations
  share that provider.
- **Memory:** a full gateway runs up to 1,536 requests at once. To keep the old limit,
  set `max_in_flight: 1024`.

### Service provider error rate alerts

The **Service provider error rates** alert metric is now the share of providers
that had at least one error, as the alert pages describe it. v1.68 and earlier
measured the share that had none. What happens to a saved alert depends on the
release it was created on:

- **Before v1.68, with a static threshold:** the bootstrap job's migration
  converts it, and it fires as before. The alert shows the opposite operator
  and 1 minus the saved number: `less than 0.9` becomes `greater than 0.1`.
- **Before v1.68, with a percentage-change or anomaly threshold, or a static
  one that has no exact conversion:** it keeps its numbers, is still judged on
  the share with no errors, and fires as before.
- **On a v1.68 release, duplicates included:** it keeps its numbers and is now
  judged on the share with errors. An alert tuned to the values that release
  charted can fire all the time or never. Review the threshold of each of these
  after the upgrade.

The bootstrap job's log says how many alerts the last case covers, deleted ones
included. It has no such line when there are none:

```text
[convert_provider_thresholds] service-provider error-rate monitors already current, now read on the share with errors: <count>
```

Until every old pod has exited, an old worker can judge a converted alert the
wrong way, and a threshold saved through an old pod is saved in the old
meaning. Do not change thresholds on this metric during the rollout.

### Hugging Face dataset imports

Dataset imports use only the Hugging Face key the organization has saved under
**Settings › AI Providers**. `HUGGINGFACE_API_TOKEN` no longer has any effect. If
your values or Secret set it, save a key in every organization that imports
gated or private datasets before you upgrade.

Do not start a Hugging Face import until every worker runs the new release. An
import that a new backend pod queues can fail on a v1.68 or earlier worker and
leave the dataset with empty rows. Repeat an import started during the rollout.

### Experiments during the rollout

Do not start, rerun or edit an experiment until every worker runs the new release. A
v1.68 worker does not know recorded runs: the results appear in the table, but the
run stays queued, and the experiment refuses every rerun and edit. Stop on the
experiment's page does not free it. Send
`POST /model-hub/experiments/v2/<experiment id>/stop/` with the body `{}` instead: the
experiment then shows as stopped, keeps its finished results and can be run again.

### Scores for an archived default queue, and evaluators in CI runs

Deleting a default annotation queue archives it. In v1.68.0 the next score sent
without a `queue_item_id` restored it, whoever sent it. Now only a score from a
manager of that queue or an organization or workspace admin does. A score from anyone
else is refused with `400`, and `/tracer/observation-span/add_annotations/` lists its
label under `failed_labels`. If other members or their API keys send scores, restore the
queue first under **Archived** on the annotation queues page.

`POST /sdk/api/v1/evaluate-pipeline/` now finds only the evaluators of the project's
workspace and the built-in ones. Evaluators stored without a workspace belong to the
default workspace. v1.68.0 accepted any evaluator of the organization. A CI job that
names an evaluator of another workspace gets `400`: create the evaluator in the
project's workspace, or run the job on a project in the evaluator's workspace.

### Scenarios created under a fixed name

`POST /simulate/scenarios/create/` now answers `400` when the workspace already has a
scenario with the same name, in upper or lower case. Deleted and failed scenarios do not
count. v1.68.0 accepted any name. If a script creates its scenario under one fixed name
on every run, give each run its own name or delete the earlier scenario first.

### Adding people to a workspace by script

`POST /accounts/workspaces/<workspace id>/members/` now answers `400` with
`User does not have an active organization membership` when one of the people has not
accepted their invitation yet or was removed from the organization. Nobody in that
request is added. v1.68.0 had no such check. Leave these people out of the request, and
add a waiting person after they accept.

### Omega data of a deleted workspace (`omega.enabled=true`)

With Omega enabled, deleting or deactivating a workspace now also asks Omega EE to
erase what it holds for that workspace. v1.68.0 and earlier never asked. The request
is sent 30 minutes after the workspace is switched off, and erased data cannot be
restored. To keep the data, make the workspace active again in Django admin within
those 30 minutes; the next section says how to keep Django admin on. Deleting an
organization sends the request at once. Installs with `omega.enabled=false`, the
default, are unaffected.

### Django admin defaults (`config.adminEnabled` and `config.adminRequire2fa`)

`config.adminEnabled` now defaults to `false` (previously the application
default `ADMIN_ENABLED=true`), so Django admin routes under `/admin/` return
`404` on upgrade unless you opt back in. `config.adminRequire2fa` also defaults
to `true` (`ADMIN_REQUIRE_2FA=true`), requiring every staff account to enter a
code from an authenticator app confirmed for their account in the product after
password sign-in.

To keep Django `/admin/` enabled on upgrade, first verify every active staff
account has a confirmed authenticator app (`python manage.py
admin_staff_without_authenticator` shows `0`), then opt back in:

```sh
helm upgrade futureagi oci://ghcr.io/future-agi/charts/futureagi --version X.Y.Z \
  --namespace futureagi -f my-values.yaml --set config.adminEnabled=true \
  --wait --timeout 20m
```

If staff accounts do not have authenticator apps configured yet, keep
`config.adminEnabled=false` until they do (or explicitly pass `--set
config.adminRequire2fa=false` if password-only admin sign-in is intended).

### Check the collector admin address

fi-collector's `/metrics`, and the counters in its `/healthz`, on port 9464 now
require `Authorization: Bearer <FI_COLLECTOR_ADMIN_TOKEN>`; without it
`/metrics` answers `401`, and a Prometheus scrape job stops collecting. The
chart generates the token in `<release>-secrets` during the upgrade. To choose
it first, set `secrets.extra.FI_COLLECTOR_ADMIN_TOKEN`; with
`secrets.existingSecret`, add the key to that Secret yourself. The scrape job
can send the header before the upgrade: earlier releases ignore it. Probes,
which read only the status code, are not affected.

A saved `fiCollector.extraEnv.FI_ADMIN_ADDR: ":9500"` now moves the collector's
Pod listener, readiness probe, Service target and optional GKE health check
together. Clients keep using Service port `9464`. With no override, the Pod also
listens on `:9464`. If you manage a separate fixed-port load-balancer check,
update it to match the Pod port.

Before upgrading, check saved **and** new values. The chart accepts `:PORT`,
`0.0.0.0:PORT` and `[::]:PORT` without changing the bind host. Choose an
unprivileged port (1024–65535) other than the OTLP ports 4317 and 4318. It rejects
an admin port shared with `FI_HTTP_ADDR` or `FI_GRPC_ADDR` before creating a new
release revision. If both saved addresses use `:9500`, for example, keep the
receiver on 9500 and set `--set-string fiCollector.extraEnv.FI_ADMIN_ADDR=:9501`
on the upgrade. The admin Service stays on 9464. Use numeric receiver ports so
Helm can compare them without resolving a service name or environment variable;
`FI_HTTP_ADDR: "off"` and `"disable"` still turn off that receiver.

The chart rejects loopback or other host-specific **admin** addresses rather than silently exposing them or
rolling out an unreachable Pod. If a Pod-reachable listener is appropriate,
replace such an override with `:PORT` or remove it to use the default; otherwise
do not upgrade with this chart. `HEALTHCHECK_URL` is for the standalone Docker
image check and does not configure Kubernetes probes.

### External ClickHouse privileges for upgrades

An external ClickHouse user (`clickhouse.user`) is the application's
ClickHouse user, and the pre-upgrade bootstrap job connects as it. It keeps
the read and write access it already has on the database: the application uses
it, and with `config.cdcMode=outbox` (the default) the same job also creates,
reads and writes the change-data-capture landing tables with it. The job's
native schema step also needs the privileges below to read the storage policy,
the database's table and column metadata and `spans`, create new tables, and
add metadata-only columns on retained pre-028 `spans` tables.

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
`SHOW COLUMNS` grant (which includes `SHOW TABLES`) decides which tables and
columns they list.

With a password set, each dictionary keeps the user and password it was created
with. When `clickhouse.user` or the password differs from those (a new user, a
changed password, or a password set for the first time), the job re-creates
the dictionaries with `CREATE OR REPLACE DICTIONARY`. ClickHouse builds each
one under a temporary name, swaps it in and drops the old one, so for that run
the user also needs:

```sql
GRANT CREATE DICTIONARY, DROP DICTIONARY, DROP TABLE, SELECT, INSERT ON <database>.* TO <user>;
```

Keeping the same user and password through the upgrade avoids this. When the
native schema step cannot read or change what it needs, the job fails, and the
upgrade stops before any Deployment is rolled.

### Removed chart values (`backend.trajectoryStore` and `fiCollector.trajectory`)

Values files that still set `backend.trajectoryStore` or
`fiCollector.trajectory` are refused by the chart schema; remove those keys
before upgrading.

### The Omega Hub search index

The pre-upgrade bootstrap job runs the migration
`omega_hub.0003_entry_search_vector`, which rewrites the table of Hub entries.
Every request that reads an entry waits until it ends: one to two and a half
milliseconds per entry, so about a minute with 50,000 entries.

- A long query or a running `pg_dump` that holds this table for more than 20
  seconds stops the migration with `canceling statement due to lock timeout`.
  Nothing is changed then. When every attempt of the job meets the same query,
  the upgrade stops before any Deployment is rolled: let the query or the dump
  end and run `helm upgrade` again.
- The migration drops the index that earlier releases (v1.68.1 and older) search
  with. From then until the rollout has ended, and after a `helm rollback` that
  leaves the database as it is, their Pods still find the right entries, but a
  search takes seconds instead of milliseconds in a Hub with several thousand
  entries.
- To have the old index back after a rollback, run step 2 of
  [Restoring API key secrets before a rollback](#restoring-api-key-secrets-before-a-rollback)
  once more, before step 3, with the command
  `["python", "manage.py", "migrate", "omega_hub", "0002_repair_pre_squash_schema"]`.
  The note there on `postgres.pooler.enabled=true` applies to it too.

## Prepare a signed release without changing the cluster

From a trusted checkout of this repository, use Python 3.9+ with PyYAML, Helm 4,
ORAS and cosign available on the operator host. The release must already have
been published and signed; an unreleased source checkout is not a substitute.
Use the helper shipped with the source revision you reviewed:

```sh
python3 deploy/helm/futureagi/hack/prepare-release.py \
  --version X.Y.Z --destination "$HOME/futureagi-release-X.Y.Z"
```

The destination must not exist. The helper:

- Resolves the exact chart version to an OCI digest, then verifies that digest's
  classic cosign signature against `helm-release.yml` at **that exact `vX.Y.Z`
  tag**, with the GitHub Actions OIDC issuer. A provenance attestation alone is
  not accepted instead of the chart signature.
- Pulls the chart by the verified digest, not by a tag that could move between
  verification and download. Refuses unexpected chart names/versions,
  dependencies, missing component digest pins, component defaults that override
  those pins, and unsafe archive members.
- Writes the chart `.tgz` and a private `release-lock.json` containing its hash,
  publisher identity, component digests and the exact Argo CD/Flux source fields.
  It performs no cluster action, Git commit or release publication.

**This establishes publisher identity and artifact integrity, not migration
compatibility, available backup capacity or permission to restore customer data.**
The JSON explicitly records `migration_compatibility_qualified: false`. Do not
promote it into a Phase 1 compatibility proof or treat it as an unattended-apply
approval. Re-run verification if the downloaded chart or its evidence changes.

Apply only reviewed overrides. Setting `image.tag`, a component tag/repository or
`image.pinDigests: false` can bypass the published image selection. Do not use
those overrides in this verified-release path. A registry mirror must preserve
the authenticated image digests; arbitrary replacement images need their own
review and qualification.

## Direct Helm

Before upgrading, inspect the running release without changing it:

```sh
helm status futureagi --kube-context CONTEXT -n futureagi
helm history futureagi --kube-context CONTEXT -n futureagi
kubectl --context CONTEXT -n futureagi get deployments,statefulsets,jobs,pvc
```

**From `v1.67.0` or earlier: stop the old workers right before `helm upgrade`.**
They keep writing while the bootstrap Job changes the tables. On an installation
in use the Job can then fail with `deadlock detected` or `canceling statement due
to lock timeout`. It starts again by itself up to `bootstrap.backoffLimit` times;
after that the upgrade stops before any Deployment is rolled, and you can run it
again.

```sh
kubectl --context CONTEXT -n futureagi get deployment -o name \
  | grep '^deployment.apps/futureagi-worker' \
  | xargs kubectl --context CONTEXT -n futureagi scale --replicas=0
# Repeat until it prints nothing:
kubectl --context CONTEXT -n futureagi get pods -o name | grep '^pod/futureagi-worker'
```

Background work, such as evaluations and dataset imports, waits until the new
workers run. A step that is still running after the old workers' grace period
(60 seconds by default) is stopped and started again on the new workers, unless
that step allows no second try. `helm upgrade` sets the number of workers again.
An autoscaled worker stays at 0; scale it back after the upgrade:

```sh
kubectl --context CONTEXT -n futureagi scale deployment/futureagi-worker --replicas=2
```

Complete the release/backup review above. Use the verified local chart, the
intended context/namespace and the complete current values file:

```sh
helm upgrade futureagi "$HOME/futureagi-release-X.Y.Z/futureagi-X.Y.Z.tgz" \
  --kube-context CONTEXT -n futureagi -f my-values.yaml --wait --timeout 20m
helm test futureagi --kube-context CONTEXT -n futureagi --logs --timeout 5m
```

Do not pass `--reuse-values` across chart versions. Do not enable automatic
image-only rollback (`--atomic` in Helm 3 or `--rollback-on-failure` in Helm 4)
unless that exact transition is known to tolerate it. A failed migration can
leave changed data even when no new Deployment was rolled out.

The bootstrap Job (`<release>-bootstrap`) and the post-upgrade Job
(`<release>-post-upgrade`) share the configured `bootstrap` deadline and retry
settings. A Helm timeout is not evidence that either Job stopped: inspect their
terminal state before another upgrade, rollback or restore. Keep failed Job
diagnostics; do not repeatedly replace a running Job.

### Post-rollout credential backfill

During rolling upgrades, the `pre-upgrade` bootstrap Job runs upgrade data
reconciliation in `expand` mode so running previous-version pods are not
disrupted. After the new Deployments roll out, the chart's `post-upgrade` hook
Job (`<release>-post-upgrade`, annotated `argocd.argoproj.io/hook: PostSync` for
Argo CD) automatically runs:

```sh
python manage.py reconcile_oss_upgrade_data --phase post-rollout
```

with `FI_UPGRADE_RECONCILE_PHASE=post-rollout` (`SERVICE_TYPE=bootstrap`,
`STARTUP_DB_MUTATION_MODE=operator`, `NO_STARTUP_DB_MUTATIONS=false`),
encrypting any legacy plaintext monitor delivery credentials (`enc:v1:`) once
all pods can read encrypted rows.

Gateway org configs can also hold secrets in clear (cache backend, A2A agent,
audit sink and alert channel credentials). No upgrade step encrypts them.
`python manage.py agentcc_encrypt_org_config_secrets` counts them in every
config version, and `--apply` encrypts them. Run `--apply` only after every pod
runs a release that has this command and you no longer plan to roll back: an
earlier release sends the encrypted values to the gateway as they are, which
breaks those integrations until you move forward again or enter each secret
again. The app runs this command and `integrations_reencrypt` below only with
`SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false`,
as in the `kubectl exec` command at the end of this section.

Encrypted org-config secrets, including those a config save encrypts, can be
read only with the integration encryption keys. When you rotate those keys, keep
the old key configured until `python manage.py integrations_reencrypt` reports
0 remaining and 0 undecryptable and lists the `agentcc_org_config` columns among
the columns it checked. Releases without `agentcc_encrypt_org_config_secrets`
do not list or move them: with such a release, do not remove the old key.

`integrations_reencrypt` changes nothing until you pass
`--external-readers-updated`, which confirms that every reader outside the app,
such as a span collector deployment, already has the newest key. `--dry-run`
only counts and does not need it.

The Job also seals the stored API keys, which releases up to `v1.68` cannot
read. Before both steps it waits until every backend, worker and collector pod
carries this release's label `futureagi.com/reads-sealed-keys`, terminating
pods of the earlier release included, whether or not you pass `--wait`. An
upgrade that finishes normally adds about a minute for it. When a pod of the
earlier release still runs 300 seconds before `bootstrap.activeDeadlineSeconds`
(a new pod that does not become ready, or workers that drain for longer), the
Job encrypts nothing, prints a warning that names the components and succeeds.
Keys and credentials keep working on both releases; the next upgrade encrypts
them, or run the command below once the rollout is over. Set
`bootstrap.waitForRollout=false` to start at once, for example when a workload
is scaled to zero.

If `<release>-post-upgrade` fails (for example, on a database error or malformed
`INTEGRATION_ENCRYPTION_KEY`) after updated Deployments become ready (with
`--wait`), `helm upgrade` exits with `post-upgrade hooks failed` and the release
is marked `failed`. With `--atomic` / `--rollback-on-failure`, images roll back,
but rows from completed encryption batches remain encrypted; fix the key or
database issue and re-run `helm upgrade` (`before-hook-creation` replaces the
failed Job and `reconcile_oss_upgrade_data --phase post-rollout` is idempotent)
instead of blindly rolling back to `v1.67.0` or earlier (where `enc:v1:`
webhooks are unreadable and alerts fail silently). The same `enc:v1:` rollback
caveat applies to Compose installs: the Standalone bootstrap runs full upgrade
reconciliation (`--phase all`), and on Distributed the `post-rollout-reconcile`
job runs `--phase post-rollout` on each `docker compose up` (outside the
production overlay, where the operator runs that step).

If Helm hooks were skipped (`--no-hooks`) or you manage jobs manually, inspect
or run the post-rollout backfill explicitly after rollout succeeds:

```sh
kubectl --context CONTEXT -n futureagi logs job/futureagi-post-upgrade
kubectl --context CONTEXT -n futureagi exec deploy/futureagi-backend -c backend -- \
  env SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false FI_UPGRADE_RECONCILE_PHASE=post-rollout \
  python manage.py reconcile_oss_upgrade_data --phase post-rollout
```

(`python manage.py encrypt_monitor_webhooks` under the same operator environment
performs the monitor delivery credential backfill alone.)

### Restoring API key secrets before a rollback

Earlier releases cannot authenticate `OrgApiKey` secrets this release sealed
(see [Sealing `OrgApiKey.secret_key` at rest](#sealing-orgapikeysecret_key-at-rest-fi_api_secret_pepper-and-rollback-order)).
Restore the plaintext values before a Helm rollback, while this release and its
`INTEGRATION_ENCRYPTION_KEY` are still configured. With the writers scaled to 0
there is no pod to exec into, so the command runs once in a Pod cloned from the
backend Deployment's pod template: same image, environment, Secrets, volumes and
security context, with the operator environment the command needs. This needs
`kubectl` and `jq` 1.6 or later. With Argo CD or Flux, suspend reconciliation
first, as [Failed rollout and recovery](#failed-rollout-and-recovery) describes,
so the controller does not scale the writers back up.

```sh
NS=futureagi        # release namespace
FULL=futureagi      # chart full name: Deployments $FULL-backend, $FULL-fi-collector, $FULL-worker*
RELEASE=futureagi   # Helm release name

# Going back to v1.68 or v1.67: first wait until no simulation, experiment or agent playground run is
# running. They cannot continue one that this release has worked on; it would stay open for good.

# 1. Record the writers' replicas, then scale them to 0.
kubectl -n "$NS" get deployment -o name | grep -E "^deployment.apps/$FULL-(backend|fi-collector|worker)" > writers.txt
while read -r d; do echo "$d $(kubectl -n "$NS" get "$d" -o jsonpath='{.spec.replicas}')"; done < writers.txt > writer-replicas.txt
xargs kubectl -n "$NS" scale --replicas=0 < writers.txt
# Repeat until it prints nothing:
kubectl -n "$NS" get pods -o name | grep -E "^pod/$FULL-(backend|fi-collector|worker)"

# 2. Run the reverse once in a Pod cloned from the backend's pod template.
kubectl -n "$NS" get deployment "$FULL-backend" -o json | jq --arg pod "$FULL-seal-reverse" '
  .spec.template as $t
  | ($t.spec.containers[] | select(.name == "backend")) as $c
  | {apiVersion: "v1", kind: "Pod",
     metadata: {name: $pod,
                labels: {"app.kubernetes.io/name": $t.metadata.labels["app.kubernetes.io/name"],
                         "app.kubernetes.io/instance": $t.metadata.labels["app.kubernetes.io/instance"],
                         "app.kubernetes.io/component": "seal-reverse"}},
     spec: (($t.spec | with_entries(select(.key | IN("serviceAccountName", "automountServiceAccountToken",
               "securityContext", "volumes", "imagePullSecrets", "nodeSelector", "tolerations",
               "affinity", "priorityClassName"))))
           + {restartPolicy: "Never",
              containers: [($c | with_entries(select(.key | IN("image", "imagePullPolicy", "envFrom",
                                 "volumeMounts", "securityContext", "resources"))))
                           + {name: "seal-reverse",
                              command: ["python", "manage.py", "seal_org_api_keys", "--reverse"],
                              env: ([($c.env // [])[]
                                     | select(.name | IN("SERVICE_TYPE", "STARTUP_DB_MUTATION_MODE",
                                                         "NO_STARTUP_DB_MUTATIONS") | not)]
                                    + [{name: "SERVICE_TYPE", value: "bootstrap"},
                                       {name: "STARTUP_DB_MUTATION_MODE", value: "operator"},
                                       {name: "NO_STARTUP_DB_MUTATIONS", value: "false"}])}]})}' \
  | kubectl -n "$NS" create -f -
until phase=$(kubectl -n "$NS" get pod "$FULL-seal-reverse" -o jsonpath='{.status.phase}') \
  && { [ "$phase" = Succeeded ] || [ "$phase" = Failed ]; }; do sleep 5; done
kubectl -n "$NS" logs "pod/$FULL-seal-reverse"
kubectl -n "$NS" delete pod "$FULL-seal-reverse"

# Before step 3, work through the points from "Generated keys" to "Private files" below.

# 3. Roll back, then bring back any writer the rollback left at 0.
helm -n "$NS" rollback "$RELEASE" <REVISION> --wait --timeout 20m
while read -r d n; do
  [ "$(kubectl -n "$NS" get "$d" -o jsonpath='{.spec.replicas}' 2>/dev/null)" = 0 ] \
    && kubectl -n "$NS" scale "$d" --replicas="$n"
done < writer-replicas.txt
```

Step 2 also clears the stored hash of each key: the rollback can drop the
generated `FI_API_SECRET_PEPPER`, and a later upgrade hashes the keys again.
It prints one JSON line. Continue to step 3 only when `status` is
`unsealed` or `clean` and `undecryptable` is `0`; undecryptable rows mean the
configured key is not the one that sealed them. The Pod keeps the release's
`app.kubernetes.io/name` and `app.kubernetes.io/instance` labels, so the chart's
NetworkPolicy admits it to the bundled datastores, and its own component label
keeps it out of the backend Service and ReplicaSet. To also reverse `accounts`
migration `0044_orgapikey_seal_secret_key`, run step 2 again with the command
`["python", "manage.py", "migrate", "accounts", "0043_merge_0041_authtoken_refresh_family_and_0042"]`
(when `postgres.pooler.enabled=true`, pass `PG_DIRECT_HOST` / `PG_DIRECT_PORT`
— or `--database=default_direct` — and optional `PG_MIGRATION_LOCK_TIMEOUT_MS`
so the manual migration bypasses PgBouncer with a bounded `lock_timeout`);
with the operator environment its post-migrate reconciliation runs only the
expand step.

**Generated keys.** If the chart generates your keys, `helm rollback` to v1.68
puts back that release's copy of `<release>-secrets`, which has no
`FI_API_SECRET_PEPPER` and no `FI_COLLECTOR_ADMIN_TOKEN`, and the next upgrade
generates new ones. Save both from the Secret before step 3 and pass them to
that upgrade as `secrets.apiSecretPepper` and
`secrets.extra.FI_COLLECTOR_ADMIN_TOKEN`. With a new token, whatever scrapes the
collector gets 401 until you change it there. With a new pepper, an upgrade
after a rollback without step 2 answers the API keys with 401 until its
`<release>-post-upgrade` Job has finished; step 2 removes the old hashes.

```sh
# Move this file into your secret manager.
(umask 077
 for key in FI_API_SECRET_PEPPER FI_COLLECTOR_ADMIN_TOKEN; do
   echo "$key=$(kubectl -n "$NS" get secret "$FULL-secrets" -o jsonpath="{.data.$key}" | base64 -d)"
 done > rollback-keys.txt)
```

**Model Hub credentials.** This release writes Model Hub provider and BYOK keys,
dataset secrets and custom model credentials as `enc::` Fernet ciphertext and
its `<release>-post-upgrade` Job converts older ones. Earlier releases (v1.68.0
and older) cannot read `enc::`, so before step 3 also run step 2 again with
the command `["python", "manage.py", "encrypt_provider_credentials", "--reverse"]`
and `{name: "FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET", value: "false"}` added to
its `env` list. It converts them back to the legacy encoding and prints one
JSON line; continue only when `mode` is `reverse` and `skipped_undecryptable`
is `0`. Running it again reports `reversed: 0`.

**Voice calls.** Two Temporal workflows that hand out voice calls never finish
by themselves, and v1.68 or v1.67 cannot continue one that this release has
worked on: every voice simulation would then wait without an error. Going back,
let running voice simulations finish before step 1, and end both workflows
after it. The older release starts new ones with its next call. An answer that a workflow is
not found is fine. With bundled Temporal:

```sh
for id in call-dispatcher-singleton phone-number-dispatcher-singleton; do
  kubectl -n "$NS" exec "statefulset/$FULL-temporal" -- temporal workflow terminate \
    --address 127.0.0.1:7233 --namespace default --workflow-id "$id" --reason "rollback"
done
```

With an external Temporal, run the same `temporal workflow terminate` commands
against `temporal.external.address`. In both cases use the namespace in
`temporal.namespace`.

**Decision tree evaluators.** v1.68 and v1.67 do not know decision tree
evaluators, or remote evaluators made through the API, and show an error instead
of their list of evaluators. Going back, hide them after step 1. With bundled
PostgreSQL (otherwise run the statement on your own server, in the application's
database):

```sh
kubectl -n "$NS" exec -i "statefulset/$FULL-postgres" -- \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
UPDATE model_hub_evaltemplate SET visible_ui = false
WHERE eval_type IN ('dag', 'remote') AND visible_ui AND NOT deleted
RETURNING id;
SQL
```

Keep the ids it prints. After the next upgrade, show these evaluators again with
`UPDATE model_hub_evaltemplate SET visible_ui = true WHERE id IN ('<id>', ...);`.

**Scoped API keys.** Going back to v1.68 or v1.67, turn off the API keys whose
access is not "Full access", after step 1 and before step 2 (before reversing
`accounts` migration `0044_orgapikey_seal_secret_key`; if you already went back
without it, turn those keys off on the Keys page instead). With bundled
PostgreSQL (otherwise run the statement on your own server, in the application's
database):

```sh
kubectl -n "$NS" exec -i "statefulset/$FULL-postgres" -- \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
UPDATE accounts_orgapikey SET enabled = false
WHERE scope <> 'full' AND enabled AND NOT deleted
RETURNING id;
SQL
```

Keep the ids it prints. After the next upgrade, turn these keys on again with
`UPDATE accounts_orgapikey SET enabled = true WHERE id IN ('<id>', ...);`.

**Going back to v1.67.0 or earlier.** All steps above apply. Three more points:

- *Alert addresses.* v1.67.0 cannot read the encrypted Slack and webhook addresses
  of alerts and sends nothing. Enter them again on each alert after step 3.
- *Service provider error rates.* The upgrade turned these alerts around (`less
  than 0.9` became `greater than 0.1`), and v1.67.0 measures the opposite share.
  Before step 3 run step 2 again with the command
  `["python", "manage.py", "migrate", "tracer", "0171_evaltask_failure_reason"]`.
  It gives back the saved numbers. The next upgrade converts them again.
- *Scheduled jobs.* v1.67.0 does not know some jobs of this release. They stay open
  in Temporal, and its workers log `Workflow class ... is not registered`. The next
  upgrade continues them.

**Private files.** With bundled object storage, or with
`objectStorage.privateBucket` set, v1.68 and v1.67 do not find the knowledge base
files, agent source code, Falcon attachments and other private files saved since
the upgrade: this release keeps them in the private bucket (`futureagi-private`
with bundled storage), which they do not read. They are back after the next
upgrade, so do not delete that bucket.

## Argo CD

Use an Argo CD version with native OCI application-source support. The example
uses `repoURL: oci://ghcr.io/future-agi/charts/futureagi`, `path: .` and a digest in
`targetRevision`, not the older tag-only Helm repository source shape.

1. The platform operator creates the destination namespace and applies
   [argocd-project.yaml](examples/gitops/argocd-project.yaml). The AppProject
   allows only this chart repository and that namespace, with no cluster-scoped
   resources or application RBAC creation. This is an additional project boundary,
   not a claim that it replaces the controller's Kubernetes RBAC configuration.
2. Pre-create the application's keys (including `FI_API_SECRET_PEPPER`) and datastore credentials as described
   in [Secrets](README.md#secrets). Argo's `helm template` cannot use Helm `lookup`
   to preserve generated keys; never rely on random values during reconciliation.
3. Copy [argocd-application.yaml](examples/gitops/argocd-application.yaml), set the
   environment's non-secret values and use the prepared `argocd_source` fields.
   A protected Git review is the signature-enforcement boundary: **Argo CD does
   not natively enforce this example's cosign identity policy.** Restrict who can
   change the digest and require verification before promotion.
4. Approve and sync the complete Application. The example permits automatic sync
   of reviewed changes, but disables automatic pruning, self-heal and retry loops.
   Do not enable selective sync or `ApplyOutOfSyncOnly`: those can skip hooks.

The chart's bootstrap is PreSync when every datastore is external. With bundled
stores it is a Sync hook in wave -1, after the stores in wave -2 and before the
application in wave 0. Existing old pods are not automatically quiesced by those
waves. Use the migration review/maintenance plan above for active writers.
After wave 0 workloads become healthy, `<release>-post-upgrade` runs as a
`PostSync` hook (sync wave `1`) with `FI_UPGRADE_RECONCILE_PHASE=post-rollout`
to execute `reconcile_oss_upgrade_data --phase post-rollout`.

Inspect the Application's desired revision, observed sync revision, health and
operation state, then the actual Job and workload rollouts:

```sh
kubectl --context CONTEXT -n argocd get application futureagi -o yaml
kubectl --context CONTEXT -n futureagi get jobs,deployments,statefulsets,pvc
kubectl --context CONTEXT -n futureagi logs job/futureagi-bootstrap
kubectl --context CONTEXT -n futureagi logs job/futureagi-post-upgrade
```

Treat the Application YAML as operator-only output: inline values may contain
secrets if your deployment did not follow the existing-Secret guidance. Do not
publish it as an application status endpoint or paste it into a public issue.
A green sync for a different digest, or a successful old hook, is not the target
release's health evidence. Check the observed revision and current operation.

## Flux

**Existing installations:** these examples describe a new, namespace-scoped
installation, not a namespace or ownership migration. Preserve your existing
HelmRelease name/namespace, Helm release name, target namespace and storage
namespace unless you have a separately reviewed migration plan. Do not delete
and recreate the old HelmRelease or apply a second one to adopt this example:
that can uninstall the old release or leave two owners reconciling it. Moving
from a control namespace such as `flux-system` also requires an explicit review
of Secret storage and ServiceAccount/RoleBinding scope; it is not a chart upgrade.

Use [flux-rbac.yaml](examples/gitops/flux-rbac.yaml) as an operator-applied,
namespace-scoped boundary and [flux-helmrelease.yaml](examples/gitops/flux-helmrelease.yaml)
for reconciliation. The controller impersonates `futureagi-reconciler`; application
and bootstrap pods continue to use their own tokenless ServiceAccounts. No
ClusterRole, RoleBinding creation permission, pod exec or namespace mutation is
granted to this reconciler. The platform's Flux installation remains separate.

Replace `OCIRepository.spec.ref.digest` and its exact OIDC subject together using
`release-lock.json`'s `flux_source`. Put your non-secret values in
`futureagi-values` in the same namespace, with credentials supplied through
existing Secrets. Never add a semver range or a second mutable image updater.

Flux verifies the chart's cosign signature before releasing its source artifact.
The example explicitly selects `RemediateOnFailure`, with zero retries and no
last-failure remediation for both install and upgrade. Thus a failed attempt
stops visibly, rather than repeatedly running migrations, uninstalling data-bearing
resources or automatically choosing an image rollback. Helm tests are enabled;
failures are not ignored.

```sh
kubectl --context CONTEXT -n futureagi get ocirepository futureagi -o yaml
kubectl --context CONTEXT -n futureagi get helmrelease futureagi -o yaml
kubectl --context CONTEXT -n futureagi get jobs,deployments,statefulsets,pvc
```

Check `SourceVerified` and `Ready` for the current source generation, the actual
source artifact digest, and the HelmRelease's current observed generation,
attempted digest and test result. A stale Ready condition is insufficient. The
source must match the reviewed digest; application readiness must be checked too.

## Failed rollout and recovery

1. Stop further deployment changes. Disable Argo automated sync or suspend the
   Flux HelmRelease **in its source of truth**, so an outer ApplicationSet or
   GitOps reconciliation cannot immediately undo the pause. Suspending does not
   cancel an operation already in progress. Confirm the active operation and
   bootstrap Job have finished before manual mutation.
2. Preserve controller events, the failed Job's logs, the intended chart digest,
   values revision, installed image identities and backup identifiers. Keep
   credentials and raw Helm/Secret output out of public diagnostics.
3. Choose recovery for the observed state. A failed image rollout with no
   incompatible data change may permit an image/configuration rollback. If
   `<release>-post-upgrade` failed after Deployments rolled out, inspect
   `logs job/<release>-post-upgrade`, fix any database or
   `INTEGRATION_ENCRYPTION_KEY` error, and re-run `helm upgrade`
   (`before-hook-creation` replaces the failed Job and
   `reconcile_oss_upgrade_data --phase post-rollout` is idempotent); do not roll
   back to `v1.67.0` or earlier once legacy monitor webhooks are encrypted as
   `enc:v1:` unless you restore the pre-upgrade database backup. A partial
   or incompatible migration requires the deployment-specific data restore plan;
   a newer chart becoming Healthy does not itself prove data preservation.
4. If restoration is required, stop application writers and reconcile PostgreSQL,
   ClickHouse, object storage, Temporal state and encryption keys to a consistent
   recovery point. Do not have old and recovered instances accept divergent writes.
   Follow the tested procedure for your datastore operators or backup system.
5. Make the intended recovered release the Git source of truth before resuming
   reconciliation. Check login, an existing trace/evaluation and an existing file,
   not just pod readiness. Resume only after that evidence is satisfactory.

Argo CD rollback does not run Helm's pre-rollback hooks, and automated sync must
be disabled before an Argo rollback. With Flux, suspend the HelmRelease before
manual Helm recovery and reconcile Git before resuming. Do not operate one
controller's release using the other controller.

**There is no universal Kubernetes database-restore command or zero-loss
promise here.** Snapshot authority, operators, external services and retained
state determine the recovery path. Image/chart signature verification and a
Helm revision rollback cannot substitute for those facts.

### Trace ingestion retries during rolling upgrades

If a trace batch fails PII scrubbing during a rolling upgrade or rollback,
its delayed retry (up to 15 minutes) may be picked up by a worker running an
older image that does not recognize a newly added retry keyword argument. In
that rare window, the retried batch is dropped rather than stored unredacted.
Current workers ignore unknown keyword arguments on
`bulk_create_observation_span_task` so future retry parameters remain
forward-compatible across rolling deploys.
