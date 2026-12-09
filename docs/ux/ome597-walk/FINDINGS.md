# OME-597: upload path in the "Your code (SDK / CLI)" runner

BASE is `2d0f8c38` (tree `eeb64fdf`). Line numbers refer to BASE.

## What the runner advertises

| Where                                                                                                       | Method       | Path or body                                                                               |
| ----------------------------------------------------------------------------------------------------------- | ------------ | ------------------------------------------------------------------------------------------ |
| `frontend/src/sections/common/RunSources/snippets/lines.js:16-17` (`UPLOAD_HEADER`, line 1 of both runners) | POST (text)  | `/model-hub/experiments/v2/{EXPERIMENT_ID}/runs/{RUN_ID}/results/`                         |
| `frontend/src/sections/common/RunSources/snippets/python.js:293-297` (`results_url()`)                      | GET and POST | `/model-hub/experiments/v2/{EXPERIMENT_ID}/runs/{RUN_ID}/results/`                         |
| `python.js:329-333` (`select_rows`)                                                                         | GET          | reads `{"results": [{"example_id", "error", "passed"}]}`                                   |
| `python.js:600-609` (`upload`)                                                                              | POST         | body `{"results": batch, "complete": bool}`, 50 per batch                                  |
| `python.js:536`, `:575`                                                                                     |              | `"example_id": row["id"]`, where `row["id"]` is the table `rowId` (`:274`)                 |
| `frontend/src/sections/common/RunSources/snippets/typescript.js:161-163`, `:180-183`                        | GET          | same path, reads `.results`                                                                |
| `typescript.js:550-559` (`upload`)                                                                          | POST         | same path, body `{results: batch, complete: bool}`                                         |
| `frontend/src/sections/common/RunSources/PathTabs.jsx:973`                                                  | text         | "Uploads results to POST /model-hub/experiments/v2/{experiment_id}/runs/{run_id}/results/" |
| `frontend/src/sections/common/RunSources/setupRecipe.js:93`                                                 | text         | says the path "answers 404 until the run is added"                                         |

## What the backend registers

Every `model_hub` route is mounted under `/model-hub/` (`futureagi/tfc/urls.py:76`).

| Route (`futureagi/model_hub/urls.py`)                                           | View                                                                               | Methods                                                                                                                                                                   |
| ------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `experiment-runs/` (`:1504-1508`)                                               | `ExternalRunCreateView` (`futureagi/model_hub/views/experiment_run_api.py:95`)     | POST `{run_id, dataset_version_id, expected_items, evaluator_metric_ids, experiment_id, model_config, metadata}`                                                          |
| `experiment-runs/<uuid:run_id>/results/` (`:1514-1518`)                         | `ExternalRunResultsView` (`experiment_run_api.py:211`)                             | POST `{items: [1..100]}`; each item has `example_id, trial_number, receipt_key, status, output, error, trace_id, root_span_id, latency_ms, token_usage, cost, score_refs` |
| `experiment-runs/<uuid:run_id>/` (`:1519-1523`)                                 | `ExperimentRunDetailView` (`experiment_run_api.py:302`)                            | GET (plan, version, status, `app_url`)                                                                                                                                    |
| `experiment-runs/<uuid:run_id>/items/` (`:1524-1528`)                           | `ExperimentRunItemsView` (`experiment_run_api.py:325`)                             | GET (paged items with `status`)                                                                                                                                           |
| `experiments/v2/<uuid:experiment_id>/runs/<uuid:run_id>/record/` (`:1565-1569`) | `ExperimentRunRecordView` (`futureagi/model_hub/views/experiment_recording.py:78`) | POST `{}`; lists the run in its experiment                                                                                                                                |

Nothing is registered at `experiments/v2/<experiment_id>/runs/<run_id>/results/`. The only `experiments/v2/<id>/runs/<id>/...` routes are `summary-scores/` (`:1545`), `record/` (`:1565`) and `session/` (`:2182`). The frontend API contract agrees (`frontend/src/api/contracts/api-surface.generated.js:767-773`).

## Gaps beyond the path

1. **The body.** `ExternalRunResultsRequestSerializer` (`futureagi/model_hub/serializers/experiment_run_api.py:262-296`) is strict and rejects unknown fields at every level (`views/experiment_run_api.py:221`). The runner's `results`, `complete`, `trial`, `cost_usd`, `passed` and `end_state` would all be refused with 400.
2. **The run is never created.** The ingest route only accepts an external run created first with `POST /model-hub/experiment-runs/` and a pinned plan (`futureagi/model_hub/services/experiment_run_ingestion.py:141-146`). For this card, nothing creates one: the drawer's reserved run id comes from `suggest-name`, which never returns `reserved` (`futureagi/model_hub/views/experiments.py:8282`). So `RUN_ID` is empty.
3. **Row ids versus example ids.** A plan is keyed by `DatasetVersionItem.example_id`, which is separate from the table row id (`futureagi/model_hub/models/dataset_versions.py:114-129`). The runner sent the table `rowId`.
4. **No `complete` flag.** A run finalizes itself once every planned `(example_id, trial_number)` is terminal (`experiment_run_ingestion.py:243-263`).

