# Attachments: deployment notes

Everything here is inert while `FI_ATTACHMENTS_ENABLED` is not `true`.
Nothing in this file implies a Cloud rollout.

## Turning it on

Set `FI_ATTACHMENTS_ENABLED=true` where the backend and workers read it; the
fi-collector follows the same switch (it maps an untyped LiveKit call root to
a Voice `conversation` only when it is on):

- Docker Compose (standalone): in `.env`. The collector runs in the `app`
  container and inherits it.
- Docker Compose (distributed, e2e): in `.env`; the `fi-collector` service
  reads `${FI_ATTACHMENTS_ENABLED}` from the same file. With the production
  overlay (`--env-file deploy/.env.production`), compose interpolates the
  collector's value from that file while the backend still reads `.env`: set
  it in both.
- Helm: `config.extraEnv` (or `backend.extraEnv`). The collector takes the
  backend's value; `fiCollector.extraEnv` overrides it.

Binding reads a parent span only if it started at most
`FI_ATTACHMENTS_BIND_LOOKBACK_HOURS` (default 48) before its upload, so a late
attach or import to an older trace needs a wider lookback. The backend and
workers read this interval, `FI_ATTACHMENTS_ORPHAN_GRACE_HOURS` and
`FI_ATTACHMENTS_AUDIT_RETENTION_DAYS` from their environment when enabled.
Lookback and grace use whole hours (1–876000); audit retention uses whole
days (1–36500). Unset or
blank uses the default; other invalid values prevent enabled startup.

### GCS permissions for historical cleanup

On **each bound bucket** (quarantine and serving), grant the read-only posture
identity `storage.buckets.get`. Cleanup fetches that bucket by name and checks
its name, project number and creation time against the persisted binding before
using HMAC credentials. Neither identity needs project-wide `storage.buckets.list`.

Keep `posture_credential_ref` in the binding's `FI_ATTACHMENTS_BINDING_ACCESS`
entry pointed at a valid OAuth credential in `FI_ATTACHMENTS_POSTURE_CREDENTIALS`
on the cleanup workers, including for retired bindings. A missing or expired
token, an unreadable bucket or a different incarnation leaves cleanup pending;
there is no fallback to the current default or to HMAC-only deletion.

Object permissions remain bucket-scoped: the purpose-specific HMAC identity
lists and deletes object generations and lists and aborts multipart uploads.
The posture identity also needs `storage.objects.get` and `storage.objects.list`
to verify that no soft-deleted data remains before releasing cleanup charges.
Enable soft delete on both buckets with a retention period of **7–90 days**
(GCS default: 7 days). GCS retains deleted generations until their individual
`hardDeleteTime`; they cannot be purged early. The cleanup workers keep capacity
charged and retry on their normal schedule. They release it only after a fresh
successful listing proves no retained copy of the exact key remains, not just
because the retention window elapsed. Disabling soft delete or losing listing
permission can leave cleanup pending even when the live listing is empty.

## Lifecycle schedules

Three Temporal schedules (`tfc/temporal/schedules/attachment_lifecycle.py`)
exist only when `FI_ATTACHMENTS_ENABLED=true`. They run on the existing
`tasks_s` queue; no new queue, pod or Compose service is needed.

| Schedule | Interval | Work per tick |
|---|---|---|
| `attachment-outbox-drain` | 15 s | outbox rows by kind: up to 8 `validate` (one sandbox probe each), 16 `erase`, 100 `settled`, 100 `admitted` |
| `attachment-lifecycle-sweep` | 60 s | expire reservations; per scope, expire occurrences and (for fenced scopes) tombstone the old generation; purge expired media sessions, playback grants and old audit rows |
| `attachment-orphan-sweep` | 600 s | up to 200 bound occurrences, least recently checked first: tombstone those whose parent span is gone from ClickHouse on two sweeps at least the orphan grace apart (see below) |

