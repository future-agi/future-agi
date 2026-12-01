# TH-11282 Phase E backend validation

Scope: E1–E5 only, platform branch `feat/TH-11282-bundle-upload`. No push, frontend change, Playwright run, or Docker container/volume lifecycle operation.

## Authoring archive blocker resolved

The reviewer resolved the input-shape blocker: ALK uploads the local authoring tree, containing `contract.json`, `scenarios/`, optional `handlers/` and `schema.sql`, and the locally certified Bundle V2 under `environment-bundle/`. It excludes `runs/`, `generic-harness/` internals, and runtime certificates. The platform requires `contract.json` and `environment-bundle/manifest.json`, validates the bundle subtree's V2 schema, seal, file hashes and sizes, and absence of unlisted files. Archive-wide safe-path and no-symlink checks remain enforced. `runs/` and `generic-harness/`, including empty directory entries, are rejected with `bundle_unexpected_path`; every `runtime-validation.json` is stripped regardless of depth.

Job creation stores the sanitized upload bytes unchanged as `metadata.authoring_object_key`, using the existing authoring-archive consumer. After certification and before the source check, bundle copy, and hosted entrypoint, a new step compares `/work/bundle/manifest.json`'s digest with the server-owned uploaded `metadata.bundle_digest`. A changed, missing, or malformed manifest fails closed with `bundle_changed_by_certification`, written as a non-retryable structured refusal. This prevents a certification rebuild with a different digest from running.

**The design blocker is resolved; a successful live uploaded-authoring run remains unverified.** Tests cover archive admission/storage, byte-preserving job input, sandbox step order, execution of the digest guard, and reconciliation of its typed failure. They do not establish that the deployed ALK version certifies this tree without changing its digest.

The existing guest job model also does not accept source kind `bundle`. The platform now sends `archive` to the guest while retaining `bundle` and its IDs/provenance in the stored platform job. A regression test covers that translation.

Generic credential mounts are tested with the sandbox fake, including binary contents, path mapping and mode 0600. Access from separate guest process identities has not been verified live; mounts retain the controller-private model of existing Google ADC handling.

## Test invocation

Every pytest invocation ran from `futureagi/` with:

```sh
timeout 900 .venv/bin/python -m pytest -q -p no:cacheprovider <files>
```

This Mac lacks `timeout`, so `/tmp/th11282-bin/timeout` provides a Python `subprocess.run(..., timeout=900)` wrapper and its directory is prepended to PATH. After the initial neighboring run failed during unrelated ClickHouse schema setup, subsequent runs also used:

```sh
FI_SKIP_CH25_SCHEMA_APPLY=1 FI_SKIP_CH25_MIGRATION=1 CH_USE_REPLICATED_ENGINES=false
```

The existing ClickHouse service lacks the `tiered` policy and shard macro expected by its migrations. No container configuration was changed. These runs do not validate ClickHouse schema migration behavior.

## Task and neighboring results

Paths below are relative to `futureagi/simulate/tests/`.

| Step | Files / selector | Result |
| --- | --- | --- |
| E1 red | `test_harness_job_serializer.py` | 6 failed, 37 passed |
| E1 green | same | 43 passed |
| E1 neighbors, original environment | `test_harness_provider_modes.py test_hosted_harness_parallelism.py test_required_variable_names.py` | 69 passed, 106 setup errors (ClickHouse migration) |
| E1 neighbors, explicit skips | same | 175 passed |
| E2 red | `test_harness_bundle_upload.py` | 10 failed, 1 passed |
| E2 green | same | 11 passed |
| E2 neighbors | `test_harness_versioning_archives.py test_harness_job_serializer.py test_harness_provider.py` | 143 passed |
| E3 red | `test_harness_bundle_job.py` | 5 failed |
| E3 green | same | 5 passed |
| E3 additional versioned-source regression | same | 1 failed, 5 passed; then 6 passed |
| E3 neighbors | `test_harness_provider.py test_harness_agent_versions.py test_harness_versioning_backfill.py test_hosted_harness_gateway.py test_harness_bundle_upload.py` | 743 passed, 1 existing Python 3.11 scrubber assertion failure |
| E4 red | `test_hosted_harness_gateway.py -k provided_bundle` | 3 failed, 449 deselected |
| E4 green | same | 3 passed, 449 deselected |
| E4 neighbors | `test_hosted_harness_gateway.py test_harness_versioning_assembly.py test_harness_bundle_job.py` | 542 passed |
| E4 guest source compatibility regression | `test_hosted_harness_gateway.py -k uploaded_bundle_guest_source` | 1 failed, 452 deselected |
| E4 final targeted check | `test_hosted_harness_gateway.py -k 'uploaded_bundle_guest_source or provided_bundle'` | 4 passed, 449 deselected |
| E5 red | `test_harness_secret_compare.py test_agent_stored_secrets.py` | 7 failed, 16 passed |
| E5 first green attempt | same | 22 passed, 1 fixture error (missing Workspace.created_by); fixed |
| E5 green | same | 23 passed, then 24 with gateway integration coverage |
| E5 file ownership exploration | `test_agent_stored_secrets.py -k 'generic_file or generic_credential'` | 1 failed, 1 passed, 17 deselected; discarded svc-agent ownership assertion because provider operations run as svc-control |
| E5 alias regression | `test_agent_stored_secrets.py -k non_google` | Initial helper-call fixture error fixed; 2 passed for ordinary aliases; LIVEKIT alias then failed (1 failed, 1 passed); fixed file-vs-provider precedence |
| E5 final task run | `test_harness_secret_compare.py test_agent_stored_secrets.py` | 25 passed |
| E5 neighbors | agent-version/provider/gateway/serializer/bundle/API files below, excluding E5 task files | 742 passed, 1 Python 3.11 scrubber assertion failure; fixed test portability |

