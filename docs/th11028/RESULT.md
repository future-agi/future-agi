# TH-11028 result: the API-secret pepper refuses an implicit local fallback

- Branch `fa/th11028-pepper`, from `fa/final13-1057` = `abe4cfdc0d09f2b0d3bf3b53fc743c30cf27d1bc` (bundles fa-final10 → 11 → 12 → 13 from `/srv/fleet/inputs/o0027pep/`, SHA256SUMS verified).
- Commits are nik13 <oss@futureagi.com> as author and committer, with no trailers. Each was pushed as soon as it was made, and nothing was force-pushed.

## Findings (step 1)

`docs/th11028/FINDINGS.md`. When the process environment leaves `ENV_TYPE` unset, **both** `tfc.settings.settings` and `tfc.settings.test` give `settings.ENV_TYPE == 'local'`. Set explicitly, the value passes through lower-cased (`local`, `test`, `production`, `''`). Neither module sets a value of its own. The settings-level guard (`[FATAL] FI_API_SECRET_PEPPER is unset ...`) also counts an unset `ENV_TYPE` as local.

## The rule (step 3)

The rule is in `futureagi/accounts/api_secrets.py`, `_explicit_local_env()`, and is named in its docstring. With no `FI_API_SECRET_PEPPER` configured, the pepper is derived from `SECRET_KEY` only when both of these hold:

- the **process environment** sets `ENV_TYPE` to `local` or `test` (case and surrounding spaces ignored);
- `settings.ENV_TYPE` is also `local` or `test`.

`settings.ENV_TYPE` alone never counts, because settings fill in `"local"`. Otherwise `ApiSecretConfigError` is raised with this message, which quotes no value:

> FI_API_SECRET_PEPPER is required unless the environment sets ENV_TYPE to local or test: API secrets are stored as a keyed hash under it. To fix, set FI_API_SECRET_PEPPER (production) or ENV_TYPE=local/test (development).

The `lru_cache` key is now `explicit_local` rather than the `ENV_TYPE` string. A configured pepper (32+ characters) is used unchanged whatever `ENV_TYPE` says, and retired peppers are unchanged. Migration 0027 is **not** edited: the update-safety checker refuses a changed existing migration. It refuses through `backfill_secret_hashes`, at the first row, before any write.

## Tests added (step 2, RED then GREEN)

`futureagi/accounts/tests/test_api_secret_explicit_env.py` has 24 tests:

- **Refused when ENV_TYPE comes only from settings.** Settings `local`, `test` or `LOCAL` with nothing in the environment: `peppers`, `hash_secret`, `verify_secret` and `seal` all refuse.
- **Refused with no ENV_TYPE at all.** `settings.ENV_TYPE` is deleted, which exercises the module's own fallback.
- **Refused when the environment says something else.** Environment values `''`, `' '`, `production` and `staging`.
- **Refused for production settings even with `ENV_TYPE=local` in the environment.**
- **Every refusal message** names `FI_API_SECRET_PEPPER` and `ENV_TYPE`, contains the fix sentence, and does not contain `SECRET_KEY`, the derived pepper, its id, or a configured pepper.
- **Unchanged with an explicit environment value.** `local`, `test`, `Local`, `TEST` and `' local '` derive exactly `local_pepper_from_secret_key(SECRET_KEY)`.
- **A configured pepper wins over every `ENV_TYPE` combination**, and a short pepper is still refused.
- **Migration 0027 without an explicit `ENV_TYPE` refuses before writing.** It stays unapplied, every row keeps its plaintext, and the error quotes no seeded secret. With `ENV_TYPE=local` in the environment it seals as before, and every stored hash verifies.
- **A subprocess that loads the real `tfc.settings.settings`**, with `ENV_TYPE`, `FI_API_SECRET_PEPPER` and `SECRET_KEY` removed, prints `REFUSED` and names both settings. It skips only if a `.env` file supplies one of them, and it did not skip here.

Changes to existing tests:

- `test_api_secret_hashing.py::TestStorage::test_golden_vector_matches_fi_collector` now sets `ENV_TYPE=local` in the environment for the local vector. Nothing else in the accounts suite needs the derive path: the test settings configure a pepper, which was checked at runtime without printing it.
- `deploy/tests/test_api_secret_pepper_compose.py`: the model of Django's pepper follows the new rule, and one new test was added (see step 4).

