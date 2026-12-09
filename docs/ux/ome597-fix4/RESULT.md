# OME-597 fix 4: combined explanation and item limits, the four no-wrong-input paths, the harness redirect guard, the CI receipt check, and plain TS refusals

Branch `ome-597/runner-upload`. It was fast-forwarded from BASE `b8fe302c7358d8b3a1868327e7c4e7eb585b0eef`, with no force-push and no merges. It was pushed after every commit.
Code head: `35ee9aac7b5b89ad16aa2c6a64ec479f1eb1920c`. This RESULT is the next commit on top of it.
Every commit has `nik13 <oss@futureagi.com>` as author and committer, and none has a trailer.

| Commit | Item |
|---|---|
| 67138f6f | 1 + 2, Python: combined code-point and byte cut; deep copy per try and per score; fixed row and example id; refuse an `id` column or repeated column names; column order counts as a change |
| cce9730e | 1 + 2, TypeScript: the same, with `structuredClone` |
| 25182e3e | 5, TypeScript: every remaining refusal path prints one plain line |
| 2b85aeb0 | 3, Agent Harness: all 5 keyed calls go through the no-follow `api()`; the receipt is written only after a 2xx results and a 2xx record |
| 9f36669b | 3, Agent Harness: an unexpected status prints a one-line diagnostic |
| 35ee9aac | 4, CI: publish the receipt only when it is exactly one UUID line |

Files changed:
- generators: `snippets/python.js`, `snippets/typescript.js`, `snippets/harness.js`, `snippets/ci.js`;
- tests in `RunSources/__tests__/`: `runnerUpload.execution`, `runnerUploadTs.execution`, `harnessRunner.routes`, `ciComment.execution`, and the new `runnerUploadTsPlain.execution`.

No backend file and no fixture changed.

## 1. C1-b / MN-5 regression: DONE (both runners)

- **The bug.** The byte pass cut the explanation and then appended the 14-code-point marker again, without checking the 16384 code-point budget.
- **The fix.**
  - `shorten_text` / `shortenText` now take the code-point budget, and the marker counts against both budgets.
  - Python asserts both limits on each item before upload. TS refuses the upload plainly, before the first batch, if either limit would be exceeded.
  - The 1 MiB item cap and its canonical-encoder measurement are unchanged.
- **RED → GREEN**: five astral-heavy explanations at exactly 16384 code points, in an item 1 byte over the cap, among 201 tries. The fake enforces the server's 16384-code-point and 1 MiB limits.
  - `run_and_upload.py preserves inputs and result limits uploads every batch when a full explanation also needs a byte trim`. At BASE only 100 tries were accepted, because batch 2 got a 400.
  - `run_and_upload.ts input isolation and combined upload limits keeps both limits on score explanations and records all 201 tries`. At BASE batch 2 got a 400 and the run exited 1.
- **Verifier.** At TIP both runners sent a 1,047,832-byte item with each explanation at 16384 code points. All 201 tries were accepted (100/100/1), then recorded, with a receipt. At BASE: 16,396 code points per explanation and 100/201 accepted.
  - Own orders N05 (BMP-only, an item exactly at 1,048,576 bytes, kept uncut) and N06 (205 tries, with mixed astral and BMP cuts at three tries) pass in both runners.
  - At BASE, N06 stopped after 58 tries.

## 2. No output recorded against an example whose input changed, 4 paths: DONE (both runners)

1. **(a) In-place mutation across tries.**
   - Each try receives a fresh deep copy of the stored row: `copy.deepcopy` in Python, `structuredClone` in TS. So does each score call.
   - Two tries never share an object, at any concurrency.
2. **(b) The agent rewriting the row id.**
   - The row id and example id are fixed as job fields before any user code runs.
   - The result's `example_id`, the span attributes `fi.row_id` and `fi.experiment.example_id`, and the printed `<row> try N` line all use those fixed values. Nothing reads `row["id"]` after the agent returns.
3. **(c) A real column named `id`.**
   - Refused where the table's `column_config` is read, before any capture, create or other POST.
   - Exit 1, with one line: `This dataset has a column named "id", which the runner uses for the row id; rename the column and run again.`
