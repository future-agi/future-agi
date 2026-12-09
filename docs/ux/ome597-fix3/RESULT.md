# OME-597 fix 3: a retry after an edit never records against an old example (MJ-1), plus the data-loss minors

Branch `ome-597/runner-upload`. It was fast-forwarded from BASE `fa7c2ef7d7c9fe6e325e9603ae08fa322e1f87f0` with no force-push and no merges, and it was pushed after every commit.
Code head: `85482a220d7a5cf2108159d6defda36c2e50eb91`. This RESULT is the next commit on top of it.
Every commit has `nik13 <oss@futureagi.com>` as author and committer, and none has a trailer.

| Commit   | Item                                                                                                                                                     |
| -------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 4d0d45b4 | 1. MJ-1: `--rows failed\|new` snapshots a row edited since the `--run` run's version, and pins the retry to that snapshot                                |
| d542178d | 2. C1-d: an ordinary run (`--rows all`, or an id list) snapshots edited rows, and pins the run to that snapshot                                          |
| aad5d04d | 3. MN-5 / C1-b: an explanation over 16384 characters, and an item over 1 MiB, are cut, and every batch is uploaded                                       |
| 82768b94 | 4. MN-6 / C1-a: CI publishes only the run id the runner acknowledges after its upload, and fails when nothing was uploaded                               |
| 85482a22 | 5. MN-2 / MN-3: a run read that cannot be used gets one plain line (TS 4xx, a null body, 5xx in both runners), and a bad `dataset_version_id` is refused |

Files changed: `snippets/python.js`, `snippets/typescript.js`, `snippets/ci.js` and `snippets/harness.js`. Tests changed in `RunSources/__tests__/`: `runnerUpload.execution`, `runnerUploadTs.execution`, `runnerUploadRedirect.execution`, `ciComment.execution` and `harnessRunner.routes`. No backend file and no fixture changed.

## 1. MJ-1: FIXED (both runners)

