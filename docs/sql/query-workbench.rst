Project SQL workbench
=====================

Requirement: TH-8685. This is a bounded analytical interface, not a database
console. Natural-language generation is explicitly outside this release.

Delivered surface
-----------------

* Observe → Query: an editor for TrajectDB SQL and ATQL (the **SQL | ATQL** switch),
  schema browser and completion, asynchronous execution/cancellation, paged
  results, a one-measure bar chart, CSV and Parquet.
* Private or project-shared saved queries; sharing requires authentication and
  current project access. A link shares the definition, never the creator's results.
  A saved query keeps its language.
* A project-shared query can be added to a workspace dashboard. The widget submits
  the saved id to the same service and reauthorizes the viewer on each execution.
  It does not run SQL copied from dashboard JSON. Diagnostic ATQL commands cannot
  go on a dashboard.
* MCP tools ``run_sql``, ``get_sql_result``, ``cancel_sql``, ``get_sql_catalog``.
  Their generated raw-envelope contract preserves id/state/error/result instead
  of unwrapping only rows. ``run_sql`` returns HTTP 202 and a personal execution
  id. Dashboard widgets retry temporary admission pressure with bounded backoff
  for at most 90 seconds; queued waits and superseded work are cancellable,
  without relaxing the server's one-active-query-per-actor rule.
* Operator tooling prints TrajectDB role and row-policy statements for
  project-specific BI access.

Languages
---------

``dialect`` is ``sql`` (the default) or ``atql`` on a run, an estimate and a saved
query, and is recorded on every execution. Queries saved before the switch existed
are SQL.

**SQL** is one SELECT over the virtual datasets below.

**ATQL** adds what plain SQL cannot name. It has two tiers.

*Tier 1* is the same SELECT, through the same compiler, with three extra
predicates. They are allowed only in the ``WHERE`` of a query over ``spans`` or
``traces`` without a JOIN:

* ``TRAJECTORY 'AGENT -> TOOL(ERROR)'``: spans of the traces that contain this
  pattern of steps;
* ``MATCHES 'timeout rate_limit'``: full-text search;
* ``SIMILAR_TO 'the agent repeats a call' TOP 25``: similarity search.

::

  SELECT name, count() AS n
  FROM spans
  WHERE TRAJECTORY 'AGENT -> TOOL(ERROR)'
  GROUP BY name
  ORDER BY name

*Tier 2* is a closed list of diagnostic statements, each matched as a whole:
``SHOW TREE '<trace id>'``, ``DIFF TRAJECTORIES '<trace id>' VS '<trace id>'``,
``ANALYZE VOICE '<session id>'`` and
``CLUSTER FAILURES|SPANS|TRACES|USERS|SESSIONS K = 2..20 [WHERE <condition>]``.
They answer with text or a structured report instead of rows, have no scan
estimate, and may contain no backslash. Everything else ATQL can do on TrajectDB
(replay, promotion, erasure, writes, access control and so on) is refused.

Datasets
--------

All virtual datasets are scoped by a PostgreSQL-authorized project, organization
and non-null workspace. No legacy null-workspace fallback is allowed. Queries must
supply an aware UTC-compatible start/end window of at most 31 days. The backend
injects the window independently into every source, including CTEs, joins, unions
and scalar subqueries. Row grain and window semantics are important:

``spans``
  One current non-deleted span starting in the window: ids, name, timing, status,
  ``kind``, model/provider, tokens, cost, ``input_text``/``output_text``, tags and
  attributes. ``attrs_string`` holds every scalar attribute whatever its type;
  ``attrs_number`` is an empty map. Read a number with
  ``toFloat64(attrs_string['key'])``.
``traces``
  One row per trace with a span in the window, computed from those spans: name,
  first start, span count, tokens and cost. ``duration_ms`` is NULL in this release
  (see ``dateDiff`` below).
