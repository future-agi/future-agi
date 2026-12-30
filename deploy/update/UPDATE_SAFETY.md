# Developer update safety

For the team checklist, migration examples and PR handoff template, start with the
[automatic-update developer guide](DEVELOPER_GUIDE.md). This file specifies the
technical gate contract.

This gate catches **honest developer mistakes** in the base OSS Standalone
unattended-update path. It is a developer aid, **not a security boundary** or a
proof that arbitrary Python, Go, shell or SQL is safe. Deliberate obfuscation,
split/concatenated SQL literals, aliases, `getattr`, and computed SQL are outside
the keyword scan's threat model. A reviewer still checks actual behavior.

The gate does not judge the move from ClickHouse to TrajectDB. That crossing is
manual by design (`trajectdb_crossing`, `deploy/update/crossing.py`): `bin/update`,
automatic setup and the rehearsal harness all refuse an install whose data is
still in ClickHouse and name [the guide](../../docs/MIGRATION_TRAJECTDB.md).

A passing PR or a declaration does not enable an update. The safety net is the
real-data upgrade/restore rehearsal, signed exact-transition evidence, host
capacity/time admission, runtime deadline/stall/disk guards and a sealed cold
backup. A rollout failure before the durable success decision routes to
restoration when retained evidence and host state allow it. `recovery_required`
does not always mean “restore”: an unsealed attempt reconciles quiescence, an
accepted B is finalized rather than reverted, and identity, capacity or integrity
ambiguities stop for safe retry or operator review. Unqualified releases remain
notify-only. Legacy/manual CLI behavior is unchanged.

## What fails and what to change

| Change                                                                                              | Required action                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| --------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Models changed without migrations                                                                   | `makemigrations --check --dry-run` fails. Add a migration.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| Existing migration edited/deleted                                                                   | Deployed histories are immutable; add a new migration. The sole exemption is a modified (`M`) path whose merge-base version has no module-level `UPDATE_SAFETY` assignment and whose working-tree version adds exactly one: removing that statement must leave an identical `ast.dump()` of the module, without line/column attributes (comments/formatting are not compared). The declaration still receives the same static metadata and Django operation/table-risk validation as a new migration. Deletions, renames, changes/removals of an existing declaration, and any other AST edit remain forbidden. |
| New non-noop `RunPython` or `RunSQL`                                                                | Add a reviewed module-level `UPDATE_SAFETY` declaration, including small tables, read-only payloads and imported helpers. Only exact Django forward/reverse noop pairs are exempt.                                                                                                                                                                                                                                                                                                                                                                                                                              |
| Risky schema operation on a registered existing high-volume table                                   | Declare its resolved physical tables and risks. Real Django loader/model state and backend field parameters resolve these, not filename or class-name guesses.                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| New migration whose A9 scope reaches a registered high-volume table, for example through a relation | `deploy/tests/test_update_usage_pending_scope.py` fails. List those tables, as `<database>:<table>`, in the migration's `UPDATE_SAFETY` `tables`, or in a module-level `UPDATE_SCOPE = ("postgres:<table>",)`. The database must match: `trajectdb:<table>` does not declare a Postgres table. A migration that reaches no high-volume table needs no declaration.                                                                                                                                                                                                                                              |
| Changed production source containing a schema/mutation statement in either blob                     | Add an exact before/after hash-bound human review to `raw-sql-change-reviews.json`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| New statement source outside the scan roots                                                         | Register its path/root in `raw-sql-sources.json`, then add its review.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| Required env variable with no unattended value                                                      | Supply a Compose default or a real generator/entrypoint in `env-generators.json`, and document it in `env-reference.toml`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| Unsupported Compose service, mount, named volume, profile or restart policy                         | Update `automatic-layout.json`, runtime support and backup/restore coverage together. Only `unless-stopped` and string `"no"` restart policies are supported.                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Unknown active app, squash/replacement, custom `MIGRATION_MODULES`, or unclassified operation       | Update the fixed mapping/classifier and its tests, or keep that layout unsupported.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |

Declarations cannot authorize a manual script, new credentials or an operator
step during an automatic update. Those transitions need genuinely unattended
bootstrap support and real qualification, or stay notify-only.

## Run the checks

Use the PR's actual base, normally `origin/dev`. The gate compares merge-base to
the working tree, including untracked files. Do not use `HEAD` to hide PR changes.

