# OME-386 proof: OPTIONS on a refused path answers the typed 403

- Branch `fa/ome386-options`, base F10 `5b5eeb7725af90117ea67b740633e98dbeb46fb3`.
- RED `b3ad8ac17f446ea25c42ce23a16a80be46c9f754`: adds `services/omega-gateway/test/eeonly-w2-receipt.test.mjs`, byte-identical to the supplied input (`cmp` clean, input SHA256SUMS OK).
- GREEN `8f1f0876c992f9afb2b99d986f1ead7f2867d561`: `src/server.mjs`, `src/routes.mjs` (`decidePreflight`), new `test/options-preflight.test.mjs`.
- REVIEW FIXES `ddff4bef890f4b9968ad8991ac3c27089c92b20e` (tip arm below): three findings from one review round (3 lenses, each finding verified by an adversarial reproducer), all fixed with a test for each:

  - an OPTIONS whose target is not origin-form (`#fragment`, absolute form) now gets the 400 `bad_request_target` every other method gets, instead of 204;
  - `decidePreflight` probes `ROUTE_METHODS` (now exported from `manifest.mjs`) through `manifest.match`, so a matcher-only manifest no longer turns preflights into 502;
  - a test pins the Console CSP report path's 204 when the base path covers it.

  Each new test fails when its fix is removed: tests 5 and 6 fail on 8f1f0876's `src`, and test 7 fails with the CSP exemption deleted.

- Node v22.23.5. Every gateway test file ran on its own (`node --test --test-reporter=tap test/<file>`) in clean worktrees of each arm.

## Behaviour

The manifest admits no OPTIONS route, so a preflight is judged by its path. It is admitted when some method the manifest lists is admitted on that path. Otherwise it is refused with the same reason `decideRoute` gives every method there (`route_not_in_manifest` or `path_refused`).

A refused preflight goes through the same `respond(403, { error: "route_not_allowed", reason })` as other methods. It gets the same body, the same headers (CORS on the app listener, security headers on the Console listener, `x-request-id`, `server-timing`) and the same refusal-log line, before any session exchange or upstream call.

These keep the local 204 with the same bytes as before: preflights on admitted paths (whatever `access-control-request-method` says), `/healthz` and `/readyz`, the Console CSP report path, and paths outside the base path (Console static pages included).

Raw responses from the real handler (Date removed, request id and timing masked; the full base and tip captures differ only in the refused cases; the captures at 8f1f0876 and ddff4bef are identical).

### Refused path, app listener, allowed origin: `OPTIONS /omega/api/billing/rate-card`

Base `5b5eeb77`:

```http
=== [app] refused eeOnly path, allowed origin: OPTIONS /omega/api/billing/rate-card
HTTP/1.1 204 No Content
access-control-allow-origin: http://127.0.0.1:3031
access-control-allow-credentials: true
access-control-allow-headers: authorization, content-type, idempotency-key, if-match, if-none-match, last-event-id, x-api-key, x-secret-key, x-organization-id, x-workspace-id, traceparent, tracestate, x-omega-event-id, x-omega-timestamp, x-omega-trigger-signature
access-control-allow-methods: GET,POST,PATCH,PUT,DELETE,OPTIONS
access-control-expose-headers: retry-after, server-timing, x-request-id, x-upstream-request-id, etag, x-omega-operation-id, x-omega-receipt-id, x-omega-idempotency-key, content-disposition
timing-allow-origin: http://127.0.0.1:3031
vary: Origin
Connection: close
```

Tip `ddff4bef`:

```http
=== [app] refused eeOnly path, allowed origin: OPTIONS /omega/api/billing/rate-card
HTTP/1.1 403 Forbidden
content-type: application/json; charset=utf-8
cache-control: no-store
access-control-allow-origin: http://127.0.0.1:3031
access-control-allow-credentials: true
access-control-allow-headers: authorization, content-type, idempotency-key, if-match, if-none-match, last-event-id, x-api-key, x-secret-key, x-organization-id, x-workspace-id, traceparent, tracestate, x-omega-event-id, x-omega-timestamp, x-omega-trigger-signature
access-control-allow-methods: GET,POST,PATCH,PUT,DELETE,OPTIONS
access-control-expose-headers: retry-after, server-timing, x-request-id, x-upstream-request-id, etag, x-omega-operation-id, x-omega-receipt-id, x-omega-idempotency-key, content-disposition
timing-allow-origin: http://127.0.0.1:3031
vary: Origin
x-request-id: <masked>
server-timing: <masked>
Connection: close
Transfer-Encoding: chunked

6d
{"error":"route_not_allowed","reason":"route_not_in_manifest","requestId":"<masked>"}
0
```