Without these schedules, the outbox does not drain: streamed uploads can stay
`validating`, reservations stay charged and bytes awaiting erasure remain in
the buckets. Every outbox `event` kind has exactly one consumer
(`lifecycle.CONSUMERS`); a test fails if a kind is added without one.

### Admission capacity and 429s (option C: keep the existing limits)

A transfer slot counts a **reservation awaiting cleanup**, not just a transfer
on the wire. Each reservation must fit its deployment pool, its organization
and its project. The project has 16 transfer slots and 120 attempts per minute;
the organization has 32 and 240 respectively. Uploads, imports and derivatives
**share** both tenant budgets. Adding workers does not increase them.

| Deployment pool | Transfer slots | Attempts per one-minute window |
|---|---:|---:|
| Ordinary uploads | 4 per shard × 16 shards (64 total) | 30 per shard |
| Imports | 48 | 360 |
| Derivatives | 16 | 120 |

A new upload is assigned one shard by its server-generated upload ID. That
shard cannot borrow spare slots or bytes from another: a full shard can return
`429 throttled` while fewer than 64 uploads are held deployment-wide. Bytes,
validation jobs, recordings, objects and links have their own ceilings too.
The attempt window is a separate check: each pool, org and project row starts
a new window on its first counted attempt at least a minute after its previous
window began. Retries and rejections that reach the counter count even if no
new reservation is made. A new window does **not** release held slots.

For an ordinary upload, cleanup cannot release the slot before **30 minutes
from admission plus 15 seconds**, even if the upload is already `ready`.
Release also needs a successful cleanup check that preserves the published
version and accounts for temporary and unowned versions. Failed or deleted
uploads can wait longer for erasure. At the minimum hold, the long-run ceiling
is `slots × 3600 / 1815` uploads per hour: about **32 per project**, 63 per
organization, or 127 across all shards. These are separate upper bounds under
ideal conditions, not hourly quotas or guaranteed rates. A burst can fill the
slots immediately; sweep delays, soft delete and competing work lower
sustained throughput.

Each eligible stereo asset queues three separate derivatives (`channel-0`,
`channel-1` and `peaks`); mono queues only `peaks`. Enqueueing takes no slot.
Each claimed representation holds one derivative slot **and** one slot at
each tenant level until cleanup succeeds, even after publication. With a full
15-minute lease the earliest release is 15 minutes 15 seconds after claim;
the lease is clipped at the work deadline. At full-length holds, all 16
derivative slots yield at most about 63 representations (21 stereo sets) per
hour on average, before tenant contention, retries and cleanup lag. Queued
work expires **3 hours after enqueue**, not 3 hours after claim. Under sustained
load a derivative may never publish; its expiry sends unfinished work to
cleanup, but does not expire the playable original or free a charge by itself.

For persistent 429s, distinguish recent attempts from held reservations.
Check the assigned pool and **both** tenant budgets, then the relevant worker
and cleanup backlog, including historical storage access (see above). Back off
rather than retrying immediately. Do not clear counters to free capacity.

Each row and each scope is isolated: a failing one is logged by reason code
and pushed back (60 s on error, 300 s when an erase still has a live
occurrence), and never stalls the rest. If the private storage is not
configured, the `validate` and `erase` rows stay queued (the tick logs
`validate_skipped_<reason>`); they are never settled against a missing store.

### The validate drain needs the sandbox on `tasks_s`

Upload and import admission on API pods check the requested format, available
space in `FI_ATTACHMENTS_WORK_DIR`, the executables `/usr/bin/bwrap` and
`/usr/bin/prlimit`, and the installed media scripts. Admission does not start
a decoder, create a user namespace or install a seccomp filter. API pods need
these files and the private scratch directory, but no extra privileges.
Passing admission does not certify a worker can decode the attachment.

`validate` runs `sandbox_probe` (bubblewrap, unprivileged user namespaces).
There is no in-process fallback: on a worker without it every upload settles
`failed` after 5 attempts. The `tasks_s` worker needs both executables and the private
scratch directory. Its runtime must allow the media worker's seccomp self-test
and bubblewrap's unprivileged user namespaces. Before reading a snapshot,
validation checks confinement and probes a known WAV; it then probes the
snapshot itself.

