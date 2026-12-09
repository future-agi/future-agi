# OME-29 fix 4: the add-time probe uses the connectors-runtime egress decision

Branch `ome-29/rest-fix4`, from `ome-29/rest-fix2` @ `0fd751d9ae02b7363ca372687b68f2614dd79ed3`.
Product code head (before this proof commit): `e2ac250b25b2ea78b3776e8487ab6690db6005d7`.
Author and committer on every commit: nik13 <oss@futureagi.com>. There are no merges and nothing was force-pushed. Each commit was pushed straight after it was made.

## Commits (base..head)

1. `aabe94d8ff00b9cdffc454849eb79d30e589ff92`: tests. These are the failing tests for the add-time runtime probe, plus the refusal guards.
2. `2990c377194f2c5a86208d9db9fa5643c667d1f0`: fix. The probe takes its client from the factory's single runtime decision.
3. `57b7a82a329a6059291d96134bc02f0d1508037e`: tests. A zero-padded runtime port or an empty query in a redirect hop must be refused. These tests fail before commit 4.
4. `e2ac250b25b2ea78b3776e8487ab6690db6005d7`: fix. The runtime client reads the port the way the dialer does and refuses an empty query. This closes the verifier's hole.
5. The proof commit, which adds this file and its artifacts.

## The defect

`internal/mcp/probe.go` `Server.probe` built every client from `s.Deps().Dialer.HTTPClient`, the plain guard, which refuses private addresses. The connectors-runtime allowance (`egress.RuntimeGuard`) was handed only to the upstream factory (`cmd/agentcc/wiring_mcp_upstream.go` `factory.SetRuntime`). As a result, a catalog add of a REST connector failed with `egress_refused` ("private, not_allowed") before the key was ever checked, even though the same URL is allowed at run time.

## The fix

The fix adds one decision, used both at run time and at add time:
- `internal/mcp/upstream/factory.go:50` `(*Factory).RuntimeClientFor(catalogRef, url)` returns the runtime client maker only when three things hold: the runtime is set, `catalogRef != ""`, and the catalog declares that ref at that URL. Otherwise it returns nil. `Build` now uses this method too, instead of its own inline check.
- `internal/mcp/deps.go`: a new `Deps.RuntimeClientFor` field. When it is nil (the default), there is no runtime and behaviour is the same as before.
- `cmd/agentcc/wiring_mcp_upstream.go:29` sets `deps.RuntimeClientFor = factory.RuntimeClientFor`. It reads the factory's atomic runtime scope at call time, so it is nil-safe before `SetRuntime`, and it opens nothing when `mcp.egress.connectors_runtime` is unset.
- `internal/mcp/probe.go:630-633`: when the wired guard is in place and `RuntimeClientFor(req.CatalogRef, req.URL)` returns a maker, every client the probe makes comes from `maker(0, req.URL, sensitive...)`. These keep the same sensitive headers and the same credential RoundTrippers on top. Every other probe gets the plain guard client, as before.
- `internal/mcp/egress/runtime_scope.go:106` `runtimeHostPort` now reads the port as a number, the way the dialer does. `:87` and `:130` also refuse `ForceQuery`, an empty `?`. Before this, a redirect from the runtime to `http://<runtime-ip>:0<port>/<other-app>/mcp` was not recognised as a request to the runtime, so `onlyEndpoint` let it through. The dialer then matched the runtime allow entry, and the hop reached any path or app on the runtime. That was true at run time as well as at add time.

There is no new allow-list entry, flag, env var or config relaxation. Every other private, loopback, link-local or metadata address is refused exactly as before.

### fi-sec A: where "runtime-scoped" is decided

The decision is made only from the catalog record and operator configuration:
- `internal/mcp/vendors/client_admission.go:71-80` `RuntimeEndpoint`. The provider must be the catalog's own: publisher `futureagi`, kind REST, id `k2Provider` (line 76). The URL must equal exactly `"http://"+addr+"/"+app+"/mcp"`, where the app comes from the catalog ref (line 80).
- `addr` is the operator's `mcp.egress.connectors_runtime` (`internal/config/config.go:2426`, env `AGENTCC_CONNECTORS_RUNTIME_ADDR`). It is validated by `egress.NewRuntimeGuard` (`cmd/agentcc/wiring_mcp_upstream.go:52`) and installed at line 56.
- The probe route is admin-token only (`internal/server/routes_mcp_probe.go:11`). A tenant cannot mark anything as runtime-scoped: any URL other than the exact catalog endpoint for a catalog-declared REST ref goes to the plain guard and is refused. The test `TestOME29Fix4_TenantConnectorAtTheRuntimeIsRefused` covers 15 variants, and the runtime is never hit in any of them.

