# OME-597 fix 5: the one runner contract

Applies to the three generated runners: Python (`snippets/python.js`), TypeScript (`snippets/typescript.js`) and the Agent Harness (`snippets/harness.js`, which reuses the Python `api()`). Each rule below is implemented once per language, with the same inputs, decisions and one-line messages. A runner never prints the base URL (it may carry userinfo) or any header value.

## (a) What counts as a server acknowledgement

| Call                                                                            | Valid acknowledgement (all must hold)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `POST /model-hub/experiment-runs/{RUN_ID}/results/` (one per batch)             | HTTP **200**; the body parses as a JSON object; `result` is an object; `result.run` is an object whose `id` equals `RUN_ID` (UUIDs compared lowercase); `result.items` is an array with exactly one entry per sent try, and the set of `(example_id, trial_number)` pairs in it equals the set that was sent (`example_id` a string, compared lowercase; `trial_number` an integer, not a boolean). Source: `views/experiment_run_api.py:274-291` (`ExternalRunResultsResultSerializer` = `{run, items}`).                                                                                                                                                                                                                                                                     |
| `POST /model-hub/experiments/v2/{EXPERIMENT_ID}/runs/{RUN_ID}/record/`          | HTTP **200**; the body parses as a JSON object; `result` is an object; `result.run_id` equals `RUN_ID` (lowercase); `result.recorded` is `true`. Source: `views/experiment_recording.py:121-131`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| Every read the runner makes before it uploads (table, versions, run, run items) | Unchanged from fix 4, plus (fix 6: one page reader for version items and run items in all three runners): the body is valid UTF-8 JSON (no BOM, no NaN/Infinity) whose `result` is an object; `result.items` is an array **and** `result.has_more` a boolean (`"false"`, `0`, `null` or a missing key are refused); every item has a UUID string `example_id`. A version-items page must name the requested version in `result.version.id`. A run-items page must name the requested run in `result.run_id` (lowercase), and each entry needs an integer (not boolean) `trial_number` in 1..2147483647 and a `status` in `pending, running, completed, failed, skipped` (Django's set). Otherwise: `GET <path>: invalid response (expected <what>)`, exit 1, before any write. |

Every other reply is a refusal. That includes `{}`, `{"result":{}}`, a bodyless 200/201/204, a non-JSON body, another run's id, a partial or extra item set, any 1xx/3xx, and any other 4xx/5xx. On a refusal the runner:

1. stops at once: no later batch, no `record/`;
2. writes **no** receipt: `FI_UPLOADED_RUN_FILE` is written only after every batch **and** (when the runner records) `record/` were acknowledged;
3. prints one plain line on stderr, no stack: `run <RUN_ID> did not acknowledge batch <n> of <N> (<why>); nothing was recorded and no receipt was written` for results, or `run <RUN_ID> was not confirmed as recorded (<why>); no receipt was written` for record. `<why>` is one of `HTTP <code>`, `the reply is not JSON`, `the reply names another run`, `the reply acknowledges <a> of <b> tries`, `the reply is missing <field>`;
4. exits **1**.

The existing 409 message on results ("did not take batch …: <server message>; omit --run …") stays as is (exit 1, no record, no receipt). A dry run sends nothing and therefore checks nothing.

## (b) What a capture stores, so a retry can prove its input is unchanged

A capture is the version a runner POSTs to `/model-hub/datasets/{id}/versions/` when a row is not in the pinned version.

- Each item: `{"input": <row without "id">, "legacy_row_id": <row id>}` (unchanged).
- Version `metadata`: `{"capture": "external-runner-v1", "column_order": [<column names, in the order the agent saw them>]}`. `column_order` is a JSON **array** because Postgres `jsonb` keeps array order but not object key order. It lists the row's keys except `id`, in table order.
- Reading it back: for an `external-runner-v1` item, the input is unchanged only if
  - `metadata.column_order` is an array of strings with no repeats, **and**
  - it equals the live row's key order (without `id`), **and**
  - the stored input equals the live values key by key (exact keys, exact values).
- A capture without a valid `column_order` (any capture made before fix 5) counts as **changed**: the runner makes a fresh capture and files the try under it.
- `dataset-rows-v1` (person-saved versions) keeps fix 4's rule: ordered `(id, name)` columns plus values.
- Live table columns: one column id listed more than once is one column (skip the repeat, L4-MN-1). Refuse only when two **different** ids share a name, when one id carries two different names, or when a column is named `id`.
- Every later page of the live table must return the same ordered columns as the first page (after skipping repeats). Otherwise the runner refuses before any write, exit 1: `Dataset columns changed while reading pages; try again.` So every captured row was presented under one order.
- "Table order" is the order of `column_config` after repeats are skipped. Python and the harness give the agent a dict in that order. A JavaScript object lists integer-like keys (`"1"`, `"9"`) first, so TS stores and compares the table order itself, never `Object.keys(row)`.
- Harness: the pinned version maps **planned example ids** to live rows (several examples may point at one row; an unplanned example never hides a planned one).
- Harness (fix 6): it cannot capture, so before any write it compares each selected planned example's stored input with the live row by the same rule as `matches_input` (`external-runner-v1`: `column_order` plus exact values; `dataset-rows-v1`: ordered `(id, name)` columns plus values; anything else is changed). On a mismatch: `row <label or id> changed since run <id> was planned; start a new run`, exit 1.
- Harness plan completeness (fix 6): it runs the plan's own `(example_id, trial_number)` pairs, never `range(--trials)`. For `--rows all|failed|new`, every planned pair the selection covers must map to a live row, else `run <id> has <k> planned tries with no live row`, exit 1, before any write. An explicit `--rows` list must match planned live rows entry by entry, else `--rows did not match planned live rows: "<entry>", …`, exit 1. `--rows failed|new` key the history by `(example_id, trial_number)`: `failed` retries exactly the failed pairs, `new` runs the planned pairs not in the history.

## (c) The `--rows` grammar (all three runners where the flag exists)

```
--rows absent                → all rows
--rows all | failed | new    → that mode, only when it is the whole value (after trimming spaces)
--rows <entry>[,<entry>...]  → the rows whose id, label, number (12) or T-number (T12) matches an entry
                               (entries trimmed, case-insensitive; empty entries ignored;
                                "all", "failed", "new" inside a list are plain names, never modes)
```

A row's number (fix 6, the same in all three runners) is its `n` cell only when that cell is a positive integer: a JSON integer token > 0 (not a boolean, not `7.0`), or text of ASCII digits with no sign, space or leading zero. Otherwise it is the row's 1-based position in the live table; the run's plan never shifts it. When `--rows` is a list (not absent, `all`, `failed` or `new`) and two live rows end up with the same number, the run is refused before the agent loads and before any write: `Two dataset rows have number <k>; fix or rename the column n.`, exit 1. Python and the harness keep oversized integers exact; TS keeps the wire spelling.
Refused before the agent module is loaded and before any request, with one plain line on stderr and a non-zero exit:

- `--rows` as the last argument, or followed by another `--flag` (no value);
- `--rows ""`, a value of only spaces, or a list with no non-empty entry (`","`).

Message: `--rows needs a value: all, failed, new, or a comma-separated list of row ids or labels`. `failed` and `new` still need `--run` (unchanged).

## (d) Values a try uploads

An output or score that holds a non-finite number (NaN, Infinity, -Infinity, at any depth) is not uploaded as `null`: that try is sent as a **failed** try with the error `output contains a non-finite number` (or `score <name> is not a finite number`). Applies to TS (L4-MJ-4) and, since fix 6, to Python and the harness by the same rule: the check walks the value as JSON would serialize it (`dict.items()`, lists, tuples, `array`, `Decimal` incl. sNaN) and runs before the pass_fail coercion, before truncation and before the dry-run preview; uploads serialize with `allow_nan=False`. Only that try fails; the other tries are still uploaded. A scorer error counts as a failure for the pass rate and `--fail-under`.
