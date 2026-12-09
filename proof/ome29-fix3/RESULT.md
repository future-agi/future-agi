# RESULT: gateway refuses approve for a key or value the console store rewrites, and docs wording

- Repo: fa-t48k. Branch: `ome-29/rest-fix2`, fast-forwarded from `0fd751d9ae02b7363ca372687b68f2614dd79ed3` with no force and no merge.
- Code head: `68b95bbf6fc53397d050d99dbdecd3ce831988e2`. This RESULT commit sits on top of it and adds only `proof/ome29-fix3/`.
- Format-patch of the two code commits: `proof/ome29-fix3/0fd751d9..68b95bbf.patch` (sha256 `1db40d54860982b78d1b79bf5d5dea8091f894aabe5d7a2831d4100be45d0a17`).

## Commits (author and committer: nik13 <oss@futureagi.com>)

1. `94dda86e406f36a8229a535140cc6d0c8699789b` — item 1, the fix and its tests in one commit.
2. `68b95bbf6fc53397d050d99dbdecd3ce831988e2` — item 2, docs wording.

The branch history has usually split a failing-test commit from its fix. Here each item is one commit, as asked. The REDs were proved by copying the new test files onto a scratch copy of 0fd751d9 and running them there; see the RED proof section.

## Item 1: FIXED (agentcc-gateway/internal/mcp/approval_review.go at 68b95bbf)

- `:145` `reviewRewritten(s)` is the shared helper. It reports true for U+0000 (NUL) or any code point from U+D800 to U+DFFF. That is exactly the set `_sanitize_text` rewrites to U+FFFD (futureagi/agentcc/services/mcp_tool_call_ingestion.py), and the console store applies it to keys and values (`_sanitize_json`).
- `:103` Every object key at any depth goes through `reviewRewritten` and is not shown on a hit. Before this fix, keys were only escaped.
- `:244` Every string value goes through the same helper. It replaces the old NUL-only check.
- `:245-246` The comment is corrected. It used to say the console's store "refuses NUL in a JSON string"; it now says the store rewrites such a character to U+FFFD, so the stored call does not hash to the approval's args_hash.
- `:75` and `:161` `reviewDecoderRewrites`: `reviewFields` also refuses canonical bytes that Go's decoder would read as another character. These are invalid UTF-8, or a surrogate \\uXXXX escape that is not a high escape followed at once by a low one. Go decodes such a surrogate to U+FFFD, so a decoded Go string cannot hold a surrogate rune. This check is what makes the surrogate classes refused when `reviewFields` is called directly.
- An admin-token approve of such a call gets 409 `{"error":"approval_args_not_shown"}`, and deny still works.
- Not changed: `CanonicalApprovalBytes`, the public record, error codes, futureagi, the frontend.
- Reachability: in production the canonical bytes come from `json.Marshal`, which never writes a surrogate escape or invalid UTF-8. So the fail-open that could actually be reached was a NUL in a key, at the top level or nested, on a REST connector or an MCP upstream. That case is now refused.

### RED ids: each FAILS at 0fd751d9 (go test -race, logs/red_at_base_race.txt) and PASSES at head (logs/green_at_head_race.txt)

- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/nul_in_a_top-level_key`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/nul_as_a_whole_key`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/nul_in_a_nested_key`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/nul_in_a_key_of_a_list's_object`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/nul_in_a_key_under_an_empty_value`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/lone_high_surrogate_in_a_key`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/lone_low_surrogate_in_a_key`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/reversed_pair_in_a_key`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/lone_high_surrogate_in_a_nested_key`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/lone_high_surrogate_in_a_value`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/lone_low_surrogate_in_a_value`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/reversed_pair_in_a_value`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/high_surrogate_before_a_letter`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/high_surrogate_before_another_escape`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/high_surrogate_before_a_valid_pair`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/lone_surrogate_in_a_list`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/byte_that_is_not_UTF-8_in_a_key`
- `TestReviewOfAKeyOrValueTheConsoleStoreRewritesIsNotShown/byte_that_is_not_UTF-8_in_a_value`
- `TestApproveOfAKeyTheConsoleStoreRewritesIsRefused`
- `TestApproveOfAKeyTheConsoleStoreRewritesIsRefused/rest_connector/top-level_key`
- `TestApproveOfAKeyTheConsoleStoreRewritesIsRefused/rest_connector/nested_key`
- `TestApproveOfAKeyTheConsoleStoreRewritesIsRefused/rest_connector/key_in_a_list's_object`
- `TestApproveOfAKeyTheConsoleStoreRewritesIsRefused/mcp_upstream/top-level_key`
- `TestApproveOfAKeyTheConsoleStoreRewritesIsRefused/mcp_upstream/nested_key`
- `TestApproveOfAKeyTheConsoleStoreRewritesIsRefused/mcp_upstream/key_in_a_list's_object`
- `TestAdminRouteRefusesAnApproveOfAKeyTheConsoleStoreRewrites`
- `TestAdminRouteRefusesAnApproveOfAKeyTheConsoleStoreRewrites/top-level_key`
- `TestAdminRouteRefusesAnApproveOfAKeyTheConsoleStoreRewrites/nested_key`
- `TestAdminRouteRefusesAnApproveOfAKeyTheConsoleStoreRewrites/key_in_a_list's_object`

Files:

- `internal/mcp/approval_review_rewritten_test.go`: the REST connector cases (Mailgun catalog REST tool `send_message`) and the MCP upstream cases are decided through `ApprovalManager.Decide`, the call the admin route makes. It also holds the direct `reviewFields` cases for every class `_sanitize_text` rewrites.
- `internal/server/approvals_admin_review_rewritten_test.go`: drives the real HTTP admin decision route with the MCP upstream `mock__delete_repo`, with approvals kept in memory.

Guards that stay approvable (32 ids, PASS at both trees, logs/guard_ids.txt): a clean ASCII key, an accented key, an emoji key both raw and as a valid pair escape, a U+FFFD key or value, a tab key, and an escaped backslash before `u`. Each is checked on the REST connector, the MCP upstream and the admin route, where the approve is recorded with 200. `TestAdminRouteRefusesAnApproveOfANestedValueTheConsoleStoreRewrites` passes at both trees, because a NUL in a value was already refused at base.

## Item 2: docs/gateway/mcp.md (~205, ~208)

- "The record keeps the redacted arguments, which hash to a different value than `args_hash`, so the card says the recorded arguments don't match the fingerprint and offers only Deny."
- "The approval binds, and the gateway sends, the unredacted arguments, so the console offers Deny, not Approve, for values it cannot show."

## Proof (one tree at a time; /tmp/o29base at 0fd751d9, then /tmp/o29head at 68b95bbf)

- `go version`: `go version go1.26.10 linux/amd64`.
- `go env CC`: `/home/fleet/tools/gcc`, a wrapper around Ubuntu gcc-13 13.3.0 with --sysroot (no root on this VM). CGO_ENABLED=1, GOTOOLCHAIN=local.
- Test Redis: a local, synthetic redis-server 7 on 127.0.0.1:26379 with no persistence (TEST_REDIS_ADDR).
- `go vet ./...`: exit 0 at base and at head.
- `go test -race -count=1 ./internal/mcp/... ./internal/server/...`:
  - Base: 23067 pass, 216 fail, 5 skip.
  - Head: 24632 pass, 215 fail, 5 skip.
  - The failures at both trees are untouched tests that fail on this VM's environment (`TestCap*`/`TestR2-6*`/`TestStrictRun*`: `strconv.Atoi: parsing ""` from an unset env var).
- PASS_TO_FAIL by id: **EMPTY (0)**, so no 5x reruns were needed.
  - FAIL_TO_PASS: `internal/mcp TestStdioStdinWriteDeadline`, a timing test in an untouched file.
  - Ids that differ between the trees are all subtests of the untouched `TestCAT2PlanDispatchMatrix`, whose subtest names contain `/` (model names). Every observed subtest passes at both trees: 4504 at base, 6006 at head.
  - The other new ids at head are the 62 ids added here, all passing.
- Django pytest: not run, because no futureagi file changed.
- Banned test-title words (charge|billing|credit|money|cost|double|paid): **0**.
- Ticket or row codes in test names, comments or commit subjects: **0**. AI trailers: 0.
- gitleaks 8.30.1, `gitleaks git --log-opts=0fd751d9..HEAD`: **no leaks found** (logs/gitleaks.txt). `gitleaks dir proof/ome29-fix3`: no leaks.

## Adversarial verifier (Opus 5.5 high, at 68b95bbf): FAIL-OPEN FOUND: no

Verdicts (gateway / console):

- C02 depth 512: APPROVABLE / APPROVE.
- C03 depth 700 with a long path: REFUSED / DENY_ONLY.
- C04 BOM U+FEFF in a key or value: APPROVABLE / APPROVE.
- C05 BOM before the object: REFUSED / DENY_ONLY.
- C06 noncharacters: APPROVABLE / APPROVE.
- C07 private use: APPROVABLE / APPROVE.
- C08 < > & (Go \\u003c and so on): APPROVABLE / APPROVE.
- C09 U+2028 and U+2029: APPROVABLE / APPROVE.
- C10 controls and DEL: APPROVABLE / APPROVE.
- C11 U+FFFD: APPROVABLE / APPROVE.
- C12 empty key: APPROVABLE / APPROVE.
- C13 long key at the 2048-byte line cap: APPROVABLE / APPROVE.
- C14 key over the line cap: REFUSED / DENY_ONLY.
- C15 keys that collide after rewriting: REFUSED / DENY_ONLY.
- C16 marks, zero-width characters, tags, Zs, Hangul fillers: APPROVABLE / APPROVE.
- C17 the line cap at its limit and one over, for 28 classes (112 cases): verdicts equal.
- C18 hidden tables: Go hides a superset of what the console hides.
- C19 every code point from U+0001 to U+10FFFF, surrogates excluded: the fingerprint after `_sanitize_json` and the jsonb round trip equals the canonical sha256, with 0 differing.
- C20 a value shaped like the truncation meta: APPROVABLE / APPROVE.
- C21 numbers the console reads back as the same value: APPROVABLE / APPROVE.
- C22 numbers it reads as another value: REFUSED / DENY_ONLY.
- C23 numbers that overflow to inf: REFUSED / DENY_ONLY.

All of these are OK. Latent, cannot be reached, and not changed here:

- C01: nesting depth of 513 or more is APPROVABLE at the gateway, while the console's `_drop_too_deep_content` drops the arguments, so it offers DENY_ONLY.
- It cannot be reached because MCP ingress `contentpolicy` caps request depth at 128, and `/-/mcp/test` cannot create approvals (it answers -32700).
- If that cap is ever raised past 512, `reviewFields` should refuse depth over the console's limit.
