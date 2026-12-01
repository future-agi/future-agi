# TH-11282 API contract validation

Validated on 2026-12-01 in `feat/TH-11282-bundle-upload`. No Docker operations or push.

## Changes

- Bundle upload and secret-file upload declare multipart request serializers with `validated_request`, typed responses, and unknown-field rejection.
- Secret compare uses its validated request and a response serializer restricted to `new`, `unchanged`, and `different`. Secret values remain write-only and are never returned.
- Jobs create already declares `HarnessJobCreateSerializer` and strict unknown-field rejection. Its source serializer includes bundle/archive artifact IDs. Versions already declares `HarnessVersionsSerializer`, including source kind, bundle digest, and build timestamp. Their generated fragments were checked against fresh output.
- Generated Swagger fragments and frontend contracts were refreshed. Runtime doc-only input contract debt is now zero.

## Backend commands and results

Run from `futureagi/`:

```sh
.venv/bin/python -m pytest -q -p no:cacheprovider \
  simulate/tests/test_harness_upload_contracts.py tfc/tests/test_api_contracts.py
```

Tests-first result before implementation: **6 failed, 30 passed**, reproducing missing runtime contracts and unknown-field acceptance.

```sh
.venv/bin/python -m pytest -q -p no:cacheprovider \
  simulate/tests/test_harness_upload_contracts.py tfc/tests/test_api_contracts.py \
  simulate/tests/test_harness_secret_compare.py simulate/tests/test_harness_bundle_upload.py \
  simulate/tests/test_harness_bundle_job.py simulate/tests/test_harness_job_serializer.py \
  simulate/tests/test_harness_provider.py simulate/tests/test_harness_staged_file_workspace.py \
  simulate/tests/test_harness_versioning_api.py simulate/tests/test_harness_read_dto.py
```

Result: **251 passed**. The shared test setup logged a CH25 schema-apply warning; no test failed.

After adding generated-schema/response regression assertions and removing redundant input checks:

```sh
.venv/bin/python -m pytest -q -p no:cacheprovider \
  simulate/tests/test_harness_upload_contracts.py simulate/tests/test_harness_secret_compare.py \
  simulate/tests/test_harness_bundle_upload.py simulate/tests/test_harness_staged_file_workspace.py \
  simulate/tests/test_simulate_api_contract_debt.py
```

Result: **44 passed, 5 fixture errors**. PostgreSQL returned `psycopg.errors.DiskFull: could not extend file ... No space left on device` for the five secret-compare fixtures. All five passed in the earlier full run. Services were left untouched.

```sh
.venv/bin/python -m pytest -q -p no:cacheprovider \
  simulate/tests/test_harness_upload_contracts.py -k 'not reject_unknown_fields'
```

Final metadata, generated-schema, and response-validation assertions: **6 passed, 3 deselected**.

## Generation and remaining limitation

```sh
TMPDIR=/tmp/th11282-openapi-run UV_NO_SYNC=true yarn contracts:check
```

The root command runs `scripts/generate-openapi-schema.sh` but stops at its surface-shrink guard: local output lacks **57 paths, 80 operations, and 124 definitions** from Enterprise. `futureagi/ee/cloud` and `EE_REPO_READ_TOKEN` are absent. The CI private EE checkout and full-schema byte-for-byte drift check cannot be verified here. The shrink guard was not bypassed.

The initial plain `yarn contracts:check` stalled during uv dependency setup and was interrupted; `UV_NO_SYNC=true` uses the existing backend venv. A dedicated existing TMPDIR avoids macOS mktemp's literal suffix filename collision during concurrent attempts.

Generated local schema with the script's underlying command:

```sh
cd futureagi
.venv/bin/python manage.py generate_swagger /tmp/th11282-schema.json \
  --format json --overwrite --mock-request --url http://localhost:8000 \
  --settings tfc.settings.openapi --verbosity 0
```

Copied the five affected paths and their transitive generated definitions into the full schema, preserving unavailable Enterprise entries. Restored the TH-11282 paths/definitions to their generated positions. All available path and definition contents match local generated output; full Enterprise ordering remains unverified.

From the repository root:

```sh
yarn --cwd frontend contracts:generate
yarn gateway-contracts:check
yarn --cwd frontend test:contracts-codegen
yarn --cwd frontend contracts:check
```

Generation, gateway check, and **the complete frontend `contracts:check` passed** (including client regeneration drift, runtime debt, endpoint registry, and surface usage). Codegen tests: **10 passed**.

Frontend CI test command (Node 25 locally; CI uses Node 22):

```sh
NODE_OPTIONS=--no-experimental-webstorage yarn --cwd frontend test:run \
  src/api/contracts/__tests__/openapi-contract.test.js \
  src/api/contracts/__tests__/filter-contract.test.js \
  src/api/contracts/__tests__/api-surface.test.js \
  src/utils/__tests__/axios.test.js \
  src/api/annotation-queues/__tests__/annotation-queues.test.js \
  src/api/scores/__tests__/scores.test.js \
  src/sections/projects/LLMTracing/__tests__/TraceFilterPanel.test.jsx
```

The six contract/API files passed independently: **307 passed**. The combined Node 25 run exited 1 without a final filter-panel result. The final run using `/usr/local/bin/node` v22.16.0 and `node_modules/vitest/vitest.mjs run` with the same seven files completed successfully: **551 passed across 7 files**, including all 244 filter-panel tests (129.87 seconds overall).

Node's experimental web storage was disabled after the initial run hit `localStorage.setItem/removeItem is not a function`. Tests were rerun after generation finished, since Orval temporarily removes generated files during regeneration.

## Self-review

Ruff check/format and `git diff --check` pass for the touched Python files. The E2E coverage classifier passes with the branch's existing `SIM-E2E-051`, `SIM-E2E-052`, and `SIM-E2E-053` flows (`E2E: new`); Playwright was not run for this contract-only follow-up. No additional implementation findings.