``sessions``
  Sessions *first seen* in the window, not every session active during the window.
  ``locale`` is the latest present span attribute ``locale`` in this same window
  (ties break deterministically by span id; missing keys do not erase a value).
  Absent attributes return an empty string. A query that does not reference
  locale or project a wildcard omits that join.
``users``
  Users *first seen* in the window, not an active-users rollup. ``external_id`` is
  the external user label, while ``id`` is the internal UUID.
``eval_results``
  Evaluations created in the window, of configurations the project owns, on spans,
  traces or sessions the project owns. Ownership lookups do not filter the target's
  time, so a recent evaluation of an old span is kept. **This dataset is empty in
  this release:** it reads ``tracer_eval_logger_v2``, which nothing fills (evaluations
  arrive in ``pg_tracer_eval_logger``), and its ``score``, ``passed``, ``label`` and
  ``run_id`` columns are fixed to NULL. Ownership comes from every configuration the project owns, *including
  soft-deleted ones*; those rows carry ``config_deleted = 1`` (Observe hides them).
  At most 1,000 configurations (deleted ones count) are admitted. A project with
  more never gets a partial dataset: the catalog marks ``eval_results`` unavailable
  with that reason, and a query that reads it is rejected with HTTP 400 and the
  same message. The other datasets keep working.
``annotations``
  Scores of spans and traces of this project created in the window. **Also empty in
  this release:** it reads TrajectDB's own ``scores`` table, which nothing fills
  (annotation scores arrive in ``pg_model_hub_score``). ``session_id`` and
  ``label_id`` are fixed to NULL.

``derived_metrics`` is an optional seventh dataset over the committed-attempt view
of the derived metrics feature (``SQL_WORKBENCH_DERIVED_METRICS_ENABLED=true``). It
preserves metric/run/result ids, version, rollup/group key,
value/numerator/denominator, status, unit/valid/missing/invalid probability counts,
UTC window/as-of and definition/source lineage. All three org/workspace/project
predicates apply, and only metric windows fully contained in the selected window
are returned.

The catalog endpoint supplies actual column names/types and these descriptions;
there is no user-readable system-schema discovery.

Identity semantics are deliberately explicit: the catalog exposes raw storage
identifiers, including ``raw_id``, ``raw_session_id`` and ``raw_user_id`` aliases.
``session_id``/``user_id`` are also raw, NOT canonical survivor keys. Unlike
Observe's remap-aware readers, it does not consolidate historical merged
session/user identities. The catalog and a persistent Query UI notice disclose
this limitation. Joins/distinct counts across an identity merge can differ from
Observe.

Each dataset keeps its documented event-time meaning, and a join intersects those
windows. Do not sum trace/session metrics across one-to-many joins without
preaggregating at the desired grain.

What TrajectDB SQL does differently
-----------------------------------

* An unknown **column** reads as NULL instead of failing, in the workbench too: a
  typing error in a name gives an empty column, not a message. Pick names from the
  catalog.
* ``dateDiff`` gives NULL in the workbench. The compiler writes the unit as a bare word
  (``DATE_DIFF(MILLISECOND, ...)``), which TrajectDB takes for a column. Until that is
  fixed, use a span's ``latency_ms``, or subtract:
  ``(max(end_time) - min(start_time)) / 1000000`` is a trace's duration in
  milliseconds. The gallery's "Slowest traces" example is affected.
* NULL sorts first when ascending. Write ``NULLS LAST`` when that matters.
* Reads always see the latest version of a row; ``FINAL`` is not needed and is
  rejected.

Security
--------

Three barriers stand between a user's text and another project's rows. The first
two are in the backend, the third in TrajectDB.

* **Compiler.** SQLGlot 28.10.1 (the pinned version) parses the statement. Exactly
  one SELECT/UNION statement, a closed AST-node set, explicit approved functions
  and unqualified virtual relations are accepted. Unknown future syntax/functions
  fail closed. Every virtual relation is replaced by a server-owned SELECT with
  explicit columns and scope predicates; user CTEs are renamed to generated
  ``__sql_cte_N`` names, so no user-chosen name reaches TrajectDB as a table.