### Tuning

`FI_ATTACHMENTS_AUDIT_RETENTION_DAYS` (default 400) is how long
`AttachmentAuditEvent` rows are kept. Media sessions and playback grants are
deleted one hour after they expire or are revoked.

## Occurrence expiry

- An occurrence starts with a 24 h deadline: ingestion must observe its
  parent span and bind it within that window, or the lifecycle sweep expires
  it and the erase drain removes its bytes.
- Binding replaces that deadline with the source's retention
  (`retention.bind_retention`: `expires_at = source.expires_at`), so bound
  media plays and is kept for as long as its trace is retained, not 24 h.
  Binding never extends a known source expiry; a rebind with a different one
  is refused.

## Deletion

- Trace and trace-session deletion (`views/trace.py`,
  `views/trace_session.py`) tombstone the traces' occurrences in the same
  request; the erase drain then removes the bytes.
- Project and workspace deletion call `fence_scope`: reads are denied at once,
  and the lifecycle sweep tombstones the scope's occurrences.
- A hook failure never fails the product's deletion. The orphan sweep is the
  backstop, and it is also the only path for deletions that touch ClickHouse
  alone: TTL expiry and the enterprise retention activities
  (`ee.cloud.tasks.retention`, not in this repository) do not call a hook.
- The orphan sweep never tombstones on one read. ClickHouse is eventually
  consistent (replica lag, a partially restored replica), and a tombstone is
  irreversible and erases the bytes. So the sweep skips occurrences bound less
  than `FI_ATTACHMENTS_ORPHAN_GRACE_HOURS` ago (default 24, minimum 1), stamps
  `source_missing_since` on the first miss, clears it on any later live read,
  and tombstones only on a miss at least the grace after the first one. It
  also keeps any occurrence whose PostgreSQL Trace or ObservationSpan is still
  present and not deleted (in every edition). An occurrence whose span is gone
  is therefore erased one to two grace periods plus one sweep cycle after the
  deletion; its `source_expires_at` still bounds it.
- Deleting a user deletes their media sessions and playback grants; write
  grants they created keep `granted_by = NULL`. Audit rows keep the bare actor
  UUID.

## Bucket lifecycle backstop

The application never changes bucket policy or lifecycle; the deployment owns
it. Add these rules as a backstop for erase work that is lost or delayed:

- Quarantine bucket: expire current objects after 2 days, delete noncurrent
  versions after 1 day and abort incomplete multipart uploads after 1 day.
  Quarantine objects are only read during validation, which finishes within
  the 30-minute upload lifetime.
- Serving bucket: delete noncurrent versions and expired delete markers after
  7 days, and abort incomplete multipart uploads after 1 day.

Retention caveat: do NOT put an age-based expiry on CURRENT versions in the
serving bucket unless it is at least the longest trace retention of any
organization (unlimited retention means never). A current-version expiry
deletes live, still-referenced media regardless of the organization's policy;
the erase outbox is what implements per-organization retention.

## Database fences (0137)

`0137_attachment_fences` installs plpgsql triggers. Their policy tuple
(`enabled`, `require_media_redaction`, `allow_unredacted_media_with_text_pii`,
`record_audio`, `allow_import`), their identity array (including the
placement columns) and their state-transition table are literal SQL. Adding a
scope policy column, an immutable column or a state needs a follow-up RunSQL
migration that redefines the function, with its own `UPDATE_SAFETY`
declaration. A model change alone is not fenced.

`0136`'s deferred foreign keys take `SHARE ROW EXCLUSIVE` on `accounts_user`,
`accounts_organization`, `accounts_workspace`, `accounts_orgapikey` and
`tracer_project` for the length of that transaction. Run `migrate` with a
`lock_timeout` and retry on timeout.

