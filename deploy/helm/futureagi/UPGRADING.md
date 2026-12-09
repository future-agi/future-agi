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
5. If you are upgrading from 1.58, review your gateway budgets first. Budgets
   you saved in 1.58 are enforced after the upgrade, even if you never turned on
   the Org config budgets switch. Open Gateway > Budgets and raise or remove any
   limit you don't want enforced before you approve the upgrade.
6. If `codeExecutor.enabled` is true, prepare the code sandbox's nodes before
   you upgrade to a chart that has `codeExecutor.confinement`. The setting
   defaults to `profiles`, so the upgraded sandbox pod asks for the Localhost
   seccomp profile `futureagi/fa-code-executor.json` and the AppArmor profile
   `localhost/fa-code-executor`. Earlier charts ran it `Unconfined`. Pods on
   a node without both profiles do not start. Either install the profiles on
   every node the sandbox can run on, as the
   [Security](README.md#security) section describes, or set
   `codeExecutor.confinement: relaxed` in your values file to keep the old
   `Unconfined` behaviour. The enforcing AppArmor profile has not yet been
   qualified on a live node.
7. **Required for an upgrade from 1.59 or earlier to this release:** [stop the old writers before upgrading](#stop-the-old-writers-before-upgrading). Budget for an outage.
8. **After the release's migrations, run the [0108 foreign-key remedy](#after-migrations-run-the-0108-foreign-key-remedy) once.**
   The Compose updater runs it for you; on Helm, Argo CD and Flux you run it by
   hand. It changes nothing where it isn't needed. Plan it into the maintenance
   window: while it runs, its table lock blocks traffic on that table.
9. **Temporal SDK and server upgrade step:** this release pins the Python
   Temporal SDK to `temporalio==1.35.0` (bundled evaluation server
   `temporalio/temporal:1.9.1`; external Temporal 1.2x). Before rolling worker
   Deployments across a Temporal SDK or server change, complete the
   [Temporal upgrade runbook](../../../docs/ops/temporal-upgrade-runbook.md):
   confirm replay compatibility, pause Temporal schedules with
   `register_temporal_schedules --pause`, drain workers, back up Temporal
   persistence, upgrade the server before workers, and unpause schedules after
   verifying worker health.

### Stop the old writers before upgrading

The bootstrap Job runs database migrations while old pods can still serve and write; this release encrypts stored webhook credentials and simulation agent API keys, then removes the unencrypted copies.

1. **Identify the install and pause reconciliation.** Prepare the [verified chart](#prepare-a-signed-release-without-changing-the-cluster). Pause automatic deployment in its source of truth, including any parent controller. Wait for any sync, upgrade or earlier bootstrap to finish. Use one deployment owner throughout.

   Replace `CONTEXT` below. The example release and namespace are both `futureagi`; substitute the installed names. Run the commands in the same shell:

   ```sh
   k() { kubectl --context CONTEXT -n futureagi "$@"; }
   release='app.kubernetes.io/instance=futureagi'
   k get deployments,statefulsets -l "$release" -L app.kubernetes.io/component
   k get hpa
   k get cronjobs -o custom-columns='NAME:.metadata.name,SUSPENDED:.spec.suspend'
   apps=$(k get deployments -l "$release" -o name)
   bootstrap_job=futureagi-bootstrap
   ```

   Check `$apps` against the installed release. It must include the backend, **all** worker Deployments (including `futureagi-worker-*`), collector and other installed application services, and nothing unrelated. Record their desired replica counts and autoscaler targets. Use the actual bootstrap Job name from the reviewed chart: a name override can make its prefix different from the release name. If ownership, names or labels do not match, stop and resolve them. Account separately for other releases, namespaces, custom workloads and clients that write to the same database. Keep PostgreSQL, ClickHouse, Redis, MinIO and Temporal available.

2. **Stop new work and drain.** Close ingress to new work. The chart registers Temporal schedules, not Kubernetes CronJobs. For CronJobs added by your install, set `resume_crons` to the space-separated names of the **active application schedules**; use an empty list if there are none. Preserve this list for restart. Repeat in the owning namespace for site-managed writers elsewhere.

   ```sh
   resume_crons=''
   for cj in $resume_crons; do
     k patch cronjob "$cj" --type=merge -p '{"spec":{"suspend":true}}' || break
   done
   k get cronjobs -o custom-columns='NAME:.metadata.name,SUSPENDED:.spec.suspend'
   k get jobs -o custom-columns='NAME:.metadata.name,ACTIVE:.status.active,CONDITIONS:.status.conditions[?(@.status=="True")].type'
   ```

   Require `true` for each application CronJob. Suspension does not stop Jobs already created: require a terminal `Complete` or `Failed` condition and no live pod for each earlier application Job. Have the Temporal operator run `python manage.py register_temporal_schedules --list` in the install's management environment. Use `--describe ID`, then `--pause ID` for each affected running schedule; record its ID and confirm `State: paused` with `--describe ID`. Drain accepted work while workers can finish it, including workers outside this release that poll the same queues.

3. **Scale to zero before `helm upgrade`.** Scale every verified Deployment. This chart has no application StatefulSet; its five StatefulSets are bundled datastores.

   ```sh
   k scale --replicas=0 $apps
   k get deployments -l "$release" -o custom-columns='NAME:.metadata.name,DESIRED:.spec.replicas'
   app_pods="$release,app.kubernetes.io/component notin (postgres,clickhouse,redis,minio,temporal)"
   k get pods -l "$app_pods" --field-selector='status.phase!=Succeeded,status.phase!=Failed' -o name
   ```

   **Proceed only if each desired count is `0` and the pod command succeeds with empty output.** A `pod/...` line includes a terminating or unready pod: let it exit. If it comes back, pause its controller and repeat the check. Verify out-of-release writers separately. If a node is unreachable or a writer cannot be accounted for, do not upgrade.

4. **Back up the database with its key.** With writers stopped, take the [coordinated backup](README.md#backup-and-restore). Have the custodian retain the persistent `INTEGRATION_ENCRYPTION_KEY` used by this install with that recovery point. Use the actual `secrets.existingSecret` or chart-managed Secret in this context and namespace; record the reference and version, not its value.

   Verify that the target bootstrap Job, every app and worker pod, and the collector use that same nonempty key version. Check `config.extraEnv`, `backend.extraEnv`, `worker.extraEnv`, each `worker.queues[].extraEnv` and `fiCollector.extraEnv` for overrides; do not print or rotate the key. The upgrade cannot detect a mismatch between the Job and the pods.

   **Key preflight for credential conversion:** If the key is unset, the upgrade stops before it changes any row. This check protects the guarded step's own writes; earlier bootstrap steps or migrations can already have committed.

5. **Apply the reviewed release.** Recheck zero desired counts, empty pod output, terminal earlier Jobs and paused schedules immediately before handoff. Keep writers stopped through the bootstrap hook.

   - **Direct Helm:** run the [`helm upgrade` command](#direct-helm) with the verified local chart, current values, context and namespace.
   - **Argo CD:** with automatic sync paused, authorize one full sync of the reviewed target, not a sync of the old revision.
   - **Flux:** while the HelmRelease is suspended, stage the verified target. In its reviewed values, temporarily disable autoscaling on affected Deployments and set their intended positive replica counts. Resume the HelmRelease at that revision only. The hook runs before the counts apply, so Flux can run its blocking Helm tests against live **new** pods. Restore autoscaling in Git after the target passes its tests.

6. **Check the new pods, then resume.** The rollout restores the replica counts rendered from the chart and its values. Compare the desired and ready counts and image digests with the reviewed target:

   ```sh
   k get deployments -l "$release" -o custom-columns='NAME:.metadata.name,DESIRED:.spec.replicas,READY:.status.readyReplicas,IMAGE:.spec.template.spec.containers[*].image'
   ```

   The chart omits `spec.replicas` for autoscaled Deployments. If a target is still at zero, first verify the **new** pod template, then restore its intended running count (for example, `k scale deployment/futureagi-backend --replicas=2` for a recorded count of two) so its HPA can resume. Reconcile other discrepancies with the deployment owner. A green rollout at zero is not service readiness. Run the release tests and check a known webhook and simulation agent using approved test destinations. If the bootstrap log reports webhooks without an address, ask their owners to set the real address and re-enter their header and secret values before enabling them.

   Helm does not resume site-added CronJobs. Verify their templates use the new image and matching key. Resume **only** the recorded schedules after the new workloads are healthy. Restore GitOps-owned schedules in Git; for manually managed schedules:

   ```sh
   for cj in $resume_crons; do
     k patch cronjob "$cj" --type=merge -p '{"spec":{"suspend":false}}' || break
   done
   k get cronjobs -o custom-columns='NAME:.metadata.name,SUSPENDED:.spec.suspend'
   ```

   Expect `false` for the CronJobs you resumed; a missed schedule can run immediately. Bootstrap preserves existing Temporal pauses: use `register_temporal_schedules --unpause ID` for each recorded ID and verify `State: running` with `--describe ID`. Reopen traffic and resume paused reconciliation against the new revision.

**If migration fails:** Inspect `k get job "$bootstrap_job"` and `k logs "job/$bootstrap_job"`. A timeout does not stop the Job. Webhook encryption retains the originals before the removal step, but simulation key conversion clears plaintext in each committed batch. Do not assume all unencrypted copies are still present.

Before restoring, pause deployment again, wait for active operations and Jobs to finish, and verify that **both old and new writers** are stopped. Restore the coordinated pre-upgrade backup and its key, fix the cause (for example, the key or a process still writing), and retry through the deployment owner. If conversion or removal committed, even a later rollout or test failure requires that restore before starting old images. **Do not roll back the images alone.** See [failed rollout and recovery](#failed-rollout-and-recovery).

### Check the collector admin address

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

Complete the release/backup review above. Use the verified local chart, the
intended context/namespace and the complete current values file:

```sh
helm upgrade futureagi "$HOME/futureagi-release-X.Y.Z/futureagi-X.Y.Z.tgz" \
  --kube-context CONTEXT -n futureagi -f my-values.yaml --wait --timeout 20m
```

After a successful upgrade, [check the new replicas](#stop-the-old-writers-before-upgrading) before testing the release:

```sh
helm test futureagi --kube-context CONTEXT -n futureagi --logs --timeout 5m
```

Then run the [0108 foreign-key remedy](#after-migrations-run-the-0108-foreign-key-remedy).

Do not pass `--reuse-values` across chart versions. Do not enable automatic
image-only rollback (`--atomic` in Helm 3 or `--rollback-on-failure` in Helm 4)
unless that exact transition is known to tolerate it. A failed migration can
leave changed data even when no new Deployment was rolled out.

The bootstrap Job has its own deadline. A Helm timeout is not evidence that the
Job stopped: inspect its terminal state before another upgrade, rollback or
restore. Keep failed Job diagnostics; do not repeatedly replace a running Job.

## Argo CD

From 1.59 or earlier, [stop the old writers](#stop-the-old-writers-before-upgrading) **before syncing** the target revision; hook waves do not stop them.

Use an Argo CD version with native OCI application-source support. The example
uses `repoURL: oci://ghcr.io/future-agi/charts/futureagi`, `path: .` and a digest in
`targetRevision`, not the older tag-only Helm repository source shape.

1. The platform operator creates the destination namespace and applies
   [argocd-project.yaml](examples/gitops/argocd-project.yaml). The AppProject
   allows only this chart repository and that namespace, with no cluster-scoped
   resources or application RBAC creation. This is an additional project boundary,
   not a claim that it replaces the controller's Kubernetes RBAC configuration.
2. Pre-create the application's eight keys (plus `CODE_EXECUTOR_API_TOKEN` when
   `codeExecutor.enabled`) and datastore credentials as described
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

Inspect the Application's desired revision, observed sync revision, health and
operation state, then the actual Job and workload rollouts:

```sh
kubectl --context CONTEXT -n argocd get application futureagi -o yaml
kubectl --context CONTEXT -n futureagi get jobs,deployments,statefulsets,pvc
kubectl --context CONTEXT -n futureagi logs job/futureagi-bootstrap
```

Treat the Application YAML as operator-only output: inline values may contain
secrets if your deployment did not follow the existing-Secret guidance. Do not
publish it as an application status endpoint or paste it into a public issue.
A green sync for a different digest, or a successful old hook, is not the target
release's health evidence. Check the observed revision and current operation.

## Flux

From 1.59 or earlier, [stop the old writers](#stop-the-old-writers-before-upgrading) **before reconciling** the HelmRelease at the target digest.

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

## After migrations: run the 0108 foreign-key remedy

A database that applied the **first** body of the `prism` migration
`0108_mcp_upstream_client_per_app` keeps a foreign key on
`agentcc_mcp_upstream_client.app_organization_id` with no `ON DELETE` action
(`confdeltype = 'a'`). The current body creates it as `ON DELETE CASCADE`
(`'c'`). Django records the migration's name, not its body, so running
`migrate` again does not repair the key. Until it is repaired, a pre-0108 image
that hard-deletes an organization with a per-app upstream client fails at
commit with a foreign-key error and the whole delete rolls back (the old Django
admin is expected to answer with a 500). Whether any non-test database applied the first body is
undetermined, so run the remedy on every install. The bootstrap Job does not
run it.

**Detect.** Connect `psql` to the install's PostgreSQL database with
`search_path` set to the application schema (`public` on a standard install),
and read the table's foreign keys:

```sql
SELECT conname, condeferrable, condeferred, confdeltype
FROM pg_constraint
WHERE conrelid = 'agentcc_mcp_upstream_client'::regclass AND contype = 'f'
ORDER BY conname;
```

The app-organization key shows `a` on a first-body database and `c` on a
current or repaired one, with both deferral flags true. If the key is already
`c` and the expected key and triggers are present, no change is needed.

**Remedy.** Run it once per install, after the bootstrap Job has completed the
release's migrations. Use the reviewed release's own
`docs/release/sql/0108_app_organization_fk_cascade.sql` from a trusted checkout
of the same source revision. Run it from the root of that checkout, so the
input path resolves:

```sh
kubectl --context CONTEXT -n futureagi exec -i deploy/futureagi-backend -c backend -- \
  env SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator \
  python manage.py update_safety_0108 --sql - \
  < docs/release/sql/0108_app_organization_fk_cascade.sql
```

The two settings are the ones the Compose updater passes; without them the
backend refuses to start the command. The command refuses any file whose
sha256 is not `b4177bf8f8dcfd6bfc1d8fb87ba6952ebd0a54fb66c3e51f28a95c730ebcbda9`
(`stopped-sql-changed`). It runs the file in one transaction, takes an
`ACCESS EXCLUSIVE` lock on `agentcc_mcp_upstream_client` with a 5-second lock
timeout, and replaces the key only when it has the first body's exact shape.
It prints one line, `UPDATE-SAFETY-0108 outcome=<word>`:

- `applied`, `already-cascades` or `not-applicable` (exit code 0): done.
- `stopped-commit-unknown` (exit code 3): the database did not acknowledge the
  final `COMMIT`, so the key may or may not have changed. Run the detection
  query before anything else.
- Any other `stopped-<reason>` (exit code 3): nothing was changed. Check the key
  and what held the table, and rerun once the table is free. If it stops again,
  ask Future AGI support for an applied-state review.

Afterwards, run the detection query again and expect `c` with both deferral
flags true. Do not mark 0108 applied with `--fake`, delete its migration
record, or reverse it to make the edit apply. The `psql` form of the remedy,
the pre-read queries and the full rationale are in
[`docs/release/UPDATE-SAFETY-0108.md`](../../../docs/release/UPDATE-SAFETY-0108.md).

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
   incompatible data change may permit an image/configuration rollback. A partial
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
