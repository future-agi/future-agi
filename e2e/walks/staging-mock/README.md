# Staging mock connectors: the walk

A real-user walk of the two staging mock apps (`staging-mock-key`, `staging-mock-oauth`; see
`agentcc-gateway/docs/staging-mock-connectors.md`) on a Standalone stack that looks like staging
for them: the flag is set, the staging catalog is mounted in the gateway and Django, and the mock is
reached the way staging's ingress will serve it, through a TLS proxy that maps only
`/_mock-connectors/*` and the two path-inserted well-known documents to the mock service (plain HTTP).
It is a walk, not a catalogue flow: it is outside the main Playwright config.

```bash
export PATH=/tmp/node22/bin:$PATH             # Node >= 22.18, Go on PATH for the catalog build
cd <repo>
E2E_STACK=standalone bin/e2e build standalone # the app image at this checkout
E2E_STACK=standalone bin/e2e build mcpmock    # the mock image (staging mode is in it)

# the staging catalog, into the profile's own mount (e2e/.mcp/catalog), then the proxy's TLS
MOCK_BASE_URL=https://mcp.e2e-public.test:8443/_mock-connectors OUT_DIR=$PWD/e2e/.mcp \
  scripts/connector-catalog/build-staging-mock.sh
export WALK_TLS_DIR=$(e2e/walks/staging-mock/gen-cert.sh)   # also writes e2e/.mcp/ca.pem

# the walk overlay is added to every compose call of bin/e2e by a PATH shim
export STAGING_MOCK_OVERLAY=$PWD/e2e/walks/staging-mock/docker-compose.staging-mock.yml
export PATH=$PWD/e2e/walks/staging-mock/shim:$PATH
export WALK_ALLOW_TEST_CONNECTORS=1           # empty to start the stack with the flag unset
bash e2e/stack/with-mcp-subfeatures.sh connectors-browse bin/e2e up

(cd e2e && PLAYWRIGHT_BROWSERS_PATH=... bash ../e2e/stack/with-mcp-subfeatures.sh connectors-browse \
  yarn playwright test --config playwright.staging-mock-walk.config.ts)
```

Shots land in `docs/ux/staging-mock-walk/` (`WALK_SHOTS_DIR` to change), `steps.jsonl` records each
step's PASS or FAIL as it happened.

`staging-mock-saved.spec.ts` checks a saved server after the flag is turned off: run it with
`WALK_PHASE=on` on the stack above, then restart with `WALK_ALLOW_TEST_CONNECTORS=` (empty) and a
`e2e/.mcp/catalog` that holds only the real/e2e apps (the bundle in `e2e/.mcp/catalog/dist/catalog.json`
stays the staging one), and run it with `WALK_PHASE=off`.