4. **(d) Repeated column names.**
   - Refused at the same point, before any POST. Exit 1, with one line: `This dataset has two columns named "<name>"; rename one and run again.`
5. **Column order.** For a person-saved version, a difference in column order between the saved `metadata.columns` and the live table now counts as a change, so it makes a capture. That is lens 3's order 29.

- **Python.** The live table is now read before the agent module is loaded, so a refusal comes before any setup.
- **RED → GREEN** (py and ts). Every test failed at BASE on a behavioural assertion:

  | Test | Failure at BASE |
  |---|---|
  | `… each agent and scorer sees the stored nested input at concurrency 1` / `… concurrency 2` (py); `… the agent and scorer each see the stored nested input with concurrency 1` / `… 2` (ts) | the second try got the mutated value |
  | `… files each result under its own example when the agent rewrites the row id` (py); `… files and prints tries under their original row when the agent rewrites id` (ts) | the results were filed under the opposite examples |
  | `a dataset column named "id" is refused before anything is sent` (py, ts) | exit 0, and the run was uploaded |
  | `… refuses repeated column names in a reordered live table before anything is sent` (py); `… refuses a reordered dataset with duplicate column names before anything is sent` (ts) | exit 0 |
  | `… captures a pure column reorder before running the agent` (py); `… captures a pure column reorder from the saved version` (ts) | no capture POST |

- **Two BASE test ids were replaced on purpose.** They asserted the exact behaviour that lens 3 ranks MAJOR (L3-MJ-2a): a real `id` cell silently replaced by the row UUID, while the run is still pinned to the stored example.
  - The two old ids are:
    - `run_and_upload.py against a fake model-hub a dataset column named "id" does not replace the row id`;
    - `run_and_upload.ts against the real routes' limits and answers a dataset column named id does not replace the row id`.
  - The same scenarios now assert the refusal under `… a dataset column named "id" is refused before anything is sent`.
  - Kept as they were, those 2 ids would fail at TIP. They are the only BASE ids missing at TIP.
- **Verifier**, at TIP and BASE, in both runners:
  - Lens 3 orders 26, 27, 28, 29 and 40, and the L3-MJ-2b duplicate-name reorder: **all pass at TIP, all fail at BASE.**
  - Lens 3 order 01 and a sample of orders 02–25: unchanged in both trees. Unchanged rows still make no capture, and edited rows are still captured.
  - Own orders, all passing at TIP:
    - N01: columns `ID` and ` id`, which are distinct keys and not refused;
    - N02: `é` vs `e` + U+0301, with no false collision;
    - N03: a closure mutating an earlier try's row;
    - N04: concurrency 8 with separate agent and scorer mutations;
    - N10: an `id` column or a repeated name only on the second table page, under `all`, `failed`, `new` and an id list. Exactly 2 table GETs, one plain line, 0 POSTs.

## 3. Agent Harness redirect guard: DONE

- `harness.js` imports the code runners' `PY_API`. Only its declaration in `python.js` changed, from `const` to `export const`.
- The table read, run plan, run items, results and record now all use `api()`: `allow_redirects=False`, and any 3xx exits with the plain `FI_BASE_URL answered <code> with a redirect to <scheme://host>; …` line.
- `FI_UPLOADED_RUN_FILE` is written only after every results batch and the record have returned 2xx. A 1xx or a bare 3xx no longer counts as success.
- **RED → GREEN** (`harnessRunner.routes.test.js`, real loopback servers, with a second port as the redirect target):
  - `HTTP 302|307 refuses a redirect at table read|run plan|run items|results|record` (10 tests). At BASE the target got 1–2 requests carrying the FI headers, and the run exited 0 and wrote a receipt.
  - `refuses a bare 307 on results before a record could acknowledge it`. At BASE: record was called, exit 0, and a receipt was written.
  - `does not acknowledge an informational response at results` / `… at record` (HTTP 103). At BASE: exit 0 and a receipt.
  - Control `writes a receipt after results and record both succeed` passes at both trees.
- **Verifier.** It re-ran the 10 redirect cases: 0 requests and 0 FI headers at the target, no later call, no receipt. Own order N07 (a relative `Location` on a 308 at results) is refused, with no request to the relative path.