* **Verification of the result.** The emitted text is re-parsed: each generated
  scoped source must appear exactly as often as it was referenced, and the rest must
  contain no table except a generated CTE name of the same statement, no IN-table
  form, no table-name function, no qualified column and no unreviewed syntax. Any
  doubt fails closed with ``UnsafeQuery``. A compiled statement larger than 256 KiB
  is rejected before it is sent.
* **Signed project token.** There is no database account for the workbench. The
  worker signs a token for each request (HS256 with
  ``TRAJECTDB_OIDC_HS256_SECRET``, valid for 60 seconds) that names one project, and
  TrajectDB adds ``project_id = '<that project>'`` to every table the request
  reads. A table without a ``project_id`` column returns no rows. The client
  refuses to send workbench text without such a token when the deployment uses
  keys, and marks every request read-only, which the server enforces.

Rejected in every position: writes, multiple statements, SETTINGS, FORMAT, OUTFILE,
table functions, dictionaries, system/information_schema access, file/network
functions, recursive CTEs, ARRAY/CROSS/GLOBAL/NATURAL joins and Cartesian ON
expressions, ``FROM (name)``, ``EXISTS``, ``ANY``/``ALL``, lambdas, ``ARRAY JOIN``,
``SAMPLE``/``FINAL``, and every function that takes a table, dictionary or setting
name. JOIN ON supports one or more AND-combined equality keys between different
aliases (or USING). The right side of ``IN``/``NOT IN`` has a positive allow-list: a
SELECT subquery, or a list of constant expressions; a bare name there would be read
as a table.

Diagnostic ATQL needs one more rule. Before ``SHOW TREE``, ``DIFF TRAJECTORIES`` and
``ANALYZE VOICE`` run, the ids they name must belong to the project, which is checked
under the project token; an unknown and a foreign id get the same answer, "Trace not
found". TrajectDB runs ``SHOW TREE`` and ``ANALYZE VOICE`` only for an admin key and
then filters nothing, so for these two the worker also proves, before and after the
statement, that **every** span under the id is the project's. Without an admin key
(``TRAJECTDB_ADMIN_API_KEY``, or ``TRAJECTDB_API_KEY`` where that one is the admin
key) they stay refused. ``CLUSTER`` gets the project, organization and window added
to its condition.

Memberships must be active at admission, worker execution, completion, polling,
history, cancellation, export and saved-query/widget operations. A viewer can read
but cannot save, share, delete or attach queries. Organization-level viewer
restrictions cannot be overridden by a stale workspace-member record. Saved
definitions are project-scoped; execution snapshots are additionally creator-scoped.
Removing a membership revokes access to previously completed results. API responses
and downloads carry ``Cache-Control: no-store``.

Limits and lifecycle
--------------------

* PostgreSQL locks serialize per-organization admission (two active jobs maximum,
  one per actor; 2-second admission lock and 5-second statement ceilings). Daily
  operational defaults allow 1,500 submissions per actor and 30,000 per
  organization per 24 hours, with 128 MiB/512 MiB result-body budgets. Operators
  configure these positive limits through ``SQL_WORKBENCH_MAX_ORG_ACTIVE_QUERIES``,
  ``SQL_WORKBENCH_MAX_ACTOR_QUERIES_24H``, ``SQL_WORKBENCH_MAX_ORG_QUERIES_24H``,
  ``SQL_WORKBENCH_MAX_ACTOR_RESULT_BYTES_24H`` and
  ``SQL_WORKBENCH_MAX_ORG_RESULT_BYTES_24H``. They are resource protection, not
  pricing or edition entitlements.
* An execution stops after 30 seconds. A result has at most 10,000 rows (more are
  cut and marked ``truncated``) and 8 MB. Memory per query is the server's own
  limit (``--max-query-memory-mb``, 2048 in the Compose files). There is no limit on
  scanned rows: narrow the window when a query runs out of time.
