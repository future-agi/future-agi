# OpenAPI 3.0 contracts

The complete, checked-in [Swagger 2.0 document](../../api_contracts/openapi/swagger.json) is the input to `api_contracts/openapi/openapi.json`, an OpenAPI 3.0 document that describes the same API. Use the latter with OpenAPI 3.0 tooling. The management UI, Zod and MCP generators still consume Swagger.

`openapi.json` is generated, not committed, and is listed in `.gitignore`. It derives entirely from `swagger.json`, so committing it would make every Swagger change carry a second large generated file and make concurrent contract PRs conflict. Instead, the API Contracts workflow converts the regenerated Swagger on every backend contracts run, compiles a Go client from it and uploads the result as the `openapi-v3` build artifact. Fork PRs convert the committed Swagger in the read-only `fork-openapi` job.

From the repository root, use the Node version in `frontend/.nvmrc`, Yarn Classic and the Go version in [go.mod](go.mod).

```sh
yarn --cwd scripts/openapi-v3 install --frozen-lockfile --ignore-scripts
node scripts/openapi-v3/generate.mjs           # writes api_contracts/openapi/openapi.json
node scripts/openapi-v3/generate.mjs --check   # converts twice, validates, writes nothing
node --test scripts/openapi-v3/generate.test.mjs
bash scripts/openapi-v3/check-go.sh            # needs the generated file
```

Generation validates the document and resolves local references before writing. The output is deterministic: the same Swagger input always produces the same bytes, which `--check` and the tests verify. Repeated identical schemas, parameters and responses use shared, content-named components to keep the document compact. When Swagger repeats an operation ID, the second operation gets an `_alt` suffix and records the original in `x-original-operationId`.

The Go smoke test uses the locked module tools and a temporary directory. The overlay handles Go naming collisions, decimal numbers and a nullable JSON map value. It leaves the generated JSON untouched. Use the supplied configuration and overlay together from this directory when reproducing the build.

## Backend changes

With the full private EE checkout and backend services available, run the root `yarn contracts:generate` and `yarn contracts:check` after installing the dependencies above and in the frontend. The backend runs drf-yasg with the contract settings, then the surface and reference guards, before converting Swagger. Never enable the shrink override to regenerate contracts from an incomplete checkout.

Backend PRs never need to touch `openapi.json`. Only `swagger.json` follows the existing dev drift rules and the post-merge contracts sync.

## Public API compatibility

For dev PRs, API Contracts compares the checked-out commit with its Git merge base on dev. The backend job uses the regenerated contract on the PR merge commit or queue commit. The read-only fork job uses the PR head's committed Swagger. A backend-only change on a fork needs an updated Swagger to be visible to this check.

With the dependencies above installed on Linux x86-64, run from the repository root (substitute your dev remote if needed).

```sh
node scripts/openapi-v3/generate.mjs
bash scripts/openapi-v3/check-changes.sh upstream/dev
```

The script verifies the pinned oasdiff archive, runs the regression tests, converts the base Swagger with the same converter and compares both complete documents. It classifies the changelog by HTTP method and path after reference resolution. Public operations from either revision count, including removed endpoints. Warnings, errors, endpoint removals and optional response property removals block public operations. Other findings appear in the step summary and log. A failed conversion or diff fails the job.

### Refresh the catalogs

MCP comes directly from `futureagi/mcp_server/catalog/tools.yaml`. On SDK or CLI releases, update the SDK commit and CLI package version in `catalog.mjs`, run `node scripts/openapi-v3/catalog.mjs` twice and review the stable diff in `public-operations.json`. This reads the public futureagi-sdk catalog's SDK surface and the published CLI's offline `fagi schema` command tree. Only the refresh needs curl and npm access to those sources. CI uses the checked-in snapshot.

### Approve an intentional break

Before changing the contract, open a separate change to `accepted-changes.json` for code owner review. Copy the exact text after `blocked | ` into `change`. Include the migration decision and review link in `reason`. For example,

```json
[
  {
    "change": "GET /example/ | api-path-removed-without-deprecation | API path removed without deprecation",
    "reason": "All clients migrated to /v2/example/ in #123"
  }
]
```

Only identical entries present at both the merge base and head apply. Remove the entry after the migration lands so a future regression cannot reuse it.