## 4. CI receipt check: DONE

- The publish step accepts only a receipt of exactly one UUID, the shape `ciComment.js` checks, with or without a final LF.
  - A blank, whitespace-only, tab-only, non-UUID, multi-line, CRLF, NUL-carrying, space-padded or oversized receipt fails the step with `::error::The runner's upload receipt is not a run ID.`
  - In those cases `GITHUB_OUTPUT` is not touched.
  - A missing or empty file still gives `::error::No run was uploaded.`
- **RED → GREEN** (`ciComment.execution.test.js`): 9 `rejects an upload receipt with … without changing job output` tests (spaces, tab, non-UUID, a second line, leading spaces, trailing spaces, trailing garbage, a blank line, a NUL byte).
  - At BASE each exited 0 and published a bad `run_id`.
  - `publishes an upload receipt with an uppercase UUID and no trailing newline`: at BASE it failed with "No run was uploaded".
  - Control `… lowercase UUID and a trailing newline` passes at both trees.
- **Verifier.** Own order N08 covered CRLF, a trailing CR, a NUL prefix or suffix, repeated lines, an oversized tail, and the four valid case and LF variants. All passed.

## 5. TS refusals print one plain line: DONE for the listed paths

- `api()` now calls `fail()` for:
  - a non-2xx answer;
  - a fetch rejection;
  - a 2xx answer whose body is not `{result: <object>}`.
- `fail()` collapses the message to one line. The top-level `main().catch` prints one plain line instead of the error object.
- A run-items 404 on any page now gives the same "run … was not found for these keys, or the dataset version it ran on was deleted" line as the run read.
- A fetch rejection prints `Could not reach FI_BASE_URL (<scheme>//<host>): …` and never the URL's userinfo.
  - When the URL carries userinfo, the reason is replaced with "remove the username and password from FI_BASE_URL", because Node can echo the full URL.
  - This also closes MN-10a.
- **RED → GREEN**: 18 tests in the new `runnerUploadTsPlain.execution.test.js`. At BASE each printed a stack, multi-line text or the userinfo, or accepted a malformed body. They cover:
  - table read 403;
  - capture save 422;
  - version-items 503;
  - run-items 500;
  - results 422;
  - record 503;
  - run-items 404 at offsets 0 and 500, in `failed` and `new` mode;
  - a multi-line 409;
  - a null table body;
  - invalid version-items JSON;
  - a run-items, results or record body with no `result`;
  - a network rejection;
  - userinfo on a rejection.

  Each asserts exit 1, exactly one stderr line, and no later POST.
- **Verifier**: confirmed at TIP; at BASE every case printed a stack.

## Proof

Everything ran on this VM, one tree at a time per suite. Tooling:
- docker image with node 22.18.0, Python 3.11 and `requests` 2.31.0;
- vitest, one file per run, 300 s cap;
- deps from `frontend/yarn.lock`.

**Whole `frontend/src/sections/common/RunSources` folder** (`__tests__`, `endpoint/__tests__`, `recipe/__tests__`):

| Tree | Files | Tests | Passed | Failed | Skipped |
|---|---|---|---|---|---|
| BASE b8fe302c | 66 | 948 | 946 | 0 | 2 |
| TIP 35ee9aac | 67 | 1003 | 1001 | 0 | 2 |

- **PASS_TO_FAIL by id: EMPTY (0).** FAIL_TO_* = 0.
- There are 57 new ids, and all of them pass.
- 2 BASE ids are missing at TIP: they are the replaced `id`-column tests described in item 2.
- Banned title words (charge|billing|credit|money|cost|double|paid) in the new ids: 0.

**Django**:
- Files: `model_hub/tests/test_your_code_runner_upload.py` + `test_your_code_runner_snapshot.py`.
- Run in python:3.11 with deps from `uv.lock`, against `futureagi/docker-compose.test.yml` (Postgres 16; compose project `o597fix4-dj`, brought down with `-v` after each run), through `bin/test --no-services`.
- BASE: **4 passed**, 0 failed, 0 errors (JUnit).
- TIP 35ee9aac: **4 passed**, 0 failed, 0 errors (JUnit, 848 s).
- Ids at both trees: `test_runner_requests_finish_a_run_listed_in_the_experiment`, `test_another_organizations_key_sees_none_of_the_runner_requests`, `test_old_experiment_results_path_is_not_a_registered_route` and `test_runner_snapshot_of_one_row_is_not_the_latest_version`.