## Fix chosen

**We corrected the runner, not the backend: no alias was added.**

- **An alias cannot work.** An alias of `ExternalRunResultsView` would still refuse the runner's body (gap 1), and it would not create the run (gap 2). A translating adapter view would be a new write surface.
- **Nothing shipped uses the advertised path.** No backend code, e2e flow, example or SDK source in the repo calls it. The Python/TypeScript SDK that would carry this runner is unpublished (the registry publish is owner-held). The only other callers are frontend prototype paths: `frontend/src/utils/axios.js:1563` (`uploadResults`, `uncontractedApiPath`), `frontend/src/sections/common/Runs/useRunActions.js:501-507`, `frontend/src/sections/develop-detail/Experiment/uploadSnippets.js:74,153,282` (only tests import it) and the DSX_PROTOTYPE exception at `frontend/src/api/contracts/api-contract-exceptions.js:111`. This change leaves them alone, and they are listed here for follow-up.

**What the runner now does.** It talks to the registered external-run protocol, the same one the harness runner (`snippets/harness.js`) already uses:

1. It resolves the dataset version as of now (`GET datasets/{DATASET_ID}/versions/resolve/`) and maps each table row to its example id through the version's items (`legacy_row`). If no version exists yet, or the latest one is missing a picked row, it first saves the picked rows as a snapshot version (`POST datasets/{DATASET_ID}/versions/`).
2. It creates its run with `POST /model-hub/experiment-runs/`, planning rows × tries.
3. It uploads `{items}` to `POST /model-hub/experiment-runs/{RUN_ID}/results/`.
4. It reads `GET /model-hub/experiment-runs/{RUN_ID}/items/` for `--rows failed|new`.
5. When an experiment id is set, it lists the run in that experiment with `record/`.

**Auth and scoping are unchanged.** No backend product file is touched. The runner sends the same `X-Api-Key` / `X-Secret-Key` pair, and the existing views keep their organization, workspace and dataset checks.

## Found while fixing (this round)

1. **The table read used the wrong keys.** `GET /model-hub/develops/{dataset}/get-dataset-table/` answers in snake_case: `result.column_config`, `result.table[].row_id`, cells as `{"cell_value": ...}` and `result.metadata.total_pages` (`futureagi/model_hub/views/develop_dataset.py:3824-3830`). The frontend grid reads `row_id` too (`frontend/src/sections/develop-detail/DataTab/DevelopDataV2.jsx:181`). At BASE the runner read `columnConfig`, `rowId`, `cellValue` and `totalPages` (`snippets/python.js:271-280`), so it would have stopped with a `KeyError` before any upload. The runner now reads the snake_case keys.
2. **Re-runs and limits.** A run id that already has results is refused before any row runs. Batches are split by count (100) and by size (under the route's 2 MiB body limit). Outputs over the per-field limit are cut, and the runner says so. A snapshot version holds only the picked rows, and a plan over 10,000 tries is refused with a hint. A dataset column named `id` no longer replaces the row id.
3. **What the drawer shows today.** The step-1 "Your code (SDK / CLI)" card is an SDK door (`frontend/src/sections/common/RunSources/catalog.js:474-496`, `SourcePicker.jsx:179-214`). It opens `SdkDoorPanel` with the `futureagi-py run` command of the unpublished SDK 0.8.0 (`frontend/src/sections/develop-detail/Experiment/sdkRunner.js:14`). It stays greyed ("Not available on this deployment yet") unless a release-candidate wheel is configured. The `run_and_upload.py` / `.ts` runner is rendered by `PathTabs` for framework entries, and those are not offered in this build (`catalog.js:285`, `isOffered` at `:299`). The walk therefore runs the runner from this tree's generator against the local stack, and shoots the card as it renders.

## Follow-ups (not changed here)

- **Harness runner (`snippets/harness.js`).** It has the same table-key bug (`:490-497`). It also uses the table `rowId` as the `example_id` (`:903`, `:921`) and filters the plan by it (`:563-564`), while a plan is keyed by `DatasetVersionItem.example_id` (`futureagi/model_hub/models/dataset_versions.py:114-171`). It does not create its run.
- **Old-path prototypes.** These still name `/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/results/`: `frontend/src/utils/axios.js:1563`, `frontend/src/sections/common/Runs/useRunActions.js:501-507`, `frontend/src/sections/develop-detail/Experiment/uploadSnippets.js` and `frontend/src/api/contracts/api-contract-exceptions.js:111`.
- **Drawer-picked evaluators.** These are bound to the experiment's dataset, and that can be a snapshot dataset, so an external run on the source dataset cannot pin them (`futureagi/model_hub/views/experiment_run_api.py:134-142`). The runner pins only the scores the user's own `score()` returns, as external metrics.