* Jobs expire in the queue after 90 seconds. When a worker starts a job, its
  deadline is re-anchored to that start (45 seconds, the activity limit), so a
  long queue wait never shortens or kills the execution itself. Cancelling a
  queued job frees its slot at once. Cancelling a running job marks it
  cancelled but keeps its admission slot until the worker confirms that the query
  stopped or the execution deadline passes; the cancel request waits up to 3
  seconds for that confirmation. A malformed execution or saved-query id, in a URL
  or an MCP tool argument, returns 404; it never reaches a database query.
* Results are readable/downloadable for 24 hours. The Temporal worker erases
  expired terminal result bodies in batches of at most 1,000 every 15 minutes.
  Audit metadata is preserved by default: no policy means no hard deletion. An
  operator may explicitly set ``SQL_WORKBENCH_AUDIT_RETENTION_DAYS`` to a positive
  day count (for example, 90). Only expired terminal records older than that cutoff
  are eligible; queued/running jobs are never deleted by cleanup.
  ``purge_sql_results`` invokes this same policy manually. Audit metadata includes
  actor, org/workspace/project, original text and language, window, state and
  timestamps. The text can contain sensitive literals and is not written to
  application logs. Driver errors/physical schema details are not returned.
* CSV export neutralizes spreadsheet formulas. Both exports contain the same
  bounded snapshot as the table, not an unbounded second scan. Very wide numeric
  values are strings to avoid JavaScript precision loss. Nonfinite floats are null.

The estimate (``POST /tracer/sql-query/estimate/``) compiles the same scoped query and
asks TrajectDB for ``EXPLAIN ESTIMATE`` under the same project token, for at most five
seconds. It creates no execution record. It is advisory: contention, a timeout or a
diagnostic command yield no figures, and Run stays available.
``SQL_WORKBENCH_ESTIMATES_PER_MINUTE`` defaults to 30 per actor.

``SQL_WORKBENCH_RESULT_CACHE_SECONDS`` defaults to 60 (0 disables reuse; maximum
3,600). An identical ad-hoc request of the same person can return its completed
snapshot without a new scan. The key includes actor, organization, workspace,
project, current memberships, language, normalized text, exact UTC interval, catalog
version, evaluation scope and limits. A hit retains the original execution id, exact
window, rows and timestamps; it is not a fresh read, and changes within the TTL may
not appear. Rolling editor windows normally scan anew. Saved/dashboard runs always
use a fresh scan. No cache entry is shared across actors, tenants or projects, and
expired/failed/cancelled results are not reused.

Deployment
----------

Apply the Django migrations with the normal bootstrap job
(``tracer/0177_sql_query_dialect`` adds the language to saved queries and
executions). Reversing that migration drops the language, so saved ATQL queries are
then taken for SQL; it removes no audit records or result bodies.

``TRAJECTDB_OIDC_HS256_SECRET`` (at least 32 bytes) must be the same for TrajectDB,
the backend and the workers. ``./bin/install`` and ``deploy/setup.sh`` generate it,
and the Compose files hand it to all of them together with the issuer, the audience
and the tenant column. For a TrajectDB you run yourself, set on the server::

  TRAJECTDB_OIDC_HS256_SECRET=<the same secret>
  TRAJECTDB_OIDC_ISSUER=futureagi
  TRAJECTDB_OIDC_AUDIENCE=trajectdb-sqlbench
  TRAJECTDB_OIDC_TENANT_CLAIM=project_id
  TRAJECTDB_OIDC_TENANT_COLUMN=project_id

Changing the secret needs a restart of the server and of its clients; nothing
stored depends on it. The catalog does not check it: without the secret the editor
still offers Run, and every query then fails.