**eslint**: 0 errors and 0 warnings (`--max-warnings=0`) on all 9 touched frontend files.

**gitleaks 8.30.1**: `git --redact --log-opts=b8fe302c..35ee9aac` scanned 6 commits and found no leaks.

**Commits**:
- 6 code commits, plus this RESULT;
- merges: 0; trailers: 0;
- author and committer: nik13 on every commit;
- fast-forward of b8fe302c;
- no commit message contains charge, billing, money or paid.

## Method

- **5 implementation lanes** (gpt-6.2-sol): py, ts, tsp, harness and ci. Each worked in its own worktree from b8fe302c, wrote its tests first and ran them RED against the unfixed code, then fixed the code. I cherry-picked the lane commits in order, with no conflicts, and pushed after each one.
- **1 lane** ran the Django proof.
- **1 adversarial verifier** (gpt-6.2-sol) replayed lens 3's orders 01, a sample of 02–25, 26–29, 40, L3-MJ-2b, MN-5, L3-MJ-3, MN-L3-1, MN-L3-2 and MN-L3-3 at TIP and BASE in both runners. It then added 10 orders of its own (N01–N10). Its findings are below. It removed its scratch files, and both worktrees were clean afterwards.

## Left open (not named in this task; listed, not fixed)

The verifier found these. Each reproduces at BASE, so none is new in fix 4.

- **Retry pinned to an existing runner capture ignores a pure column reorder** (MAJOR, pre-existing; `python.js:1045-1056`, `typescript.js:283-286`).
  - The order check added here covers person-saved versions only. A runner capture stores its input as an object with no order array, and jsonb does not keep key order, so a reorder with the same names and values reuses the capture.
  - An order-sensitive agent (`list(row)` / `Object.keys(row)`) is then recorded against it.
  - Fix: store the column order in the capture's metadata and compare it, or treat every capture as order-changed. The second option means one capture per retry, which is MN-7.
- **L3-MJ-4: a malformed run-items page in TS is read as an empty history.**
  - `{"result":{"has_more":false}}` with no `items` is accepted (`typescript.js:380-388`).
  - With fix 4 a body with no `result` object is now refused, but a missing `items` array is not.
- **TS acknowledges an object-shaped but empty results answer** (MAJOR, pre-existing; `typescript.js:224-229,731-747`).
  - A 200 `{"result":{}}` on results is followed by record and a receipt.
  - Fix: check the results route's response contract (run id and accepted items) before counting a batch as uploaded.
- **L3-MJ-5**: TS stores NaN and ±Infinity as `null`.
- **L3-MJ-6**: TS reads `--rows all,<uuid>` as the mode `all`.
- **MN-L3-2, Python half**: a run-items 404, or a page with no `items`, prints a traceback. There is still 0 POSTs and exit 1.
- **MN-L3-4**: one canonical-invalid value (a lone surrogate, NUL, or deep nesting) blocks the later batches. Python non-finite values fail inside `requests`.
- **MN-1, MN-4, MN-7, MN-8, MN-9, MN-10b, C1-a (a fixed `--run` on later triggers) and C1-c (10 MiB snapshot)**: unchanged from lens 3.
- **NIT**: NT-L3-1 (fix3 RESULT wording), NT-L3-2 (no per-try "cut short" line when only an explanation is cut), and NT-1, NT-2 and NT-3: unchanged.

## Format-patch

- The code commits: `git format-patch --stdout b8fe302c..35ee9aac` is 89915 bytes, sha256 `d4a760b2cbc5aa2d8d6add192a4ce38ed8c22a4237652ce74b0b5bd35de36a52`.
- With this RESULT: `git format-patch --stdout b8fe302c..origin/ome-597/runner-upload` regenerates it from the pushed branch.
