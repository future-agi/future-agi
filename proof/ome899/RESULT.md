# OME-899 writer redaction fix-forward: result

- BASE: `74e1a91a56b69661ae2edc8b5bfe9c0671dd71e9` (`lane/gateway-connectors-2197/redact-fixfwd`, pinned head checked with `git rev-parse` before starting)
- Branch: `ome-899/writer-redact`. It is new from BASE, had no earlier run, was pushed after every commit, and was never force-pushed or merged.
- Code tip proven: `8d6d8577c49f260765bc8bd64631c30798d41477`. The commit that adds this file sits on top of it and changes only `proof/ome899/`.
- Inputs: `/srv/fleet/inputs/o899/`. SHA256SUMS verified OK (`TASK-OME899-WRITER-REDACT-r2.md` 96fa3cf2…, `TASK-OME899-WRITER-REDACT.md` edeaaed0…).
- Lens report read: `REVIEW-OME32.md` on `origin/ome-32/lens` @ `9b4641a0003dea81b48f5ab13e3dbe2464ef7305`, §3 rows WEP-1..WEP-4 and the §4 probe list.
- WEP-3 gate: `git diff 74e1a91a5 origin/ome-32/redact-fixfwd-r4 -- agentcc-gateway/internal/models/errors.go` was empty at start (r4 head `b4bc5db20`), so errors.go was untouched there and WEP-3 was in scope.
- Not touched: `internal/models/redact.go`, `internal/models/redact_cut.go`, `internal/privacy/**`, and every excluded-by-name path.

Reporting rule: case ids and LEAK/OK only. No probe input, captured body or log line appears here.

## Commits (author and committer `nik13 <oss@futureagi.com>` on all)

| # | sha | subject |
|---|---|---|
| 1 | `1d5c53ad2167ca82368e2488c858eadacd0f20c1` | Stream provider, translator and upstream read errors on the Messages and GenAI stream paths are logged with their credentials redacted |
| 2 | `e36864f21939336f18c2e5fa41bf503f52e72a40` | Request log records replace credentials in a provider error's code and text |
| 3 | `b38c466a0c0c8d0baf3e94d47816d8a76e2b0127` | Redact a credential in the error code of a translated Messages error body |
| 4 | `8d6d8577c49f260765bc8bd64631c30798d41477` | Redact credentials in nested error metadata and replace unreadable metadata with the placeholder |
| 5 | (this commit) | Record the writer redaction proof |

Each item commit carries its own tests and its fix. The fixes call only the shared redactor: `models.LoggedError`, `models.RedactCredentials`, and the package constant `redacted`. No new redaction logic was added.

## Per id

### WEP-1: FIXED

Fix sites (operator log now goes through `models.LoggedError(rc.EndpointType, err)`):
- `internal/server/handlers_anthropic.go:1241`: "provider stream error" in `recordProviderError` on the translated /v1/messages stream.
- `internal/server/handlers_genai.go:979`: "provider stream error" on the translated streamGenerateContent stream.
- Same class, fixed in the same commit:
  - `handlers_anthropic.go:1405` and `handlers_genai.go:965`: "translator stream error".
  - `handlers_anthropic.go:737` and `handlers_genai.go:514`: native relay "error reading … stream".

Left as they are: client-request body read errors and client ResponseWriter write errors. Those values never come from a provider.

Tests: `internal/server/stream_error_operator_log_test.go`
- `TestStreamProviderErrorOperatorLogCarriesNoCredential` has 12 cases: {messages translated, genai translated, messages native, genai native} × {api error with a credential url in its message; api error with a redacted message and a credential in its code (composition); plain error with a credential url in its text}.
  - All 12: **LEAK at 74e1a91a5 → OK at tip.**
  - Each case drives the real handler (`srv.httpServer.Handler`) with a provider that fails mid-stream, and asserts on the operator log record captured from slog. It checks raw, JSON-escaped, query-escaped and path-escaped forms.
- Control: `TestStreamProviderErrorOperatorLogKeepsAPlainError` passes at BASE and at the tip.

### WEP-2: FIXED

Fix site: `internal/plugins/logging/record.go:247`, `rec.ErrorCode = models.RedactCredentials(apiErr.Code)`.