```sh
# Repository root, Python 3.9+ stdlib, serial and daemon-free.
python3 -m unittest discover -s deploy/tests -p test_update_safety_gate.py -v
python3 -I scripts/check_update_safety.py --static --base origin/dev --json

# From futureagi/, in the frozen real backend environment.
export DJANGO_SETTINGS_MODULE=tfc.settings.settings EE_LICENSE_KEY= ENV_TYPE=local
export NO_STARTUP_DB_MUTATIONS=true FI_SKIP_TRAJECTDB_MIGRATION=1 LITELLM_MODE=PRODUCTION
uv run --no-sync python -m unittest discover -s tests -p test_update_safety_gate_django.py -v
uv run --no-sync python manage.py makemigrations --check --dry-run
uv run --no-sync python -I ../scripts/check_update_safety.py \
  --static --django --base origin/dev --json
uv run --no-sync python -I ../scripts/check_update_safety.py --calibrate --json
```

Do not run unittest discovery with `-I`: it removes import roots. Direct gate
scripts and child interpreters reading isolated historical sources use `-I`.
The required Backend CI aggregate depends on `update-safety`. That job installs
`uv sync --frozen --no-dev`, runs both gate test modules serially, runs real OSS
`makemigrations --check --dry-run`, and checks real production `INSTALLED_APPS`
and `MigrationLoader`. `tfc.settings.test` deliberately enables EE and is not the
OSS app inventory. Python, Go, SQL, shell, bootstrap and deployment changes must
trigger the job.

The OSS loader cannot see migrations of EE-only apps (`unsupported_ee` in
`migration-apps.json`, today `ee.falcon_ai`). `--django` defers those paths and
lints them in a separate child process with the EE inventory, still under
`tfc.settings.settings`, not `tfc.settings.test`. The child gets no license,
cloud, activation or gateway (`AGENTCC_*`) setting from your environment. Its
`EE_LICENSE_KEY` is the fixed placeholder `update-safety-gate-not-a-license`,
which only switches EE apps on. Its license, telemetry, cloud-gateway and
gateway URLs point at a closed loopback port, so those services cannot
be reached; sockets are not otherwise blocked. Other variables in your
environment, such as database or provider credentials, are still inherited, and
a failing child's last stderr lines appear in the gate error. The EE pass must
lint exactly the deferred paths, and a crash,
nonzero exit, timeout or unreadable result fails the gate. The same declaration
rules apply, and its rehearsal rows join the same list. Cloud-only apps
(`ee.cloud`) are out of scope.

The real upgrade/restore E2E is a separate requirement, not part of this gate:
Update CI's `Real automatic latest-stable to PR and cold restore` job installs the
latest stable release, seeds witnesses, upgrades to the PR's images through the
real automatic path, then induces a failure after the migration and checks that
the automatic restore brings back the previous version with every witness
intact. It runs as two legs on separate runners, `(forward)` and `(restore)`.
Each leg builds the PR images and qualifies them on its own, and both legs must
pass. A green gate is not evidence that this job passes.

Layout validation renders all profiles with Compose >=2.30 `config` only,
without shell or `.env` overrides. It does not start containers or use the daemon.
A `DOCKER_CONTEXT` in the environment is passed to Compose; nothing else from the
shell is. `--compose-model FILE` accepts an equivalent pre-rendered model for
fixtures; it is not runtime admission.

## Migration declarations and schema risks

Add a module-level **literal dictionary** to the new migration. This example is
only a format illustration; substitute the real reviewer and review discussion.
Never invent approval or copy example identities as evidence.

```python
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:tracer_trace"],
    "mitigation": "Backfill idempotently in batches of 500 with a resumable cursor; measure duration, WAL/temp growth and restoration in the real rehearsal.",
    "reviewer": "reviewer-login",
    "review": "https://github.com/future-agi/future-agi/pull/123#discussion_r456",
    "large_volume_rehearsal": True,
}
```

All seven fields are required. Unknown/missing fields, duplicate keys or values,
nonliteral/nested/duplicate declarations, wildcard or empty tables, invalid risk
classes, review URLs or types fail. `schema_version` is integer `1`, not boolean;
`large_volume_rehearsal` is boolean `True`, not integer. Mitigation is 30–2000
characters. `reviewer` is an actual GitHub login and `review` is an actual PR
review-comment URL. These references are auditable, not machine proof of human
approval. Required code review verifies the mitigation and complete table roster.

Tables use `postgres:table_name` or `trajectdb:table_name`. Declare every actual
affected table, including unregistered small/non-model tables. No wildcard or
sentinel identities are accepted. The gate does not infer arbitrary code's table
roster. Risk classes are `type_change`, `not_null`, `volatile_default`, `index`,
`constraint`, `data_migration`, `table_rewrite`, `raw_sql_rewrite`,
`raw_sql_mutation`, `raw_sql_change`.

Every non-noop `RunPython`/`RunSQL` needs `data_migration`, regardless of payload
spelling. Only exact Django pairs are exempt:

```python
migrations.RunPython(migrations.RunPython.noop, migrations.RunPython.noop)
migrations.RunSQL(migrations.RunSQL.noop, migrations.RunSQL.noop)
```

