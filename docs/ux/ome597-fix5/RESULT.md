# OME-597 fix 5: one runner contract, and lens 4's 6 MAJORs

Branch `ome-597/runner-upload`, fast-forward from `6683c7ec` (BASE). Code head `46cb5fbf47dbdbb37b30293aea9ad034373fdcbe`; this file is the commit after it.

- **Contract:** `docs/ux/ome597-fix5/CONTRACT.md`, blob `78cc3dba6343c3b8542053985e1af6284deff6cd` at the code head. The first version was `2cd1a73d` (commit `38d8cf0e`). Two later amendments came out of the verifier loops: cross-page columns and table order (`8cd393fd`), and what a row number is (`a591ce3a`).
- **Generators:** `snippets/python.js`, `snippets/typescript.js`, `snippets/harness.js`. The harness now reuses five Python parts from python.js: `PY_API`, `PY_TABLE_READER`, `PY_CONFIRM_UPLOAD`, `PY_READ_RUN_ITEMS` and `PY_ROWS`. So all three runners share one table reader, one acknowledgement check, one history reader and one `--rows` grammar, not three patches.
- **Verdict: all 6 MAJORs and the 3 fix4 MINORs are CLOSED** on the lens's exact orders and on every order an adversarial verifier found broken in loop 1. Loop 2 (the last allowed) closed the fixable new classes. The classes still open are listed below with their exact orders. Every one is either pre-existing at BASE or a diagnostic/edge case that stops with exit 1 and writes no receipt.

## CONTRACT summary

- **(a) Acknowledgements.**
  - Results: HTTP 200 with a JSON object whose `result.run.id` is `RUN_ID`, and whose `result.items` holds exactly the set of `(example_id, trial_number)` pairs that was sent.
  - Record: HTTP 200 with `result.run_id` = `RUN_ID` and `result.recorded === true`.
  - Every other reply is refused: no later batch, no record, no receipt, one plain line, exit 1. That covers `{}`, 204, non-JSON, invalid UTF-8, an unreadable body, a partial or extra set, another run id, a 1xx or 3xx, and any other status.
  - A run-items page needs `items` as an array and `has_more` as a boolean.
- **(b) Captures.**
  - Metadata is `{"capture":"external-runner-v1","column_order":[…]}`. `column_order` is a JSON array, because Postgres jsonb keeps array order but not key order.
  - On reuse, the order and the exact values must match. A capture without `column_order` counts as changed.
  - Columns:
    - an identical repeated column entry is skipped;
    - distinct ids with one name, one id with two names, and a column named `id` are refused;
    - every later page must have the first page's columns;
    - table order is the order the runner uses (TS never uses `Object.keys(row)`).
  - The harness maps **planned** example ids to rows.
- **(c) `--rows`.**
  - `all`, `failed` or `new` is a mode only when it is the whole trimmed value. Anything else is a comma list of id, label, number or T-number.
  - A missing or empty value, or an empty list, is refused before the agent loads and before any request.
  - A row's number is its `n` value when it has one, else its position in the live table.
- **(d) Values.** A non-finite number anywhere in an output or score (as JSON would serialize it) makes that try **failed**. It is never uploaded as a completed `null`.

## Per-finding table

RED = a test that fails when the tip's test files are laid over the BASE generators, and passes at the tip. The counts come from that overlay. File names are under `frontend/src/sections/common/RunSources/__tests__/`.

