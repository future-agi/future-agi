Project-scoped identity for Falcon analysis
===========================================

Scope
-----

Design proposal for #4901, based on ``dev`` at ``609985c6b4c7``.
Use ``(project_id, trace_id)`` for an analysis and its attempts. A cluster
grants access through a current membership. Two clusters in one project
can share a trace result. Two projects that both report trace T in cluster
K must be able to analyze T independently, even within one organization.

Current paths
-------------

Paths below are relative to ``futureagi/``.

* **Feed.** In ``tracer/queries/feed.py``, ``_cluster_trace_project_id``
  joins the requested trace's current memberships to accessible clusters.
  No match denies both GET and dispatch. Multiple matches currently select
  the first project in project ID order. GET reads the newest matching
  ``TraceErrorAnalysis`` by analysis date and its details. A row wins
  before any status cache read. Ordinary dispatch also returns ``done``
  before claiming when that pair has a result.
* **Claim.** ``tracer/queries/deep_analysis_state.py`` keys running and
  failed markers only by trace for one hour. A claim deletes failed then
  calls atomic ``cache.add`` on running. Failure deletes running and sets
  failed. A different project can suppress a dispatch, report a false
  failure or clear the owner's claim. Force bypasses a lost claim. A cache
  exception or enqueue failure can interrupt dispatch after a partial write.
* **Queue.** In ``tracer/tasks/error_analysis.py`` the Feed passes trace,
  force and project to ``run_deep_analysis_on_demand``. Missing project
  fails before deletion or billing but still marks the bare trace failed.
  Force attempts to delete the pair's visible rows before replacement.
  ``analyze_single_trace``
  checks existing results by pair, scopes the ClickHouse root lookup to the
  project and uses its organization and workspace for usage accounting.
  Cache cleanup after summarization shares the analysis exception handler.
  A cache exception can therefore report failure and trigger a refund
  after persistence.
* **Batch.** Feed skips embeddings. ``process_trace_error_batch`` derives
  project from the task, runs individual analyses and queues project
  clustering. Pending selection uses the task project, but skipped IDs
  and failed trace lookups still use bare trace IDs. The separate Falcon
  multi-trace entry point
  ``analyze_traces_on_demand`` is blocked by
  ``require_background_analysis_ready``. This proposal leaves the
  accounting hold in place.
* **Vectors.** ``tracer/queries/error_analysis.py`` selects the pair's
  analysis for ingestion and writes ``error_embeddings`` with project as
  ``eval_id`` and project, trace and detail in metadata. The existence
  probe checks both ``eval_id`` and live detail metadata.
  In ``tracer/queries/error_clustering.py``
  candidate reads and both the fetch and soft delete for marking clustered
  already filter by ``eval_id``. Marking reinserts the fetched vectors with
  updated metadata. A failure between mutation and insert can lose live
  work. The caller marks matched and unmatched inputs even when assignment
  failed or skipped a detail.
* **Membership.** ``tracer/models/trace_error_analysis.py`` makes a live
  group unique by project and cluster ID. ``ErrorClusterTraces`` points
  to the group row. Existing-cluster assignment loads a detail by PK and
  takes the project from that detail. New-cluster creation loads a list
  of PKs without checking the requested project. Both trust vector metadata.
  ``get_cluster_traces`` and ``get_cluster_spans`` filter by cluster ID
  alone, so identical labels can mix members.
* **Centroids.** Initial matching reads by project. Incremental updates
  read the previous count and vector by cluster ID alone, then write the
  group's project. Even perfect read filters cannot protect two K rows.
  In ``tracer/services/clickhouse/clustering_tables.py`` the shared
  ``cluster_centroids`` table uses ``ReplacingMergeTree(last_updated)``
  ordered only by cluster ID. A merge can discard another project's row.
  ``FINAL`` applies that same replacement rule.

Claim and publication protocol
------------------------------

A project prefix on Redis keys would isolate double clicks at low cost. It
would still leave a timeout ambiguous. Enqueuing on every cache error risks
duplicate charges, while treating every error as a lost race invents a
running job. Extend PostgreSQL generation ownership to Feed
dispatch. It costs a write and requires recovery, but serializes refreshes
even during an outage.

``tracer/queries/background_analysis_state.py`` already claims a unique
project and trace pair and compares generation and expected status on
transition. ``tracer/services/analysis_result_binding.py`` exposes legacy
rows without a lifecycle or the completed generation's bound result. It
protects owned rows against legacy deletion. The Feed cache claim does
not use this protocol. Calling ``begin`` unchanged would clear the result
binding on retry, and running generations have no automatic expiry.

Separate the last published result pointer from the active generation.
Seed it from the newest visible result under lock when adopting a legacy
pair. Change visibility to follow that pointer throughout a refresh.
Keep reads of untouched legacy pairs free of writes.