### fi-sec B: decided at dial time on the resolved IP:port

The runtime client dials through the guard's `Control` check, which runs after DNS on each resolved `ip:port`:
- Forbidden and metadata addresses are always refused, whatever entry matches.
- The runtime entry also requires the configured port, and the host name as dialled.

As a result:
- Another name or address for the runtime is not treated as the runtime (`TestOME29Fix4_AnotherNameForTheRuntimeIsNotTheRuntime`).
- A runtime name that resolves to a metadata or forbidden address is refused (`TestOME29Fix4_RuntimeNameResolvingToForbiddenIsRefused`).

One caveat: when the operator configures the runtime by host name, the allowance belongs to that name. That is the existing run-time rule (`runtimeEntry`). The configured name can resolve to any private address, but never to a forbidden one. When the runtime is configured as an IP, any name that resolves to a different private IP is refused.

### fi-sec C: no redirect off the runtime

The full guard runs again on every hop. In addition, `onlyEndpoint` refuses, before any connection is made, every hop that names the runtime but is not the exact endpoint: another path, another app, any query including an empty one, userinfo, a non-http scheme, or a zero-padded port.
- Hops to metadata, to other private addresses and to other paths on the runtime are refused, and the target is never hit (`TestOME29Fix4_NoRedirectOffTheRuntimeEndpoint`, `TestOME29Fix4_NoRedirectToTheRuntimeByAnotherSpelling`).
- The key never leaves the runtime's origin.

## New tests and their outcome at each tree

All new tests are prefixed `TestOME29Fix4_`. Raw output is in `red-base-0fd751d9.txt` and `red-tip.txt`. To produce the base result, the tip's test files were copied into a clean worktree at 0fd751d9.

| id | at 0fd751d9 | at tip |
|---|---|---|
| cmd/agentcc TestOME29Fix4_RuntimeScopedRESTAddWrongKeyReachesTheRuntime (R1: wrong key gives `auth_required`, which Django maps to 400 connector_credential_rejected; the runtime saw the key) | FAIL (egress_refused) | PASS |
| cmd/agentcc TestOME29Fix4_RuntimeScopedRESTAddRightKeyListsTools (R2) | FAIL (egress_refused) | PASS |
| cmd/agentcc TestOME29Fix4_NoRedirectToTheRuntimeByAnotherSpelling (C, zero-padded port or empty query) | FAIL | PASS |
| internal/mcp/egress TestOME29Fix4_RuntimeClientRefusesAnotherSpellingOfThePort (C, unit) | FAIL | PASS |
| cmd/agentcc TestOME29Fix4_RuntimeAddressForANonRuntimeConnectorIsRefused (G1) | PASS | PASS |
| cmd/agentcc TestOME29Fix4_TenantConnectorAtTheRuntimeIsRefused (A, 15 subtests) | PASS | PASS |
| cmd/agentcc TestOME29Fix4_MetadataAndPrivateAddressesStayRefused (G3) | PASS | PASS |
| cmd/agentcc TestOME29Fix4_AnotherNameForTheRuntimeIsNotTheRuntime (B, 3 subtests) | PASS | PASS |
| cmd/agentcc TestOME29Fix4_NoRedirectOffTheRuntimeEndpoint (C, 3 subtests) | PASS | PASS |
| internal/mcp/egress TestOME29Fix4_RuntimeNameResolvingToForbiddenIsRefused (B, unit) | PASS | PASS |

The R1 and R2 failures at base are real failed assertions, not compile errors. Both tests use only symbols that exist at base: they drive the real `cmd/agentcc` wiring and call the admin probe route.

## Proof (0fd751d9 vs tip)

