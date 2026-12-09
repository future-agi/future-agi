# Update safety: `prism.0108_mcp_upstream_client_per_app`

## Declaration

This edit changes **what happens when an organization is deleted**. The first
body used PostgreSQL's deferred `NO ACTION` foreign key. The current body uses
`ON DELETE CASCADE`: a database delete takes that organization's per-app upstream
clients with it, even if the application image does not know about the field.
It does not take shared clients or another organization's clients. This is a
behavior change, not a cosmetic change. The migration diff is quoted in §1. In
the delete rehearsal (§3) the erase on a repaired first-body database took the
organization and its one per-app client and left the other app's, the other
per-app and both shared clients.

| Release condition          | What operators need to know                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **R1 — Affected installs** | The old behavior persists on a database that actually applied the **first** 0108 body and still has the `NO ACTION` key (`confdeltype = 'a'`). The refs and stacks found with the first body are summarised in §2: 17 refs held 0108, eight of them the first body, and every stack found that ran the first body was a test stack. An authorized plain `migrate`, or a bootstrap with `AGENTCC_DEPLOYMENT_PROFILE` self-hosted or unset, from an OLD image could have applied it outside tests; the startup-route review found these as the routes that apply it. Whether any non-test database actually did is **undetermined**.                                                                                                                                                                                                                                                                                                                                                                                                                      |
| **R2 — Before repair**     | If a pre-0108 image hard-deletes an organization with a per-app client, its collector doesn't delete that client. PostgreSQL raises a foreign-key error at commit; the **whole delete rolls back** and no rows from that attempt are lost. The old Django admin would show a **500**, not a clean policy refusal: the old admin catches `HardEraseRefused`, not this `IntegrityError`. The database error and the unaltered rows were reproduced in `test_0108_first_body_refuses_erase_until_the_remedy_cascades`, in `psql`, and with the prior image's ORM collector. The HTTP response is inferred from the old code, not an HTTP test. Results: the test passed; `psql` reported `update or delete on table "accounts_organization" violates foreign key constraint "agentcc_mcp_upstream_app_organization_id_c23b4713_fk_accounts_"`, and the counts afterwards were still `1` organization and `1 / 1 / 1 / 2` clients; the old admin's `delete_view` catches only `HardEraseRefused`, and Django turns any other exception into a 500 response. |
| **R3 — How to repair**     | **Required manual operator step for any database still on the first body**: run [`docs/release/sql/0108_app_organization_fk_cascade.sql`][remedy] with the checks below. On Docker Compose installs `bin/update apply` now runs it automatically after migrations on every update ([automatic run-once step](#automatic-run-once-step-binupdate)); Helm and custom installs run it by hand. `futureagi/entrypoint.sh` and `hosted_gateway_migrate` do not run it. The declaration adds no migration. On the expected schema, a second run after repair and both runs on new-only databases made no change, and the final file's re-proof gave the results in the case table under [Manual remedy](#manual-remedy); see the OIDs below.                                                                                                                                                                                                                                                                                                                  |
| **R4 — Regression test**   | [`futureagi/agentcc/tests/test_upstream_client_fk_remedy_0108.py`][test] executes the byte-pinned first body, checks the failed erase, runs the actual operator SQL, and compares the repaired catalog snapshot to current-body 0108, including `confdeltype`, constraint definition, columns, indexes, and RI trigger functions and flags. The second test checks that two runs on current-body 0108 leave the catalog and FK OID as they were. Both passed; a scratch run with empty remedy SQL failed at the intended `a` vs. `c` assertion.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |

The owner's decision (2026-11-28) was “accept it with a written declaration.”
The edit stays **in 0108**. The manual remedy was shown to work on the expected
first-body schema; this is not an unconditional pass for schema drift, prior
callback overrides, or an unverified deployment inventory. See
[Limits and findings](#findings).

## 1. What changed

The only edit to the migration file is the SQL block and a `RunSQL` after
`AddField(app_organization)`. It replaces the FK under its existing name,
preserving `DEFERRABLE INITIALLY DEFERRED`. The reverse SQL restores `NO ACTION`.
The original fields and partial unique indexes are identical in both bodies.
The diff below is the full `git diff` of the migration file from the first body
to the current one.

```diff
diff --git a/futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py b/futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py
index aed7a753e..7533f9720 100644
--- a/futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py
+++ b/futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py
@@ -1,6 +1,47 @@
 import django.db.models.deletion
 from django.db import migrations, models

+# Django creates app_organization's foreign key with no ON DELETE in the
+# database (NO ACTION, DEFERRABLE INITIALLY DEFERRED); its collector cascades.
+# After a rollback, the previous image's Organization hard erase does not know
+# this field, so its deferred check would refuse the commit for any organization
+# that owns per-app clients. The database cascades instead, still deferred.
+# The constraint keeps Django's own (hashed) name, looked up here, and Django's
+# migration state is unchanged: the model already says CASCADE.
+_REPLACE_APP_ORGANIZATION_FK = """
+DO $$
+DECLARE
+    fk_name text;
+    fk_count integer := 0;
+BEGIN
+    FOR fk_name IN
+        SELECT c.conname
+          FROM pg_constraint c
+          JOIN pg_attribute a
+            ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
+         WHERE c.conrelid = 'agentcc_mcp_upstream_client'::regclass
+           AND c.contype = 'f'
+           AND a.attname = 'app_organization_id'
+    LOOP
+        fk_count := fk_count + 1;
+        EXECUTE format(
+            'ALTER TABLE agentcc_mcp_upstream_client DROP CONSTRAINT %%I', fk_name
+        );
+        EXECUTE format(
+            'ALTER TABLE agentcc_mcp_upstream_client ADD CONSTRAINT %%I '
+            'FOREIGN KEY (app_organization_id) REFERENCES accounts_organization(id) '
+            '%s DEFERRABLE INITIALLY DEFERRED',
+            fk_name
+        );
+    END LOOP;
+    IF fk_count <> 1 THEN
+        RAISE EXCEPTION
+            'expected one foreign key on agentcc_mcp_upstream_client.app_organization_id, found %%', fk_count;
+    END IF;
+END
+$$;
+"""
+

 class Migration(migrations.Migration):
     dependencies = [
@@ -24,6 +65,10 @@ class Migration(migrations.Migration):
                 to="accounts.organization",
             ),
         ),
+        migrations.RunSQL(
+            sql=_REPLACE_APP_ORGANIZATION_FK % "ON DELETE CASCADE",
+            reverse_sql=_REPLACE_APP_ORGANIZATION_FK % "ON DELETE NO ACTION",
+        ),
         migrations.AddField(
             model_name="agentccmcpupstreamclient",
             name="metadata_digest",
```

## 2. Databases that already ran the first body

Django records `prism` and the migration **name**, not the body. On a first-body
DB, switching images and rerunning `migrate` did not execute the new SQL; the
record and the `NO ACTION` FK stayed. Even `migrate --check`,
`makemigrations --check --dry-run`, and the current `hosted_gateway_migrate` check phase body could
accept both histories. Use the catalog pre-read R4, not a clean migration plan,
to tell them apart. In the update replay, `migrate prism` on the first-body
database printed "No migrations to apply."

### Manual remedy

The remedy is ONE transaction, forced to READ COMMITTED whatever the session
default is. It resolves the tables on the session's `search_path` and stops if
either table is missing or the two are in different schemas. It locks the
client table, then reads `django_migrations` and `pg_constraint`. It is a no-op
when 0108 is neither recorded nor has its column, or when the key already
cascades (`confdeltype = 'c'`). It replaces the key under the same name only
when the key is the first body's (`'a'`) and has exactly the expected shape. Any
other state stops with an error and changes nothing. That covers 0108 recorded
without its column (`--fake`), more or fewer than one key, a NOT VALID or
multi-column key, a key to another schema's table, and a disabled trigger of the
key. A comment on the key is kept. The replacement validates existing rows and
recreates the key's RI triggers on both tables. It writes no application rows
and does not touch the Django migration record.

This final file (sha256
`b4177bf8f8dcfd6bfc1d8fb87ba6952ebd0a54fb66c3e51f28a95c730ebcbda9`; its
statements are those of the re-proved file, only the header comment's commit
reference differs) was re-proved on PostgreSQL 16. The checked behaviours:

| Case                                                                            | Result                                                                                    |
| ------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| First-body DB (FK OID 118382, `a`)                                              | Replaced (OID 118740, `c`); its `pg_dump -s` is identical to a new-only database's        |
| Same DB, second run                                                             | "already cascades; nothing to do"; OID 118740 kept; dump identical                        |
| New-only DB, two runs                                                           | No-op both times; OID 29701 kept; dump identical                                          |
| DB at 0107 (0108 not applied at any point)                                      | "0108 not applied in public; nothing to do"                                               |
| `search_path=pg_catalog`                                                        | Error, exit 3; the key is still `a` (OID 118382)                                          |
| Second session with default REPEATABLE READ, waiting on the lock of a first run | The first run replaced the key; the second said "already cascades" (one replacement only) |
| Key with a comment                                                              | Replaced; the comment is kept                                                             |
| Cascading key whose RI trigger is disabled                                      | Error (shape `...,1`), no change                                                          |
| Cascading key re-added NOT VALID                                                | Error (shape `...,f,0`), no change                                                        |
| 0108 recorded by `--fake` without its column                                    | Error, no change                                                                          |

The earlier rehearsals used the two previous versions of this file. The recheck
with the second version proved the same parity on the seeded pair (§3). The
adversarial findings against those versions (wrong schema, stale
REPEATABLE READ snapshot, disabled trigger, dropped comment, NOT VALID) are
corrected by this version; see [Findings](#findings).

```sql
-- UPDATE-SAFETY-0108 remedy (see docs/release/UPDATE-SAFETY-0108.md).
--
-- For a database that applied prism 0108_mcp_upstream_client_per_app with its
-- FIRST body (commit 4047c9d0 added this file and that body, kept as
-- futureagi/agentcc/tests/data/prism_0108_first_body_431d16eb.py.txt): there
-- the foreign key on
-- agentcc_mcp_upstream_client.app_organization_id has no ON DELETE action
-- (confdeltype 'a'). This puts it back under the same name as
-- ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, the same DDL the current
-- 0108 body runs. Django's recorded migration state does not change.
--
-- One READ COMMITTED transaction. It resolves the tables on the session's
-- search_path (set it to the application's schema; it stops if either table
-- is missing or they sit in different schemas), locks the client table, then
-- reads django_migrations and pg_constraint. It changes nothing when 0108 is
-- not recorded and its column is absent, or when the key already cascades
-- ('c'). Any other state stops with an error and changes nothing: 0108
-- recorded without its column (or the reverse); not exactly one key on the
-- column; a key that is not a validated one-column reference to the same
-- schema's accounts_organization(id), ON UPDATE NO ACTION, MATCH SIMPLE,
-- DEFERRABLE INITIALLY DEFERRED; or a disabled trigger of that key. A comment
-- on the key is kept. Safe to run more than once.
--
-- Run:  psql -v ON_ERROR_STOP=1 -X -f docs/release/sql/0108_app_organization_fk_cascade.sql
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '5s';
DO $$
DECLARE
    client_table regclass := to_regclass('agentcc_mcp_upstream_client');
    recorded_table regclass := to_regclass('django_migrations');
    organization_table regclass;
    app_schema oid;
    recorded boolean;
    has_column boolean;
    fk_name text;
    fk_deltype "char";
    fk_shape text;
    fk_comment text;
    fk_count integer := 0;
BEGIN
    IF client_table IS NULL OR recorded_table IS NULL THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: agentcc_mcp_upstream_client or django_migrations is not on search_path (%); set search_path to the application schema', current_setting('search_path');
    END IF;
    SELECT relnamespace INTO app_schema FROM pg_class WHERE oid = client_table;
    IF app_schema <> (SELECT relnamespace FROM pg_class WHERE oid = recorded_table) THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: % and % are in different schemas; set search_path to the application schema', client_table, recorded_table;
    END IF;
    SELECT c.oid INTO organization_table
      FROM pg_class c
     WHERE c.relnamespace = app_schema AND c.relname = 'accounts_organization';
    -- Hold the table before reading its state, so a second run waits for the
    -- first and then reads the result.
    EXECUTE format('LOCK TABLE %s IN ACCESS EXCLUSIVE MODE', client_table);
    EXECUTE format(
        'SELECT EXISTS (SELECT 1 FROM %s WHERE app = %L AND name = %L)',
        recorded_table, 'prism', '0108_mcp_upstream_client_per_app'
    ) INTO recorded;
    SELECT EXISTS (
        SELECT 1 FROM pg_attribute
         WHERE attrelid = client_table
           AND attname = 'app_organization_id' AND NOT attisdropped
    ) INTO has_column;
    IF NOT recorded AND NOT has_column THEN
        RAISE NOTICE 'UPDATE-SAFETY-0108: 0108 not applied in %; nothing to do', app_schema::regnamespace;
        RETURN;
    END IF;
    IF recorded <> has_column THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: 0108 recorded=% but app_organization_id present=%; applied-state review required', recorded, has_column;
    END IF;
    FOR fk_name, fk_deltype, fk_shape, fk_comment IN
        SELECT c.conname, c.confdeltype,
               concat_ws(',', c.confrelid = organization_table,
                         (SELECT string_agg(r.attname, ' ' ORDER BY r.attnum)
                            FROM pg_attribute r
                           WHERE r.attrelid = c.confrelid
                             AND r.attnum = ANY (c.confkey)),
                         cardinality(c.conkey), c.confupdtype, c.confmatchtype,
                         c.condeferrable, c.condeferred, c.convalidated,
                         (SELECT count(*) FROM pg_trigger t
                           WHERE t.tgconstraint = c.oid AND t.tgenabled = 'D')),
               obj_description(c.oid, 'pg_constraint')
          FROM pg_constraint c
          JOIN pg_attribute a
            ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
         WHERE c.conrelid = client_table
           AND c.contype = 'f'
           AND a.attname = 'app_organization_id'
    LOOP
        fk_count := fk_count + 1;
    END LOOP;
    IF fk_count <> 1 THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: expected one foreign key on %.app_organization_id, found %; applied-state review required', client_table, fk_count;
    END IF;
    IF fk_shape <> 't,id,1,a,s,t,t,t,0' THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: foreign key % has an unexpected shape (%; expected t,id,1,a,s,t,t,t,0); applied-state review required', fk_name, fk_shape;
    END IF;
    IF fk_deltype = 'c' THEN
        RAISE NOTICE 'UPDATE-SAFETY-0108: % on % already cascades; nothing to do', fk_name, client_table;
        RETURN;
    END IF;
    IF fk_deltype <> 'a' THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: foreign key % has ON DELETE action %, neither the first body (a) nor the current one (c); applied-state review required', fk_name, fk_deltype;
    END IF;
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', client_table, fk_name);
    EXECUTE format(
        'ALTER TABLE %s ADD CONSTRAINT %I '
        'FOREIGN KEY (app_organization_id) REFERENCES %s(id) '
        'ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED',
        client_table, fk_name, organization_table
    );
    IF fk_comment IS NOT NULL THEN
        EXECUTE format('COMMENT ON CONSTRAINT %I ON %s IS %L', fk_name, client_table, fk_comment);
    END IF;
    RAISE NOTICE 'UPDATE-SAFETY-0108: % on % now ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED', fk_name, client_table;
END
$$;
COMMIT;
```

### Automatic run-once step (`bin/update`)

Run once on every install as part of the upgrade; it changes nothing where it isn't needed.

- **When.** After every `bin/update apply` that started the new images (manual
  or automatic; not `apply --stage`, `check` or `rollback`), so after the
  release's migrations. Every update checks again: nothing records that it
  already ran.
- **Interrupted automatic updates.** An automatic update counts as finished
  only once the remedy has returned `applied`, `already-cascades` or
  `not-applicable`. If the run is killed after the new release was accepted but
  before or during the remedy, or the remedy stops, the next scheduled run
  first completes the accepted update's records (without Docker) and then runs
  the same remedy step exactly once more, with the same pin check before any
  database contact and the same single outcome line. If that check stops, or
  its result is unknown (`stopped-runner-failed`, `stopped-commit-unknown`, or
  Docker is unavailable), the run is reported failed, not successful, and the
  following scheduled run checks again; there is no retry loop within a run.
  The accepted release is at no time rolled back for a remedy stop.
- **What.** The updater reads [`docs/release/sql/0108_app_organization_fk_cascade.sql`][remedy]
  from the release checkout and stops before touching the database unless its
  sha256 is `b4177bf8f8dcfd6bfc1d8fb87ba6952ebd0a54fb66c3e51f28a95c730ebcbda9`
  (`stopped-sql-changed`). It sends the file to `python manage.py update_safety_0108 --sql -`
  in the app service (`app` on Standalone, `backend` on Distributed and
  production). That runs the file's own statements, as written, in one
  transaction on a connection of its own, adding `statement_timeout` (60s) and a
  transaction-scoped advisory lock to the file's `lock_timeout` (5s). A second
  runner waits for the first and then finds the key already cascading.
- **Outcome.** One line with one word. `applied`, `already-cascades` and
  `not-applicable` let the update finish. `stopped-<reason>` rolls the
  transaction back, changes nothing, prints one line naming the foreign key and
  the reason, and the update command exits non-zero. Two stops are the
  exception: after `stopped-commit-unknown` (the final `COMMIT` was not
  acknowledged) or `stopped-runner-failed` the key may or may not have changed,
  and the line says the result is unknown. The output carries outcome
  words and names only, not a connection string, password or database
  message.
- **What is recorded.** Only the constant line for the word, for example
  `UPDATE-SAFETY-0108 remedy: already-cascades (foreign key agentcc_mcp_upstream_client.app_organization_id)`
  or `UPDATE-SAFETY-0108 remedy stopped: stopped-key-action; ... See docs/release/UPDATE-SAFETY-0108.md`.
  A manual `bin/update apply` prints it once (a stop on stderr, without a
  `bin/update: ` prefix, since the line names its own source). An automatic run
  prints the same line on stderr and records it on the scheduler's `apply`
  event. That event stays a version 1 record: `schema_version` (1), `sequence`,
  `event` and `target`, plus one optional key, `post_apply_remedy`, holding
  that constant line, only on an apply event (a continue line on a `succeeded`
  event, a stop line on a `failed` or `recovery_required` one). A record without
  a remedy line is byte-for-byte the previous version 1 record, and readers
  treat a missing key as no line. Raw runner output, connection strings, SQL
  and row data are not recorded.
- **Helm and custom installs (manual step).** Run the same file once per
  install as part of the upgrade, after migrations: pipe it to the command in a
  backend container (for example
  `kubectl exec -i <backend pod> -- env SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator python manage.py update_safety_0108 --sql - < docs/release/sql/0108_app_organization_fk_cascade.sql`;
  `SERVICE_TYPE=bootstrap` and `STARTUP_DB_MUTATION_MODE=operator` are the same
  two settings `bin/update` passes; without them the backend refuses to start
  the command during its mutation-free startup),
  or use `psql` as in the runbook below.
- **If it says `stopped-<reason>`.** Unless the line says the result is
  unknown, nothing was changed; the new release is running, but the foreign key on `agentcc_mcp_upstream_client.app_organization_id`
  is in a state the remedy does not expect or could not lock in time: check
  that key and what held the table with the R3/R4 pre-reads in §6, rerun the
  step once the table is free (a scheduled automatic update checks it again on
  its next run; a manual `bin/update apply` of the same release does not rerun
  it, so from the checkout run `docker compose exec -T -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator <app|backend> python manage.py update_safety_0108 --sql - < docs/release/sql/0108_app_organization_fk_cascade.sql`
  with the install's own env file and overlays), and ask Future AGI support for
  an applied-state review if it stops again. `stopped-runner-failed` and
  `stopped-commit-unknown` (the database did not acknowledge the final
  `COMMIT`) mean the result is unknown: the key may or may not have changed, so
  check it before anything else.

### Ref, image and stack audit

The audit read every Git ref available to it: the 246 advertised remote heads
and the remote `HEAD` all matched local refs, and no tags were advertised. Of
249 local refs, 17 contained the commit that introduced 0108: eight carried the
first body (OLD) and nine the current body (NEW). The other 232 did not have
this migration file; nine of them had an unrelated migration also numbered
0108, `0108_mcp_approval_principal.py`. No release-looking ref contained
either body. The walk of all reachable history found 24 OLD commits, 25 NEW
commits and four commits with an intermediate CASCADE body;
no audited ref tip carried the intermediate body.

The two bodies are these Git blobs of
`futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py`: OLD =
`aed7a753eaf15255d7a94df685002bb3405f452a`; NEW =
`7533f972026cb725f3bea038d8d9dc40ac64004d`. The eight OLD refs all carry a
stale release boundary (0107), so the `hosted_gateway_migrate` phases refuse
them.

| What was checked                        | What the records show                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| --------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **OLD body**                            | Only test use was found: Standalone end-to-end test runs, test builds of the `standalone` and `mcpmock` images, and isolated PostgreSQL/Django migration rehearsals. Refs used only for screenshot reviews reported no application build of their own.                                                                                                                                                                                                                        |
| **Intermediate CASCADE and NEW bodies** | An early repair rehearsal used the intermediate CASCADE body; the later test runs and rehearsals used NEW. The local Docker inventory showed only test support services (PostgreSQL, Redis, MinIO, ClickHouse), not a backend or Standalone image.                                                                                                                                                                                                                            |
| What could apply OLD outside tests      | An appropriately authorized plain Django migration, or a Standalone, Distributed, or Helm (`AGENTCC_DEPLOYMENT_PROFILE` self-hosted or unset) bootstrap running an OLD backend. The usual `hosted_gateway_migrate` phase command refuses all eight OLD refs because their release boundary is stale.                                                                                                                                                                          |
| How an OLD image could be published     | The normal release workflow uses stable/beta/rc tags, not branch pushes; Standalone CI uses a loopback `:ci` registry and E2E CI builds test images and may write registry caches. Manual `release-backend` dispatch can publish from a chosen branch, so no release tag is not proof of no image. The audit reviewed the release/CI workflows, Dockerfiles, local E2E build paths, and Compose/Helm definitions; key build controls were the same across the 24 OLD commits. |

No inspected record showed an OLD staging or production deployment. The audit
covered the repository and the available build and test records, not registry
history, CI run history, other machines, or deployment and database
inventories; no non-local database was contacted. Two release candidate trees
could not be read from the audit checkout (the objects were absent and
fetching them failed), so their migration trees **cannot be certified** from
it. The audit is complete for the audited refs, but **not closed** for those
candidate trees or for image and deployment history outside it. Treat repair
as required wherever the first body's key is found, not optional on the
assumption that only tests used it.

## 3. PostgreSQL 16 schema-diff proof

- **A:** cloned the empty 0107/dependency baseline, applied the first body from
  a scratch worktree, switched that worktree to the current body, and reran
  `migrate prism`. It reported an empty operation plan and no migrations to apply.
  **B:** cloned the same baseline and applied the current body directly. The
  runner recorded the imported paths and blob hashes. An independent full
  migration to every app leaf confirmed the same result.
- **AS / BS:** same comparison with three synthetic organizations and two
  shared clients seeded before 0108, then three app-owned clients seeded after
  0108, including two apps sharing the same issuer and app-client callback redirect URI (`/connect/callback/`).
  The migration-name lists and matched fixture snapshots were equal (the
  fixture snapshot omits run-specific timestamps). Before 0108 P1 was 0 and P2
  was 2; afterward use the seeded R1–R4 readings below. The seeded replay of
  `migrate prism` also printed "No migrations to apply."

The **only schema dump difference** in each pair was this line. The catalog
probe also detected the corresponding change to the organization-side DELETE
trigger. The FK itself stays deferrable and initially deferred, but the
cascade **action trigger is not deferred**; the update and client-side check
triggers were identical in the comparison. The A/B and AS/BS dump diffs each
held only the FK line below; the catalog diff held the FK line and the DELETE
trigger line.

```diff
 ALTER TABLE ONLY public.agentcc_mcp_upstream_client
-    ADD CONSTRAINT agentcc_mcp_upstream_app_organization_id_c23b4713_fk_accounts_ FOREIGN KEY (app_organization_id) REFERENCES public.accounts_organization(id) DEFERRABLE INITIALLY DEFERRED;
+    ADD CONSTRAINT agentcc_mcp_upstream_app_organization_id_c23b4713_fk_accounts_ FOREIGN KEY (app_organization_id) REFERENCES public.accounts_organization(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;
-accounts_organization|"RI_FKey_noaction_del"|9|t|t
+accounts_organization|"RI_FKey_cascade_del"|9|f|f
```

With the quoted remedy, A matched B and AS matched BS: schema dumps, FK and RI
trigger definitions/flags (not generated names or OIDs), migration names, and
the seeded snapshot. This establishes schema parity on the expected fixture,
not physical identity or reconciliation of earlier writes. After the remedy
the A/B and AS/BS dump diffs were both empty. See [Limits](#findings).

| Database in recheck     | FK OID before → after redundant run(s) | Result           |
| ----------------------- | -------------------------------------- | ---------------- |
| A, after repair         | `47451 → 47451`                        | Second run no-op |
| AS, after repair        | `47456 → 47456`                        | Second run no-op |
| B, current-only         | `29701 → 29701` on both runs           | No-op both times |
| BS, seeded current-only | `29906 → 29906` on both runs           | No-op both times |
| 0107 baseline           | absent → absent                        | No schema change |

Each redundant run printed the remedy's "already cascades; nothing to do" or
"0108 not applied ... nothing to do" notice and left the dump as it was. Before repair, the seeded
`psql` erase failed and counts stayed `1` organization and `1 / 1 / 1 / 2`
clients (target / other app at same issuer / other per-app / shared). After
repair the same erase committed: `0` organization and `0 / 1 / 1 / 2` clients.

## 4. Risks and status

| Risk                                                            | Status and evidence                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| --------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Pre-0108 image reads and writes by `(issuer, redirect_uri)`** | **Default routes do not collide.** The old default is `BASE_URL.rstrip('/') + '/agentcc/mcp/connect/callback/'`; app-owned rows use the origin plus `/connect/callback/`. The old code reads `AGENTCC_MCP_CONNECT_CALLBACK_URL` from Django settings first, then the environment. A path of `/connect/callback/` is a warning; the database match requires the **whole stored URI** and issuer to agree. If they agree, old lookup, race recovery and lock paths can pick the lowest-PK match, and stale-client refresh can update any rows also matching `client_id`. Old inserts omit the new columns (shared scope and empty digest); its updates leave the uniqueness keys alone. No deployed override was verified. The local pre-0108 probe ran the code from just before 0108 was introduced, not the exact revision of an affected image.                             |
| **`forget_upstream_client` on the pre-0108 image**              | **Operator hazard.** With the app-client callback redirect (`/connect/callback/`) and matching issuer it can delete the lowest-PK matching app client and cannot select an app. The current command scopes to `--organization` or, when omitted, the shared row. The old command deletes `AgentccMCPUpstreamClient.objects.filter(issuer=issuer, redirect_uri=redirect).first()`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| **Reverse 0108**                                                | **Not runnable if apps share the same `(issuer, redirect_uri)`** (or any rows otherwise collide on that pair). The restored unconditional unique index failed in PostgreSQL and the transaction left schema and migration history as they were. Even without collisions, a successful reverse drops app ownership and metadata digests; reapplying cannot restore them. This is not an image-only rollback or a repair method. The failed reverse raised `could not create unique index "agentcc_mcp_upstream_client_one_per_issuer"`, and the schema dump and `showmigrations` before and after it were identical.                                                                                                                                                                                                                                                           |
| **`RELEASE_BOUNDARY`**                                          | **Corrected forward, not backward.** OLD refs have leaf 0108 but boundary 0107: the `hosted_gateway_migrate` phases `schema`, `backfill`, and `check` refuse before migration. NEW pins this image's single prism leaf, `0110_enforcement_visibility` (prism ends `0108_mcp_upstream_client_per_app` -> `0109_mcp_approval_principal` -> `0110_enforcement_visibility`), and tests the pin; the phases refuse an image whose prism leaf is anything else. On a pre-0108 image after image rollback, those phases refuse the unknown applied 0108 and require applied-state review. `verify-indexes` is a separate read-only path; app and worker startup do not use this phase gate. NEW `schema` targets 0046, not 0108; `backfill --apply` can apply pending NEW 0108, 0109 and 0110 subject to its phase gates; `check` rejects a pending plan and is not a catalog check. |

**The 0108 SQL sites, all classified** in the source-site registry, [`futureagi/accounts/tests/hard_erase_source_sites.py`][registry]:

| Site                                                                                                                               | Status                                                                                                                                                                                                                                    |
| ---------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py:11` (`_REPLACE_APP_ORGANIZATION_FK`)                             | **ROUTED** (`MIGRATION_TEMPLATE`): executor-dispatch-only forward/reverse DDL. Direct `execute` and `executemany` were refused before the mock driver. Re-adding the FK validates client rows and installs organization-side RI triggers. |
| `futureagi/agentcc/tests/test_upstream_client_org_fk.py:96` (`test_an_old_code_hard_erase_commits_and_takes_the_apps_own_clients`) | **TEST_DATABASE_ONLY**: native synthetic organization delete, not a runtime permit.                                                                                                                                                       |
| `docs/release/sql/0108_app_organization_fk_cascade.sql:1`                                                                          | **OUT_OF_SCOPE** in the updated registry: guarded manual release SQL, not dispatched by application code or permitted on its runtime cursor.                                                                                              |

The new rehearsal's native `_delete_organization` is separately
**TEST_DATABASE_ONLY**; the old probe’s two catalog `SELECT` helpers are
read-only and **OUT_OF_SCOPE**. The classification result is not a claim that the repository-wide scan is green; the suite counts are under [Findings](#findings).

**The three known-issue SQL sites (the unclassified ones).** The repository-wide
guard `test_repository_has_zero_unclassified_candidates` fails on exactly three
sites, both on the clean baseline before the 0108 edit and with every 0108
file in place (including a re-run on the final files):

| Site                                                                 | What it is                                                                               | Status                                     |
| -------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- | ------------------------------------------ |
| `futureagi/accounts/migrations/0046_orgapikey_scope.py:49`           | `_ADD_COLUMN`: `ALTER TABLE "accounts_orgapikey" ADD COLUMN IF NOT EXISTS "scope" ...`   | **UNCLASSIFIED**; pre-existing, not 0108's |
| `futureagi/accounts/migrations/0046_orgapikey_scope.py:53`           | `_DROP_COLUMN`: `ALTER TABLE "accounts_orgapikey" DROP COLUMN IF EXISTS "scope" CASCADE` | **UNCLASSIFIED**; pre-existing, not 0108's |
| `futureagi/model_hub/tests/test_automation_rule_destinations.py:671` | a test assertion string that ends in `FOR UPDATE OF "model_hub_automationrule"`          | **UNCLASSIFIED**; pre-existing, not 0108's |

This declaration adds no unclassified site and changes none of these three.
They are matched to the release's three known-issue SQL sites by the guard's
output only: the release candidate's own known-issues list could not be read.
Every 0108 site above, and the two this declaration adds, is classified.

## 5. Operator runbook and why there is no split

The owner chose to keep the fix in 0108 with a declaration. A later migration
was not needed to repair the canonical first-body schema **in the rehearsal**:
the manual SQL matched the fresh current schema without changing migration
history. `bin/update apply` runs this SQL for you on Docker Compose installs (see
[the automatic run-once step](#automatic-run-once-step-binupdate)); startup and the
`hosted_gateway_migrate` phases do not, and Helm and custom installs run it by hand. Do not
mark 0108 applied with `--fake`, delete its recorder entry, or reverse it to
trigger the edit: a `--fake` 0108 left no column and an ORM read then failed
(`42703`), and the reverse results are in §4 and [Findings](#findings).

1. **Identify the affected DB before image rollback.** Use the counts below.
   Verify the `prism` 0108 recorder entry against the **actual** schema. If
   recorded but the column or table is missing, R3 is nonzero, or the FK or
   triggers are unexpected, stop for applied-state review. Confirm the SQL's
   unqualified names resolve to the intended application tables, including
   `accounts_organization`. For the canonical `public` install use a clean
   session with `search_path = public, pg_catalog`; other schemas or custom RI
   or DELETE triggers need review before using the script as-is. Do not infer
   that trigger enforcement works from `c` alone if triggers may be disabled:
   the search-path, disabled-trigger and trigger-order results are under
   [Findings](#findings).
2. **Repair the expected first-body `a` key, even if R1 is zero today.** Have
   one operator run the release checkout's SQL against the intended writable DB,
   with autocommit outside the file's own transaction and a `READ COMMITTED`
   session. Schedule a maintenance window: `ACCESS EXCLUSIVE` on the client
   table blocks traffic, and the FK swap also needs a lock on the organization
   table and validates client rows. Use the intended target connection with:

   ```sh
   psql -X -v ON_ERROR_STOP=1 \
     -c 'SET search_path TO public, pg_catalog' \
     -c "SET default_transaction_isolation TO 'read committed'" \
     -f docs/release/sql/0108_app_organization_fk_cascade.sql
   ```

   On an error, including a lock timeout, don't proceed with the rollback or
   bypass validation. Check what blocked it and take an applied-state review
   if the shape was unexpected. After commit, repeat R3/R4: expect no orphans,
   the app FK validated and `c`, with both deferral flags true. If it was already
   `c` and the expected FK and triggers were present, no change is needed. If
   0108 is genuinely not applied, use the normal current-image migration route
   when ready, not this SQL. [Remedy and validated shape][remedy]. In the lock
   probes, client-reader and referenced-table contention both hit the 5-second
   lock timeout and left the key as it was; the isolation and repeat-run
   results are under [Findings](#findings) and in §3.

3. **Before running the old image**, keep `AGENTCC_MCP_CONNECT_CALLBACK_URL` off
   `/connect/callback/` and require R2 = 0 for the actual effective old URI.
   Do not run `forget_upstream_client` with the app-client callback redirect (`/connect/callback/`) on the old image.
   The FK remedy does not change either old-code behavior (see the first two
   rows of §4).
4. **Roll back the image, not the migration.** A pre-0108 image needs an
   applied-state review before using `hosted_gateway_migrate` phases other than
   `verify-indexes`. Do not reverse 0108 if any `(issuer, redirect_uri)` pair
   collides; even without a collision the reverse loses app ownership and
   metadata digests. On the prior image the `hosted_gateway_migrate` phases
   refused the unknown applied 0108 (§4).

## 6. Pre-reads: P1, P2, R1–R4

Run P1/P2 before applying 0108. P1 must be 0; P2 is informational. Use
`psql -v before_0108=1` for that pass. Run R1–R4 after 0108 and before any image rollback: omit `before_0108` and pass
`-v old_callback=...` with the actual effective old callback URL. Keep only the
counts and catalog names/flags; do not print the callback or row data. R1 > 0
means the FK action can matter now; R2 and R3 must be 0. R4 should show the app
FK's two deferral flags true, action `a` for the first body or `c` for current
or repaired. The seeded fixture reported R1/R2/R3 = 3/0/0 with `a` on AS and `c`
on BS. P1 can be nonzero **after** 0108: after 0108 the seeded fixture
reported P1 = 1 and P2 = 5 on both AS and BS, and before 0108 P1 = 0 and P2 = 2.
The SQL below is the exact pre-read SQL that produced those readings.

```sql
-- psql: set :old_callback to the actual old callback URL (pass -v old_callback=...).
-- Default old URL = BASE_URL (trailing slash removed) + /agentcc/mcp/connect/callback/.
-- P1 and P2 are baseline reads: P1 is required to be zero before 0108.
-- After 0108, P1 can be nonzero because distinct apps may share (issuer, redirect_uri).
SELECT count(*) AS p1_duplicate_issuer_redirect_pairs
FROM (
    SELECT issuer, redirect_uri
    FROM agentcc_mcp_upstream_client
    GROUP BY 1, 2
    HAVING count(*) > 1
) d;
SELECT count(*) AS p2_upstream_clients FROM agentcc_mcp_upstream_client;

-- Before 0108, pass -v before_0108=1 to stop after P2; omit the flag after 0108.
\if :{?before_0108}
\else
SELECT count(*) AS r1_per_app_clients
FROM agentcc_mcp_upstream_client
WHERE app_organization_id IS NOT NULL;

SELECT count(*) AS r2_per_app_clients_at_old_callback
FROM agentcc_mcp_upstream_client
WHERE app_organization_id IS NOT NULL AND redirect_uri = :'old_callback';

SELECT count(*) AS r3_orphaned_per_app_clients
FROM agentcc_mcp_upstream_client c
LEFT JOIN accounts_organization o ON o.id = c.app_organization_id
WHERE c.app_organization_id IS NOT NULL AND o.id IS NULL;

SELECT conname, condeferrable, condeferred, confdeltype
FROM pg_constraint
WHERE conrelid = 'agentcc_mcp_upstream_client'::regclass AND contype = 'f'
ORDER BY conname;
\endif
```

## Findings

**Adversarial refutations and limits first.** The adversarial checks ran
against the two earlier versions of the remedy. After each finding:
**corrected in the final file** (re-proved, see the case table under
[Manual remedy](#manual-remedy)) or **limit** (still true, handled by the
runbook).

- Status of each: wrong schema off `search_path` — **corrected** (stops, exit 3);
  shadow tables earlier on `search_path` — **partly corrected** (the client table,
  `django_migrations` and `accounts_organization` must resolve to one schema,
  otherwise it stops), so keep the runbook's `search_path` line; stale
  REPEATABLE READ waiter — **corrected** (`BEGIN ISOLATION LEVEL READ COMMITTED`;
  one replacement only in the re-run); disabled cascade trigger — **corrected**
  (stops); NOT VALID key — **corrected** (stops); dropped constraint comment —
  **corrected** (kept); `--fake`-recorded 0108 without its column — **corrected** (stops);
  internal trigger names and order with custom triggers — **limit**; past
  refused deletes — **limit** (by design, see below); pre-existing orphan —
  **limit** (validation fails and the swap rolls back, as it should).

- **Wrong schema can give a successful no-op or repair the wrong table.** With
  `public` absent from `search_path`, the tested script skipped the real OLD
  public table. With matching shadow tables first, it repaired only that FK.
- **Under a stale snapshot, concurrent runs can do more than a no-op.** A
  `REPEATABLE READ` waiter also replaced the FK after the first run committed;
  with `READ COMMITTED` the waiter saw `c` and no-oped. Both client-reader and
  referenced-table contention hit the 5-second lock timeout and left the key
  as it was.
- **A `c` catalog action alone does not prove working cascade.** An already
  validated `c` FK with disabled organization-side DELETE trigger passed the
  no-op branch; deleting left an orphan. A pre-existing orphan behind a
  nominally validated `a` FK caused revalidation to fail and rolled back the
  swap.
- **Equal canonical dumps do not mean identical behavior under custom DDL.**
  The remake changes internal trigger names/OIDs. With the same synthetic
  `AFTER DELETE` observer sorted between the two cascade trigger names, dumps
  matched but the observer saw one client on repaired OLD versus zero on
  NEW; both had zero afterward. A renamed FK retained its custom name, and
  replacing an annotated FK lost its custom constraint comment, so those
  drifted dumps did not converge.
- **Repair does not reconcile past data effects.** The same deletes before
  repair (including one transactional delete/reinsert) left five clients on
  OLD versus three on NEW; schema converged afterward, counts did not. A
  fake-applied 0108 had no new column, was skipped by the remedy and passed
  migration check, but an ORM read failed (`42703`). In contrast,
  `--fake-initial` actually ran 0108 because it is not an initial migration.
  A colliding reverse failed
  atomically; a collision-free reverse/re-apply lost app assignments and
  metadata digests.

**Other findings:**

- The organization-side DELETE trigger changed as well as the FK action;
  it is recorded in the catalog diff and test. The initial remedy draft
  wrongly accepted a `NOT VALID` cascade FK as already repaired. The quoted
  version checks validation and single-column shape; the `NOT VALID` probe
  now rejects it without changes. Missing and duplicate FKs were also
  rejected without changes.
- The adjacent suite was **67 passed, 1 failed** (the repository-wide
  `test_repository_has_zero_unclassified_candidates`). It reported 38 schema
  proof SQL sites plus three unrelated sites:
  `futureagi/accounts/migrations/0046_orgapikey_scope.py:49` and `:53`, and `futureagi/model_hub/tests/test_automation_rule_destinations.py:671`. Clean baseline and
  revised-plus-test checkouts reproduced the same three source sites; the
  new SQL and test added no unclassified source sites in that isolated check.
  The two targeted remedy tests passed both before and after the adjacent run.
  The 38 extra sites were the rehearsal's own SQL dumps and probe scripts,
  not product source. A re-run on the final files reported the same three
  unclassified sites (§4).
- **Exposure is still undetermined:** only test uses of OLD were found, but an
  authorized OLD migration path and ad hoc image publication are possible.
  Neither candidate tree nor actual non-test exposure was verified. An
  unrelated numbered 0108 and the four intermediate CASCADE revisions do not
  change which refs carried OLD.

[remedy]: sql/0108_app_organization_fk_cascade.sql
[test]: ../../futureagi/agentcc/tests/test_upstream_client_fk_remedy_0108.py
[registry]: ../../futureagi/accounts/tests/hard_erase_source_sites.py
