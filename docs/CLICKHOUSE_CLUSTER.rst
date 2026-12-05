Sharded ClickHouse deployment
=============================

Scope and release gates (TH-8686)
---------------------------------

This opt-in topology adds storage replication and horizontal sharding without
changing the default single-node install. It is not a capacity certification or
a claim of zero data loss under arbitrary failures. Existing installations must
use a separate database and, for bundled Kubernetes, a separate Helm release.
The packaged single-node SQL files and their historical hashes are unchanged.

Implemented contracts:

* Bundled three-shard/two-replica profile, three Keeper voters, persistent volumes,
  per-shard disruption budgets, anti-affinity, private Services and Keeper ingress
  isolation. Managed external clusters use the same schema contract.
* Original logical table names are Distributed tables; physical ``*_local``
  tables use ReplicatedMergeTree-family engines. Includes spans, trace/user/session
  dimensions, remaps, eval data, aggregate-state rollups and catalog tables.
* All MVs read local source tables and write local targets. Distributed routing
  selects one replica of a shard (``internal_replication=true``). Replication of
  parts does not re-execute the MV. No MV is attached to a Distributed table.
* New immutable native baseline, append-only per-step receipts, all-node DDL
  completion checks, topology validation and refusal to adopt unowned old tables.
  ON CLUSTER is **not atomic**: an interrupted CREATE can exist on some nodes;
  retries finish the identical IF NOT EXISTS step before recording success.
* Native bootstrap, observed catalog and PostgreSQL outbox CDC use the cluster
  layout when opted in. The outbox remains the existing versioned/state-based
  writer; it does not install a second capture path. Additive PG column changes
  update both physical and logical tables across the cluster. Type/key changes
  fail inspection instead of silently converting existing data.
* Collector synchronous delivery explicitly requests foreground Distributed
  forwarding, bounded quorum wait and complete HTTP response consumption.
  Cluster mode refuses fire-and-forget ``async_insert``.
* Every Python write statement (outbox drain/snapshot/reconcile, curated and
  trace dual-writes, the session-delete tombstone, the span/trace/curated/remap
  backfills, the migration tool) goes through one helper, ``cluster_runtime.durable_insert`` (and its
  raw/command forms), which sends ``async_insert=0``,
  ``distributed_foreground_insert=1``, the configured ``insert_quorum``, a
  bounded ``insert_quorum_timeout`` and block deduplication (including
  dependent MVs) **per statement**. A caller asking for a weaker value fails
  before anything is sent. Single-node calls are byte-for-byte unchanged.
* The schema/CDC/catalog preflight validates the logins the application
  actually uses (v2 and legacy application users, the CDC writer, both catalog
  roles), not only the administrative ``remote_servers`` session: each must
  exist on every node, and the settings-profile elements (including precedence),
  profile assignments, role grants/default roles, privilege grants and authentication
  configuration must match across nodes. Authentication parameters are compared
  by server-computed digest, never printed. A real session as that login must report the write
  and/or read profile below. Writers must report ``readonly=0`` **and** pass
  ``CHECK GRANT INSERT ON <database>.<logical_table>`` on that same authenticated
  session for every declared destination. The pinned 25.3 server evaluates
  effective rights, including enabled roles and partial revokes; identical empty
  grants or role definitions do not establish permission. Missing, malformed or
  failed checks refuse the preflight. No data INSERT is used as a probe, and no
  database-wide INSERT or unrelated administrative privilege is required.
  A login configured
  as server-enforced read-only (``CH25_SERVER_ENFORCED_READONLY`` /
  ``CH_SERVER_ENFORCED_READONLY``) and the catalog reader are validated as
  readers: the read profile, plus proof that the session is read-only
  (``readonly`` != 0). One login declared both read-only and a writer is refused.
  Shared writer logins require the union of their declared destinations; each
  writer declaration must supply its inventory. The v2 application inventory
  covers trace/curated writes, span tombstones and native backfill/remap outputs
  in ``CH25_DATABASE``; the legacy inventory covers dual-write and analysis-log
  destinations in the settings ``CLICKHOUSE`` database. Separately configured
  vector/clustering clients are not these application principals. CDC uses the discovered source
  landing-table names in its explicit destination database; the catalog writer
  requires only its two logical attribute tables; migration adds its selected
  copy targets. MV outputs, physical tables and the schema ledger are not
  application INSERT destinations. Custom/private writers need their own
  explicit inventory and are not certified by this public-source list.

  Bootstrap and upgrades check authorization **before** applying DDL. ClickHouse
  25.3 supports scoped grants and ``CHECK GRANT`` even before a database/table
  exists: provision table-scoped grants for the planned destinations first,
  then run bootstrap/upgrade. Do not skip absent destinations or grant ``db.*``
  merely to get through preflight. The observed-catalog provisioning path checks
  its two logins after its existing narrowly scoped grants. This is a
  point-in-time authorization check, not immunity to subsequent revocation or
  proof of separate-node delivery; hosted 3x2 qualification remains required.
* Maintenance in cluster mode targets ``<table>_local ON CLUSTER`` (OPTIMIZE,
  DELETE/MATERIALIZE mutations with ``mutations_sync=2``) and reloads
  dictionaries on every node. Commands with no reviewed cluster form refuse
  ``CH_CLUSTER_ENABLED=true`` before connecting (see "Maintenance").
* Replicated DDL carries no credential: dictionaries name a node-local named
  collection; catalog logins are created from a salted SHA-256 digest.
* ``ch25_cluster_health``: a read-only runtime check of 18 conditions with
  thresholds, JSON/human output and a non-zero exit on a breach, plus a
  shard-skew diagnosis that prints the manual resharding procedure (see
  "Operating a sharded cluster").

Required before production sign-off (not implied by Helm rendering):

* Run the isolated 3x2 correctness and failover fixture below, then the **whole
  product E2E suite** with the application and collector pointed at that topology.
* Run the same suite on GKE and EKS with the intended StorageClass, CNI,
  node/zone layout, mesh and release images. Neither provider is certified here.
* Run mixed read/write capacity, long-duration soak, pod/node/zone loss, Keeper
  majority loss, disk-full, upgrade, backup/restore and replay-reconciliation tests.
* Bound dictionary memory at the real user/session cardinality. Dictionaries
  intentionally read global Distributed dimensions; they do not assume locality.
* Verify application-level deletes/maintenance operations. Distributed tables do
  not support arbitrary MergeTree mutations; maintenance must target the named
  physical table ON CLUSTER. Native versioned INSERT/replacement writes are the
  supported update path; do not rewrite an ALTER mutation to a Distributed alias.

Durability and availability
---------------------------

