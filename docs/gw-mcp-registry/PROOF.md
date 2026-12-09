# Gateway MCP registry: proof

Base F10 `5b5eeb7725af90117ea67b740633e98dbeb46fb3`, code tip `42489bfad03885af6cd36e11bbe66aed22334f09` (branch fa/gw-mcp-registry). Every file in the diff was the same at both arms' runs except this PROOF/PERFILE pair.

## Endpoints

| Method | Path | Roles |
|---|---|---|
| GET | /agentcc/mcp-registry/ | any member of the request's organization; Owner/Admin see the org's entries in every status, members only approved ones; approved mirror (FutureAGI/official, organization NULL) entries for everyone |
| POST | /agentcc/mcp-registry/ | Owner/Admin (IsOrgGatewayAdmin); member 403; duplicate live name+version 409 `mcp_registry_entry_exists`; a removed entry with the same key is revived (201) |
| GET | /agentcc/mcp-registry/{entry_id}/ | same visibility as the list; anything else 404 |
| PATCH | /agentcc/mcp-registry/{entry_id}/ | Owner/Admin, org entries only; mirror 403 `mcp_registry_entry_read_only`; other org / hidden 404; key clash 409 |
| DELETE | /agentcc/mcp-registry/{entry_id}/ | Owner/Admin, org entries only; soft delete (deleted=True, row kept); mirror 403 |

Validation errors are a typed 400 (fixed message, code `invalid`, field names in `details`). No migration (makemigrations --check clean). The API stores entries only; it never calls the gateway or the remote URL.

## Suites (total/passed/failed/skipped)

| Suite | Base 5b5eeb77 | Tip | NEW failures |
|---|---|---|---|
| pytest futureagi/agentcc (full, 561 files, xdist, JUnit per file) | 14128/14031/31/66 | 14162/14065/31/66 | 0 |
| vitest src/sections/gateway/mcp (incl. registry), gateway/shell, src/utils, src/api/contracts (288 files) | 3804/3777/25/2 | 3871/3845/24/2 | 0 |
| pytest model_hub/tests/test_dsx_contract_parity.py (touched) | 604/596/0/8 | 608/600/0/8 | 0 |
| node --test frontend/scripts/openapi-typescript.test.mjs + generate-openapi-contract.test.mjs (generator touched) | 13/13/0/0 | 13/13/0/0 | 0 |

No 0-test file, no collection error at either arm, no file drifting more than 10% below base. Per-file tables: PERFILE.md. The 31 pytest failures and the vitest failures (16 of them gateway/shell/__tests__/GatewayRail.test.jsx) are the same ids at both arms.

## Static
- yarn contracts:check passes (989/989 apiPath calls backed by Swagger); the swagger diff is the registry paths and definitions only.
- ruff check + ruff format --check clean on the changed Python; eslint and the design-system eslint config clean on the changed frontend files.
- e2e: GW-E2E-043 (e2e/flows/gateway/mcp/registry.spec.ts) typechecks, collects, catalog regenerated and catalog:check passes; flow coverage node tests 124 passed.
- gitleaks 8.21.2 config-free (bare clone, default rules) over 5b5eeb77..tip: no leaks.

## Known limits
- The e2e flow was not run: it needs the checkout-built Standalone MCP stack (next step: `E2E_STACK=standalone E2E_GATEWAY_PROFILE=mcp DOCKER_CONTEXT=default bin/e2e test flows/gateway/mcp/registry.spec.ts`).
- The Python env was synced without the `ml` extra (hdbscan needs gcc, absent on this VM); identical at both arms; no collection error resulted.
- Screenshots show the MCP page's "Gateway unreachable" banner because the Go gateway was not running; the Registry tab itself talks to the real Django API.
- The list API pages by page/limit only; search and filters in the UI apply to the loaded page, which the UI states when there is more than one page.