A missing reverse, user-defined noop or overridable subclass is not exempt.
`SeparateDatabaseAndState` and `RunSQL.state_operations` are traversed too.

On registered existing tables the gate resolves type/collation changes (including
inbound FKs), FK targets/`to_field`, NOT NULL additions without `db_default`,
nullability tightening, callable/volatile defaults, indexes, constraints,
generated columns and rewrites/destructive operations. **A nullable positive
integer column adds a backend CHECK that validates existing rows**: it needs
`constraint` even with `null=True` or constant `db_default=0`. Backend-generated
CHECK additions/changes, `AddConstraintNotValid` and `ValidateConstraint` are
classified. Unchanged existing CHECKs on help-text-only edits are not new risks.
An existing constrained **ForeignKey becoming nullable also needs `constraint`**:
Django drops and recreates the FK, validating existing rows even though relaxing
NOT NULL alone looks harmless. The gate uses the backend schema editor's field
comparison on real historical model state to catch FK recreation for nullability,
default, index and other column-definition changes, not just type/target changes.
It constructs the editor without entering it or executing database operations.
Help text, form/relation metadata and a database comment alone do not recreate the
FK and remain declaration-free. Tests pin this behavior to the locked Django
version and collect PostgreSQL DDL without a live database.
**Dropping a foreign key needs `constraint` for its parent table**: when
`RemoveField` or `DeleteModel` drops an installed foreign key, PostgreSQL locks the
referenced table to remove the constraint. The gate reports one `constraint` row
per existing registered parent, even when the child table is not registered;
declare `constraint` for each one. Foreign keys added or dropped by name in
`RunSQL` are followed through renames and state-only changes.
A Python `default=0` is not `db_default=0`. Unmanaged/proxy aliases of a physical
registered table do not certify it as empty. Prefer **add a nullable column,
backfill in batches, add the index in its own migration**.

**A new FK also locks the table it references.** A constrained `ForeignKey`,
`OneToOneField` or auto-created `ManyToManyField` through table, added by
`AddField` or `CreateModel`, is reported as `constraint` on each registered
existing parent table. Adding the constraint takes SHARE ROW EXCLUSIVE on that
parent, blocking its writes; in an atomic migration the lock is held until the
migration commits. The failure message lists these locks. A new or small child
table does not exempt the parent. No lock is reported for `db_constraint=False`,
an unmanaged/proxy model, an explicit `through` model's field (that model's own
`CreateModel` is checked) or a parent created in the same migration. A
state-only `CreateModel` (inside `SeparateDatabaseAndState`) is still reported;
declare it, and say in the mitigation that no DDL runs. An FK to a proxy model
fails; target its concrete model. A `NOT VALID` FK added through `RunSQL` still
needs `data_migration`, and its declaration must list the parent table. The
mitigation should state a `lock_timeout` with retry, or an off-peak window.
An `AlterField` that re-adds an FK, retargets it to another model or turns
`db_constraint` on, and dropping an FK through `RemoveField` or `DeleteModel`,
also lock the parent but are not yet reported here; review those by hand.

## Raw SQL statement review, not client/path review

Every schema or mutation statement outside a Django migration is reviewed,
whichever database runs it: TrajectDB's schema files and writers, and raw
PostgreSQL DDL. `raw-sql-sources.json` defines production scan roots, not blanket
review requirements. A keyword scan of Python, Go, SQL, shell and extensionless
entrypoints finds ALTER, CREATE, DROP, RENAME, TRUNCATE, OPTIMIZE, ATTACH/DETACH,
ALTER TABLE UPDATE/DELETE mutations and lightweight DELETE FROM. TRUNCATE also
matches without the optional TABLE keyword, including `SYNC` and `ON CLUSTER`.
Shell sources include `.sh`, `.bash` and plainly identified shell shebangs
regardless of filename (including extensionless or hidden scripts and
`#!/usr/bin/env bash` / `#!/usr/bin/env -S bash -eu`). Both old and new shebangs
are considered, so deleting a script or removing its shebang cannot hide its old
statements. Non-source text and binary assets without a source suffix or shebang
are not shell sources. Whole-line source/SQL comments are ignored; literal
statement-looking text is otherwise a conservative alarm, not a SQL parser.
Both base and candidate blobs are scanned, so additions, removals and deletions
of statements cannot disappear silently.

**Client calls/imports, MergeTree mentions, SELECT-only builders and path
registration alone require no declaration.** A changed file with a real schema
statement still needs one hash-bound review even if that particular edit is a
comment: the deliberate unit of review is the exact source blob. Split strings
and deliberately indirect code are outside this aid's threat model, not a reason
to turn every client call into a review requirement.

