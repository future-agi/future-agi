# OpenAPI 3.0 contracts

The complete, checked-in [Swagger 2.0 document](../../api_contracts/openapi/swagger.json) is the input to [openapi.json](../../api_contracts/openapi/openapi.json). Both describe the same API. Use the latter with OpenAPI 3.0 tooling. The management UI, Zod and MCP generators still consume Swagger.

From the repository root, use the Node version in `frontend/.nvmrc`, Yarn Classic and the Go version in [go.mod](go.mod).

```sh
yarn --cwd scripts/openapi-v3 install --frozen-lockfile --ignore-scripts
node scripts/openapi-v3/generate.mjs
node scripts/openapi-v3/generate.mjs --check
node --test scripts/openapi-v3/generate.test.mjs
bash scripts/openapi-v3/check-go.sh
```

Generation validates the document and resolves local references before writing. The check compares bytes without writing. Repeated identical schemas, parameters and responses use shared components to keep the JSON under the repository file limit. When Swagger repeats an operation ID, the second operation gets an `_alt` suffix and records the original in `x-original-operationId`.

The Go smoke test uses the locked module tools and a temporary directory. The overlay handles Go naming collisions, decimal numbers and a nullable JSON map value. It leaves the published JSON untouched. Use the supplied configuration and overlay together from this directory when reproducing the build.

## Backend changes

With the full private EE checkout and backend services available, run the root `yarn contracts:generate` and `yarn contracts:check` after installing the dependencies above and in the frontend. The backend runs drf-yasg with the contract settings, then the surface and reference guards, before converting Swagger. Never enable the shrink override to regenerate contracts from an incomplete checkout.

Fork checks use the committed Swagger document. Internal CI also regenerates Swagger, converts the result and compiles a client. Existing dev drift rules apply to both files. The post-merge sync and regeneration patch include both.