`0139_attachment_recordings` adds one more foreign key to `accounts_user`:
`tracer_attachmentproviderconnection.created_by_id` (nullable, `SET_NULL` in
the model). Its deferred `ADD CONSTRAINT ... FOREIGN KEY` takes
`SHARE ROW EXCLUSIVE` on `accounts_user` until 0139's transaction commits, and
its other foreign keys take the same lock on the attachment tables they
reference. The same `lock_timeout` advice applies. With `PG_DIRECT_HOST` set,
`manage.py migrate --database default_direct` connects past PgBouncer with
`lock_timeout` = `PG_MIGRATION_LOCK_TIMEOUT_MS` (default 20000 ms) set on the
connection.

## Recording imports

Completed-recording imports (`imports.py`) and their derivatives
(`derivatives.py`) run on the existing `tasks_xl` worker queue. No new queue,
pod or Compose service is needed. Two Temporal schedules
(`tfc/temporal/schedules/tracer.py`) drive them:

| Schedule | Interval | Work per tick |
|---|---|---|
| `run-attachment-recording-jobs` | 30 s | reconcile provider work; process up to 2 import jobs, then up to 20 derivative rows (generation or cleanup, not 20 completed assets) |
| `sweep-attachment-recordings` | 300 s | sweep provider completions and expired envelopes, move up to 1000 ineligible derivative rows to cleanup, and check up to 100 import jobs for expiry or cleanup |

The derivative queue uses `att_derivative_dispatch_due` on `(available_at, id)`.
Production needs a live bound occurrence on an enabled scope. Cleanup remains
selectable without one, including reconciliation of already-published versions.
These batch sizes are work limits per tick, not delivery rates.

An import has at most three attempts. Its deadline is the earliest of three
hours from admission, source expiry and capture-session expiry. Each claim
gets a 15-minute lease clipped to that deadline. It sets the earliest cleanup
time to at least lease end plus 15 seconds. Terminal status alone does not
release the reservation: the sweep must also establish that scratch work has
stopped and temporary or unowned versions have been cleaned up on the job's
original storage binding. It preserves published versions. A storage or
scratch error leaves the charge in place for a later sweep.

Both single-asset and whole-recording imports charge `global:imports` and the
shared organization and project rows, not an upload shard. For a whole
recording, admission reserves the source plus one output window, including one
transfer, validation and recording slot. After fetch and probe, the worker
checks the exact plan before staging: each segment adds three times its byte
length, three objects and one link to the peak. A peak that cannot fit even
in empty budgets is `too_large` (413); one that fits but lacks headroom is
`throttled` (429). For a single-asset import the job and its upload share the
initial reservation. The upload's cleanup horizon is the **job deadline plus
15 seconds**, and job cleanup waits for upload cleanup. Neither finishing the
fetch nor publishing the asset returns that slot early. Derivatives have their
own reservations as described under admission capacity above.

### Opt-in

Imports are a per-project opt-in: `AttachmentScope.allow_import` (default
off). Admission needs it on the scope AND in the capture session's policy
snapshot, so switching it off denies live sessions and queued jobs at once.
`allow_import` is in the 0137 scope-fence policy tuple, so flipping it (either
way) must bump `policy_version` in the same update. Live capture sessions then
carry a stale policy version and the SDK has to bootstrap a new session before
it can import. While it is on, bootstrap advertises an import source in
`Policy.allowed_sources` only if a deployed route can create it
(`contract.IMPORT_SOURCE_PRODUCERS`): `RemoteUrl` needs a mounted trusted
resolver that seals envelopes; `ProviderFile` needs a mounted provider
registration and webhook intake, and also a qualified output reader
(`provider_recordings.READERS`). `record_audio` (creating new recordings) is a
separate switch and never implies `allow_import`.

The recording tick checks prerequisites per job or derivative. A missing
source, decoder or storage binding can defer work without preventing unrelated
cleanup. Check the affected binding before assuming the entire queue is down.

