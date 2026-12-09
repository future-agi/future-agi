# OME-597 fix 2: runner snapshots never become latest; `--rows failed|new` use the run's version

Branch `ome-597/runner-upload`, fast-forwarded from BASE `49b06107f7e4e2558b10dff2df436a4a83ab21bb` (never forced, no merges).
Code head: `13d9f61334a0da72c67b693c389dd714f82ceeb7`. This RESULT is the next commit on top of it.
Every commit has `nik13 <oss@futureagi.com>` as author and committer, and none has a trailer.

| Commit   | Item                                                                                                                                               |
| -------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| b64aca8a | M1: the runner's snapshot is tagged as a capture                                                                                                   |
| e2abce5b | M2: `--rows failed\|new --run R` maps rows through R's own version                                                                                 |
| 0252058f | S1 (minor): the key headers go to FI_BASE_URL only; a redirect is refused                                                                          |
| 13d9f613 | M2 follow-up from the verifier: a deleted version 404s the run too, so the message names both causes; any 4xx on the run read gets a plain refusal |

Files changed: `snippets/python.js`, `snippets/typescript.js`, the tests in `RunSources/__tests__/` (the new file is `runnerUploadRedirect.execution.test.js`), and the new `futureagi/model_hub/tests/test_your_code_runner_snapshot.py` with its fixture `fixtures/your_code_runner_snapshot_request.json`. No backend product file changed.

## M1: FIXED

- `python.js:1000` (`save_version`) and `typescript.js:271` (`saveSnapshot`) now send `metadata: {"capture": "external-runner-v1"}` in the items-mode body.
- `versions/resolve?as_of` (`views/dataset_versions.py:268-271`) and the public `_latest` (`services/dataset_public_links.py:37-51`) exclude any version whose metadata has a `capture` key. A runner snapshot, partial or not, is therefore never "latest".
- No backend change was needed. Items mode accepts `metadata` (`serializers/dataset_versions.py:156-206`), and the view passes it through (`views/dataset_versions.py:178`).
- Why a different value from the native runner's `native-snapshot-v1`: several readers treat `native-snapshot-v1` and `http-append-v1` as a native snapshot that has `columns` and `table_schema`. Those readers are `dataset_version_table.py:44`, `dataset_classification.py:165`, `results_analysis.py:293`, `results_grid.py:221` and `dataset_version_native.py:124`. The runner writes neither field. With a distinct value, each of those readers behaves exactly as it did for the untagged body, and the only change is the exclusion from latest.
- Side effect: the runner's own `latest_version()` also skips its snapshots. A later `--rows all` therefore snapshots rows that are missing from the person-saved version again. Their example ids are stable, because they are uuid5 per legacy row.

RED ids (each fails at 49b06107 for a behavioural reason):

- `runnerUpload.execution.test.js > run_and_upload.py against a fake model-hub > a one-row snapshot is tagged as a run capture and matches the fixture the backend replays` (new). Also the existing snapshot-body cases "rows missing from the version are saved as a snapshot version first" and "the snapshot holds only the rows that run (--limit 1, no version yet)", which now pin the metadata.
- `runnerUploadTs.execution.test.js`: "no version yet: saves a snapshot of the rows, then reads its items" and "the snapshot version holds only the picked rows". At BASE the body has no metadata.
- BE `model_hub/tests/test_your_code_runner_snapshot.py::test_runner_snapshot_of_one_row_is_not_the_latest_version`.
  - The test uses the real views with real API-key auth.
  - It replays the runner's own recorded 1-row snapshot body; the Python exec test writes the fixture with `UPDATE_RUNNER_FIXTURE=1`.
  - It then asserts that `versions/resolve?as_of=now` and the public "latest" link still serve the person-saved V1.
  - With the fixture recorded from the 49b06107 runner, it fails at `:145`: resolve returned the runner's 1-row snapshot.

## M2: FIXED

- **Python.** `python.js:796`: `main` calls `run_version(RUN_ID)` (defined at `:968`) for `--rows failed|new` before `select_rows`. That reads `GET /model-hub/experiment-runs/{R}/` for `dataset_id` and `dataset_version_id`, then the items of that version (`version_items`, `:938`). It never uses latest.
- **TypeScript.** The same logic: `runVersion` at `typescript.js:235`, called at `:1062`, and `exampleIds` at `:216`.
- Rows of `--rows new` that R's version does not hold get a capture snapshot whose parent is R's version. The new run pins a version that holds every picked row.
- **Refusals.** Each one prints a single plain line, exits 1, prints no traceback, and sends no POST:
  - the run is not found, or the route answers another 4xx;
  - the dataset version R ran on was deleted (the run route then 404s, `services/experiment_run_read.py:41-52`);
  - R belongs to another dataset;
  - the version disappears between the run read and the version read.

RED ids. Python is under `run_and_upload.py --rows failed|new maps rows through the --run run's version`, and TS under `run_and_upload.ts ...`:

- "--rows failed runs exactly the failed row when latest is a partial snapshot" and "... when latest is no version". At BASE: `No rows to run (--rows failed).` and exit 0.
- "--rows new runs exactly the rows the earlier run does not hold when latest is a partial snapshot" and "... no version". At BASE: 3 rows re-run instead of 1.
- "--rows failed stops with a plain message (TS: exits 1 with a plain message) when":
  - "its version is gone between the run read and the version read";
  - "the run is not found (a deleted version 404s its runs too)";
  - "the run route answers 405 (--run names no run)";
  - "the run is of another dataset".
    At BASE these exit 0 or print a traceback.
- Python "--dry-run --rows failed --run sends nothing and plans every row" is a guard and already passes at BASE.

## Minors