Final combined command:

```sh
timeout 900 .venv/bin/python -m pytest -q -p no:cacheprovider \
  simulate/tests/test_harness_agent_versions.py \
  simulate/tests/test_harness_provider.py \
  simulate/tests/test_hosted_harness_gateway.py \
  simulate/tests/test_harness_job_serializer.py \
  simulate/tests/test_harness_bundle_upload.py \
  simulate/tests/test_harness_bundle_job.py \
  simulate/tests/test_agent_versions_api.py \
  simulate/tests/test_harness_secret_compare.py \
  simulate/tests/test_agent_stored_secrets.py
```

**769 passed, 0 failed (71.50 seconds).** The scrubber assertion now inspects nested code-object locals on Python 3.11, preserving the check on Python 3.12 where comprehensions are inlined. Production secret minting was not changed for this portability issue.

## Migrations and contracts

```sh
NO_STARTUP_DB_MUTATIONS=false DJANGO_SETTINGS_MODULE=tfc.settings.test \
  .venv/bin/python manage.py makemigrations simulate
NO_STARTUP_DB_MUTATIONS=false DJANGO_SETTINGS_MODULE=tfc.settings.test \
  .venv/bin/python manage.py makemigrations --check --dry-run
```

Generated `0133_alter_harnessagentversionruntime_source_kind.py`; the final check reports **No changes detected**. The first generation attempt was refused by mutation-free startup; `NO_STARTUP_DB_MUTATIONS=false` is the repository's documented local migration mode.

`./scripts/generate-openapi-schema.sh` was run, but refused surface shrink because this checkout lacks `ee.cloud` (57 routes, 80 operations, 124 definitions absent). Used its underlying generator instead:

```sh
.venv/bin/python manage.py generate_swagger /tmp/th11282-schema-e5.json \
  --format json --overwrite --mock-request --url http://localhost:8000 \
  --settings tfc.settings.openapi --verbosity 0
```

Only generated affected operations/definitions were copied into the committed schema, preserving cloud entries. The full repository OpenAPI drift gate remains unverified with the required EE package. The affected generated fragments match the committed schema.

```sh
DJANGO_SETTINGS_MODULE=tfc.settings.openapi \
  .venv/bin/python ../scripts/generate-mcp-tools.py --check
```

MCP check passed. `git diff --check` passed.

## Deviations and remaining verification

- Used the timeout wrapper and explicit ClickHouse skip flags described above.
- Required explicit `ALK_SANDBOX_VERSION`, returning 503 if absent: template references contain no reliable ALK version. Version mismatch returns 409 with expected/got.
- Generator version is stored in server-owned job metadata; existing `job.bundle_digest` stores the digest. Upload IDs resolve through a tenant/workspace-scoped object-storage index to content-addressed archives.
- Removed uploaded runtime certificates **before** certification, preserving the fresh certificate for execution.
- Translated the source kind for the existing guest job contract. The authoring-archive design resolves the earlier bare-bundle certification blocker; live certification remains unverified.
- E1 caller audit found no internal serializer callers passing the newly reserved keys. `_authoring_archive_for` reads an object key without a tenant check; reservation blocks public submission of that key. No cross-workspace data was accessed, and no external security ticket was filed.
- No ALK imports were added to Django code. Existing guest command strings name ALK modules.
- No full backend suite, live sandbox certification, live multi-user credential mount, or real object-storage upload/download round trip was run. Storage tests use an in-memory fake.
- E6 Playwright and E7 frontend were explicitly excluded.


## Authoring archive follow-up (2026-12-01)

Each implementation item used failing tests before production changes and has its own local commit. The documentation check likewise failed before this update and passed afterward.

| Item | Red | Green |
| --- | --- | --- |
| Upload authoring archive | 12 failed, 9 passed | 21 passed |
| Preserve job authoring bytes | 1 failed, 5 passed | 6 passed |
| Post-certification digest guard | 6 failed, 2 passed | 18 passed, including refusal reconciliation |

Follow-up tests run directly from `futureagi/` using `.venv/bin/python -m pytest -q -p no:cacheprovider`, with the existing ClickHouse skip flags above and no timeout wrapper. No Docker containers or volumes were touched, and no commits were pushed.

Remaining live checks: real object-storage round trip; ALK upload through sandbox certification and execution with the same digest; certification mutation producing the typed job failure; multi-user credential mounts; E6 Playwright and E7 frontend. The full backend suite and full OpenAPI drift gate with the EE package remain unverified.

Final follow-up regression command:

```sh
FI_SKIP_CH25_SCHEMA_APPLY=1 FI_SKIP_CH25_MIGRATION=1 CH_USE_REPLICATED_ENGINES=false \
  .venv/bin/python -m pytest -q -p no:cacheprovider \
  simulate/tests/test_hosted_harness_gateway.py \
  simulate/tests/test_harness_job_serializer.py \
  simulate/tests/test_harness_bundle_upload.py \
  simulate/tests/test_harness_bundle_job.py
```

**529 passed, 0 failed (37.56 seconds):** gateway 459, serializer 43, upload 21, bundle-job 6. `git diff --check` passed. Documentation assertions for the resolved blocker, digest-failure code, and remaining live verification passed.