| Finding                                                | Status     | RED ids (file > group: count)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ------------------------------------------------------ | ---------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **L4-MJ-1** capture column order (py, ts)              | **CLOSED** | `runnerCaptureI1.execution` > Python runner capture order: 7, TypeScript runner capture order: 7 (lens orders: pinned retry after a pure reorder, first capture after a reorder, capture without `column_order`). Loop 1: `runnerFix5Loop1.execution` > {Python, TypeScript, Agent Harness} table pagination: 3 each; TypeScript numeric column order: 2; Python numeric column order: 2. Loop 2: {Python, TypeScript, Agent Harness} later-page columns: 2 each                                                                                                                              |
| **L4-MJ-2** acknowledgement (py, ts, harness)          | **CLOSED** | `runnerUploadI23.execution` > Python upload acknowledgements: 11, TypeScript: 11, Harness: 12 (`{}`, `{"result":{}}`, 204, non-JSON, another run, partial, duplicate, boolean trial, record `{}`, `recorded:false`, …). Loop 1: `runnerFix5Loop1b.execution` > TypeScript refuses a trial number that only rounds to an integer; TypeScript refuses an unreadable upgrade reply on results / on record. Loop 2: `runnerFix5Loop2.execution` > {Python, TypeScript, Harness} rejects invalid UTF-8 / an invalid gzip body on results / on record (12)                                          |
| **L4-MJ-3** (= L3-MJ-4) run-items page without `items` | **CLOSED** | `runnerUploadI23.execution` > TypeScript run-items pages: 5, Python: 7, Harness: 7. Loop 1: `runnerFix5Loop1b.execution` > {Python, Harness} keeps the run-not-found hint for an unreadable history page                                                                                                                                                                                                                                                                                                                                                                                      |
| **MN-L3-2 (Python half)**                              | **CLOSED** | Same as L4-MJ-3, Python and Harness groups                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| **L4-MJ-4** (= L3-MJ-5) TS non-finite values           | **CLOSED** | `runnerUploadI23.execution` > TypeScript non-finite try values: 5. Loop 1: `runnerFix5Loop1b.execution` > 10 TypeScript tests (toJSON scalar and array, non-enumerable and inherited array slots, boxed Number from another realm, Map, Set, numeric and pass_fail score). Loop 2: `runnerFix5Loop2.execution` > TypeScript checks the uploaded output when toJSON sees the wire key / a boxed Number, Map or Set subclass has another tag; uploads the checked value for stateful toJSON / getter; checks a score under its metric name (7, plus 1 control: finite object with a Number tag) |
| **L4-MJ-5** (= L3-MJ-6, widened) `--rows` grammar      | **CLOSED** | `runnerUploadI23.execution` > TypeScript row selection grammar: 9, Python: 6, Harness: 10 (`all,<uuid>`, trailing `--rows`, `--rows ""`, spaces, `,`, followed by a flag). Loop 1: `runnerFix5Loop1.execution` > Agent Harness row numbers under a partial plan: 3; `runnerFix5Loop1b.execution` > {Python, Harness} selects a row by id past a row with an object / array label (4). Loop 2: `runnerFix5Loop2.execution` > TypeScript matches a zero label (3), selects by id with a non-stringifiable label before / after it (2)                                                           |
| **L4-MJ-6** harness real snake-case table              | **CLOSED** | `harnessRunner.i4.execution` > the Agent Harness runner reads the dataset table contract: 8. The fixture cites `views/develop_dataset.py:3824-3845` and `serializers/develop_dataset_contracts.py:355-367`, and the old camelCase fake in `harnessRunner.routes` was replaced by that shape. Loop 1: `runnerFix5Loop1.execution` > Agent Harness shared live row: 4. Loop 2: Agent Harness plan reads that fail: 2. Live API: `futureagi/model_hub/tests/test_your_code_runner_harness_e2e.py::test_generated_harness_records_every_planned_try` (below)                                      |
| **L4-MN-1** one column id listed twice                 | **CLOSED** | `runnerUploadI5.execution` > python / typescript live table column identities: 2 each (+1 control each: distinct ids sharing a name still refused)                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| **L4-MN-2** TS null-prototype throw at load            | **CLOSED** | `runnerUploadI5.execution` > typescript agent load diagnostics: 2 (+1 control, a Symbol)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| **L4-MN-4** no-receipt assertions                      | **CLOSED** | The 2 replacement `id`-column tests and the 2 duplicate-name tests in `runnerUpload.execution` / `runnerUploadTs.execution` now use a fresh `FI_UPLOADED_RUN_FILE` and assert that it does not exist. A receipt-only mutant fails all 4 (`/srv/fleet/work/o597tools/red-i5.txt`, scratch only)                                                                                                                                                                                                                                                                                                |

Overlay totals (tip tests on BASE generators, 13 files):