RED at `abe4cfdc` with the new file, own Postgres server (slot 9): 24 tests, **11 failed / 13 passed**. Each failure is the expected one: `DID NOT RAISE ApiSecretConfigError` ×9 (migration included), the old message lacks `ENV_TYPE` ×1, and the child process prints `DERIVED` ×1. At `8b9199e8` and at the tip: 24/24 passed.

## Standalone and self-host check (step 4)

- **Full Standalone start: NOT RUN, NEEDS-HOST-SETTING.**
  - A sub-agent cloned the tip and stopped before `./bin/install` ran.
  - The default Standalone stack runs the code executor under the enforcing AppArmor profile `deploy/apparmor/fa-code-executor`. That profile is not loaded on this VM: two unprivileged `docker run` probes with it exited 127 ("could not apply the AppArmor profile").
  - Loading it means changing host AppArmor, which fleet VMs forbid.
- **What was checked instead: the Standalone compose as rendered**, by `deploy/tests/test_api_secret_pepper_compose.py` (`docker compose config` inside the test; I did not open the compose files).
  - Standalone's `app` service always has a pepper: the published default, or the operator's.
  - With the published default, settings accept it only under a local or test `ENV_TYPE`.
  - So the derive path is never used there, and **Standalone is unaffected by this change**. The test passes at both arms with the same result.
  - `./bin/install` and `bin/update apply` generate a real pepper. Helm generates one into its Secret. `./bin/dev` installs through `./bin/install --from-source`.
- **What did rely on the implicit fallback:** the backend-source development compose, `futureagi/docker-compose.yml` + `futureagi/docker-compose.harness.yml`, with an empty `futureagi/.env`.
  - Its Django services render with neither `ENV_TYPE` nor a pepper.
  - Before: they derived the pepper from the default `SECRET_KEY`, matching their collector.
  - Now: their API-key requests and migration 0027 refuse with the message above. Their collector still derives a pepper (see known limits).
  - The fix uses no compose, env or values file. **A developer adds `ENV_TYPE=local` to `futureagi/.env`**, which is documented in `CHANGELOG.md`.
  - `test_backend_source_compose_collector_follows_the_backend_env_file` now checks that `.env` = `ENV_TYPE=local` derives one shared pepper. The new `test_backend_source_compose_without_env_type_or_pepper_refuses_api_secrets` pins the refusal.
  - If the owner wants that stack to keep working with an empty `.env`, the change belongs in **NEEDS-OWNER-FILE: `futureagi/docker-compose.yml`**: give its Django services `ENV_TYPE: ${ENV_TYPE:-local}`, as the root compose does.
- **What a self-hoster must now set.** Anything started with neither `FI_API_SECRET_PEPPER` nor an `ENV_TYPE` in its environment now refuses API-key work instead of silently using a derived pepper. That includes hand-made containers and migrate jobs. Set one of:
  - `FI_API_SECRET_PEPPER` (production; the same value on the backend and fi-collector), or
  - `ENV_TYPE=local` / `ENV_TYPE=test` (development).
  - Installs made by `./bin/install`, Helm, the Standalone and Distributed compose files and `./bin/dev` need no change.
- **Docs:** `deploy/env-reference.toml` (the `FI_API_SECRET_PEPPER` and `ENV_TYPE` rows) and an Unreleased `CHANGELOG.md` entry.
  - `scripts/env_reference.py --check`: exit 0, 283 variables, 0 undocumented.
  - `--render-md`: exit 0.
  - `futureagi/tests/test_env_reference.py`: 40/40 passed at the tip.
  - `deploy/tests/test_update_pepper_step.py`: OK; it pins the `bin/update apply` / `automatic updates` wording, which is kept.

`deploy/tests/test_api_secret_pepper_compose.py` (unittest, host Python, `docker compose config`):

| arm      | tests | failures                                     |
| -------- | ----- | -------------------------------------------- |
| abe4cfdc | 5     | 1–3 over 7 runs                              |
| tip      | 6     | 1 in each of the last 3 runs; 1–3 over all 5 |