- **Toolchain:** `go version go1.26.10 linux/amd64`. `go env CC` is `/home/fleet/tc/bin/gcc`, a wrapper for gcc-13 (Ubuntu 13.3 packages, unpacked into the user's home because the VM has no system gcc). See `toolchain.txt`.
- **go vet ./...:** exit 0 at both trees (`vet-base.txt`, `vet-tip.txt`).
- **go test -race -count=1** for `./internal/mcp/...` (which contains `internal/mcp/egress`, where RuntimeGuard lives) and `./cmd/agentcc/...` in full (`p2f.txt`):
  - base: 6138 pass, 180 skip, 240 fail.
  - tip: 6170 pass, 180 skip, 240 fail.
  - **PASS_TO_FAIL: 0 (EMPTY).** FAIL_TO_PASS: 0. Missing at tip: 0. New at tip: 32 (all pass), all of them TestOME29Fix4_* ids and their subtests.
  - With the default 10m timeout, `cmd/agentcc` timed out at BOTH trees inside `TestK2ConstructionAdmission`. It was re-run at both trees with `-timeout 45m` and completed in about 716s each time. The cmd numbers above come from that run. The first run's comparison is kept as `p2f-first-run-10m-timeout.txt`, and it is also P2F 0.
  - The 240 failures are the same ids at both trees. They are environmental: internal/mcp W5b/CallCounts and internal/mcp/vendors W4b/K2Hosted/Held need `TEST_REDIS_ADDR` (no Redis on this VM). cmd/agentcc `TestR7fBatchItemsAreJudgedByTheSubmittingAddress` fails with 403 IP not allowed at both trees.
  - No P2F appeared, so no 5x reruns were needed.
- **gitleaks** 8.30.1 `git --log-opts=0fd751d9..HEAD`: no leaks found. `gitleaks-pre-result.txt` covers the 4 product commits; the final scan over 5 commits is reported in the task result.

## Adversarial verifier

One Opus 5.5 agent attacked the add-time probe with its own throwaway tests (`verifier-attack-tests.go.txt`). They ran first at `2990c377` (`verifier-attack-at-2990c377.txt`) and again at the tip (`verifier-attack-rerun-at-tip.txt`). An attempt counts as ALLOWED if the probe reached anything other than the configured runtime's exact catalog endpoint.

At `2990c377`, the result was HOLE:
- TestAttack_LeadingZeroPortRedirect: ALLOWED (301/302/307/308 to `http://127.0.0.1:0<port>/{adyen/mcp, clockify/other, admin?x=1}`).
- TestAttack_RedirectTargets(`//127.0.0.1:0<port>/adyen/mcp`): ALLOWED.
- TestAttack_LaterCallRedirect: ALLOWED (a 307 on tools/list to `:0<port>/adyen/mcp`).
- TestAttack_RuntimeByName/redirect: ALLOWED (`localhost:0<port>`).
- TestAttack_RedirectTargets(`/clockify/mcp?`): ALLOWED (minor: same path, empty query).
- Every other attack was REFUSED:
  - redirects to metadata IPs and names, 10/8, other loopback ports, ::1 and ::ffff:, decimal/hex/octal IP spellings, traversal and escaped paths, query, fragment, userinfo, https, relative paths, and a public host;
  - about 300 initial URL spellings against 11 refs;
  - SSE endpoint events;
  - leaking the key on a redirect;
  - the runtime configured by name;
  - a nil runtime before SetRuntime;
  - no runtime configured.

All of these holes were fixed by commits 3 and 4. When the verifier's attack file was re-run at the tip, 495 lines were REFUSED and 1 was ALLOWED. The one ALLOWED is by design: `adyen/futureagi-rest@1.0.1` reached its own exact catalog endpoint `/adyen/mcp`. **Verdict at tip: no hole.**

## Report: the failed-connect alert (not changed)

The text "mailgun/futureagi-rest@x.y.z: the gateway could not list the provider's tools (egress_refused)." has no next step:
- It is rendered at `frontend/src/sections/gateway/connectors/components/ConnectForm.jsx:702` (`{error && <Alert severity="error">{error}</Alert>}`).
- The state is set at `ConnectForm.jsx:376` through `messageOf` (`:138-145`). That function passes the backend message through and never branches on the code `connector_tool_listing_failed`.
- The text itself is built in the backend:
  - `futureagi/agentcc/services/connector_tool_listing.py:166-170` writes "(…reason…)".
  - `futureagi/agentcc/services/connector_catalog.py:3089` (`_listing`) prefixes `plan.catalog_ref`. The same pattern is at `:2591`.