Interactive SQL uses a dedicated two-slot ``sql_workbench`` activity worker in
Standalone, Distributed Compose and Helm, separate from the single-slot exact
aggregation refresh worker. Workflow admission and the retention schedule honor
``EXACT_AGGREGATION_TASK_QUEUE`` (``exact_aggregation`` or ``tasks_xl``); ensure
that queue has a poller. Invalid queue settings fail closed. The ``tasks_s``
control queue finalizes activity admission failures and reconciles abandoned
jobs every minute. Never raise the exact-refresh worker's concurrency to make
SQL responsive.

Compose passes the shared ``.env`` to the API and workers. Helm uses the existing
``secrets.extra``/Secret reference mechanism for secrets and
``backend.extraEnv``/``worker.extraEnv`` for nonsecret settings.
``.env.example`` and ``deploy/env-reference.toml`` list every supported setting,
default, consumer and validation range.

Project-specific direct BI/notebook access (self-hosted operator only)::

  export SQL_DIRECT_PASSWORD='<a random key, at least 24 characters>'
  python manage.py provision_sql_reader \
    --organization '<org UUID>' --workspace '<workspace UUID>' --project '<project UUID>' \
    --principal analyst_team --client-cidr 10.30.0.0/24 > sql-reader.sql
  # Review, then apply with the operator's TrajectDB client.

This prints statements and runs none: a TrajectDB role with an API key of its own,
SELECT on the workbench's tables, and two row policies that limit the role to that
organization and project. The output contains the key, so protect it. TrajectDB does
not check the client network: ``--client-cidr`` is validated but not part of the
statements, so restrict the network in front of the server. Direct credentials are
NOT browser viewers and cannot consult Django memberships at each query. Operators
must revoke/rotate them when access changes, for example ``DROP ROLE analyst_team``.
Never give the application's own key or the signing secret to a person, notebook or
BI tool.

Result retrieval and rollback
-----------------------------

Execution responses include ``finished_at``. Each submission also reports
``reused`` for that request only; polling the original job does not change its
provenance. Set ``reuse=false`` on a run to force a fresh scan. Current access and
exact scope are checked before reuse, just as they are before a new run.

REST retrieval accepts optional ``offset`` (0–10,000) and ``limit`` (1–1,000);
omitting the limit retains the full bounded REST snapshot. MCP defaults to
100 rows and a 56 KiB snapshot page. Follow ``result.next_offset`` while
``result.has_more`` is true; ``page_row_count`` is this page, ``row_count`` is the
stored snapshot. A single oversized row is explicitly marked ``previewed`` with
a retrieval note. Use the authenticated CSV/Parquet download for full cells before
expiry. Pagination never extends retention or bypasses actor/project checks.
Downloads return 409 when no successful result exists, 410 when a successful
snapshot expired, and 503 only for a dependency/configuration failure. For failed
or cancelled jobs, 409 takes precedence over retention expiry.

Before rolling back SQL code or workers, pause both schedules by exact id::

  python manage.py register_temporal_schedules --pause sql-workbench-result-retention
  python manage.py register_temporal_schedules --describe sql-workbench-result-retention
  python manage.py register_temporal_schedules --pause sql-workbench-deadline-reconciliation
  python manage.py register_temporal_schedules --describe sql-workbench-deadline-reconciliation

Verify each description says ``paused``, stop new SQL submissions, and drain
in-flight SQL workflows before replacing the workers. Keep a maintenance worker
on the current release and invoke ``python manage.py purge_sql_results`` every
15 minutes during a prolonged rollback so 24-hour result-body erasure continues;
retain PostgreSQL audit metadata unless an explicit audit-retention policy permits
deletion. Do not drop the SQL tables to erase bodies. Global ``--cleanup-orphans``
affects every unknown schedule and is not a feature-specific rollback command.

For roll-forward, apply migrations, deploy workers and confirm all three required
queues have pollers, then re-register schedules. Registration preserves pauses.
Explicitly unpause the two exact ids only after their activities are available::

  python manage.py register_temporal_schedules --unpause sql-workbench-result-retention
  python manage.py register_temporal_schedules --unpause sql-workbench-deadline-reconciliation

