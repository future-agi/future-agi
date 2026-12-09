# OME-260 fix C: one usage event per import chunk, image slot and collector submission

Branch `ome-260/fix-c`, cut from `f564632324d276d34d8096f5446ba4bf58389cea` (`origin/ome-146/seal-fixes-final`). The census `docs/ome260/USAGE-RETRY-CENSUS.md` @ `03334a1d32a98ca72750cd790823635799350271` was verified to sit on that base before work started. The usage consumer is excluded code, so this work relies only on its documented contract: one usage event per event ID. No excluded path was opened.

## Per-site table

| Site | Key used | When an input is missing | RED ids | Status |
|---|---|---|---|---|
| T09 · spans / trace roots to dataset | `uuid5(14b691f7-b00d-42df-a7ce-1eeecf863fe8, "{operation_id}:{chunk_index}")`. `create_new_cells` mints one `operation_id` (uuid4) per accepted import request. It passes `(operation_id, chunk_index)` as a new trailing activity argument, `import_chunk`, to every chunk. Temporal activity retries and the `delay()`-failed synchronous fallback reuse the same pair. A second import request, or another chunk of the same import, gets a different ID, even for identical spans. | Old 6-argument in-flight activities and direct writers (for example the receipt-backed T10 bulk path) pass no identity. The event is emitted without `event_id`, so it gets a fresh ID exactly as before. Usage is never dropped. | `tracer/tests/test_dataset_import_usage_replay.py::test_import_chunk_replay_reuses_one_usage_event_id[activity-retry]`, `…[sync-fallback]` | **DONE (event ID)**. The census's receipt + outbox part is **NOT DONE**: it needs a model and migration, which are out of scope. See below. |
| B02 · image bytes | `upload_image_to_s3(..., usage_event_id=)` passes `event_id` to the existing `OBSERVE_ADD` event. **File import, IMAGE cell:** `uuid5(083187f1-…, json[dataset_id, cell_id, 0, sha256(staged source), cell.updated_at])`. **File import, IMAGES cell:** `uuid5(083187f1-…, json[dataset_id, cell_id, slot index, sha256(staged slot source)])`. **Hugging Face:** `uuid5(ddae96df-…, json[dataset_id, preallocated row_id, column_id, 0])`. **Trace media (otel.py):** `uuid5(00bbfe7b-…, json[project_id, canonical trace UUID hex, span_id, flattened attribute key incl. attachment index])`. The digest is always combined with the durable cell + slot (+ revision), never used alone. | A missing dataset, cell, row, column, project, trace or span identity, a missing cell revision, or an unparseable trace ID gives `usage_event_id=None`. The event then gets a fresh ID. An own-storage URL still short-circuits before upload, as before. | `model_hub/tests/test_image_upload_replay.py::test_media_batch_retry_reuses_each_slot_event_until_the_source_changes[image-1]`, `…[images-2]`, `::test_huggingface_image_retry_reuses_the_event_for_the_import_row_and_column`, `::test_restaging_an_earlier_image_starts_a_new_upload`, `::test_import_image_without_a_complete_identity_still_records_each_upload[missing-revision]`; `tracer/tests/test_span_image_upload_replay.py::test_span_redelivery_reuses_each_image_slot_event_across_conversion_paths`, `::test_span_redelivery_reuses_image_events_for_equivalent_trace_id_encodings` | **DONE** |
| T01 · collector multi-trace export | A multi-trace export gets dedup key `multi-trace:v1:` + SHA-256 over the length-prefixed authenticated org ID followed by the sorted, de-duplicated `(stamped fi.project_id, trace_id, span_id)` of the accepted spans. The existing emitter turns the key into a UUIDv5. This hashes span **identity**, not payload: identical content exported again under new span IDs, or a later batch adding spans to a seen trace, gets a new ID. The same spans under another org or project also get a new ID. The single-trace (T02) key and both meters are unchanged. | A missing org or stamped project, or an all-zero trace or span ID, gives an empty key, so the event gets a fresh random ID. The loop fix also applies this to a single all-zero trace ID, which previously collapsed every such export onto one ID. | `fi-collector/pkg/server TestAcceptedMultiTraceExportReusesUsageEventIDOnRetry` (`/storage`, `/events`), `TestAcceptedExportsWithoutTraceIDsRecordFreshUsageEvents` | **DONE (event ID)**. Re-admission drift is NOT DONE (see below). |