The opt-in bundled cluster has three shards, each with two replicas. Its
foreground ClickHouse insert waits for **one copy per affected shard**
(``insertQuorum: 1``). If one replica stops, its peer can continue to accept
writes while Keeper has a majority. If the only replica holding a new write
fails before it replicates, **an acknowledged row can be lost**. An OTLP success
response acknowledges the collector's acceptance of telemetry, not a ClickHouse
commit or a replica count. The default single-node install does not use these
cluster settings.

Set ``clickhouse.cluster.insertQuorum: 2`` to require two acknowledged copies.
With two replicas, the affected shard then refuses writes while either replica
is unavailable. To keep that guarantee and still write through one replica loss,
provision at least three replicas per shard with quorum two. Higher-replica
bundled profiles and external clusters still default to two when unspecified;
configure the same quorum on all external server profiles and clients.
Three Keeper voters tolerate one voter loss, not two. Replication is not backup.

Foreground Distributed forwarding avoids acknowledging a file in the initiator's
background distribution queue as if it were replicated data. It does not make a
multi-shard batch transactional. A failed/timed-out response can mean partial
commit across shards or materialized-view targets. Reconcile before replaying.
Deterministic block retries can deduplicate only within the configured Keeper
block-deduplication windows (on 25.3.14.14 the build defaults, read from
``system.merge_tree_settings`` with ``changed = 0``, are
``replicated_deduplication_window = 1000`` blocks and
``replicated_deduplication_window_seconds = 604800``, seven days); different chunking, changed defaults, changed row
order or expired windows invalidate that protection. ReplacingMergeTree dedup
is not an exactly-once guarantee for additive aggregate states.

The existing aggregate-state MVs count insert events. They are not retractions:
a semantic span update with a new version can add another aggregate state, just
as on a single node. Exact latest-row queries must read ``spans FINAL`` and
aggregate the latest versions. Do not infer exact business counts from a
non-retracting MV under arbitrary updates. The fixture distinguishes same-block
retry dedup from a new-version replacement.

The collector's existing best-effort dimension writes are reconciled from their
source; they are not promoted to acknowledged canonical events by this feature.
The collector dead-letter file/receiver buffer is not a new durable distributed
queue. Preserve source retries and backups; loss of that pod's ephemeral disk is
outside the acknowledged ClickHouse-write guarantee.

Read consistency
----------------

Distributed reads pick one replica per shard. With ``insertQuorum: 1`` (or a
lagging replica after maintenance) that replica can miss acknowledged rows.
The profile therefore sets, and the preflight requires:

* ``max_replica_delay_for_distributed_queries`` (``clickhouse.cluster.maxReplicaDelaySeconds``,
  default 30; ``CH_CLUSTER_MAX_REPLICA_DELAY_S`` for the application): a
  replica lagging at least this long is skipped. A stricter (lower) value is
  accepted; 0 (no check) is refused.