There is **no test-filename exemption**: production
`simulate/services/test_executor.py` and management commands with `_test` names
are scanned. Unpinned exclusions must name a concrete, verified test directory,
not `**/test_*.py`, `**/*_test.go` or wildcard test directories. Colocated test
files and genuine false positives need an inspected exact blob
SHA-256 and rationale; an edit invalidates that pin. Django migration files route
to the immutable-history/real-loader declaration checks instead of requiring a
duplicate raw SQL review. SQL helpers outside migration packages are scanned.

For each changed statement-bearing production file add this shape to
`deploy/update/raw-sql-change-reviews.json`:

```json
{
  "path": "futureagi/tracer/services/trajectdb/schema/example.sql",
  "before_sha256": "<exact base blob SHA-256, or null for an addition>",
  "after_sha256": "<exact candidate blob SHA-256, or null for a deletion>",
  "declaration": {
    "schema_version": 1,
    "risk_classes": ["raw_sql_change", "raw_sql_mutation"],
    "tables": ["trajectdb:spans"],
    "mitigation": "Describe bounded mutation, lock and disk behavior and the actual upgrade/restore rehearsal for this change.",
    "reviewer": "reviewer-login",
    "review": "https://github.com/future-agi/future-agi/pull/123#discussion_r456",
    "large_volume_rehearsal": true
  }
}
```

Place rows in the file's `changes` list under `schema_version: 1`. Existing
blobs use 64 lowercase hex digits, not placeholders or normalized SQL hashes.
Resolve `git merge-base origin/dev HEAD`, hash `git show BASE:path` bytes and
the working-tree bytes. A rebase/edit invalidates stale hashes. The failure
message lists **every missing path, exact hashes and detected statement lines**,
and tells the human which declaration fields to add. No automatic reviewer
identity, approval URL or mitigation is generated.

Up to the last ClickHouse release the review register was
`clickhouse-change-reviews.json`. The gate still reads that name from Git
history, so a pull request that crosses the rename keeps its old rows; the file
itself is gone and a new row goes into `raw-sql-change-reviews.json`.

## Env and shared contracts

Every required Standalone env row and Compose interpolation needs an explicit
`:-`/`-` default (including intentional empty) or an entry in the explicit
`env-generators.json` registry. Nested substitutions are independently checked;
bare/required/conditional interpolations are not defaults. Registry entries name
variables, source path, language, exact generator/installer entrypoint symbols,
availability and rationale. Tests locate actual function **definitions**, never
calls, log strings or a generated-section label; source is not executed. Shell
generator sources with heredocs are intentionally unsupported. Fresh-install
secret generation must never rotate retained installation credentials.

`migration-apps.json` pins AppConfig labels/modules/image-relative roots and OSS
conditionals. Update the fixed host observer with it. `high-volume-tables.json`
pins growth-prone PostgreSQL/TrajectDB tables and source rationales; do not
remove tables to silence a risk. `automatic-layout.json` pins services, mounts,
profiles, the four named volumes and complete physical/logical backup coverage; changing
expected JSON alone does not implement runtime/restore support.

## A9 measurement scope and developer cost

The gate's JSON keeps `new_migrations` and the existing
`large_volume_rehearsal_required` declaration list (`path`, complete `tables`,
`risk_classes`, `large_volume_rehearsal`). The declaration's true flag is a
commitment to the applicable rehearsal, **not a demand to seed every declared
table at scale**. The producer must intersect pending migrations' actual touched
tables with the high-volume registry. Only that intersection gets reference-scale
seeding and signed duration/throughput/disk-amplification/WAL/temp measurements.
Every other pending migration is still measured as executed in the normal real
`migration_forward` rehearsal on the witness corpus, without host-size scaling.
Backup and restore throughput are measured in every rehearsal. Static declarations
and source hashes are never measurements or product qualification.

`--calibrate` audits v1.48.0 through v1.55.0, starting at v1.47.1, using read-only
Git history and fresh isolated real historical Django-loader processes. It reports
per release added migrations, declaration files and raw SQL statement-review
files/counts. The review cost uses the same keyword classifier, not every edit to
a client wrapper. A separate source inventory is explicitly not loader evidence.
If the locked dependencies/settings cannot initialize a historical loader, the
command exits nonzero with `status: blocked`, a real error and **null** exact
migration declaration cost, not an invented zero. A loader child that runs past
its timeout reports `status: timeout` instead (still exit 1). Each release records
`calibration_seconds`, `calibration_timeout_seconds` and
`calibration_margin_seconds` for its OSS loader child. Current exact-blob exclusions
may need fresh inspection for historical versions; those
conservative candidates remain visible. This is developer-cost visibility, never
real large-volume qualification or a claim that Phase 1 is complete. EE-only
migrations are recorded with status `deferred_ee`, never `passed`. Their EE-loader
result under `ee` is report-only and never changes `status`: these old tags were
never qualified in EE mode. EE children get 90 seconds each and 180 seconds in
total; a release past that budget records `"ee": {"skipped": "budget"}`.