- **Selection.** Selection still maps through the version that run R used, so fix2's M2 is unchanged: `run_version` / `runVersion` are untouched by this commit.
- **Execution.** Before the run is created, each picked row is compared with the item that the version to be pinned holds for it. A row that is missing or changed makes the runner save a capture of the picked rows (`metadata.capture = external-runner-v1`, parent = R's version). The new run is pinned to that capture, and its example ids are read from the capture. No output is recorded against an example whose stored input differs from what ran.
- **Comparison** (`matches_input` in Python, the same rule in TS):
  - **Runner capture.** Its stored input must equal the row exactly, keyed by column name.
  - **Person-saved version** (`metadata.snapshot_format = dataset-rows-v1`, input `{"values": {column_id: value}}`). Two things must both match the live table:
    - the stored values by column id;
    - the saved column id → name map, because the agent reads values by name, so a rename or a swap counts as a change.
  - **Anything else** counts as changed: an unknown shape, a missing input, or a cell value that was transformed. A false "changed" only costs one extra capture, while a false "unchanged" would be silent wrong data.
- The row handed to the agent is unchanged. The live values by column id are kept in a separate map (`LIVE_INPUTS`).
- If a row id appears twice while the table pages are read (the table changed mid-read), the run stops before any POST and asks to try again. Otherwise a later copy of a row could validate an earlier one.
- **RED ids**, Python (`runnerUpload.execution`) and TS (`runnerUploadTs.execution`). At BASE each failed with "No capture POST":
  - `--rows failed snapshots an edit saved after the earlier run`
  - `--rows new snapshots an edit saved after the earlier run`
  - `--rows failed snapshots swapped column names`
  - `--rows failed refuses a row repeated across live pages`. At BASE the run continued with no refusal.
- **Controls.** Unchanged rows make no capture and pin V or latest as before; this is covered by the existing tests, which keep their ids and now use a fake that serves real item `input`.

## 2. C1-d: FIXED (both runners)

- The ordinary path applies the same comparison against the latest version: `--rows all`, an id list, or the default.
- A row edited after the latest saved version is snapshotted, with parent = latest, instead of being planned against the old item content. That covers a saved edit, an unsaved edit and a renamed column.
- **RED ids** (py and ts):
  - `--rows all snapshots a live edit not in the latest saved version`
  - `--rows 10000000-0000-4000-8000-000000000002 snapshots a live edit not in the latest saved version`
  - `--rows 10000000-0000-4000-8000-000000000002 snapshots swapped column names`
  - `--rows 10000000-0000-4000-8000-000000000002 refuses a row repeated across live pages`
- `runnerUploadRedirect.execution`'s fake now serves item `input` too. Its 6 ids are unchanged and pass.

## 3. MN-5 / C1-b: FIXED (both runners)

- **Explanations.** `score_refs[].explanation` is cut to at most 16384 Unicode code points, marker included, which is how the server's `max_length` counts. Python joins explicit surrogate pairs before it cuts, so no lone surrogate is sent.
- **Item cap.** The server's 1 MiB cap is measured on its own canonical JSON (`serializers/experiment_run_api.py`). An item over the cap is cut until it fits: explanations first, then output or error. One plain line names the try, for example `<row> try 101: over 1048576 bytes of JSON, uploaded cut short`. Every batch is still uploaded.
- TS measures small floats the way the server re-encodes them. It measures UTF-8 wire bytes separately when it splits batches.
- **RED ids**, in the `... result item limits` describe of each file:
  - `cuts a Unicode score explanation and uploads all 201 tries`. At BASE it sent 20,012 code points.
  - `cuts an item over 1 MiB of escaped JSON and uploads all 201 tries`. At BASE it sent a 1,101,079-byte item.
  - Follow-ups from the reviewer:
    - py `keeps a score explanation that fits after decoding paired surrogates`;
    - ts `keeps an item that fits with the server's small decimal spelling`;
    - ts `splits batches by their wire bytes without cutting small decimals`.

## 4. MN-6 / C1-a zero-row path: FIXED

- **Runners.** The Python, TS and harness runners write the run id they actually uploaded to the file named by `FI_UPLOADED_RUN_FILE`. They write it only after a real upload and its record step have succeeded, never on a dry run, and before `--fail-under` decides the exit code. For `--rows failed|new`, that is the new run's id.
- **The generated CI step** is shared by the per-run file and the Start it whole-experiment file:
  - it points `FI_UPLOADED_RUN_FILE` at a fresh file under `$RUNNER_TEMP`;
  - it runs the runner under `set -euo pipefail`;
  - when that file is missing or empty (no rows to run), it fails with a plain `::error::` line;
  - otherwise it publishes `run_id=<acknowledged id>`. A `--fail-under` failure still fails the step and publishes nothing.
- **Harness.** An empty harness run no longer records or acknowledges anything. It still applies `--fail-under` to its zero pass rate.
- **RED ids:**
  - `ciComment.execution`:
    - `publishes the acknowledged run id instead of the requested id`
    - `fails without publishing when the acknowledgement file is empty`
    - `... is missing`
  - `harnessRunner.routes`:
    - `writes the id it uploaded rather than the runner's embedded id`
    - `does not record or acknowledge an empty run`
    - `fails a positive pass-rate threshold even when the run is empty`, a reviewer follow-up
  - py and ts `... acknowledges its upload`:
    - `writes the uploaded run id after recording results`
    - `acknowledges the new run id for a failed-row retry`
    - `writes the acknowledgement before a failing pass-rate check`
- The fixed `--run` in CI (C1-a's first path) is unchanged. It still fails loudly from the second trigger on; see "Left as listed".

## 5. MN-2 / MN-3: FIXED

- **4xx and 5xx.** Both runners refuse a 4xx or 5xx on `GET experiment-runs/{R}/` before they decode the body. The refusal is one plain line with exit 1: no stack trace or traceback, no further version read, and no POST.
- **TS `api()`.** Its allow path tolerates a null or non-object body.
- **Bad success bodies** are refused plainly in both runners:
  - a `result` that is null, an array, or not JSON (an HTML 200, an oversized integer);
  - a `dataset_id` that is not a string;
  - a `dataset_version_id` that is missing, null, or not a UUID.
  - In every one of these cases there is no GET of `versions/None/` or `versions/null/`.
- Diagnostics echo `--run` only when it is a canonical UUID, so a pasted newline cannot split the line.
- **RED ids**, in `... refuses unusable run details`:
  - TS: `stops on HTTP 409`, `410`, `422`, `429` and `503`, and `404 with a null body`. Each is followed by `without reading a version or posting`.
  - Both runners: a missing, a null, and a non-UUID dataset version id; a null result; an array result; an HTTP 200 with an HTML body; and HTTP 503 when `--run` contains a newline.
  - Python only: HTTP 503, and an oversized JSON integer.
  - TS only: an array containing the right dataset id, and a dataset id with a non-callable toString.
  - 24 ids in all. At BASE each one printed a traceback or stack, read `versions/None/`, or uploaded.

## Left as listed (not security or data loss)

C1-c (10 MiB snapshot cap), both S1 nits (MN-8, the malformed-`Location` traceback, and NT-1, the same-origin advice), MN-1 (share-form label), and MN-4 (history and save-conflict head count captures) are unchanged, as the task lists them. MN-7 (repeated captures), MN-9 (an ambiguous legacy-row map), MN-10, NT-2 and NT-3 are also unchanged.

## Method

- **Implementation.** Four implementer lanes on gpt-6.2-sol, each in its own scratch worktree from fa7c2ef7: A for items 1 and 2, then B, C and D for items 3, 4 and 5. Each wrote its RED tests first and checked them against the BASE generators.
- **Review.** One adversarial reviewer per lane. Every lane got CHANGES_REQUIRED. Each confirmed defect was folded into its item's commit by a fixer, with a new RED test, and none was rejected:
  - **A:** a column rename or swap went undetected; a page overlap validated a row against another copy of it.
  - **B:** a split surrogate pair; small decimals over-counted in TS.
  - **C:** an empty harness run skipped `--fail-under`.
  - **D:** a TS array or object `dataset_id`; success bodies decoded before the refusal; a newline in `--run`.
- **Integration.** The lead cherry-picked the commits in item order onto the branch, pushing after each one. Conflicts occurred only where test blocks were appended at the end of the same two test files; both sides were kept.
- **Verification.** One adversarial verifier ran on the tip; its result is below.

**Adversarial verifier: MJ-1 FIXED. The verifier's overall verdict was FAIL, because of 2 defects that already existed at fa7c2ef7 and lie outside this task.**

- **Setup.** One gpt-6.2-sol agent ran the generated runners in both languages, with real HTTP against a stateful loopback fake. The fake served person-saved versions (`{"values": {column_id: value}}`), runner captures stored from the POST, and `resolve` returning the newest non-capture version. The agent logged the input it received, and the verifier checked it against the pinned item of every uploaded result.
- **MJ-1 replay.** The order: V1 saved; run R on V1 with one row failing; that row edited and saved as V2; then `--rows failed --run R`.
  - At the TIP, both runners selected only the failed row through V1. They saved a capture (parent V1) holding the edited input, pinned the new run to it, and recorded the result against that edited input. Exit 0.
  - At fa7c2ef7, the same order pinned V1 and recorded the edited output against V1's old input. That is the bug, reproduced.
- **23 other orders, py and ts.** 20 passed in both runners, including:
  - an unsaved edit then `failed`;
  - a saved edit then `new`, also with an added row;
  - a column renamed or deleted;
  - an edit reverted, which made no capture;
  - a retry of a retry;
  - `--rows all` after an edit, then `failed`;
  - `--trials 2`;
  - numbers, JSON, Unicode and null cells;
  - `--limit 1` with the second row edited;
  - R on a capture;
  - latest being a capture;
  - an id list;
  - a deleted failed row;
  - paginated version items, run items and table pages;
  - no saved version at all.
- **Defects found.** 3 orders failed, all from 2 defects. Both reproduce at fa7c2ef7 too, so neither comes from fix3, and neither is among this task's items. Both are left as follow-ups:
  1. With `--trials N`, an agent that **mutates its own row object in place** changes what the next try receives. Both tries are still recorded against the input as it was before the first try. Fix: hand each try a deep copy of the row (`copy.deepcopy` / `structuredClone`).
  2. **TS only:** an explicit `--rows` list whose first entry is a row _label_ named `all`, `failed` or `new` is read as that mode. `--rows all,<uuid>` therefore runs every row; Python filters the list correctly. Fix: treat only a single-entry list as a mode.
- Every scratch directory and worktree the verifier made was removed.

## Proof (one tree at a time; node 22.18.0, vitest one file per run, 300 s)

- **Whole `frontend/src/sections/common/RunSources` folder** (66 files, `__tests__`, `endpoint/__tests__` and `recipe/__tests__`):

  | Tree          | Files | Tests | Passed | Failed | Skipped |
  | ------------- | ----- | ----- | ------ | ------ | ------- |
  | BASE fa7c2ef7 | 66    | 881   | 879    | 0      | 2       |
  | TIP 85482a22  | 66    | 948   | 946    | 0      | 2       |

- **PASS_TO_FAIL by id: EMPTY (0).** No BASE id is missing at TIP. There are 67 new ids, all passing.
- **Django pytest.** The tests are `model_hub/tests/test_your_code_runner_upload.py` + `test_your_code_runner_snapshot.py`. They ran against the repo's `futureagi/docker-compose.test.yml` (Postgres 16, compose project `fix3-test`) in a python:3.11 image built from `uv.lock`, through `bin/test` with its exported test environment. BASE: 4 passed. TIP: 4 passed. The replayed fixtures are unchanged.
- **Lint and wording.** eslint: 0 errors and 0 warnings on the 9 touched frontend files. prettier --check: clean. Banned test-title words (charge|billing|credit|money|cost|double|paid) in the 67 new ids: 0.
- **gitleaks 8.30.1** `git --log-opts=fa7c2ef7..85482a22`: 5 commits scanned, no leaks found.
- **Commits.** Merges 0, trailers 0. Author and committer are nik13 on all of them. The branch is a fast-forward of fa7c2ef7.

## Format-patch

- `git format-patch --stdout fa7c2ef7..52d4e237` regenerates it from the pushed branch: the 5 code commits, this RESULT, and the commit that names the patch. It is 125113 bytes, sha256 `5eb0e8e70c854528c5e7d0cc346919f64d166cd5e6907ac7355d35145542afca`.
- The code commits alone, `git format-patch --stdout fa7c2ef7..85482a22`, are 108658 bytes, sha256 `3459833a648672f8ab311ce3ea704b5692e54e63bd0fbd9a3844b5625a3331ad`.
- Board note `patch:ome-597/fix3` records these ranges and checksums. The patch is over the size of one note, so the board does not hold its text; the pushed branch is the source.
