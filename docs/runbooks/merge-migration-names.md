# Merge Migration Names

Django records every applied migration by `(app, name)` in `django_migrations`.
Once a database has applied a migration, its file name is part of that
database's history. Renaming the file does not rename the row.

## Do Not Rename Applied Migrations

Renaming an applied migration breaks every database that already ran it:

- `bootstrap_install` refuses to run `migrate` when `django_migrations` holds a
  name it cannot find on disk (`ensure_known_migrations` in
  `futureagi/tfc/management/commands/bootstrap_install.py`). The only override
  is `FI_ALLOW_UNKNOWN_MIGRATIONS=true`.
- Even with that override, Django's consistent-history check fails when an
  applied migration now depends on a renamed parent that is recorded as
  unapplied.

A rename is only safe with a `replaces` entry on the new file or a matching
`KNOWN_RENAMES` entry plus a `django_migrations` row rewrite. For a name that is
only cosmetic, that cost and risk is not worth it. Leave the file as it is.

## Frozen Names

The merge migrations below have names that describe how a branch was assembled,
not what they merge. Each one is an empty merge (`operations = []`). They are
already applied on existing databases, so they keep their names. Do not rename
them, and do not copy their naming style.

| App       | Migration                           |
| --------- | ----------------------------------- |
| accounts  | `0046_merge_round2_accounts_leaves` |
| accounts  | `0048_merge_r8_accounts`            |
| accounts  | `0050_merge_r13_accounts`           |
| agentcc   | `0040_merge_round2_prism_leaves`    |
| agentcc   | `0041_merge_r5_prism`               |
| agentcc   | `0044_merge_r12_prism`              |
| agentcc   | `0045_merge_r13_prism`              |
| agentcc   | `0046_merge_r14_prism`              |
| ee/usage  | `0034_merge_c26_dev_candidate`      |
| model_hub | `0138_merge_r3_pr10439`             |
| model_hub | `0139_merge_r5_model_hub`           |
| model_hub | `0140_merge_r9_model_hub`           |
| model_hub | `0141_merge_r10_model_hub`          |
| simulate  | `0193_merge_r13_simulate`           |
| simulate  | `0194_merge_r14_simulate`           |
| tracer    | `0160_merge_r7_tracer`              |
| tracer    | `0161_merge_r7_tracer`              |
| tracer    | `0162_merge_r9_tracer`              |
| tracer    | `0165_merge_r8_tracer`              |
| tracer    | `0166_merge_r9_tracer`              |
| tracer    | `0167_merge_r12_tracer`             |

## Naming New Merge Migrations

When two branches leave an app with more than one migration leaf, create the
merge with an explicit name that describes the leaves it joins:

```bash
cd futureagi
NO_STARTUP_DB_MUTATIONS=false python manage.py makemigrations <app> --merge --name merge_<leaf_a>_and_<leaf_b>
```

Use short forms of the two leaf names, for example
`merge_0045_interactive_auth_and_orgapikey_seal`. Do not put batch, round,
branch, lane or PR labels in a migration name. Pick the name before the
migration lands on `dev`, because that is the last point where it can still
change without touching any database.