### Allowed path, app listener: `OPTIONS /omega/api/workspace/capabilities`

The base and tip responses are identical:

```http
=== [app] allowed GET path, allowed origin, preflight: OPTIONS /omega/api/workspace/capabilities
HTTP/1.1 204 No Content
access-control-allow-origin: http://127.0.0.1:3031
access-control-allow-credentials: true
access-control-allow-headers: authorization, content-type, idempotency-key, if-match, if-none-match, last-event-id, x-api-key, x-secret-key, x-organization-id, x-workspace-id, traceparent, tracestate, x-omega-event-id, x-omega-timestamp, x-omega-trigger-signature
access-control-allow-methods: GET,POST,PATCH,PUT,DELETE,OPTIONS
access-control-expose-headers: retry-after, server-timing, x-request-id, x-upstream-request-id, etag, x-omega-operation-id, x-omega-receipt-id, x-omega-idempotency-key, content-disposition
timing-allow-origin: http://127.0.0.1:3031
vary: Origin
Connection: close
```

Other cases, base to tip:

| Case                                                       | Base                  | Tip                                           |
| ---------------------------------------------------------- | --------------------- | --------------------------------------------- |
| Refused unlisted `/os/w2-unlisted-probe`, no origin        | 204                   | 403 `route_not_in_manifest`                   |
| Refused encoded `/workspace/%2e%2e/billing`                | 204                   | 403 `path_refused`                            |
| Console listener, refused `/billing/rate-card`             | 204                   | 403 `route_not_in_manifest`, security headers |
| Allowed path, preflight for DELETE (not admitted there)    | 204                   | 204, identical                                |
| Allowed path, no origin or foreign origin                  | 204, no CORS headers  | identical                                     |
| `/omega/api/healthz`, `/elsewhere` (outside the base path) | 204                   | identical                                     |
| Console listener, allowed path and `/omega/console/`       | 204, security headers | identical                                     |
| Upstream or exchange calls across all cases                | 0                     | 0                                             |

## Per-file counts (`services/omega-gateway/test`)

| File                           | Base total / pass / fail / skip | Tip total / pass / fail / skip | Note                                                                                           |
| ------------------------------ | ------------------------------- | ------------------------------ | ---------------------------------------------------------------------------------------------- |
| `assertion.test.mjs`           | 5 / 5 / 0 / 0                   | 5 / 5 / 0 / 0                  |                                                                                                |
| `boundary.test.mjs`            | 8 / 8 / 0 / 0                   | 8 / 8 / 0 / 0                  |                                                                                                |
| `channel-token.test.mjs`       | 10 / 10 / 0 / 0                 | 10 / 10 / 0 / 0                |                                                                                                |
| `client-error.test.mjs`        | 9 / 9 / 0 / 0                   | 9 / 9 / 0 / 0                  |                                                                                                |
| `config.test.mjs`              | 7 / 7 / 0 / 0                   | 7 / 7 / 0 / 0                  |                                                                                                |
| `console-origin.test.mjs`      | 16 / 16 / 0 / 0                 | 16 / 16 / 0 / 0                |                                                                                                |
| `customer-routes.test.mjs`     | 7 / 7 / 0 / 0                   | 7 / 7 / 0 / 0                  |                                                                                                |
| `eeonly-w2-receipt.test.mjs`   | absent                          | 1 / 0 / 1 / 0                  | NEW (RED input). **FAIL** at line 132: `283 !== 163` (stale route-count pin, see Known limits) |
| `emergency-authority.test.mjs` | 1 / 1 / 0 / 0                   | 1 / 1 / 0 / 0                  |                                                                                                |
| `forward-target.test.mjs`      | 4 / 4 / 0 / 0                   | 4 / 4 / 0 / 0                  |                                                                                                |
| `hidden.test.mjs`              | 10 / 10 / 0 / 0                 | 10 / 10 / 0 / 0                |                                                                                                |
| `lifecycle.test.mjs`           | 29 / 29 / 0 / 0                 | 29 / 29 / 0 / 0                |                                                                                                |
| `one-key-status.test.mjs`      | 4 / 4 / 0 / 0                   | 4 / 4 / 0 / 0                  |                                                                                                |
| `options-preflight.test.mjs`   | absent                          | 7 / 7 / 0 / 0                  | NEW (GREEN + review fixes)                                                                     |
| `policy.test.mjs`              | 6 / 6 / 0 / 0                   | 6 / 6 / 0 / 0                  |                                                                                                |
| `product-wall.test.mjs`        | 8 / 8 / 0 / 0                   | 8 / 8 / 0 / 0                  |                                                                                                |
| `ratelimit-redis.test.mjs`     | 7 / 5 / 0 / 2                   | 7 / 5 / 0 / 2                  | skips need EE files or live Redis (same at both arms)                                          |
| `ratelimit.test.mjs`           | 14 / 14 / 0 / 0                 | 14 / 14 / 0 / 0                |                                                                                                |
| `redirect.test.mjs`            | 52 / 52 / 0 / 0                 | 52 / 52 / 0 / 0                |                                                                                                |
| `refusal-log.test.mjs`         | 5 / 5 / 0 / 0                   | 5 / 5 / 0 / 0                  |                                                                                                |
| `sandbox-create.test.mjs`      | 8 / 8 / 0 / 0                   | 8 / 8 / 0 / 0                  |                                                                                                |
| `server.test.mjs`              | 13 / 13 / 0 / 0                 | 13 / 13 / 0 / 0                |                                                                                                |
| `session-only.test.mjs`        | 12 / 11 / 0 / 1                 | 12 / 11 / 0 / 1                | skips need EE files or live Redis (same at both arms)                                          |
| `signed-triggers.test.mjs`     | 7 / 7 / 0 / 0                   | 7 / 7 / 0 / 0                  |                                                                                                |
| `trace.test.mjs`               | 8 / 8 / 0 / 0                   | 8 / 8 / 0 / 0                  |                                                                                                |
| `union-credential.test.mjs`    | 2 / 2 / 0 / 0                   | 2 / 2 / 0 / 0                  |                                                                                                |
| `upstream.test.mjs`            | 18 / 18 / 0 / 0                 | 18 / 18 / 0 / 0                |                                                                                                |
| `wall.test.mjs`                | 13 / 12 / 0 / 1                 | 13 / 12 / 0 / 1                | skips need EE files or live Redis (same at both arms)                                          |
| **Total**                      | 283 / 279 / 0 / 4               | 291 / 286 / 1 / 4              |                                                                                                |

