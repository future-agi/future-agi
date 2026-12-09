# OME-386 fold on F42: proof

- **Branch:** fa/f43-o386, started at the fold input 704b0ab0 (a two-parent merge of F42 eb4ed27c and fa/ome386-options 4d9ab6fc, with conflict markers in services/omega-gateway/src/server.mjs). There was no earlier-run branch on origin.
- **Behaviour:** a CORS preflight (OPTIONS) on a path the live route manifest refuses now answers the 403 `route_not_allowed` that GET gets there, with no exchange call and no upstream call. A preflight on an admitted path still answers the same 204. At F42 every preflight answered 204.

## Commits

1. 75a8f550: resolve the OME-386 fold onto F42 with the live route manifest.
   - server.mjs keeps F42's manifest-source and route-policy imports and imports `decideIdentity`, `decidePreflight` and `decideRoute` from routes.mjs. `ROUTE_MANIFEST` no longer exists at F42.
   - `decidePreflight` defaults to `EMPTY_ROUTE_MANIFEST`, as `decideRoute` does. The OPTIONS branch passes `manifest`, the per-request `manifestSource.current()`.
   - test/options-preflight.test.mjs builds its manifest the way F42's route tests do: `fixtureManifestSource()` and `fixtureManifest()` from test/helpers.mjs, with no ROUTE_MANIFEST or MANIFEST_PATH import. Every assertion is kept and points at the fixture equivalent:
     - GET-only path: /workspace/capabilities became /workspace/x-fixture/stream.
     - Admitted path: /workspace/sandboxes became /workspace/x-fixture/sandboxes.
     - eeOnly path: /billing/rate-card became /x-fixture-ee/gamma.
     - /os/memory/events became /x-fixture-ee/gamma/events, a path under the eeOnly entry that no manifest entry names.
     - The matcher-only manifest is now `{ match: fixtureManifest().match }`.
   - One assertion was added: `decidePreflight` with no manifest refuses with `route_not_in_manifest`.
2. cb237b92: test/eeonly-w2-receipt.test.mjs.
   - OME-386's RED commit b3ad8ac1 added this test. It read `MANIFEST_PATH`, the hand-copied route list that F42 removed in a7f02596.
   - It now reads the fixture manifest the gateway is started with (`manifest: fixtureManifest(), routePolicy: fixturePolicy()`).
   - **Route-count pin: old 163, new 25. eeOnly pin: old 73, new 2.**
     - The new values were computed from the file the test now reads: `node -e` over test/fixtures/console-route-manifest.fixture.json printed `routes 25 eeOnly 2`.
     - The old 163 was already stale at OME-386's own tip: its manifest had 283 routes and 73 eeOnly entries.
   - The contract is unchanged:
     - Every eeOnly entry, by each of the 8 matrix methods (OPTIONS included), gets a typed 403 `route_not_in_manifest` with zero exchange, forward or upstream calls.
     - Unlisted paths are closed (/x-fixture-ee, /x-fixture-ee/w2-unlisted-probe, /os, /os/memory/events, /os/w2-unlisted-probe).
     - The admitted control (GET /workspace/x-fixture/alpha) is exchanged and forwarded exactly once.
     - The direct-upstream controls still accept every eeOnly path.

Markers after the fold: `git grep -n '^<<<<<<<\|^>>>>>>>\|^=======$' -- services/omega-gateway` finds **0**.

## Hook checks, by name, on the touched files

The pre-commit mapping in .lintstagedrc.cjs:

- `**/*` maps to `node scripts/check-staged-safety.mjs`.
- `*.{js,cjs,mjs,json,yaml,yml,md,mdx}` (and `docs/**/*.md`) maps to `node scripts/lint-staged-root-format.mjs`.

Both were run in node:22-bookworm (non-privileged), with root and frontend deps installed from the yarn lockfiles (`--frozen-lockfile`; prettier 3.3.0 from frontend/):

| commit                                                        | check-staged-safety.mjs             | lint-staged-root-format.mjs                                                       |
| ------------------------------------------------------------- | ----------------------------------- | --------------------------------------------------------------------------------- |
| 75a8f550 (routes.mjs, server.mjs, options-preflight.test.mjs) | rc 0 (staged set and explicit args) | rc 0: options-preflight.test.mjs reformatted before staging, the others unchanged |
| cb237b92 (eeonly-w2-receipt.test.mjs)                         | rc 0                                | rc 0, unchanged                                                                   |
| docs commit (this file, live-options.mjs)                     | rc 0                                | rc 0: PROOF.md reformatted before staging, live-options.mjs unchanged             |

## `node --test` per file, both arms

Each file ran with `node --test <file>` in node:22-bookworm. The arms were F42 eb4ed27c (a scratch worktree) and the tip at cb237b92 (code). Per-test TAP and junit are in /srv/fleet/out/proof/ (`tap-<suite>-<arm>.tap`, `node-<suite>-<arm>.xml`, `node-counts-<arm>.tsv`).