Tests: `internal/plugins/logging/error_credentials_sinks_test.go`
- `TestErrorCredentialsNeverReachTheLogSinks` drives `Plugin.ProcessResponse`. It asserts on three sinks: the request-log entry the real LogFlusher posts, the TraceRecord given to the emitter, and the `request.trace` slog line from the emitter's own worker.
  - `code_holds_credential_url` × {request_log, trace_record, request_trace_line}: **LEAK at 74e1a91a5 → OK at tip.**
  - `redacted_message_and_credential_code` (composition) × the same three sinks: **LEAK at 74e1a91a5 → OK at tip.**
  - `message_holds_credential_url` and `plain_error_holds_credential_url` × 3 sinks: OK at 74e1a91a5 and OK at tip. They are regression guards: BASE already redacts the message there.
- Controls `TestRedactedPlaceholderMessageKeptInTheLogSinks` and `TestPlainErrorCodeUnchangedInTheLogSinks` pass at both trees.
- I re-ran the RED myself after merging: I reverted only record.go to BASE and the six LEAK lines above failed.

### WEP-4 (task item 3): FIXED

Fix site: `internal/translation/anthropic/to_anthropic.go:260`, `Code: models.RedactCredentials(err.Code)`.

Tests:
- `internal/server/anthropic_translated_error_code_credentials_test.go` `TestTranslatedMessagesErrorBodyCarriesNoCredentialFromTheCode` drives the real handler: POST /v1/messages reaches `ErrorFromCanonical`, and the test asserts on the decoded client error body.
- `internal/translation/anthropic/error_code_credentials_test.go` `TestErrorFromCanonicalRemovesACredentialFromTheCode` asserts on the body bytes the translator returns.
- The credential cases in both tests, including the composition case (REDACTED placeholder in the message plus a credential in the code), are **LEAK at 74e1a91a5 → OK at tip**. That is 4 + 4 subtests.
- Controls (`provider_502`, `gateway_timeout`, `content_blocked` unchanged) pass at both trees.

Dialects whose client-visible error.code changes under this item (shape names only, verified by reading each writer):

| Dialect writer | Code field | Before → after |
|---|---|---|
| translation/anthropic `ErrorFromCanonical`: inbound Anthropic on a translated /v1/messages, non-stream (`to_anthropic.go:260`) | `error.code` | **CHANGED**: credential-url-in-code raw → REDACTED; redacted-message-plus-credential-code raw code → REDACTED code; plain-code-provider_502 unchanged |
| OpenAI-compatible `models.WriteError` (`errors.go:246`) | `error.code` | unchanged (already REDACTED) |
| OpenAI SSE `streaming.SSEWriter.WriteError` (`sse.go:83`) | `code` | unchanged (already REDACTED) |
| Anthropic native `anthropicfmt.WriteAPIError` / `StreamErrorEvent` (`anthropicfmt/errors.go:101,135,162`) | `error.code` | unchanged (already REDACTED) |
| Google `genaifmt.WriteAPIError` / `StreamErrorEvent` (`genaifmt/errors.go:77,107,128-142`) | `details[].reason` (error.code is the numeric status) | unchanged (already REDACTED) |
| translation/gemini `ErrorFromCanonical` (`to_gemini.go:120`) | `reason` via `genaifmt.ErrorInfo` | unchanged (already REDACTED) |
| `anthropicfmt.WriteError`, `genaifmt.WriteError`, translation/anthropic `emitStreamError`, translation/gemini `buildErrorEvent` | no string code | not applicable |

So exactly one dialect changes: the translated Anthropic Messages error body.

### WEP-3: FIXED (in scope: errors.go untouched on ome-32/redact-fixfwd-r4 at start)

Fix site: `internal/models/errors.go:282` and `:330` onwards.
- `RedactErrorMetadata` walks every string leaf, at any depth, through `RedactCredentials`. It walks `map[string]any`, `[]any`, `map[string]string`, `[]string`, strings, scalars and `[]byte` directly.
- Any other type goes through its JSON encoding, which is what clients receive: a struct, a pointer, a typed map or slice, `json.RawMessage`, or a Marshaler. That encoding is decoded with UseNumber and the decoded tree is walked. A credential in a byte slice inside such a value fails closed.
- Depth bound: `maxErrorMetadataDepth = 32`.
- Cycle protection: an ancestor-path set of maps and slices for the direct walk, plus encoding/json's own cycle error for everything else.
- **Fails closed:** a value that cannot be walked, a cycle, or a value past the depth bound makes the WHOLE metadata the placeholder `REDACTED`.
- Metadata with no credential in it is returned itself, and the caller's value is never modified.
- Map keys are written unchanged (out of scope; that is the separate lens row P3A-3).