- The failure on both arms is `test_distributed_stacks_share_one_pepper` (stack=production): the production overlay needs `FI_COLLECTOR_MEDIA_SECRET`, which the test's `PRODUCTION_ENV` doesn't supply.
- `test_production_refuses_to_render_without_a_pepper` fails intermittently on **both** arms (0–2 subtests from run to run). Compose reports either the `FI_COLLECTOR_MEDIA_SECRET` or the `FI_API_SECRET_PEPPER` interpolation error first.
- **NEW failures: none.** The tip's failing tests are exactly the base's.

## Proof: futureagi/accounts pytest, one file per run (step 5)

- Base arm `abe4cfdc`: 234 test files. Tip arm: 235 (the new file added).
- Every run was its own pytest process, 600 s cap, 9 slots on 8 CPUs (load about 11). The per-file table, with total/passed/failed/skipped per arm, is in `docs/th11028/PERFILE.md`.

| suite                                | files in set | abe4cfdc                                                                                                                                 | tip                                                                                                                                     | NEW failures |
| ------------------------------------ | ------------ | ---------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- | ------------ |
| accounts, files run on **both** arms | 78           | 1481/1463/16/0                                                                                                                           | 1481/1463/16/0                                                                                                                          | **none**     |
| accounts, every file run on the arm  | 234 / 235    | `base {'files': 234, 'run': 109, 'total': 1971, 'passed': 1948, 'failed': 21, 'skipped': 0, 'timeout': 3, 'loadfail': 0, 'notrun': 125}` | `tip {'files': 235, 'run': 111, 'total': 2011, 'passed': 1989, 'failed': 18, 'skipped': 2, 'timeout': 2, 'loadfail': 0, 'notrun': 124}` | **none**     |

How to read the counts:

- Counts are total/passed/failed (errors included)/skipped.
- In the second row, "run" counts files with a result. "notrun" counts files the 120-minute window did not reach (known limit 1).
- Timed-out files count as FAIL, never as "NEW 0".

Results:

- **The 78 files run on both arms give identical counts** and fail the same test ids on each arm.
  - No file has 0 tests or a load or collect error.
  - No total drifts more than 10% below base.
- **Timeouts on both arms:** `test_api_secret_migration_locks.py` and `test_demo_seed_recovery.py` (FAIL on both). `test_retirement_upgrade.py` timed out at base and was not reached at the tip.
- **Pre-existing failures on both arms**, the same ids, not touched by this change: `test_api_secret_system_keys.py::test_a_copy_no_key_opens_is_reported_and_never_presented_half` (KeyError `api_key`), `test_e2e_multi_org_lifecycle.py`, `test_invitation_key_auth.py`, `test_offboarding_cross_org.py`, `test_offboarding_sibling_routes.py`, `test_personal_keys.py`.
- **Files touching API keys, secrets or `ENV_TYPE`: 81.** 57 ran on both arms. Each of the rest ran on one arm or neither (see PERFILE.md).
- **New file** `test_api_secret_explicit_env.py`: tip 24/24 passed. At base, with the file copied onto `abe4cfdc`: 24 tests, 11 failed (the RED evidence above).

## gitleaks

- gitleaks 8.30.1: the release checksum verified OK.
- Run config-free on a bare clone (so the tracked `.gitleaks.toml` is not picked up) over `abe4cfdc..` the tip:
  - first scan, up to `287120f5`: 6 commits, **no leaks**;
  - a second scan after this document's commit is reported in the board RESULT.
- Identity: every commit in the range is nik13 <oss@futureagi.com> as author and committer, and 0 carry a trailer.

## Known limits

1. **Full accounts suite incomplete at both arms (time limit).** The table above lists every file. "NOT RUN" marks a file the 120-minute window did not reach.
   - The files touching API keys, secrets or `ENV_TYPE` (`git grep -lE 'api_secrets|api_key_lookup|OrgApiKey|ENV_TYPE|secret_key|SECRET_PEPPER|api_key'`) ran first on both arms.
   - Next step: run each NOT RUN file in its own process on both arms. Use one Postgres server per slot: `tfc.settings.test` uses one fixed test-database name, so slots that share a server corrupt each other's migration state. Command: `docker run --rm --network host -v <worktree>:/app -w /app/futureagi -e DJANGO_SETTINGS_MODULE=tfc.settings.test -e DATABASE_URL=postgres://test_user:test_password@localhost:<slot port>/test_tfc -e PG_PORT=<slot port> ... python -m pytest --reuse-db --import-mode=importlib <file>`, with the remaining `bin/test` variables.