### Binding and deletion of imported segments

Each published segment is its own attachment with one occurrence, parented on
the import request's `association.parent`. Its initial binding deadline is
24 hours after publication or the import source's expiry, whichever is earlier.
The binding worker looks for the parent span within
`FI_ATTACHMENTS_BIND_LOOKBACK_HOURS` of the import. A whole-recording segment
has no upload row: on tombstone, cleanup uses the persisted segment and
derivative object identities. For published media the erase horizon is at least
15 minutes 15 seconds from tombstone (`retention.ATTACHMENT_ERASE_HORIZON`);
later writer deadlines and storage retention can delay final cleanup.

### Required configuration (when enabled)

| Variable | Purpose |
|---|---|
| `FI_ATTACHMENTS_ENVELOPE_KEYS` | `id:base64url(32 bytes)[,id:key...]`. The first key seals and every key can open, which allows rotation. Keep it in a secret, never in plain values. It is never `SECRET_KEY`. |
| `FI_ATTACHMENTS_IMPORT_HOSTS` | Comma-separated hosts (or parent domains) the importer may fetch from. Empty denies every remote source. |
| `FI_ATTACHMENTS_WORK_DIR` | Private, non-shared scratch directory. Size it for each concurrent job's source snapshot plus one window, at most 1 GiB + 8 MiB per job, with up to 2 jobs per tick per worker. |
| `FI_ATTACHMENTS_BINDING_ACCESS` | JSON object keyed by immutable binding fingerprint, with `quarantine` and `serving` credential-reference mappings. Values name environment variables, not secrets. Missing or invalid references deny access for that binding. Historical access does not use the current storage default. |
| `FI_ATTACHMENTS_STORAGE_*` | The private storage from the backend-core lane (DPL01). |

`FI_ATTACHMENTS_TRANSFER_SECONDS`, `FI_ATTACHMENTS_IMPORT_BYTES_PER_SECOND`
and `FI_ATTACHMENTS_IMPORT_GLOBAL_PERCENT` are legacy settings, not runtime
transfer or capacity controls. For compatibility, enabled processes accept
positive integer values (1–100 for the percentage); blank or unset uses 120,
8388608 and 50 respectively. Disabled processes ignore these overrides.

With Compose these pass through `env_file`. With Helm, put the plain values in
`config.extraEnv` and the keys in the chart's secret-backed environment.

## Two media sandboxes

Two different isolation runtimes handle untrusted media; see `SANDBOX.md`.

- Upload validation (the `validate` drain on `tasks_s`, `validation.py`) runs
  in bubblewrap. It needs `bwrap` in the `tasks_s` image and unprivileged user
  namespaces on the host (see "The validate drain needs the sandbox on
  `tasks_s`" above).
- Recording imports and derivatives (`tasks_xl`, `sandbox.py` +
  `media_worker.py`) run in a child that installs its own
  seccomp-bpf filter, so the runtime only has to allow
  `prctl(PR_SET_SECCOMP)`. The Docker default profile and Kubernetes
  `RuntimeDefault` both do. No privileged mode, added capability or user
  namespace is needed. A runtime that blocks it fails readiness. The worker
  image's Python must support isolated mode. Operations on normalized PCM WAV
  use `-I -S`; the confined input decoder (`pcm`, including for peaks) uses
  `-I` and needs PyAV from the locked `audio` extra in that worker image.
  Missing derivatives leave the trace position slider usable; audio playback
  is not proof that the worker can generate a waveform.

## Gateway routing (for when the media gateway is mounted)

Media must be served from the same origin as the app, through the
authenticated gateway only, never straight from storage. A proxy in front of
`/tracer/v1/attachment-media/` must:

- pass `Range`, `If-Range` and `If-None-Match` through unchanged, and return
  206 responses unaltered;
- not buffer or cache: `proxy_buffering off`, `proxy_cache off`, and keep the
  upstream `Cache-Control: private, no-store`;
- not log query strings or cookies for that path.