- 400 tests: 207 failed, 170 passed, 23 skipped.
- 203 test ids are new: 184 RED, 17 controls that pass at both trees, and 2 skipped at BASE (the redirect checks for the pinned-version read, a route that does not exist at BASE).
- 23 existing ids fail at BASE. Their fakes now answer with the real route shapes, or their expectations follow the contract:

  - capture bodies now carry `column_order`;
  - TS results and record refusals assert the exact contract line, replacing `toContain(status)` and `toContain(message)`;
  - the redirect test asserts `exit 1`, replacing `not 0`.

  None of these weakens an assertion. One trade-off: a TS results or record refusal no longer echoes the server's message, per contract (a). The 409 path still prints it.

## Verifier results (all gpt-6.2-sol; lens order + ≥2 own orders + RED check each)

| Round               | Finding     | Verdict    | New classes (→ where fixed)                                                                                                                        |
| ------------------- | ----------- | ---------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1 (on lane commits) | L4-MJ-1     | PARTLY     | Rows on a later page captured under the first page's order; TS integer-like names (→ `816a4f72`, `ab20c181`)                                       |
| 1                   | L4-MJ-6     | PARTLY     | An unplanned example hides a planned one on the same row (→ `5f68d049`)                                                                            |
| 1                   | L4-MN-1/2/4 | PARTLY     | Rename of a repeated id between pages (→ `816a4f72`)                                                                                               |
| 1 (on `8cd393fd`)   | L4-MJ-2     | PARTLY     | TS fractional trial token; TS HTTP 101 diagnostic (→ `5528ab75`, `405112f9`)                                                                       |
| 1                   | L4-MJ-3     | PARTLY     | Python/harness traceback on an undecodable 404 (→ `904477af`)                                                                                      |
| 1                   | L4-MJ-4     | PARTLY     | toJSON, array slots, other realm, Map/Set (→ `a9489ac0`)                                                                                           |
| 1                   | L4-MJ-5     | PARTLY     | Harness positions after the plan filter; unhashable label (→ `57532ae6`, `cc047518`)                                                               |
| 2 (on `57532ae6`)   | L4-MJ-1     | PARTLY     | Later-page name conflict printed the name line, not the page line (→ `b9053c2e`)                                                                   |
| 2                   | L4-MJ-6     | PARTLY     | Base URL in a traceback on a pinned-version 503 (→ `2d91ffb8`); column `n` sets the number (made the contract rule, pre-existing in all 3 runners) |
| 2                   | L4-MN-1/2/4 | **CLOSED** | none                                                                                                                                               |
| 2 (on `b434994e`)   | L4-MJ-3     | **CLOSED** | (TS diagnostic wording only, see OPEN)                                                                                                             |
| 2                   | L4-MJ-2     | PARTLY     | Invalid UTF-8 accepted; unreadable 200 wording (→ `46cb5fbf`)                                                                                      |
| 2                   | L4-MJ-4     | PARTLY     | Serialize-twice and toStringTag spoofing (→ `d26255b8`); 2 Python classes pre-existing at BASE (OPEN)                                              |
| 2                   | L4-MJ-5     | PARTLY     | TS label `0`, unprintable label (→ `b0918c8c`); `-draft` label with argparse (OPEN)                                                                |

After loop 2, by the stuck rule, nothing more was fixed. **OPEN, with exact orders** (none files a wrong result with exit 0 except the two Python items, which reproduce at BASE):

1. **Python pass_fail score with a non-finite value is assessed as a pass** (pre-existing at BASE). `SCORES = {"relevant": "pass_fail"}`. Row 1's `score` returns `{"relevant": float("nan")}` (or `{"relevant": {"a": [-float("inf")]}}`); the other rows return True. → completed, assessed 1, exit 0, receipt.
2. **Python output over the field cap hides a NaN in its truncated string** (pre-existing at BASE). Row 1 returns `{"number": float("nan"), "padding": "a" * 260000}`. → uploaded as a cut string containing `NaN`, exit 0.
3. **Python/harness `--rows -draft`** (a label starting with `-`) is read by argparse as a flag. → `--rows needs a value`, exit 1, no request. `--rows=-draft` works.
4. **TS run-items 500 with an undecodable gzip body at offset 500** prints `terminated` instead of the endpoint and status. Exit 1, no POST, no receipt.

## Tests (one file per `vitest run`, 300 s cap, docker `node:22.18.0` + python3 + requests 2.31, `--network none`)

Whole `frontend/src/sections/common/RunSources` folder (recursive), JSON reporter, two files at a time.