Tests: `internal/models/error_metadata_nested_redaction_test.go`
- `TestWriteErrorRedactsNestedMetadataCredentials` has 15 cases, all through the real `models.WriteError` client body: nested_map_in_map, nested_string_map_in_map, slice_of_strings, typed_slice_of_strings, top_level_slice_of_strings, slice_of_maps, pointer_to_struct, typed_struct_with_credential_field, struct_inside_map, raw_json_with_credential_url, plain_string, within_depth_bound, shared_map_reached_twice, composition_generic and composition_typed. All are **LEAK at 74e1a91a5 → OK at tip**.
- `TestWriteErrorRedactsByteSliceMetadataCredentials` has 8 cases: bytes_top_level, bytes_in_map, bytes_in_slice, bytes_struct_field, bytes_pointer_struct_field, bytes_struct_in_map, bytes_composition and bytes_struct_composition. All are **LEAK at 74e1a91a5 → OK at tip**. These were added after the adversarial verifier found that a credential in a byte slice survived base64 encoding.
- `TestRedactErrorMetadataFailsClosed` has one RED per fail-closed path, each **LEAK at 74e1a91a5 → OK at tip**, and at the tip each returns exactly the placeholder for the whole metadata:
  - Unwalkable: unwalkable_channel_in_map, unwalkable_func_field.
  - Cycle: cycle_map, cycle_slice, cycle_pointer.
  - Depth limit: deeper_than_bound_map, deeper_than_bound_raw_json, deeper_than_bound_composition.
  - How they are asserted:
    - At BASE, encoding/json itself refuses the unwalkable and cycle values, so `WriteError` writes no body. Those cases assert on the `RedactErrorMetadata` return value with a cycle-safe deep search; BASE returns the nested credential raw.
    - The depth-limit cases assert on the `WriteError` client body.
- Controls `TestRedactErrorMetadataKeepsCleanMetadata` (8) and `TestRedactErrorMetadataKeepsCleanByteSlices` pass at both trees.
- The callers `internal/async`, `internal/anthropicfmt` and `internal/streaming` were run with `-race`: all pass.

## Adversarial verification (one verifier per fix; scratch probes, never committed)