Verification
------------

Reproducible repository commands::

  cd futureagi
  uv run pytest tracer/sql_workbench/tests
  cd ..
  scripts/generate-openapi-schema.sh
  python scripts/generate-mcp-tools.py
  cd frontend
  yarn contracts:generate
  yarn test:run src/sections/projects/SQLQuery
  cd ../e2e
  yarn typecheck && yarn catalog

* ``test_compiler.py`` and ``test_compiler_fuzz.py`` hold the accepted and rejected
  forms and a seeded property test: variants of IN operators, right-hand sides,
  quoting, case, comments, whitespace, database qualification and query positions
  must each be rejected or compile to a statement whose only table reads are the
  generated scoped sources. To check a SQLGlot upgrade before it lands, run both with
  the newer SQLGlot first on ``PYTHONPATH``.
* ``test_atql_compiler.py`` does the same for both ATQL tiers.
* ``test_atql_security_live.py`` and ``test_trajectdb_runner_live.py`` start a real
  TrajectDB (or use the one ``SQL_WORKBENCH_LIVE_URL`` names) with two projects and
  check that a project sees only its own rows, trees, voice reports and clusters.
* ``test_permissions.py``, ``test_access.py`` and ``test_runner_contract.py`` cover
  memberships, revocation, creator-only results, sharing, admission and reuse.
* ``e2e/flows/observe/sql-workbench.spec.ts`` (OBS-E2E-061) and
  ``sql-workbench-atql-toggle.spec.ts`` (OBS-E2E-085) drive both languages in the
  browser.

``futureagi/scripts/sql_workbench/capability_check.py`` regenerates the
capability matrix live against TrajectDB. Multi-node TrajectDB, 1-billion-span
latency and 24-hour endurance have not been measured; no performance claim is
made.

Scope boundaries
----------------

All virtual datasets require a concrete authorized project, including in joins
and nested queries. Bounded equality joins, UNION and asynchronous execution
operate within the documented SQL allow-list and limits. CSV and
Parquet downloads export the bounded interactive result snapshot. This feature
does not provide unrestricted workspace-wide raw SQL or unbounded asynchronous
scans. No broader SQL or CLI capabilities are claimed. Warehouse synchronization is
outside this feature.

Dedicated full-scale profile (not executed locally)
---------------------------------------------------

``futureagi/scripts/sql_workbench/profile.json`` declares the one-billion-span
project / one-hour query window / 24-hour, single-client profile. The benchmark
client uses the normal authenticated asynchronous API, requires nonempty join
results, polls personal results, cancels failed/timed-out jobs and records
timing/status metadata without result values. It never increases backend limits,
seeds data, or independently proves the fixture's claimed size. Supply a manifest
from the ingestion fixture's verified row-count evidence (``project_id``,
``span_count``), and retain that evidence with the measurements. Keep ingesting
matching session/evaluation fixtures during the rolling-window soak; an empty join
is a failure, not a fast-query result. Do not run this load on a shared developer
database::

  export SQL_BENCHMARK_TOKEN='<scoped API bearer token>'
  python futureagi/scripts/sql_workbench/benchmark.py \
    --base-url https://dedicated-validation.example \
    --organization '<UUID>' --workspace '<UUID>' --project '<UUID>' \
    --fixture-manifest /secure/verified-project-fixture.json \
    --allow-benchmark-requests > /secure/sql-benchmark.jsonl

It needs a dedicated deployment of this release (API, Temporal workers, PostgreSQL
and a production-shaped TrajectDB), one project holding at least 1,000,000,000 spans
with sessions and evaluations ingested continuously for the full 24 hours, the
fixture manifest above, and an API bearer token of a member of that project. None of
it exists locally, so the profile has not been run. The client exits non-zero if any
sample fails, never treats an empty join as a success, and reports
``fixture_count_independently_verified: false`` because it cannot count the fixture
itself.