| Tree            | Files | Tests | Passed | Failed | Skipped |
| --------------- | ----- | ----- | ------ | ------ | ------- |
| BASE `6683c7ec` | 67    | 1003  | 1001   | 0      | 2       |
| TIP `46cb5fbf`  | 75    | 1206  | 1204   | 0      | 2       |

- **PASS_TO_FAIL by id (file + ancestors + title): EMPTY.** No id is missing at the tip.
- 203 ids are new, and all 203 pass.
- The 2 skips are the pre-existing `FI_REPO_SCANS` opt-ins (`cliName.test.js`), at both trees.
- BASE matches lens 4's TIP numbers exactly (67 / 1003 / 1001 / 2).
- PASS_TO_FAIL at the intermediate tip `a591ce3a` was 5 ids: `recipe/__tests__/recipeModel.test.js > snippets/harness > <5 harnesses>: a complete script, every line ≤ 88 characters`. The cause was one long line from fix C. `eeced3fa` fixed it, and the final run above is clean.

## Agent Harness end to end on the real backend (loopback only)

`futureagi/model_hub/tests/test_your_code_runner_harness_e2e.py` sets up:

- a real org, workspace, user and `OrgApiKey`;
- a real dataset with 2 rows;
- a real experiment;
- a real dataset version whose example ids differ from the row ids;
- a run created through the real create route.

The test then runs the **generated** harness program (`fixtures/your_code_runner_harness.py`) as a subprocess against Django's live server, at 127.0.0.1 over real HTTP.

- Only the agent CLI (a stub on `PATH`) and the remote trace exporter are replaced.
- The real routes are hit: table, run read, version items, results and record.
- `harnessE2eFixture.test.js` keeps the fixture byte-identical to `harnessScript(...)`.

Django runner tests: `bin/test --no-services --create-db --migrations` on fresh databases, in python:3.11 with the `uv.lock` deps, against `futureagi/docker-compose.test.yml`. A fresh compose project per tree, brought down with `-v` afterwards.

| Tree                    | Tests                      | Result               |
| ----------------------- | -------------------------- | -------------------- |
| BASE `6683c7ec`         | 4 (upload ×3, snapshot ×1) | **4 passed** (937 s) |
| intermediate `a591ce3a` | 5 (the 4 + harness e2e)    | **5 passed** (980 s) |
| TIP `46cb5fbf`          | 5                          | **5 passed** (865 s) |

- **PASS_TO_FAIL: EMPTY.** The 4 BASE ids pass at the tip.
- The snapshot test replays `fixtures/your_code_runner_snapshot_request.json`, which now carries `column_order`. So the real version-create route accepts and stores the new capture metadata.

**Harness e2e result** (`test_generated_harness_records_every_planned_try`, tip `46cb5fbf`):

- harness exit 0;
- **tries planned 4 (2 rows × 2 tries), tries recorded 4**, item counts `completed=4, pending=0, running=0, failed=0, skipped=0, not_started=0`;
- every item has the expected example id (the version's, not the row's), trial number and output;
- `record/` answered HTTP 200 with the matching `run_id` and `recorded: true`, and the run is listed in the experiment;
- the receipt file holds exactly the run id and a newline.

At BASE this harness could not run at all: it raised `KeyError: 'columnConfig'` on the real table (L4-MJ-6).

"Standalone stack" here means the Standalone backend from this checkout under Django's live server, with the repo's test compose services (Postgres 16, Redis, ClickHouse, MinIO). The full `deploy/standalone` image was not built: it assembles published component images, so it would not run this branch's backend.

## Checks

- eslint `--max-warnings=0` on the 16 touched frontend files: exit 0.
- Banned test-title words (charge|billing|credit|money|cost|double|paid) in added `describe`/`it`/`test` titles: 0.
- gitleaks 8.30.1 (`--network none`, repo read-only) `--log-opts=6683c7ec..HEAD`: 30 commits scanned, no leaks found.
- Commits: all nik13 <oss@futureagi.com> as author and committer, 0 merges, 0 trailers, fast-forward from `6683c7ec`. Each commit was pushed right after it was made.
- Format-patch `6683c7ec..46cb5fbf`: 378782 bytes, sha256 `f43d31a8ee792a2de57663c142778133d71b0cf9914f696d402aa4e3cd63fcc8` (regenerate with `git format-patch --stdout 6683c7ec..46cb5fbf`).