| Item | Probe file sha256 | Cases | LEAK at tip, in scope | LEAK at tip, out of scope (shared redactor's limits) |
|---|---|--:|--:|--:|
| WEP-1 | `3158e880ee1eb5683bfc461c9049e4f84c845ebcdbae67f1ea1dd02085e22f2a` | 20 | 0 | 4 (P05, P08, P15, P16) |
| WEP-2 | `22c350039da8cd3b4dc0b7bb2e821fe91a25e031d6347e3a21fc0c61777bcad7` | 41 | 0 | 6 (oos_code_json_escaped_url, oos_code_percent_encoded_url, oos_code_bearer_text, oos_code_bare_api_key_pair, oos_code_username_only_userinfo, oos_code_unlisted_param_x_api_key) |
| WEP-4 | `476f3346b47f311b86ca988382ff1574c3641fa642c445eabe46dc8a4a04de97` | 19 | 0 | 1 group (unit/*/{bare-key, bearer-text, percent-encoded-url}) |
| WEP-3 | `b81c008ff46497b77a7d7663e5b3a35a399c16ecf2f903ea0c8f458a2e88b349` | 45 | 3 at the first fix (bytes_top_level, bytes_in_map, bytes_struct_field) → fixed by the byte-slice cases above, folded into commit 4 | 7 (bearer_text, percent_encoded_url, credential_in_map_key, stateful_marshaler, plus 3 controls on the top-level message) |

Out-of-scope cases are shapes the shared `RedactCredentials` does not cover (Bearer text, percent-encoded URLs, bare key pairs, unlisted parameter names). They leak through every writer at both trees, and the fix belongs in redact.go, which OME-32 owns. The other out-of-scope cases are map keys (P3A-3) and a MarshalJSON that answers differently on a second call.

All verifiers also found: RED rechecks confirmed; no ticket codes in test names, comments or commit subjects; author and committer nik13; no forbidden file touched; no test prints a value.

Follow-ups found, not in this task's files (same class, writer outside ownership):
- `internal/server/stream_end_assistants.go:58-62` `assistantsStreamErrorEvent` writes code, message, type, param and metadata raw.
- `internal/server/handlers_responses.go:613-629` `responsesStreamErrorEvent` writes code, param and metadata raw.

## Proof (BASE vs tip, one tree at a time)

Toolchain (raw):
```
$ go version
go version go1.26.10 linux/amd64
$ go env CC
/home/fleet/toolchain/cc
```
- `CC` is a wrapper that runs Ubuntu `gcc-13 (Ubuntu 13.3.0-6ubuntu2~24.04.1) 13.3.0` with `--sysroot` over the unpacked, apt-verified `gcc-13`/`libc6-dev`/`binutils` packages. The VM had no sudo.
- `CGO_ENABLED=1`, no zig. `GOTOOLCHAIN=local`.
- The Go toolchain is the `golang.org/toolchain@v0.0.1-go1.26.10.linux-amd64` zip from proxy.golang.org. Its h1 is `5VAGHlY8yl8pTPVSNIez3SNMy6fWabs+QMR25f3oMT0=`, which matches sum.golang.org.

Runs:
- BASE: 05:20Z–06:08Z. Tip: 06:08Z–06:50Z, started after BASE finished.
- Every command was `go test -race -count=1 -json -timeout 0`.
- Each tree had 6 shards, each in its own git worktree checked out at that tree:
  - s0: `TestSpendGuardLaunchEnvelopeParity` alone.
  - s1: `./internal/plugins/logging/... ./internal/translation/... ./internal/models/...`.
  - s2–s5: the rest of `internal/server`, split round-robin from `go test -list .` with anchored `-run` selectors.
- `-timeout 0` is what gives `TestSpendGuardLaunchEnvelopeParity` its terminal event (pass at both trees; base 2647 s, tip 2394 s).

| Gate | BASE 74e1a91a5 | Tip 8d6d8577c |
|---|---|---|
| `go vet ./...` | exit 0 | exit 0 |
| internal/server `go test -list .` (Test/Example/Fuzz, Benchmarks excluded) | 2013 (sha256 of sorted list `fd2ee843…77ec`) | 2016 (`05aafb35…f502`; +3 new tests) |
| Top-level internal/server tests with a terminal event (s14 union) | 2013, missing none, unexpected none: **union = list** | 2016, missing none, unexpected none: **union = list** |
| Terminal test events (pass/fail/skip) | 44871 / 227 / 1663 | 44944 / 227 / 1663 |
| Packages | 5 pass, 1 fail (internal/server) | 5 pass, 1 fail (internal/server) |

- **PASS_TO_FAIL: 0 (EMPTY).** No id needed isolated reruns; `reruns/no-pass-to-fail.txt.gz` records that.
- FAIL_TO_PASS: 0. ABSENT_TO_FAIL: 0. PASS_TO_ABSENT: 0. ABSENT_TO_PASS: 73 (the new tests and their subtests; listed in `compare.txt`).
- BASE and tip fail the same 228 ids (package-level fail included): 30 top-level internal/server tests and their subtests.
  - Most are spend-cap, run-budget and strict-run tests, for example TestCap*, TestR2*/TestR3*, TestStrictRun*, TestUnion*, TestStreamHold_AnswerOverTheBoundIsRefused and TestMessagesRunBudgetAdmissionRunPolicy.
  - They are not changed by this work. Their list is in `compare.txt` (BASE_FAIL / HEAD_FAIL).
- The three new internal/server tests shift the round-robin shard membership at the tip by a few names. Selectors are per-test, so no id ran twice or was skipped (union check above).

Artifacts here:
- `base.json.gz` (sha256 `9158d60615051027aea47dc8a585da4eb8f52328f7f1ecab9514368e1e9532ff`) and `head.json.gz` (`0b4ff31d687837db73791cbd01a9114c346303230b832ba2427f5f865647c446`). Both are the `-json` streams with fields Time/Action/Package/Test/Elapsed plus Shard.
  - `output` events are dropped, so no captured test text is archived. That follows the rule against printing credential-shaped values.
  - gitleaks over both decompressed streams: 0 findings.
- `server-list-base.txt` and `server-list-head.txt`, `compare.txt`.

## gitleaks

`gitleaks git --log-opts="74e1a91a5..HEAD"` (gitleaks v8.21.2, built from the Go module proxy): 4 commits scanned (the code commits), **no leaks found**. Rule + path:line: none. The final commit adds only this directory: its text has no credential-shaped value, and the JSON streams were scanned above.