* ``fallback_to_stale_replicas_for_distributed_queries = 0``: when every
  replica of a shard exceeds the ceiling the query **fails** instead of
  silently serving older rows (ClickHouse's default is to fall back).
* ``select_sequential_consistency = 0``, explicitly. ClickHouse honours it only
  with ``insert_quorum_parallel=0``, which rejects concurrent quorum INSERTs
  into a table; that would serialise ingestion. With quorum == replicas (a
  2/2 reference) an acknowledged write is already on every replica, so it is
  not needed; with quorum < replicas the delay ceiling is the bound.

Trade-off: a lower ceiling gives fresher reads but more failed reads during a
replication backlog (for example right after a replica returns); a higher one
tolerates backlog but permits older reads. Staleness is bounded by the
ceiling, not eliminated, and a replica's lag is measured by ClickHouse from
its replication queue, not by the application.

Routing and query correctness
-----------------------------

Spans route by ``cityHash64(project_id, trace_id)``; trace metadata uses the same
project and string trace UUID. This keeps a trace together, evenly distributes a
large project's traces and returns updates to the original shard. A session can
contain multiple traces; one user can contain many sessions. It is impossible
to colocate all three independently without replication or concentrating large
tenants. Session/user membership can change late, so routing on those mutable
labels would strand old row versions on a different shard.

The query profile therefore forces coordinator aggregation, one replica per
shard, all-shard availability, and GLOBAL semantics for distributed IN/JOIN
subqueries. It disables shard-skipping assumptions. Session/user rollup readers
must merge aggregate states **across shards**, never concatenate local answers.
Mutable RMT identities use stable IDs (remaps use ``old_id``). Curated users
route by ``cityHash64(project_id, end_user_id)`` and curated sessions by
``cityHash64(project_id, trace_session_id)``; neither schema has an ``id`` column.
The compiler validates every routing column against its CREATE declaration
before any DDL is sent. FINAL works per
shard because every version of an identity returns to the same shard. These
settings preserve correctness, not arbitrary join efficiency: GLOBAL sets can
consume network/memory. Keep tenant/project/time restrictions and bounded
preaggregation at the application boundary.

New tables must register an explicit immutable routing key; there is no
column-name-based inference. CDC tables require an inspected single-column ID
primary key. Do not change a key or the
shard count in place. A schema name ending in ``_local`` is an administrative
surface, not an app/query-workbench dataset.

Metrics and trajectory rollout flags remain independent of schema provisioning.
The sharded planner preserves packaged tables and can copy their project history;
schema presence does not qualify their writers, retention, or erasure. Leave
``METRICS_ENABLED=0`` on this topology until Metrics maintenance has a reviewed
sharded implementation: a single-node ``ALTER ... DELETE`` or ``OPTIMIZE`` cannot
run against a Distributed alias. Do not enable direct-local source-intent delivery
for a Distributed store. Keep trajectory pointer writes disabled until item-first
delivery and readback have been qualified on the intended topology.

Install and external cluster contract
-------------------------------------

For a fresh private Kubernetes environment with at least three schedulable nodes::

  helm lint --strict deploy/helm/futureagi \
    -f deploy/helm/futureagi/examples/bundled.yaml \
    -f deploy/helm/futureagi/examples/clickhouse-cluster.yaml
  helm template cluster deploy/helm/futureagi \
    -f deploy/helm/futureagi/examples/bundled.yaml \
    -f deploy/helm/futureagi/examples/clickhouse-cluster.yaml

Review resources and persistent volumes before installing. Bundled PostgreSQL,
Redis, object storage and Temporal remain evaluation defaults; a replicated
ClickHouse does not make those services highly available. The default data pod
profile requests 4 GiB/2 CPU and limits 8 GiB/4 CPU per replica; it is a starting
point, not a throughput promise. Storage sizing and expansion remain operator
responsibilities. StatefulSets use OnDelete updates: upgrade one replica at a
time under an explicit quorum decision, not an automatic six-pod restart.

For managed infrastructure, overlay ``examples/clickhouse-external-cluster.yaml``.
Every node must expose the same ``remote_servers`` topology and ordinal ``shard``
macro, a unique replica macro within its shard, access to Keeper, and a ``tiered``
storage policy. Replicated paths contain installation prefix/database/shard/table.
The schema receipt table deliberately uses one global replication group with
``{shard}-{replica}`` identities, so another shard cannot miss migration history.
For the external example (quorum two), configure the following profile on all
application and remote-cluster users::

  async_insert = 0
  distributed_foreground_insert = 1
  insert_quorum = 2
  insert_quorum_timeout = 10000
  insert_deduplicate = 1
  deduplicate_blocks_in_dependent_materialized_views = 1
  distributed_product_mode = 'global'
  prefer_global_in_and_join = 1
  distributed_group_by_no_merge = 0
  optimize_skip_unused_shards = 0
  optimize_distributed_group_by_sharding_key = 0
  max_parallel_replicas = 1
  skip_unavailable_shards = 0
  max_replica_delay_for_distributed_queries = 30
  fallback_to_stale_replicas_for_distributed_queries = 0
  select_sequential_consistency = 0

A dedicated read-only login (``readonly`` locked to 1 or 2) needs only the
read settings (``distributed_product_mode`` and below); the write settings apply to every
login that writes. The preflight checks this profile on the administrative
session of every node **and** on a session as each application login (identical access
configuration on every node is required, so one session's profile is every
node's). External clusters must also define, in each node's server config, the
dictionary credential collection (password from the environment or a secret
file, never inline)::

  <named_collections>
    <futureagi_dictionary_source>
      <user>default</user><password from_env="CLICKHOUSE_DEFAULT_PASSWORD"/>
    </futureagi_dictionary_source>
  </named_collections>

``CH_CLUSTER_DICTIONARY_COLLECTION`` selects another name. The administrative
login needs ``named_collection_control`` (users.xml) or ``GRANT NAMED
COLLECTION, SHOW NAMED COLLECTIONS ON futureagi_dictionary_source`` so the
preflight can see the collection on every node; bootstrap refuses to create
dictionaries until it is visible everywhere.

Bootstrap needs DDL/ON CLUSTER/CREATE USER/GRANT rights; run it in an exclusive
maintenance window. External providers that do not expose these primitives or
use a different cloud engine require a separate adapter and are not supported
merely because they provide a ClickHouse endpoint.

Maintenance
-----------

Distributed tables reject OPTIMIZE and mutations, and a statement sent to one
coordinator changes only that node. In cluster mode:

* ``ch25_backfill`` (``--optimize-every``) runs ``OPTIMIZE TABLE <db>.spans_local
  ON CLUSTER ... FINAL DEDUPLICATE``; ``ch25_backfill_traces
  --materialize-spans`` and ``ch25_doctor --fix`` mutate ``spans_local`` /
  ``backfill_checkpoints_local`` ``ON CLUSTER`` with ``mutations_sync=2``;
  dictionary reloads use ``SYSTEM RELOAD DICTIONARY ON CLUSTER``.
* ``ch25_cutover``, ``ch25_remove_pg``, ``recreate_clickhouse_mv``,
  ``backfill_eval_score``, ``provision_grouping_features --apply`` and the
  vector-table commands refuse with an explicit "unsupported in cluster mode"
  error before opening a connection; ``ch25_apply_schema`` already refuses.
* ``tracer/tests/test_ch25_cluster_maintenance_guard.py`` inventories every
  ClickHouse call site in management commands, the backfill and the migration
  tool; a new or changed statement, or a new ClickHouse-touching command,
  fails CI until it is classified. It also scans all other backend Python: a
  bare client insert into a cluster table, or embedded INSERT/OPTIMIZE/ALTER/
  TRUNCATE/DELETE/DROP SQL naming one, fails unless it is a reviewed exemption.
* Out of scope: legacy (non-v2) analytics and vector tables are not part of
  the sharded schema; their writers and mutations are unchanged, and the
  commands that convert or rebuild them refuse cluster mode.

Transport is **private HTTP/native**, matching the existing application clients.
``privateNetwork: true`` is an explicit operator acknowledgement, not encryption.
Use a NetworkPolicy-capable CNI and an encrypting service mesh/sidecar where policy
requires TLS; never expose these endpoints publicly. This change does not claim
end-to-end TLS support for every Python/Go/native/CDC client or TLS-only managed
public services. Passwords come from Kubernetes Secrets, not generated XML. ON CLUSTER DDL
(including substituted query parameters) is stored in the Keeper DDL queue,
so no replicated statement carries a password: dictionary sources name the
node-local collection and catalog logins are created ``IDENTIFIED WITH
sha256_hash BY '<digest>' SALT '<random>'``. A salted digest is still a password
verifier for anyone who can read Keeper: keep catalog passwords high-entropy
(the chart generates them) and Keeper private.
Interserver replication is authenticated. Keeper is reachable only by data/Keeper
pods in the release. Kubernetes Secret encryption at rest, backup encryption,
least-privilege app roles and certificate/credential rotation are operator gates.

Operating a sharded cluster
---------------------------

Discovery, schema plan output, health and migration planning/reconciliation are
read-only commands. Use exact option names. Schema ``--apply`` and migration
``--backfill`` require the existing authorized operator process; read-only flags
cannot be mixed with write modes. Set ``LOG_STREAM=stderr`` when redirecting
JSON or SQL output. If health cannot read the initiator inventory, the other
checks are marked ``not_checked``, not healthy.

``python manage.py ch25_cluster_health`` is the runtime check. Run it from any
backend pod of the release (it uses the process's own ClickHouse settings and
``CH_CLUSTER_*`` topology) on a schedule and before and after every
maintenance step. It only reads: every statement is one SELECT over
``system`` tables (plus the schema receipt ledger), sent with ``readonly=2``;
it repairs, reloads and reshards nothing::

  python manage.py ch25_cluster_health                       # human report
  python manage.py ch25_cluster_health --json                # for a scraper/alerting job
  python manage.py ch25_cluster_health --fail-on critical    # tolerate warnings
  python manage.py ch25_cluster_health --threshold skew_warn_pct=15 --threshold disk_free_warn_pct=25
  python manage.py ch25_cluster_health --diagnose-skew spans --window-hours 24

Exit status: 0 healthy (or only findings below ``--fail-on``), 1 a warning,
2 a critical finding. Collection fans out with ``clusterAllReplicas`` and
``skip_unavailable_shards=1``: a node that cannot answer is reported as
``node_unreachable`` instead of aborting the report. Every node names its own
(shard, replica) slot from its ``remote_servers``, so labels do not depend on
DNS. A section whose query fails is a critical "check failed" finding, never
a pass, and a condition the run skipped shows ``not_checked``. While a node is
down each fan-out query waits for that node's connection attempts
(``connect_timeout_with_failover_ms``, ``connections_with_failover_max_tries``;
1000 ms and 3 tries by default on 25.3.14.14), so a report takes longer.

What it watches, the default thresholds and the first response. Defaults are
starting points, not tuned SLOs; override them with ``--threshold NAME=VALUE``.

``topology`` (critical)
  The initiator's ``remote_servers`` slots differ from ``CH_CLUSTER_SHARDS`` x
  ``CH_CLUSTER_REPLICAS``, two nodes claim one slot, or a node's own
  ``remote_servers`` places it in a slot the initiator does not define. Fix
  the configuration; never change the shard count of an installed database.
``node_unreachable`` (critical)
  A slot did not answer. Reads keep working from the other replica of that
  shard; with 2 replicas and ``insertQuorum: 2`` strict writes to that shard
  fail until it returns (see "Durability and availability"). Restore the
  node. The bundled default (quorum 1) continues writing on the surviving
  replica without a two-copy guarantee.
``version_skew`` / ``timezone_skew`` (critical)
  Nodes report different ``version()`` / ``serverTimezone()``. Finish the
  one-replica-at-a-time upgrade; give every node the same server timezone.
``keeper_session`` (critical)
  A node has no live (or an expired) Keeper session in
  ``system.zookeeper_connection``, or the initiator cannot read
  ``system.zookeeper``. Replicated tables turn read-only and ON CLUSTER DDL
  stalls. Check the Keeper voters (three tolerate one loss) and the network
  policy. This is a session check, not a Keeper quorum (``mntr``) check.
``replica_inactive`` (critical; warning for extra registrations)
  ``active_replicas`` is below the declared replica count: a replica is down
  or never created the table. A warning when Keeper registers more replicas
  than declared: a removed replica's metadata keeps the replication log from
  being trimmed; once it is confirmed gone for good, an operator runs
  ``SYSTEM DROP REPLICA '<name>' FROM TABLE <db>.<table>_local`` on a live
  replica (the tool never does).
``replica_readonly`` (critical)
  ``is_readonly`` or ``is_session_expired`` in ``system.replicas``. Usually the
  Keeper session; ``SYSTEM RESTART REPLICA <db>.<table>_local`` if it does not
  recover with the session.
``replication_queue``, ``replication_queue_age``, ``replica_delay`` (warning / critical)
  Defaults: queue size 50 / 500 entries, oldest entry 300 / 1800 s,
  ``absolute_delay`` 10 s / the read ceiling ``CH_CLUSTER_MAX_REPLICA_DELAY_S``
  (default 30 s). A fetch/merge backlog. Inspect ``system.replication_queue``
  (``last_exception``, ``num_tries``), disk and network. Distributed reads skip a
  replica lagging beyond the ceiling; when both replicas of a shard exceed it,
  reads of that shard fail by design (stale fallback is off).
``lost_parts`` (critical above ``lost_parts_allowed``, default 0)
  ``lost_part_count`` is cumulative and Keeper-persisted: parts were lost on
  every replica. Find the affected range in the server logs, restore it from
  the source or a backup, then reconcile (``ch25_cluster_migrate
  --reconcile`` when a source exists). After the investigation set
  ``--threshold lost_parts_allowed=<current count>`` so only a new loss breaches.
``parts_per_partition`` (warn at 0.5, critical at 1.0 of ``parts_to_delay_insert``)
  Active parts in one partition against each node's server-level
  ``parts_to_delay_insert`` (1000 by default on 25.3.14.14; inserts are
  rejected at ``parts_to_throw_insert``, 3000). A table-level override of these
  settings is not read. Check ``system.merges``, the background pool and the
  writers' batch size.
``inserts_delayed`` (warning; critical for rejected)
  The current ``DelayedInserts`` metric, and the ``DelayedInserts`` /
  ``RejectedInserts`` counter deltas over ``--sample-seconds`` (default 5;
  0 skips the sample and cumulative counters are not judged). A counter reset
  by a restart is not a breach. Same response as ``parts_per_partition``.
``distribution_queue`` (warn 1, critical 100 pending files; critical for broken or blocked files)
  The application writes foreground Distributed inserts, so pending files mean
  some writer used background sends. Broken files were never delivered:
  re-insert their rows from the source. ``SYSTEM FLUSH DISTRIBUTED <db>.<table>``
  sends pending files.
``ddl_queue`` (warn 60 s, critical 600 s)
  An unfinished ON CLUSTER task in ``system.distributed_ddl_queue``, by age and
  per host status. Usually a node down; read ``exception_text``, recover the
  node, then re-run the identical ``ch25_cluster_schema --apply`` (steps are
  idempotent and receipts are written only after all-node verification).
``disk_free`` (warn below 20 %, critical below 10 % free, local disks)
  Expand the volume or move cold parts; never delete parts by hand.
``shard_skew`` (warn 10 %, critical 25 % above the mean shard)
  Judged for identity-keyed tables with at least ``skew_min_rows`` (100,000)
  rows; skew is ``max / mean - 1`` over all shards. Shard sizes are read from
  active parts (a replica that lags does not hide a shard's rows: the larger
  replica counts). Tables routed by tenant only
  (``cityHash64(project_id)`` / ``workspace_id``: rollups, catalog) are
  reported, not judged: one tenant always lands on one shard. Run
  ``--diagnose-skew <table>`` (below).
``schema_drift`` (critical; warning for steps without a receipt)
  Live objects differ from the packaged plan (engine, Keeper path, routing
  expression, completeness on every node), a receipt has another checksum or
  topology identity, or the ledger is unreadable. Stop and investigate; never
  force a checksum. A packaged step without a receipt is a pending upgrade:
  apply it in a maintenance window. ``--no-schema`` skips this check.

Skew diagnosis and resharding
  ``--diagnose-skew TABLE`` reads the logical table (every shard; it fails on
  an unavailable shard and forces merged GROUP BY), bounded to the last
  ``--window-hours`` when the table has a reviewed time column. It prints rows
  per shard, the heaviest routing-key values with their share and shard, the
  per-shard spread of the largest tenants, and a verdict: ``hot_key`` (one
  key value, such as one very large trace, explains the excess: it lands on
  one shard under any shard count, so more shards do not help),
  ``tenant_concentration`` (tenant-keyed table), ``diffuse`` (unexpected for a hash
  key: look for writes into ``*_local`` tables) or ``routing_violation`` (a
  directly routed key value has rows on more than one shard; exit 2). Local-MV
  targets are identified from the packaged schema and labelled ``local_mv``:
  their states inherit the source shard, so split keys are expected and reads
  must merge aggregate states across shards. Their counts describe stored states,
  not events. An imbalance yields ``local_mv_skew`` and directs investigation to
  source placement and aggregation/merge progress, not a routing-corruption alarm.
  It then prints the manual resharding procedure. Nothing reshards automatically: routing keys
  and the shard count of an installed database are immutable. A new topology
  is a new database provisioned with ``ch25_cluster_schema --apply`` and filled
  with ``ch25_cluster_migrate``, whose source may be the old cluster database
  (read through its Distributed tables, see "Migration tooling"). Writers stay
  paused from the watermark to the endpoint switch.

What is tested, and where:

* Offline (``tracer/tests/test_ch25_cluster_health.py``, 78 tests): each
  condition breaches alone from fake system-table rows at its thresholds, a
  failed section is critical, collection sends only ``readonly=2`` SELECTs, the
  command's exit status follows the worst finding, and every skew verdict.
* The pinned ClickHouse 25.3.14.14 single node
  (``tracer/tests/test_ch25_cluster_health_clickhouse.py``, 5 tests): every
  collection statement runs on the server's one-node ``default`` cluster; a
  replication backlog injected with ``SYSTEM STOP FETCHES`` on a second replica
  of one Keeper table is reported (queue, queue age, delay) and clears after
  ``SYSTEM SYNC REPLICA``; stopped merges are counted per partition and an
  INSERT rejected by a table-level part limit inside the sampling window is a
  critical finding; a held Distributed file is reported; the skew diagnosis
  runs against a real Distributed table. It also evaluates the shipped routing
  keys with the server's own ``cityHash64`` over one project's 1,000,000
  synthetic identities on 3 shards (shard = key modulo the total shard
  weight): max/mean was 1.0026 (spans), 1.0011 (traces), 1.0007 (curated
  users) and 1.0012 (curated sessions) in one run, against the 1.10
  ``shard_skew`` warning line; a tenant-only key (the rollups) put the whole
  project on one shard (3.0), as designed. That is the routing function on
  random identities, not stored data on a 3x2.
* The hosted 3x2 acceptance (``deploy/clickhouse/cluster-acceptance``) asserts
  a healthy report on the fresh cluster, ``node_unreachable`` and
  ``replica_inactive`` for the stopped replica within 60 s of the stop, and a
  healthy report (every condition checked) after the replica returns. That
  job has **not yet run** on the commit that adds these proofs; until it does,
  the 3x2 behaviour of this command is unproven.
* Not built: a Prometheus endpoint or alert rules, Keeper quorum (``mntr``)
  checks, and per-table part-limit overrides. Detection latency is asserted
  only for a stopped replica; the other conditions have no fault-injected
  latency on a 3x2.

Migration, backfill, cutover and rollback
-----------------------------------------

1. Inventory source databases, clients, active eval table, custom tables,
   materialized views, remaps, dictionaries and schema hashes. Back up ClickHouse,
   PostgreSQL and Keeper; restore the backup in an isolated environment. Reserve
   room for both copies. Do not change the old release's topology flag or set
   ``clickhouse.mode=external`` on a release that owns bundled shards/Keeper.
   That removes their workload manifests; retaining PVCs will not keep the
   servers running. Use a separate release, even for identical shard counts.
   The Helm upgrade guard needs live ``lookup`` access. Offline/GitOps renders
   cannot inspect installed resources: enforce the same rule before syncing.
2. Provision a new release/cluster and new database. Keep application traffic on
   the source. Review the plan with the new database and cluster env settings::

     python manage.py ch25_cluster_schema > cluster-plan.sql
     python manage.py ch25_cluster_schema --apply

   The new command uses ``CH_CLUSTER_NAME``, ``CH_CLUSTER_KEEPER_PREFIX``,
   ``CH_CLUSTER_SHARDS``, ``CH_CLUSTER_REPLICAS`` and
   ``CH_CLUSTER_INSERT_QUORUM`` with the existing CH connection/database config.
   Historical ``ch25_apply_schema --force`` is **not** a conversion procedure.
   A failed CREATE has no success receipt: a pre-release correction to an invalid
   alias expression can resume after the previously successful steps. Existing
   success receipts are never bypassed or rewritten; if a different routing
   expression was actually installed, stop and use a separately reviewed
   migration/new database rather than forcing a changed checksum.
   ``CH_CLUSTER_ENABLED=true`` selects this path; keep the legacy
   ``CH_USE_REPLICATED_ENGINES=false`` as Helm does. The latter controls the old
   local/hosted bootstrap and is deliberately not the new topology switch.
   New native upgrades append a numbered SQL file with named ADD COLUMN/INDEX/
   PROJECTION IF NOT EXISTS actions. Packaged ``v2/schema`` files numbered 028
   and later are included after the frozen baseline. Every new table declares
   ``-- cluster-shard-key: table_name = cityHash64(immutable_columns)`` in that
   new file; missing routing declarations fail closed. Later MVs use cumulative
   known-table mapping, including pre-existing local sources/targets. Columns update both schemas; indexes and
   projections update only local storage. Existing-table shard annotations must
   match the previously validated routing key; an ALTER-only file need not
   recreate the table. Ordinary CREATE VIEW is made retryable with IF NOT EXISTS;
   CREATE OR REPLACE VIEW retains replacement semantics and is applied ON CLUSTER
   after column additions, refreshing SELECT-star projections over logical tables.
   A repair is a new numbered receipt, never a rewrite of prior receipts. The two 028 files have distinct
   full-filename identities. The metadata repair replaces only its three dictionaries
   on every node; their source still uses the node-local named collection.
   MODIFY/DROP/mutations and replacement of storage tables/MVs are refused.
3. Pause all canonical writers (collectors, workers, maintenance/backfills,
   metadata and eval writes), drain acknowledged work and record the cutover
   watermark. This release provides a bounded downtime migration, not an online
   CDC migration between ClickHouse clusters. The PostgreSQL outbox remains
   captured while its drain is paused; never discard its pending rows.
4. Every insertable source column must exist in the target with the same name
   and exact type. The target may carry later additive columns the source never
   applied (for example, the trajectory pointers added by 040) only when each
   has a plain ``DEFAULT`` that reads copied columns and sits outside every key;
   ``--plan`` lists them as ``defaults=(...)``. Anything else (a source-only,
   retyped or computed column, or one without a default) stops the plan.
   The copier does not fill, discard or reinterpret historical columns.
   Copy with ``ch25_cluster_migrate`` (see "Migration tooling"), run from the
   new release (its own ClickHouse settings are the target). It copies the
   latest dimension/remap/trace records first, preserving IDs, versions,
   timestamps and tombstones, and warms the target dictionaries before spans.
   Copy raw spans/eval data once through the **logical** destination tables so
   their local MVs populate rollups. Do **not** also copy the same rollups.
   For direct aggregate-state migration instead, use a separately reviewed plan
   with no overlapping MV population; never backfill once per replica.
5. When using ``--since`` and ``--until``, the normalized UTC lower bound must
   be strictly earlier than the upper bound (exclusive) at whole-second precision.
   Backfill in fixed, ordered project/time chunks. Select explicit non-materialized
   column names from ``system.columns``; do not assume historical column order.
   Stream bounded blocks and preserve the source values of DEFAULT columns.
   Record source count, identity/version checksum, destination checksum and a
   stable chunk token. Replays require the same bytes/order and unexpired dedup
   windows. An ambiguous old chunk requires reconciliation or a fresh staging
   database, not blind replay into additive rollups. There is no automatic
   destructive reset or unattended historical backfill in this release.
6. Verify every project/time bucket against latest raw source rows: distinct
   physical span identities, versions/tombstones, root traces, eval IDs/results,
   cross-trace sessions, cross-session users, remaps, filtered lists and dashboard
   aggregates. Compare raw-derived values, not only pre-existing MV counters.
   Check six physical copies and three logical shards, not six copies summed.
   Confirm no ``system.distribution_queue`` files, replication queue backlog,
   readonly replicas, lost parts or unresolved DDL tasks.
7. With writers still paused, stage the new client configurations, collect the
   deployment inventory below, and run the unfiltered ``--cutover-check``. On
   success switch **all** CH clients together (API, workers, collector,
   read-only SQL, catalog consumers and admin jobs).
   Keep single-node source volumes untouched. Resume outbox draining, then
   canonical ingestion; run product E2E and an explicit read/write smoke test.
8. Before target-only writes, rollback is simply restoring all old client
   endpoints. After target-only writes, pause again and reconcile/replay those
   writes to the source before reverting. A blind endpoint rollback loses new
   data. Do not delete the old database/PVCs until the retention and rollback
   window are approved. Topology changes use the same staged process.

Migration tooling
-----------------

``python manage.py ch25_cluster_migrate --source-host OLD --source-port 8123
--source-user U --source-password-env VAR --source-database DB`` plus one mode.
The source is a single-node database or, for a topology change, an existing
cluster database: its logical Distributed tables are read (every shard, one
replica each) while engine, version and sorting key come from the physical
``<table>_local`` they route to (a Distributed table routing anywhere else is
refused). Source statements send ``skip_unavailable_shards=0``, so a source
shard that is down fails the statement instead of yielding a partial copy or
reconcile. Before copying from a cluster source, confirm it is quiet with
``ch25_cluster_health`` run from the source release (``replication_queue`` and
``replica_delay`` ok). Modes:

``--plan`` (default, read-only)
  Lists each copied base table (engine mode, identity, windows, rows, chunks)
  and every skipped table with its reason: MV targets (rollups and eval
  aggregates are regenerated by the target's MVs from the copied rows, never
  copied), backfill bookkeeping, and optional tables absent in older sources.
  The source database must exist and contain the supported native core (spans,
  traces, curated users/sessions and both remaps). With explicit ``--table``
  selection every selected table must exist; an absent/unrelated database or
  missing required table is never treated as an empty successful migration.
  Source and target insertable columns must match by name and exact type, except
  reviewed target-only ``DEFAULT`` columns (see rule 4 above); a native table without a
  reviewed windowing spec fails the plan. Sorting keys and column names are
  read from the server and inlined into bound statements, so a sorting key
  containing ``%`` (a modulo) or a column name that is not a plain identifier
  fails the plan before any data statement is built.
``--backfill --checkpoint FILE``
  Copies (project, time window) chunks split into ``ceil(rows / --batch-rows)``
  (default 10,000) deterministic hash buckets of the identity. Counts use the
  same logical latest-version/FINAL selection as the copy, so ordinary background
  merges do not change partitions while writers remain paused. Checkpoints from
  the older physical-count partitioner are refused (different plan identity);
  reconcile those interrupted copies or use a fresh staging database rather than
  blindly replaying overlapping MV-source chunks. Each bucket is
  one source SELECT streamed in Native format into one target INSERT (no
  per-row conversion, no ``remote()`` grant needed); one bucket is held in
  memory at a time, so lower the batch for wide span rows.
  ReplacingMergeTree tables copy the newest version of each identity
  *including tombstones*; aggregating base tables copy merged rows. Before a
  bucket is written both sides are fingerprinted: equal means done without
  writing; empty means one INSERT with a stable ``insert_deduplication_token``
  and the cluster durability settings; partial presence is refused where a
  replay could double-count (MV sources, aggregates, plain MergeTree). With an
  insert quorum below the replica count the INSERT is acknowledged by one
  replica per shard, so the post-copy check re-reads for up to 120 seconds while
  the target shows *fewer* rows than the source; more rows, or the same count
  with another hash, stops at once. Each copied bucket's checkpoint line
  records its reads (``visibility_polls``) and measured wait
  (``visibility_wait_s``). The pre-copy and resume reads do not wait: a sibling
  still replicating a just-acknowledged bucket can make them refuse (a false
  stop, never a skipped or double copy); after the replicas converge, rerun
  with the same checkpoint. A target that carries a later packaged additive
  schema the source never applied (for example 040's span columns) is accepted
  only where each target-only column has a plain ``DEFAULT`` that reads copied
  columns and sits outside every key; ``--plan`` lists them as
  ``defaults=(...)`` and the copy leaves them to those defaults. The
  JSON-lines checkpoint binds both stores' live table UUIDs (including the
  physical tables on every routed replica), scope and window layout. Keep the
  source paused and the same checkpoint file. Each resumed bucket must still
  match the recorded fingerprint on **both** sides. A changed UUID, missing
  replica, changed completed bucket, pre-upgrade receipt or changed scope is a
  stop condition, not permission to replay. Inspect and reconcile both copies
  before choosing a fresh staging database. The migration login needs read
  access to ``system.tables`` and, for Distributed stores, ``system.clusters``
  and table metadata on every replica. Backfill requires an authorized
  operator process.
``--reconcile``
  Per table and window: identity count plus a wrapping sum of row hashes
  (``cityHash64`` of each row's TSV form, UTC) on both sides; windows present
  only in the target are mismatches. Exits non-zero on any mismatch.
``--cutover-check --checkpoint FILE --watermark ISO --client-inventory FILE``
  Cluster targets only. Run without ``--table``, ``--project-id``, ``--since``
  or ``--until``, using the checkpoint of an **unfiltered** backfill (even for an empty source). A scoped
  copy can be reconciled but cannot authorize switching a whole deployment;
  partial checkpoints cannot be combined. Verifies no pending chunk, full
  reconciliation against both sides and the recorded bucket fingerprints, no source or target rows after the watermark (tables with a
  reviewed time column), deployment routing (below), and
  no pending or broken Distributed background files (the ``data_files`` and
  ``broken_data_files`` counters of ``system.distribution_queue`` on every
  replica; a queue row whose files were all delivered is not a problem),
  replication queue, readonly/expired replicas, lost parts or unfinished ON
  CLUSTER DDL. It switches nothing.
``--rollback-plan [--watermark ISO]``
  Read-only guidance, **not authorization to reverse endpoints**. Reports safety
  as unknown/unsafe and requires writers paused and independent preservation of
  all target-only identities/versions before switching. Event-time watermarks
  cannot detect updates/deletes to old spans/traces, new untimed users/sessions,
  or remaps. Neither a missing watermark nor zero later event-time rows proves
  that no data needs copying. Do not filter reverse recovery by event time or
  blindly copy into overlapping MV sources; use reviewed reconciliation (possibly
  a fresh recovery database). Keep both databases and volumes. The tool has no
  complete write-provenance ledger and never certifies rollback safety.

Client inventory for cutover
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Collect effective settings from each separately configured workload in the
staged deployment, including workers and admin jobs. Do not copy the operator
pod's environment as a proxy for the other workloads. Use the target release's
``clickhouse.propertyCatalogDatabase`` for ``--target-catalog-database`` when
any catalog role is active, independently of the observed client settings.
The checker compares each attested transport, host, port and database with the
operator's target CH25 host and corresponding HTTP/native ports. It does not
interrogate a scheduler or certify that a manually supplied inventory is fresh.
If a route, alias, pod revision or disabled role cannot be verified, **stop**.

The inventory is a JSON object. Include **every** role below; use ``"disabled"``
only after confirming there is no deployed workload for that role. ``v2-http``
must be active. For each active role list every distinct workload (or revision
when a rollout is mixed). Include only these five fields, never URLs containing
credentials or secret values. Example entry for the collector role::

  "collector": [{"workload":"collector/deployment-a", "transport":"http", "host":"ch-target",
                 "port":8123, "database":"native_v2"}]

* ``v2-http`` / ``v2-native``: resolved CH25 HTTP and native configurations of
  API, workers and maintenance jobs; ``legacy``: resolved legacy native client.
* ``collector``: the collector's resolved ``FI_CH_URL`` and ``FI_CH_DATABASE``,
  not the backend's settings. Split the HTTP origin into host and integer port.
* ``cdc-http`` / ``cdc-native``: resolved outbox/CDC destination host, database,
  HTTP port and native port from the deployed drainer/installer.
* ``catalog-reader``: native ``PROPERTY_CATALOG_CH_HOST``, ``PROPERTY_CATALOG_CH_PORT``
  and the actual ``PROPERTY_CATALOG_DATABASE``. ``collector-catalog`` and
  ``catalog-consumer``: observed-catalog HTTP writer in the collector (direct
  mode) and in the Kafka consumer, respectively. Compare the catalog database,
  not the span database. Keep the previous per-role inventory for recovery.

Every source statement is a single SELECT, checked client-side and sent with
``readonly=2`` so the server refuses anything else; no mode drops, truncates,
alters or optimizes either database. Windowing columns must be immutable per
identity: the plan verifies that against the data and refuses otherwise
(curated users/sessions are therefore windowed by project only). Equal
fingerprints are strong evidence, not proof of byte equality; the hash-bucket
batch size is an expected, not a hard, bound. The tool does not move data
online: writers stay paused between the watermark and the endpoint switch.

When the derived-metric schemas are installed, ``derived_metric_inputs``,
``derived_metric_results`` and ``derived_metric_commits`` are copied as base data.
Inputs and results retain every row (including pending/unpublished attempts and
repeated sorting keys); manifests retain the latest version of each publication
identity and its original result ID. The ``derived_metrics`` ordinary view is
created by schema provisioning, not copied. These three tables are windowed by
project only: ``--project-id`` applies, but ``--since``/``--until`` do not trim
retained attempts or manifests by their different event timestamps. Migrate all
three together to preserve committed-only visibility; an explicit ``--table``
subset is a partial migration, not a complete metric-history transfer. Target
readers must remain off until the full copy and reconciliation finish. Every
source insertable column, including the uncertainty columns from 029, must exist
in the target with the same type; a source-only or retyped column is refused
rather than dropping or converting fields.

Useful operator queries (run from an administrative connection)::

  SELECT * FROM system.distributed_ddl_queue WHERE status != 'Finished';
  SELECT database, table, is_readonly, is_session_expired, queue_size,
         absolute_delay, lost_part_count FROM system.replicas;
  SELECT database, table, data_files, broken_data_files, last_exception
         FROM system.distribution_queue
         WHERE data_files > 0 OR broken_data_files > 0;
  SELECT _shard_num, count() FROM spans FINAL GROUP BY _shard_num;
  SELECT identity, step, sha256 FROM cluster_schema_versions ORDER BY step;

Run the replica/queue queries on every node (or clusterAllReplicas). A healthy
initiator alone is not cluster health. Never sum replicated copies as data volume.

Reproducible verification
-------------------------

Static/contract tests from the repository root::

  (cd fi-collector && go test ./pkg/chwriter ./pkg/observedcatalog ./cmd/fi-collector)
  (cd futureagi && pytest --reuse-db tracer/tests/test_ch25_cluster_schema.py \
    tracer/tests/test_ch25_cluster_durability.py \
    tracer/tests/test_ch25_cluster_maintenance_guard.py \
    tracer/tests/test_ch25_cluster_migrate.py \
    tracer/tests/test_ch25_cluster_health.py \
    tracer/tests/test_ch25_cluster_destination_database.py \
    tracer/tests/test_ch25_apply_schema_replicated.py \
    tracer/services/clickhouse/tests/test_oss_outbox_cdc.py \
    tfc/tests/test_bootstrap_install.py)
  # Real single-node ClickHouse (throwaway databases): copy, reconcile,
  # tombstones, MV-regenerated rollups, resume, refusal, statement grammar,
  # a cluster-shaped (Distributed) source; health SQL and injected faults.
  (cd futureagi && pytest tracer/tests/test_ch25_cluster_migrate_clickhouse.py \
    tracer/tests/test_ch25_cluster_health_clickhouse.py)
  python deploy/helm/futureagi/hack/values_docs.py --check
  python deploy/helm/futureagi/hack/test_cluster.py
  python deploy/clickhouse/cluster-acceptance/test_acceptance_proofs.py

``hack/test_cluster.py`` also compares every single-node rendering
(``examples/bundled.yaml``, ``examples/external.yaml``) with the chart at the
pinned development baseline (``hack/single-node-baseline.json``). Cluster-only
environment variables are absent; the comparison excludes only the randomized
values of generated Secrets, not their key names or any pod settings. Regenerate the digests only against a
reviewed development base, never the candidate: ``python deploy/helm/futureagi/hack/test_cluster.py
--write-single-node-baseline 757330cacff2f66c2284d447669b81504d1926d0``. Keeper readiness and startup use kubelet
TCP probes, which need no binary inside the image.

The local 3x2 fixture uses approximately 5.3 GiB of container memory limits, six
loopback HTTP ports and unique Compose project/volume names. Do not start it on a
shared VM without resource-owner coordination::

  python deploy/clickhouse/cluster-acceptance/generate.py \
    --output /path/to/NEW/isolated-fixture --port 18123
  # Review, then run the exact unique docker compose command it prints.
  python deploy/clickhouse/cluster-acceptance/acceptance.py \
    --directory /path/to/NEW/isolated-fixture --allow-faults

Use an environment with clickhouse-connect. The script does not delete volumes;
faults only stop/restart named services in its generated project. Run each full
acceptance against a fresh fixture; it intentionally fails if an earlier run's
rows remain. It checks schema replay, local MV fanout, block retry dedup, cross-
shard grouping, per-session/per-user merged groups (sessions and users whose
spans and rollup states sit on several shards, plus the user rollup's
trace-count ``uniq``), dictionary loads on every node through the named
collection, eval insertion, replacement for every ReplacingMergeTree identity
table (native and CDC), and tombstones for engines declaring an is-deleted
argument. Version-only curated users/sessions are covered for replacement, not
logical soft-delete filtering. It also checks a scan of the raw Keeper
DDL-queue entries for the server password (dictionaries must name the
collection, logins must use the salted digest), the replica-loss policy and,
after the stopped replica returns, exact physical span IDs and expected session
and user rollup counts on both copies. Strict failures use a separate project:
an unconfirmed write is not proof that zero rows were committed. The
bundled-default probe sends from another shard with no quorum override and
checks the new row on the only available physical replica before restart. It also runs the ``ch25_cluster_health`` library three
times: healthy on the fresh cluster, the stopped replica reported within 60 s
(``node_unreachable`` and ``replica_inactive``) and healthy again after the
replica returns; the hosted runner's own ``disk_free`` warning is recorded,
not waived when critical. It is
**not** the whole-app E2E suite, a benchmark, a cloud certification or a backup
restore test. Keep command output and image digests as qualification evidence.

Hosted bounded acceptance
-------------------------

``.github/workflows/clickhouse-cluster-ci.yml`` runs independently on a disposable
hosted runner, on relevant PR paths or manual dispatch. It has a 40-minute hard
limit and a 90-span fixture, not a load benchmark. Application mode adds a 256 MiB
PostgreSQL and 128 MiB Redis to the 3x2 topology (5.625 GiB total container limits).
It installs OSS dependencies before services start. The runner resolves the
caller-relative fixture directory before switching its working directory and
import root to ``futureagi/``, matching the backend image and Standalone bootstrap.
Regression subprocesses import the real demo-data loader and all four packaged
JSON assets from both repository-root and unrelated launch directories; no data
is substituted and migrations remain enabled. Fixture environment configuration
also precedes backend imports. A subprocess preflight poisons
ambient connection variables and a dotenv file, loads the real Django settings,
and verifies the default/pooler, direct and replica database aliases plus legacy/
v2/catalog/CDC ClickHouse and Redis/cache/channel targets. All aliases are pinned
to the generated loopback endpoints; stale cached settings fail before networking
or migration. Dotenv loading and incidental remote model-metadata fetching are
disabled in this fixture. The runtime repeats the resolved-settings checks before
and after Django startup. Optional libpq service, file and option variables are
removed entirely (empty service-file paths are not safe defaults). Once PostgreSQL
is running, real libpq and all three Django aliases must connect and verify their
owned database/user identities before migrations; the evidence gate requires that
executed connection proof. The runner then runs actual Django migrations,
replays the native bootstrap, creates every inspected CDC mirror/dependent view,
and proves captured insert/update/delete through the real outbox installer/drain.
It then applies a later additive table/MV/column migration without replacing the
baseline and checks global rollups, foreground writes on the bundled default
during a replica outage, explicit one-copy writes and strict-quorum refusal.
In application fault mode the fixture loads the bundled and explicit-two
Helm writer settings and calls the production Go span writer's storage-confirmation
API and the Python trace writer from another shard. It checks physical trace/span
rows on the survivor and recovered replica, and pending **and** broken queue
files. This exercises storage writers, not OTLP reception or PG post-commit
scheduling. An evidence JSON gate refuses absent/skipped proofs. Only this job's
uniquely named project is removed; sanitized logs/evidence are uploaded for seven
days, never the generated password/config files. No GKE/EKS resources are created.

Equivalent explicitly provisioned isolated run::

  python deploy/clickhouse/cluster-acceptance/generate.py \
    --output /path/to/NEW/fixture --port 28123 --application-deps
  # Before starting services, compile the collector probe; Helm and PyYAML
  # must be available to the acceptance process. Use an absolute fixture path.
  (cd fi-collector && go test -tags cluster_acceptance -c \
    -o /path/to/NEW/fixture/collector-fault.test ./cmd/fi-collector)
  # Start the exact generated project on the approved host, then:
  futureagi/.venv/bin/python deploy/clickhouse/cluster-acceptance/acceptance.py \
    --directory /path/to/NEW/fixture --application --allow-faults \
    --collector-probe /path/to/NEW/fixture/collector-fault.test

This mode publishes CH HTTP on 28123-28128, PostgreSQL on 28129, Redis on 28130
and the first CH native port on 28131. The actual product UI/Temporal-worker E2E
suite remains a separate release gate; this job does not silently claim it.

Evidence and ClickHouse references
----------------------------------

Implementation evidence is the checked-in planner/runner, chart, unit tests and
isolated harness. Helm lint/template and unit tests alone do not prove server SQL
semantics or fault tolerance. The acceptance, product E2E, GKE/EKS and full-scale
soak gates must be recorded separately; do not replace a missing run with a pass.

ClickHouse documentation for the storage semantics above (reviewed 2026-10-21):

* ClickHouse replication: per-shard replication, block dedup and independent
  Keeper paths. https://clickhouse.com/docs/reference/engines/table-engines/mergetree-family/replication
* Distributed engine: forwarding, internal_replication and background-queue
  durability. https://clickhouse.com/docs/reference/engines/table-engines/special/distributed
* Transaction boundaries: single-table vs multi-shard insert guarantees.
  https://clickhouse.com/docs/concepts/features/operations/insert/transactions
* Keeper plus shard/replica reference topology.
  https://clickhouse.com/docs/guides/oss/deployment-and-scaling/examples/2-shards-2-replicas

Ingest buffering is a separate durability layer, not supplied by replicas alone.
This topology does not add an object-storage write-ahead log or storage/compute
separation. Replication and sharding do not establish a workload's capacity;
qualification requires the recorded correctness, fault and scale gates above.