## Commits (`6683c7ec..46cb5fbf`)

- `38d8cf0e0` Your code runner fix 5: one contract for acknowledgements, captures and --rows
- `4bc672134` Your code runner: run a dataset whose column id is listed twice, and refuse one column id with two names
- `d789fd764` Your code runner: report a TypeScript agent that throws an unprintable value on one plain line
- `4df926434` Your code runner tests: refusals of an id column or a duplicate name write no receipt
- `e2c126cd0` Your code runner: store the column order a capture was made under and reuse a capture only when the order matches
- `01b0972ee` Agent Harness runner: read the dataset table in its snake case shape and map rows through the run's pinned version
- `95e2c5fd0` Your code runner: require confirmation of every uploaded try and recording
- `081710b95` Your code runner: refuse malformed run history pages before selecting rows
- `84e8e66ee` Your code runner: send non-finite TypeScript values as failed tries
- `b6c3b4b45` Your code runner: refuse absent row selector values and match list entries literally
- `8cd393fdb` Your code runner fix 5 contract: columns must not change between table pages, and table order is the order
- `816a4f722` Your code runner and Agent Harness: refuse a dataset whose columns change between table pages
- `ab20c1813` Your code runner: TypeScript stores and compares the table's column order, including integer-like names
- `5f68d0498` Agent Harness runner: keep every planned example linked to a live row, so an unplanned one cannot hide it
- `57532ae67` Agent Harness runner: --rows numbers name live table positions even when the run plans only some rows
- `ac1d141df` Agent Harness runner: an end to end run against the live API records every planned try
- `5528ab756` Your code runner: TypeScript refuses an acknowledgement whose trial number is not a whole number as sent
- `405112f99` Your code runner: TypeScript reports an unreadable results or record reply as not acknowledged
- `904477af3` Your code runner and Agent Harness: a missing run with an unreadable reply body still prints the plain hint
- `a9489ac02` Your code runner: TypeScript sends a try as failed when JSON would hide a non-finite number in its output or score
- `cc047518b` Your code runner and Agent Harness: select rows by id even when another row's label is not text
- `b434994e2` Agent Harness runner: the live API end to end fixture matches the current generated program
- `b9053c2e1` Your code runner and Agent Harness: a column that appears only on a later table page is refused as a change between pages
- `2d91ffb80` Agent Harness runner: a failed read of the run or its pinned version prints one plain line without the base URL
- `edc4ad82e` Agent Harness runner: the live API end to end fixture matches the current generated program
- `a591ce3a2` Your code runner fix 5 contract: say what a row number is
- `eeced3fac` Agent Harness runner: keep the pinned version read refusal within the line limit
- `d26255b8b` Your code runner: TypeScript checks each output and score exactly as it uploads it, so no non-finite number becomes null
- `b0918c8c8` Your code runner: TypeScript --rows matches a label of 0 and skips a label it cannot print
- `46cb5fbf4` Your code runner and Agent Harness: an acknowledgement that is not valid UTF-8 JSON is not acknowledged

## Method

- **Step 0:** I wrote CONTRACT.md before any code.
- **Workflow 1:** 4 writers, one per item, with items 2 and 3 as one writer for their shared request paths. Each worked in its own worktree from `38d8cf0e`, ran its tests RED against the unchanged generators first, then fixed. A harness e2e lane ran beside them.
  - Three of the writers declined to commit because the instruction came through workflow text. I committed their work as nik13, one commit per finding, from their verified patches.
  - I cherry-picked all lanes onto the branch in the order i5, i1, i4, i23. I resolved the conflicts myself: the harness uses i4's shared table reader plus i23's acknowledgement check, history reader and `--rows` parser. I pointed i23's harness fake at the real snake-case table.
- **Verifiers and fixers:** 4 more workflows, with one adversarial verifier per MAJOR (plus one for the minors) in each round, and RED-first fixers between rounds. I did the loop-2 harness fixes myself, RED first.
- **Regression check:** PASS_TO_FAIL at the intermediate tip `a591ce3a` caught one regression, a generated harness line over 88 characters. It was fixed in `eeced3fa` before the final run.
- **Cleanup:** all scratch worktrees, compose projects and volumes were removed at the end.