Counts are total / pass / fail / skip from each file's TAP summary, including subtests. No file has 0 tests or a load error, apart from the W2 input failure noted in the table. No count drifts below base.

**P2F (pass at base, fail at tip), by test id over 283 base ids and 291 tip ids: EMPTY.** No base test id is missing at tip.

The 4 skips are the same at both arms. `wall.test.mjs` 11 needs `OMEGA_EE_ROUTE_MANIFEST`, and `session-only.test.mjs` 8 needs `OMEGA_EE_CUSTOMER_CONTRACT`; both point into EE paths, which are excluded by name. `ratelimit-redis.test.mjs` 6 and 7 need a live Redis (`OMEGA_GATEWAY_TEST_REDIS_URL`).

## W2 receipt test

The input file is byte-unchanged and **FAILS at both RED and tip** on its first assertion (line 132): `assert.equal(manifest.routes.length, 163)` gets 283. F10's manifest has had 283 routes since 2faed441 (2026-11-25). 163 matches the manifest around 6dacfa79, before 2026-11-14. The eeOnly count (73) still matches. The failure is therefore not about OPTIONS, and the method matrix never runs.

To show the OPTIONS cases themselves, a scratch copy outside the repo was run against each arm. It changes only that line (163 to 283) and makes the imports absolute; it is not committed.

| Arm             | OPTIONS over 73 eeOnly entries | Typed refusals | Upstream / exchange | Subtests                            |
| --------------- | ------------------------------ | -------------- | ------------------- | ----------------------------------- |
| Base `5b5eeb77` | 204 x 73                       | 0              | 0 / 0               | 10 pass, 2 fail (`OPTIONS`, parent) |
| Tip `ddff4bef`  | 403 x 73                       | 73             | 0 / 0               | 12 pass, 0 fail                     |

GET, HEAD, POST, PUT, PATCH, DELETE and TRACE are 403 x 73 typed at both arms.

## gitleaks

gitleaks 8.30.1 ran with its built-in default rules over `5b5eeb77..` the branch tip. It ran on a no-checkout clone, so the repo's `.gitleaks.toml` is not loaded, with an empty ignore file. A planted canary key in a scratch repo was reported, which shows the rules were active. Result: no leaks found.

## Known limits

1. **The W2 receipt test stays red** because of its stale `manifest.routes.length === 163` pin, and the task requires the file byte-unchanged. Next step: the lead rules on updating line 132 to 283, or on dropping the absolute count in favour of the eeOnly assertions. With 283 the whole file passes at tip (12/12), as shown above.
2. The 4 environment-gated skips (EE files excluded by name, no Redis on this VM) are not exercised at either arm.
3. Design note: an OPTIONS on an admitted path still gets 204 even when `access-control-request-method` names a method the path does not admit. This keeps today's preflight bytes, and the real request then gets the typed 403 with CORS headers the page can read.