## Commits (oldest first; author and committer `nik13 <oss@futureagi.com>`; each pushed right after it was made)

| Commit | Site | Role |
|---|---|---|
| `d603bf67a8b66cddef86173716e5fcd886d4e892` | B02 | RED |
| `e04462f81478eab82a904b7eeb20547117722e7b` | B02 | fix |
| `52401839814bb424cf4a831ec3203d3a69e83d9c` | T09 | RED |
| `fa7cc2583650d9e3fca6569f3803502e04244020` | B02 | verifier-loop RED |
| `bebbfefe9f60b095c3186fda272d334e963aced9` | B02 | verifier-loop fix |
| `6fc1d9e9bdd768d35877890558f2f930f6982d0a` | T09 | fix |
| `c6a7647bcfd260b23b3a74527ac0ad3a756988a2` | T01 | RED |
| `85839d4697ff16f42c73358deaaf8e99d05f1c9c` | T01 | fix |
| `c766a968b6bddedc2c1441a630bb2f554552b315` | T01 | verifier-loop RED |
| `32f2088320281457e05ebfd417dc5117abb97ab6` | T01 | verifier-loop fix |

## Proof

- **RED ids FAIL at base, PASS at tip (Python).** I copied the four new or changed test files into a detached base worktree at `f5646323` and ran them (`pytest -n 4`, Postgres/Redis/ClickHouse/MinIO from `futureagi/docker-compose.test.yml`): 12 failed, 14 passed. All 11 RED ids listed above are among the 12 base failures. The other one, `test_import_image_event_is_scoped_to_the_dataset`, also fails at base. At the tip, `test_dataset_import_usage_replay.py`, `test_image_upload_replay.py` and `test_span_image_upload_replay.py` all pass.
- **P2F (Python, new and changed files).** One parallel tip run showed 1 failure and 3 errors in `tracer/tests/test_dataset_import_source_context.py`. A serial re-run of that file at the tip gave 11 passed, 0 failed, so those were parallel-database flakes. The same file also errored or failed under `-n 4` at base. **P2F by id over these files: EMPTY.**
- **Go (`fi-collector`), golang:1.25.** At base, both RED tests FAIL: `TestAcceptedMultiTraceExportReusesUsageEventIDOnRetry` (storage and events) and `TestAcceptedExportsWithoutTraceIDsRecordFreshUsageEvents`. At the tip, both PASS. `go vet ./pkg/auth/ ./pkg/server/` is clean. `go test -race -count=1 ./pkg/auth/ ./pkg/server/` at the tip: `ok` for both packages (auth 172.7s, server 116.8s), so no Go test fails at the tip and **Go P2F is EMPTY**.
- **Writer runs at the tip.** T09 ran 18 related tracer test files plus one id: 269 passed, 3 failed. All 3 fail identically at base: two invalid `project-A` UUID fixtures and `Custom eval config not found`. B02 ran 12/12 of its replay tests passing; its wider 54-file run was not compared to base in full.
- **NOT COMPLETE: full touched-folder comparison.** A full run of `tracer/tests`, `model_hub/tests` and `tfc/utils/tests` (about 67k collected items) did not fit the time limit. Under xdist the collection differs per worker, because some parametrized ids contain random UUIDs. A 4-way split run hit environment errors from concurrent agents sharing the same test database names; the `DATABASE_URL` suffix is not honoured by the test settings. A base-only run of the 98 test files in those folders that reference the changed modules reached 99% and then hit its 40-minute cap before writing its report. The tip side of that run was not executed. So P2F over the **whole** folders is **not established**; it is established only for the new and changed test files and for the Go packages.
- **gitleaks** (`zricethezav/gitleaks`, `git --log-opts=f5646323..HEAD`): no leaks found. It was re-run after this file was committed.
- **Naming and attribution.** No commit message contains charge, billing, money or paid. No new test name contains the banned words. Every commit is authored and committed by `nik13 <oss@futureagi.com>`. There are no trailers or merges, and nothing was force-pushed.