2. **Full Standalone start: NEEDS-HOST-SETTING.** It needs the `fa-code-executor` AppArmor profile loaded on the host. Next step: on a host with `deploy/apparmor/fa-code-executor` loaded, run `./bin/install`, create a personal API key, and authenticate one request with it.
3. **NEEDS-OWNER-FILE `futureagi/docker-compose.yml`, optional.** Only if the owner wants the backend-source dev stack to keep working with an empty `futureagi/.env`: give its Django services `ENV_TYPE: ${ENV_TYPE:-local}`. Until then the documented fix is `ENV_TYPE=local` in `futureagi/.env`.
4. **The settings-level guard counts an unset `ENV_TYPE` as local** (`[FATAL] FI_API_SECRET_PEPPER is unset ...`, in `futureagi/tfc/settings/`, which this task may not open). A process without `ENV_TYPE` therefore still starts, and the refusal comes at the first API-key operation or in migration 0027. Next step, for an owner with settings access: give that guard the same explicit-environment rule.
5. **fi-collector parity, not changed here (Go, out of scope).** `fi-collector/pkg/auth/secrethash.go` still treats an unset or empty `ENV_TYPE` as local and derives a pepper from `SECRET_KEY`.
   - The collector only verifies, so it cannot seal keys under a wrong pepper.
   - But a collector that has neither `ENV_TYPE` nor a pepper now resolves a different pepper from a Django that refuses. Its `ResolveSecretPeppers` doc comment ("applies Django's rule ... unset means local") is now inaccurate.
   - Next step: the same explicit rule in Go, plus parity cases for unset, empty and whitespace `ENV_TYPE`. The Go golden test passes an empty `ENV_TYPE` to get derivation.
6. **The Fernet fallback (`INTEGRATION_ENCRYPTION_KEY`) keeps the implicit-local rule (pre-existing, out of scope).**
   - `_fernet()` still writes new system and ingest ciphertexts under a key derived from `SECRET_KEY` when `ENV_TYPE` is unset.
   - Those copies remain readable, because `_decryption_keys` always includes the derived key, and `manage.py api_secrets backfill` moves them under the configured key. So this is not the outage class TH-11028 fixes.
   - Next step: use `_explicit_local_env()` in `_fernet()` too, with a migration test (pepper set, neither `ENV_TYPE` nor key set).
7. **Message wording.** The error suggests `ENV_TYPE=local/test`, as the spec words it. A reviewer noted that pasted literally, that is not a valid value. The CHANGELOG spells it out as `ENV_TYPE=local`/`ENV_TYPE=test`.

## Verification notes

- One review workflow ran on `8b9199e8`, with three sub-agents: the Standalone check, an adversarial review of the fix and tests, and a docs sweep.
  - The reviewer re-ran the resolver cases in isolation at both arms: base derives where it should refuse, and the tip refuses.
  - It confirmed that no Django caller builds a `Pepper` itself or calls the derivation helper directly, that the message interpolates no value, and that the cache cannot carry a derived pepper across an environment change.
  - Its two major findings are known limits 5 and 6. The docs findings that were actively wrong were fixed (env-reference, CHANGELOG). The migration docstring was left alone on purpose.
- Test environment:
  - backend image `futureagi/future-agi-base:v1.0.6` + `requirements.txt` + the root Dockerfile's pins + pytest;
  - one PostgreSQL 16 server per slot (9 slots), each restored from one migrated test database (992 migrations) and restored again after any failing file;
  - Redis 7 (one DB index per slot), ClickHouse 25.3 with `.ci/clickhouse-storage-policy.xml`, and moto for S3;
  - one pytest process per file, 600 s cap.
- An earlier attempt ran every slot against one shared test database. Its results were discarded and are not in this table.
- Two non-test modules that a too-broad glob picked up, `accounts/tests/omega_session_test_settings.py` and `omega_session_test_urls.py`, were passed to pytest (rc=5, nothing collected; neither was opened). They are excluded from the counts, because pytest's `python_files = test_*.py` never collects them.
- Disclosure: one `git grep` for `ENV_TYPE` had a pathspec that failed to exclude the two root compose files. Its output showed one line from each: the `ENV_TYPE` default in `docker-compose.yml` and in `docker-compose.distributed.yml`. Nothing else in a compose file was read, and the conclusions above rest on the rendered-compose test, not on those lines.