| suite (services/omega-gateway/test/) | F42 total/pass/fail/skip  | tip total/pass/fail/skip |
| ------------------------------------ | ------------------------- | ------------------------ |
| assertion.test.mjs                   | 5/5/0/0                   | 5/5/0/0                  |
| boundary.test.mjs                    | 8/8/0/0                   | 8/8/0/0                  |
| channel-token.test.mjs               | 10/10/0/0                 | 10/10/0/0                |
| client-error.test.mjs                | 9/9/0/0                   | 9/9/0/0                  |
| config.test.mjs                      | 8/8/0/0                   | 8/8/0/0                  |
| console-origin.test.mjs              | 16/16/0/0                 | 16/16/0/0                |
| customer-routes.test.mjs             | 7/7/0/0                   | 7/7/0/0                  |
| eeonly-w2-receipt.test.mjs           | absent (added by OME-386) | 12/12/0/0                |
| emergency-authority.test.mjs         | 1/1/0/0                   | 1/1/0/0                  |
| forward-target.test.mjs              | 4/4/0/0                   | 4/4/0/0                  |
| hidden.test.mjs                      | 10/10/0/0                 | 10/10/0/0                |
| lifecycle.test.mjs                   | 29/29/0/0                 | 29/29/0/0                |
| one-key-status.test.mjs              | 4/4/0/0                   | 4/4/0/0                  |
| options-preflight.test.mjs           | absent (added by OME-386) | 7/7/0/0                  |
| policy.test.mjs                      | 6/6/0/0                   | 6/6/0/0                  |
| product-wall.test.mjs                | 8/8/0/0                   | 8/8/0/0                  |
| ratelimit.test.mjs                   | 14/14/0/0                 | 14/14/0/0                |
| ratelimit-redis.test.mjs             | 7/5/0/2                   | 7/5/0/2                  |
| redirect.test.mjs                    | 52/52/0/0                 | 52/52/0/0                |
| refusal-log.test.mjs                 | 5/5/0/0                   | 5/5/0/0                  |
| runtime-manifest.test.mjs            | 9/9/0/0                   | 9/9/0/0                  |
| runtime-manifest-bytes.test.mjs      | 6/6/0/0                   | 6/6/0/0                  |
| sandbox-create.test.mjs              | 8/8/0/0                   | 8/8/0/0                  |
| server.test.mjs                      | 13/13/0/0                 | 13/13/0/0                |
| session-only.test.mjs                | 11/11/0/0                 | 11/11/0/0                |
| signed-triggers.test.mjs             | 7/7/0/0                   | 7/7/0/0                  |
| trace.test.mjs                       | 8/8/0/0                   | 8/8/0/0                  |
| union-credential.test.mjs            | 3/3/0/0                   | 3/3/0/0                  |
| upstream.test.mjs                    | 18/18/0/0                 | 18/18/0/0                |
| wall.test.mjs                        | 11/11/0/0                 | 11/11/0/0                |

- **F42:** 28 files, 297 tests, 295 pass, 0 fail, 2 skipped.
- **Tip:** 30 files, 316 tests, 314 pass, 0 fail, 2 skipped.
- **NEW failures: none.** Every suite shared by both arms has identical counts.
- No suite has 0 tests or a load error, and no count drifts below base.
- The 2 skips in ratelimit-redis are the same at both arms; they need a Redis server, which these runs did not have.
- options-preflight and eeonly-w2-receipt are new at the tip (OME-386). At the fold input 704b0ab0, server.mjs still had conflict markers, and the two tests imported `ROUTE_MANIFEST` and `MANIFEST_PATH`, which F42 does not export. Before the fix, the eeonly-w2-receipt load failure (`SyntaxError: ... MANIFEST_PATH`) was observed.

## Live check

docs/proof/f43-o386/live-options.mjs runs the real entry point (`node src/server.mjs`) as a child process through test/child.mjs. A fake EE serves the fixture manifest through the signed runtime manifest endpoint, and the gateway logs `route-manifest loaded` with 25 routes. The requests then go over loopback.

| request                                                  | F42 eb4ed27c | tip                                               |
| -------------------------------------------------------- | ------------ | ------------------------------------------------- |
| OPTIONS /omega/api/x-fixture-ee/gamma (eeOnly)           | 204          | **403** route_not_allowed / route_not_in_manifest |
| GET /omega/api/x-fixture-ee/gamma                        | 403          | 403 route_not_allowed / route_not_in_manifest     |
| OPTIONS /omega/api/os/w2-unlisted-probe                  | 204          | **403** route_not_allowed / route_not_in_manifest |
| OPTIONS /omega/api/workspace/%2e%2e/x                    | 204          | **403** route_not_allowed / path_refused          |
| OPTIONS /omega/api/workspace/x-fixture/alpha (admitted)  | 204          | 204, empty body, CORS allow-origin set            |
| OPTIONS /omega/api/workspace/x-fixture/stream (GET-only) | 204          | 204                                               |
| OPTIONS /omega/api/healthz                               | 204          | 204                                               |
| exchange calls / upstream calls                          | 0 / 0        | **0 / 0**                                         |

Raw JSON: /srv/fleet/out/proof/live-options-tip.json and live-options-F42.json. The F42 run is the control: there the harness fails on the refused-path rows, as expected.

Byte-identical 204: options-preflight.test.mjs asserts that the admitted-path 204 headers are `CORS_204` (and `CONSOLE_204` on the Console listener), header for header and in order, with an empty body.

## Independent adversarial verification

Two verifier agents ran, one per fix. Both were told to refute it, and both worked on scratch copies under /tmp/o386/. Both returned **refuted=false, with no defects**.

- **Resolve and preflight test:**
  - No markers are left. The OPTIONS branch uses the per-request `manifestSource.current()`. No importer of ROUTE_MANIFEST or MANIFEST_PATH remains.
  - Every original assertion is present with a fixture equivalent. The suite passes 7/7.
  - **Mutation:** with server.mjs reverted to F42's plain 204 OPTIONS, options-preflight fails 5 tests.
- **eeOnly pin:**
  - It counted 25 routes and 2 eeOnly entries in the fixture independently. The suite passes 12/12.
  - **Mutation:** with the plain 204 OPTIONS restored, the OPTIONS subtest fails (0 of 2 typed refusals).
  - **Mutation:** with the fixture manifest no longer passed to createGateway, the admitted control fails (403, not 200).