## Verifier findings (one adversarial verifier per site, one fix loop)

**T09.** Five findings. The verifier confirmed reuse of one ID for: replay after publication, worker exception after emit, overlapping workers, queued-worker-publishes-before-fallback, and fallback-first ordering. Different imports, chunk positions, datasets, orgs and projects never shared an ID. A missing identity still emitted a fresh event. All five findings are real and **out of scope**, so the loop made no commit:
1. *Rollout order.* Pre-upgrade workers reject the new 7-argument payload. Deploy workers that accept both argument lists, and drain old `tasks_l` pollers, before the producer that sends `import_chunk`.
2. *HTTP re-POST after a partial 500.* A client re-POST of the same append mints a new operation ID, so the already-committed chunk 0 is recorded again. Next step: durable request admission keyed by a caller-supplied idempotency key scoped to tenant + destination, which persists the operation ID and chunk inputs.
3. *Lost publication.* The post-commit emit is best-effort and swallows errors, so a lost event is missing (not duplicated). Next step: outbox entry in the row transaction.
4. *Legacy 6-argument replays* still get fresh IDs, by the required fresh-event fallback.
5. *Duplicate rows and cells.* Keyed replays still write duplicate rows/cells; only usage is deduplicated. Next step: a unique `(import_operation_id, chunk_index)` receipt plus one outbox entry in the same transaction as rows and cells, with replays returning the stored result. This needs a model and migration outside the T09 file scope.

**B02.** Four findings.
- **FIXED** (`fa7cc258` RED, `bebbfefe` fix): equivalent trace-ID encodings (hyphenated vs hex) produced different IDs; the trace UUID is now canonicalized.
- **FIXED** (`fa7cc258` RED, `bebbfefe` fix): restaging an earlier image (A → B → A) in a single-IMAGE cell reused the first ID; the key now includes the persisted cell revision.
- **FIXED** (`fa7cc258` RED, `bebbfefe` fix): the Hugging Face test bypassed the activity retry boundary; it now drives `process_huggingface_dataset_activity.run_sync` with a failure after emit.
- **OUT OF SCOPE**:
  - If trace ingestion rolls back a newly created project, the retry gets a new project UUID and a new image ID. Next step: make project allocation, or a project-scoped attachment receipt, durable before the first upload, in `tracer/views/observation_span.py` and `tracer/utils/trace_ingestion.py`.
  - Restaging the same URL into the same slot of a multi-image (IMAGES) cell reuses its ID. Next step: a per-slot edit revision written by `model_hub/views/develop_dataset.py`.

**T01.** Two findings.
- **FIXED** (`c766a968` RED, `32f20883` fix): exports whose only trace ID is all-zero shared one ID; they now get fresh IDs.
- **OUT OF SCOPE**: a byte-identical redelivery whose project admission changes between attempts (a span rejected on one attempt, accepted on the next) yields a different accepted set and so a new ID, and the overlap is recorded twice. Keying on the original pre-drop submission instead would suppress the newly admitted spans. Next step: a durable tenant/workspace/project-scoped submission receipt before per-attempt drops (`fi-collector/pkg/server/project_retry.go` and the admission path) that replays the original acceptance outcome.

Process note: the T01 writer and fixer left their changes uncommitted, taking the computed assignment as no authorization to commit. The main agent split their tested work into the RED → fix → RED → fix commits above, re-ran each RED at its parent, and pushed each commit.

## Other notes

- `tracer/utils/otel.py`: project resolution now runs before attribute processing in both conversion paths, so the trace-image key can include the project. In the REST path (`convert_otel_span_to_observation_span`), `get_or_create_project` therefore runs before media upload rather than after.
- `tracer/tests/test_dataset_import_source_context.py`: dropped only an assertion that the activity takes exactly six positional arguments; it still checks the sixth (`source_context`).