- **S1: DONE.** In Python, every keyed call goes through `api()` (`python.js:167-184`) with `allow_redirects=False`. In TS, `api()` uses `redirect: "manual"` (`typescript.js:183`). A 3xx exits 1 with `FI_BASE_URL answered <status> with a redirect to <scheme://host>; set FI_BASE_URL to the address it points to`. Userinfo, path and query are never printed, and the redirect target receives nothing.
  - RED (4 of the 6 ids in `runnerUploadRedirect.execution.test.js`, real `requests` and Node `fetch` against two real local servers): "the python runner keeps the keys on FI_BASE_URL > a 307 on the 'results upload' stops the run; the other port gets no request", the same for "a 302 on the 'rows read'", and both again for the typescript runner. At BASE the second port received the keys, and for the 307 also the results body.
- **NOT DONE: C1-a, CI fixed `--run`.** `ci.js:146` and `lines.js:144` pass `--run ${{ vars.FI_RUN_ID }}` on every trigger, so CI fails from its second run. Fix: drop `--run` from the generated CI job, so each trigger creates its own run (or pass `--run` only together with `--rows failed|new`).
- **NOT DONE: C1-b, explanation over 16384 characters.** A longer `score_refs[].explanation` fails `max_length` (`serializers/experiment_run_api.py:210-212`) and rejects the whole batch. Fix: cut `explanation` with the same `bounded()` helper as output and error, but to 16384 characters, in both runners' score-ref builders.
- **NOT DONE: C1-c, 10 MiB snapshot cap.** The snapshot is one POST and can exceed the 10 MiB body cap (`views/dataset_versions.py:56`). Fix: measure the JSON body first. If it is over about 9.5 MiB, refuse with a plain message that suggests `--limit`, or split it into batches; the items mode has no append, so a split needs a parent chain, which means a backend design decision.
- **NOT DONE: C1-d, edited rows.** A row edited after the latest saved version runs on its new values but is planned against the old item content. Fix: compare each picked row's values with the version item's `input` (the runner already reads the items) and include changed rows in the snapshot, not only missing ones.
- **NOT DONE (verifier nits, S1):**
  - A malformed `Location` (for example `http://[::1`) gives a `ValueError` traceback in Python, because requests parses `Location` even with `allow_redirects=False`. Nothing is sent elsewhere and no key is printed. Fix: wrap `send(...)` in `api()` with `except ValueError` and use the same plain message.
  - A same-origin redirect gives advice that names the origin FI_BASE_URL already has. Fix: for a same-origin redirect, print the target path (without the query) instead.

## Adversarial verification

One Opus 5.5 verifier worked in separate BASE and TIP worktrees, which it removed afterwards.

- **REDs.** It re-ran each RED at 49b06107 with BASE's snippets and the TIP's tests. Every failure listed above reproduced, and each was a behavioural assertion, not a syntax or import error. The BE test failed with the fixture recorded from BASE's runner.
- **Other orders**, in Python and TS, on a stateful fake:
  - no person-saved version, then R1, then `--limit 1`, then `--rows failed` and `--rows new` on R1;
  - V1 holds rows 1-2, then row 3 is added, then R1, then row 4 is added, then `new` (runs exactly row 4) and `failed` (exactly R1's failed row);
  - R1's snapshot is deleted (plain refusal, exit 1, nothing POSTed);
  - `new` when R1 holds every row (`No rows to run`, correct);
  - `--trials 2` with one failed trial;
  - a `--run` that is not a UUID or unknown;
  - every created run's `expected_items` are inside its pinned version;
  - `--rows all` after captures (example ids stable);
  - the 10000-try cap before any POST;
  - dry run sends nothing;
  - redirects: same-host, on the first call, a 307 on the snapshot POST, a 308 on create, a 302 without `Location`, and userinfo or query in `Location`. No key appeared in any output.
- **Generated code.** Every catalog Python runner parses, and no keyed call bypasses `api()`. TS `tsc --strict` shows no new errors.
- **Defects found.** One minor and three nits. The minor (the "version is gone" state can't happen on the real server) and the 4xx-traceback nit are fixed in 13d9f613; that fix's new cases fail at 0252058f and pass at 13d9f613. The two S1 nits are listed above as NOT DONE.

## Proof (one tree at a time; node 22.18.0, vitest one file per run, 300 s)

- **Whole `frontend/src/sections/common/RunSources` folder:**

  | Tree          | Files | Tests | Passed | Failed | Skipped |
  | ------------- | ----- | ----- | ------ | ------ | ------- |
  | BASE 49b06107 | 65    | 857   | 855    | 0      | 2       |
  | TIP 13d9f613  | 66    | 881   | 879    | 0      | 2       |

- **PASS_TO_FAIL by id: EMPTY (0).** No BASE id is missing at TIP. There are 24 new ids, all passing.
- **Per file at TIP:** runnerUpload.execution 31/31, runnerUploadTs.execution 48/48, runnerUploadRedirect.execution 6/6, runnerUploadRoutes 26/26, snippets 37/37, setupRecipe 7/7.
- **Django pytest** (repo `docker-compose.test.yml`, postgres 16, `bin/test --no-services`): `test_your_code_runner_upload.py` + `test_your_code_runner_snapshot.py` gave 4 passed at TIP. BASE gave 3 passed (the snapshot test does not exist there, and it fails with a BASE-recorded fixture, as described above). The BE files are unchanged since that run.
- **Lint and wording:** eslint 0 errors, 0 warnings on the touched frontend files. prettier clean. Banned test-title words (charge|billing|credit|money|cost|double|paid) in new ids: 0.
- **gitleaks 8.30.1** `git --log-opts=49b06107..HEAD`: no leaks found.
- **Commits:** merges 0, trailers 0.

The format-patch of `49b06107..` the branch head is in board note `patch:ome-597/fix2`.