1. Resolve access before looking up state. Lock the row for the canonical
   project and trace pair (create under a unique constraint). Recheck the
   published result. An ordinary request with a result returns ``done``.
   Otherwise join a live attempt or allocate a new generation with an expiry.
   Coalesce simultaneous forced requests too. Commit an outbox entry with
   the claim so a crash between commit and enqueue cannot strand it.
2. Deliver the pair and generation together. Retry broker failures from the
   outbox with backoff. Only one worker may transition that generation from
   ``retry_pending`` to ``running``. Renew while active. On confirmed worker loss,
   abort by generation and status before retry. Reconcile
   uncertain usage by attempt ID before charging again. A terminal failure
   releases the attempt for retry. Reject unscoped messages before any lookup
   or cleanup. Revalidate project access for delegated work and verify
   the root in that project before billing. Carry the pair through batch
   bookkeeping, including skips and failures.
3. Publish the analysis and its details atomically under the current lease.
   Confirm the committed row even for zero errors. Keep the previous result
   visible until its replacement commits. A failed refresh leaves it readable
   and allows another forced request. A failed first run leaves no published
   row. Record embedding work separately for callers that require it.
4. If retained, Redis hints use a new namespace with project, trace and
   generation, a bounded TTL and owner-checked cleanup. Ignore legacy keys.
   A failed read, add, delete or failure marker write cannot change the
   durable outcome, trigger a refund or mask the original error. Read the
   published row first, then durable attempt state for unfinished work.
   If PostgreSQL itself is unreachable, return a retryable error without
   dispatching. A missing cache entry proves nothing about completion.

Storage decisions
-----------------

* **Embeddings.** Keep the plain ``MergeTree`` ordered by
  ``(eval_id, id)``. That order does not enforce uniqueness. Resolve each
  vector against the published analysis by project, trace and detail PK.
  Reject missing, stale or contradictory metadata before computing distances.
  Pass the exact published analysis ID to ingestion so a concurrent refresh
  cannot redirect work. Bind typed IDs and the same project on every read
  and mutation. Prefer a
  durable assignment per project and detail revision over destructive
  vector rewrites. Store the vector ID and group PK with it. Derive pending
  work by excluding confirmed assignments. A failed or omitted detail stays
  eligible. Treat any retained ``clustered`` flag as a repairable projection.
* **Membership.** Pass the requested project explicitly to both assignment
  paths. Resolve the live group by project and label, then use its PK for
  reads and writes. Validate every detail through its analysis and validate
  span ownership within the project's trace, including ClickHouse-only
  traces. Commit assignment, membership and a centroid rebuild request
  together in PostgreSQL. Deduplicate trace-only rows explicitly because
  a nullable span permits duplicates. Count each assigned detail once even
  if it contributes several spans. Retire superseded assignments and
  rebuild affected groups on replacement.
* **Centroids.** Encoding project into public labels would change clients
  and still leave old rows ambiguous. Changing the shared table in place
  would couple scanner and eval rollouts to Falcon. Prefer a separate
  versioned error centroid table ordered by ``(project_id, group_pk)``.
  Store label and family as attributes. Use a monotonic group revision as
  the replacement version. Read the latest complete tuple per key before
  merges, including on incremental lookup. Recompute from confirmed
  assignments for that revision so replay cannot increment counts twice.
  Retry failed projections independently of analysis and membership.
* **Cutover.** Create the new table on each deployment topology. Rebuild
  from verified assignments and project vectors, regenerating missing
  vectors from published details. Quarantine ambiguous links. Copying old
  centroids cannot recover rows already merged away. Replay intervening
  changes and compare members, counts and vectors per project before
  switching readers. On mismatch pause matching and rebuild from the
  durable records. Keep the shared table for its other consumers.

Compatibility questions
-----------------------

* When several accessible projects match the same label and trace, can
  clients supply an explicit project? Until then, should ambiguous requests
  be rejected instead of using the current first match?
* Can clients display refresh failure separately while GET still reports
  ``done`` for the previous result? Do any depend on parallel force runs?
* Can old workers drain before enabling generation-bearing messages?
  Which producers can reissue rejected jobs with verified scope? How long
  must legacy consumers receive the clustered flag?

Verification scenarios
----------------------

Use two projects with identical trace and cluster IDs, first in one
organization and then across organizations. Deny an inaccessible membership
before touching state. Race clicks, deliver a stale worker after retry and
disconnect Redis at each claim and cleanup operation. Verify one accepted
attempt per pair, no cross-project charges, a readable zero-error result,
and a retry after queue failure, worker loss or failed first publication.

Mix a foreign detail into both clustering paths. Replay a trace-only
membership and interrupt centroid publication after assignment. Verify
that rejected inputs remain unmarked, replay restores one contribution
and both projects retain distinct vectors and counts after a physical
merge. Repeat with a deleted and recreated group sharing the same label.
