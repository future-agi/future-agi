# TH-11282 E6: bundle upload flow

IDs SIM-E2E-051–053 follow the highest existing ID, SIM-E2E-050. The spec uses the real source/bundle upload APIs, ApiClient job creation and StateProbe workspace-scoped Postgres reads. The deterministic authoring fixtures contain contract.json, scenarios/, handlers/, schema.sql and environment-bundle/. Regenerate them with `python3 e2e/fixtures/make-bundle-v2.py`.

The distributed overlay pins ALK_SANDBOX_VERSION=1 to match the synthetic fixture. Mock Daytona now journals both direct and session commands with sandbox and job IDs; GET /journal uses the existing loopback-only published port 28084. It handles the session and upload routes needed to reach gateway dispatch. Its session commands stay pending: it never manufactures a certification result. Commands are not attached to reports because platform exports may contain ephemeral credentials.

## Scope and deviations

The mock cannot execute ALK, so these flows prove dispatch, persisted sanitized bytes and API/UI provenance, **not successful certification or execution**. The UI leg explicitly snapshots the same job's sanitized uploaded archive through the real record_authoring service, following lib/environment-seed.ts's seeding convention. It does not mark the job completed. A real ALK run and post-certification digest preservation remain the live-sandbox gate. The forged-certificate flow verifies the stored upload, not an invented mock certification output.

The minimal archive was expanded with a valid scenario document/index for the version writer and optional metadata.built_at for E7. Two companion fixtures exercise forged certificates and version mismatch. Session routes, the version seed/storage inspector, request-origin inventory and the overlay version pin are the necessary harness additions beyond the original journal-only plan.

No Playwright execution, stack startup, image build, container/volume lifecycle operation, or push was performed. The selected existing image-handoff unit suite invokes Docker buildx's configuration-only print mode; it did not build or start anything. The other selected stack tests use their test doubles. Full live flow and fallibility runs are left to the reviewer.

## Checks

From `e2e/`:

- `yarn install --frozen-lockfile` — passed.
- `yarn tsc --noEmit -p .` — passed.
- `yarn catalog` — passed, IDs collected.
- `node --test scripts/mock-daytona.test.mjs scripts/flow-ids.test.mjs scripts/flow-catalog.test.mjs scripts/backend-request-sites.test.mjs` — 29 passed. The request-boundary test initially rejected the new attached request sites; after explicitly classifying backend uploads and loopback journal reads, it passed.
- `node --test scripts/stack-cost.test.mjs scripts/image-handoff.test.mjs scripts/standalone-sql-bootstrap.test.mjs scripts/metrics-schema-bootstrap.test.mjs` — 22 passed (and the nested image-handoff Python suite: 11 passed).

`git diff --check` passed. No full e2e selftest suite or docs gate was claimed.

## Reviewer command

Use the distributed stack with this branch's backend/frontend images and updated overlay/mock (including worker-reading); the standalone mock profile does not include Daytona. Once that stack is running:

```sh
cd /Users/atharva/FutureAGI/alk-research/worktrees/platform-th-11282/e2e
E2E_STACK=distributed yarn playwright test flows/simulate/bundle-upload.spec.ts --workers=1
```

The positive and forged flows cancel only their own jobs in finally blocks. The artifact/version inspection helper runs inside the selected backend container using the existing simulate-seed container resolver; override SIMULATE_SEED_CONTAINER if attaching to a nonstandard stack.
