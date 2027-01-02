# Your code: run your own agent in a Future AGI experiment

Use **Your code (SDK / CLI)** to run your own agent on a Future AGI dataset. Your code runs on your machine or in your CI job, not on the Future AGI server. It gets each row of the dataset, and the results are uploaded as a run you can compare in the experiment.

You do not have to download anything. Pick the way that suits you:

| Way                                                     | Use it when                                                                                                                     |
| ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| [CLI](#cli)                                             | You want one command: your Python function on every row, a prompt saved in Future AGI, or a file of results.                    |
| [SDK](#sdk)                                             | You want a few lines of Python or TypeScript in your own code. TypeScript agents and several tries per row use this way.        |
| [Short script or notebook](#prefer-a-file)              | You want the same SDK code as a file: `run_experiment.py`, `run_experiment.ts` or a Jupyter notebook.                           |
| [Standalone script](#standalone-script-without-the-sdk) | You need parallel rows, a cost cap or a retry of only the failed rows, or the CLI and SDK versions below are not published yet. |

This guide applies to builds that include the **Your code** panel and its experiment-runs API. If the experiment picker has no **Your code (SDK / CLI)** card, upgrade the stack to a release that includes both. From a checkout that includes both, the commands are `./bin/install --from-source` for Standalone and `./bin/install --distributed --from-source` for Distributed. See [installing from source](../../INSTALLATION.md#installing-a-branch-from-source). There is no switch that adds the panel or API to an older build.

The CLI and SDK ways need these versions. An older one answers `unknown command`, `unknown flag` or `has no attribute 'get_examples'`:

| Package                                | Needs a version newer than | Check with                     |
| -------------------------------------- | -------------------------- | ------------------------------ |
| `@future-agi/cli` (the `fagi` command) | 0.3.1                      | `fagi --version`               |
| `futureagi` (Python)                   | 0.9.0                      | `python -m pip show futureagi` |
| `@future-agi/sdk` (TypeScript)         | 0.4.0                      | `npm ls @future-agi/sdk`       |

If no such version is published yet, use the [standalone script](#standalone-script-without-the-sdk). It works with the packages published today.

## Before you start

1. Open a dataset with at least one row. On the **Experiments** tab, choose **New experiment**, then **Your code (SDK / CLI)**. The panel fills every command, snippet and file with the IDs of this dataset and experiment, so copy them again when you change either.
2. Open **Keys** (`/dashboard/keys`) in the workspace that owns the dataset and choose **Create API key**. Save the API key and its matching secret when you create the key; the secret is shown only once.
3. For a self-hosted install, you also need its **API address**, without a trailing slash. `http://localhost:8000` is the default on the Standalone or Distributed Compose host, including a from-source install. On another machine, use the API address that machine can reach: use the address printed in the panel if it is reachable, or ask the deployment operator for the public HTTPS API URL. For a local Helm evaluation install, run `kubectl -n futureagi port-forward svc/futureagi-backend 8000:8000` in a separate terminal and use `http://localhost:8000`. Do not use the UI (default port `3000`) or the trace collector (default port `4318`).

The CLI can save the keys for you (`fagi auth login`). The SDK, the scripts and the notebook read them from the environment. These Bash commands prompt without displaying either key:

```bash
read -rsp 'Future AGI API key: ' FI_API_KEY; printf '\n'
read -rsp 'Future AGI secret key: ' FI_SECRET_KEY; printf '\n'
export FI_API_KEY FI_SECRET_KEY
export FI_BASE_URL=http://localhost:8000   # self-hosted installs only
curl -fsS "$FI_BASE_URL/health/"
```

The health check returns HTTP 200 with `{"status":true,"result":"Server is up and running"}`. If it fails, check the [API port and address](../../INSTALLATION.md#ports-reference).

## CLI

Install `fagi` and sign in. For a self-hosted install, add `--base-url` with its API address:

```bash
npm i -g @future-agi/cli
fagi auth login
```

### Run your Python agent on every row

Put a function in `agent.py`. It gets one row as a dictionary keyed by column name and returns the answer:

```python
def target(row):
    return my_agent(row["question"])
```

Then run it on the dataset. The `futureagi` package must be installed in the same Python environment (`pip install -U futureagi`):

```bash
fagi eval run --dataset-id DATASET_ID agent.py:target
fagi eval run --dataset-id DATASET_ID --experiment-id EXPERIMENT_ID agent.py:target
```

The second form puts the run in an experiment of that dataset. To fill a run that is already waiting, use the command its page shows, which has `--run-id RUN_ID` instead. If the upload fails, the command can still finish with exit code 0: the report's `url_note` says what was and was not saved.

`fagi eval run` runs Python functions, one try per row. The same run without `fagi`, from the `futureagi` package:

```bash
python -m fi.experiments run agent.py:target --dataset-id DATASET_ID --upload
```

### Run a prompt saved in Future AGI

Future AGI runs this one itself, as a new experiment, and scores it with the evaluator you name. At least one `--eval` is required:

```bash
fagi experiments run --dataset DATASET_ID --name "my experiment" \
  --source prompt:PROMPT_ID@VERSION:MODEL --eval EVAL_NAME --wait
```

### Upload results you already have

```bash
fagi experiments upload --file results.jsonl --dataset DATASET_ID --wait
```

`results.jsonl` holds one JSON object per line. Each needs `row_id`, the ID of the dataset row, and `output` or `error`. It may also carry `trial_number`, `latency_ms`, `cost` and `trace_id`:

```json
{ "row_id": "ROW_ID", "output": "Your order has shipped.", "latency_ms": 840 }
```

## SDK

Choose **SDK** in the panel, then **Python** or **TypeScript**. The snippet is a complete program of about 30 lines: it reads the dataset, calls your function once per row and uploads the results. Install the one package it needs with `pip install -U futureagi` or `npm i @future-agi/sdk`, and replace the body of `run_agent` (`runAgent`) with a call to your own agent.

This is the heart of the Python version:

```python
from fi.platform import Client

client = Client()  # reads FI_API_KEY, FI_SECRET_KEY and FI_BASE_URL
page = client.datasets.get_examples(DATASET_ID, limit=100)
items = [
    {"row_id": row["row_id"], "output": run_agent(row["values"])}
    for row in page["examples"]
]
result = client.experiments.upload_results(items, dataset_id=DATASET_ID, name="my run")
print(result["run_id"])
```

`get_examples` returns at most 200 rows per call. The panel's snippet reads every page and uploads a row whose agent raises with its error, so use that one for a real run. To add results to a run that already exists, pass `run_id=RUN_ID` without `dataset_id`; with both, the server is asked to create the run again and refuses.

The evaluators you picked in the wizard are saved with the run as `evals`. They do not score it by themselves.

## Prefer a file?

Under either way, the panel offers the same SDK code as a file. Neither is required:

- **Download short script** saves `run_experiment.py` or `run_experiment.ts`. Run it with `python run_experiment.py` or `npx tsx run_experiment.ts`.
- **Download Jupyter notebook (.ipynb)** saves a notebook that installs the SDK, shows the first row, runs your agent and uploads the results, one step per cell. It asks for your keys when the environment does not have them and never stores them in the file.

## Agent harnesses

Choosing an **Agent harness** (`Claude Code`, `Codex CLI`, `Gemini CLI`, `OpenHands`, `Aider`, `Goose`, `mini-SWE-agent`, or a custom command) opens the same **CLI | SDK** flow:

- **CLI**: install `fagi`, the Python SDK, and the harness CLI, download the short `agent.py` wrapper, and run `fagi eval run --dataset-id DATASET_ID agent.py:target` (or `python -m fi.experiments run agent.py:target --dataset-id DATASET_ID --upload`).
- **SDK / Short script / Jupyter notebook**: run a short Python script (`run_experiment.py`) or 5-cell `.ipynb` notebook pre-filled with the dataset ID, input column, and harness CLI command. Each row executes in an isolated temporary copy (excluding `.git`, `.env*`, and escaping symlinks) without leaking `FI_*` workspace credentials. Set `AGENT_WORKDIR` to copy a specific repository per row.
- **Standalone script**: open **Need a standalone script without SDK (with full step tracing)?** when you need full stream-JSON / trajectory parsing into trace spans, MCP servers, parallel rows, cost caps, or `--dry-run`, or while on an older CLI/SDK release.

## In CI

A run set to CI shows a GitHub Actions workflow. **Runs with** says what the job runs:

- **CLI (fagi)**: commit only the workflow and your agent file. The check fails when the mean score your function returns is below the limit, or, without scores, when any row fails. The job also fails if the results were not saved in the run.
- **Short SDK script**: commit `run_experiment.py` or `run_experiment.ts`. It has no pass-rate check.
- **Standalone script**: commit the full runner, with its pass-rate check, parallel rows and cost cap.

## Standalone script without the SDK

`run_and_upload.py` (or `run_and_upload.ts`) is a longer script that calls the API itself. Open **Need a standalone script without SDK?** in the panel to get it. It can run rows in parallel, cap the cost, retry only the failed rows, trace every call and try a row without uploading.

1. Save the script next to your agent file, with its download button or its copy button. Get a fresh copy when you change datasets or experiments; the file includes their IDs.
2. Run the section's install command in the Python environment that runs your agent. With Python 3 available as `python`, you can install into that interpreter explicitly:

   ```bash
   python -m pip install futureagi fi-instrumentation-otel requests
   ```

   `requests` sends results to the API; `fi-instrumentation-otel` provides the script's tracing imports. Install your agent's own requirements in the same environment. If `python --version` does not show Python 3 but `python3 --version` does, use `python3` for both installation and execution. If your system Python refuses package installation, use `python3 -m venv .venv` and `source .venv/bin/activate` in Bash, then repeat the install command.

3. Set your keys and API address in the same shell, as [above](#before-you-start).

   To also capture a trace for each row, set `FI_TRACES_URL` to the **trace collector** (OTLP/HTTP), for example `export FI_TRACES_URL=http://localhost:4318` on the Standalone or Distributed Compose host, or the `FI_COLLECTOR_PUBLIC_URL` your operator published. Both the Python (`run_and_upload.py`) and TypeScript (`run_and_upload.ts`) runners post spans to `$FI_TRACES_URL/tracer/v1/traces`, which the collector serves; the API in `FI_BASE_URL` does not, so spans sent there fail with `404`. When this install has published its collector address (`FI_COLLECTOR_PUBLIC_URL`, the address the Observe setup snippet shows), the downloaded scripts and notebook already use it as the default. Without either, the standalone runners print one `Skipping span export: ...` line and still upload results and scores.

4. If your agent does not already expose a callable for dataset rows, create `agent.py` and start with this smoke test. The runner passes it one row at a time as a dictionary keyed by column name; this function returns a simple result without calling a model:

   ```python
   def target(row):
       return {"received_columns": sorted(row)}
   ```

5. From the directory with both files, start with the one-row command. `--agent` is `file.py:function_name`; `--limit 1` runs only the first selected row. Replace `agent.py:target` if your file or function has a different name.

   ```bash
   python run_and_upload.py --agent agent.py:target --limit 1
   ```

   With one trial per row, a successful one-row run prints `run <run-id>` (followed by the label and link if returned by the API), `<row-id> try 1: ok`, and `uploaded batch 1 of 1`. Return to the experiment and refresh its runs to see the result. Remove `--limit 1` to run all rows in a new run:

   ```bash
   python run_and_upload.py --agent agent.py:target
   ```

   **Upload results** is not a separate step for the script; the script already uploads its results. It does not run the evaluators picked in the wizard. To upload a score calculated in your code, define `SCORES` and `score(row, output)` alongside your agent, as shown in the generated script.

## If a command is unavailable or the runner stops

Angle brackets denote a value that varies, such as a run ID. Keep keys out of logs and support requests.

| What you see                                                                                                                                                                         | What to do next                                                                                                                                                                                                                                                              |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `unknown command "experiments"`, `unknown flag: --dataset-id`, `No module named fi.experiments`, or `object has no attribute 'get_examples'`                                         | The installed CLI or SDK is too old. Update it to a version newer than the one [listed above](#your-code-run-your-own-agent-in-a-future-agi-experiment), or use the standalone script.                                                                                       |
| `run UUID is already bound to another creation request`                                                                                                                              | The run exists, and the call asked to create it again. Pass `run_id` without `dataset_id`, or use the command on the run's page.                                                                                                                                             |
| `Set FI_API_KEY and FI_SECRET_KEY in this shell first.`                                                                                                                              | Export both values in the same shell and repeat `python run_and_upload.py --agent agent.py:target --limit 1`.                                                                                                                                                                |
| `requests.exceptions.HTTPError: 401 Client Error: Unauthorized for url: http://localhost:8000/model-hub/develops/<dataset-id>/get-dataset-table/?page_size=100&current_page_index=0` | The first dataset read was refused. Check `FI_BASE_URL`, then use **Keys** to create a fresh matching key pair in the dataset's workspace, export it, and rerun the one-row command. If it still fails, give the workspace operator the status and dataset ID, not the keys. |
| `the dataset version or experiment was not found for these keys (check FI_BASE_URL and the keys' workspace)`                                                                         | The API returned 404 while creating the run. Correct `FI_BASE_URL` or switch to a key pair for that workspace. Reopen **Your code (SDK / CLI)** in the intended experiment and get a fresh copy of the command, snippet or script.                                           |
| `run <run-id> was not found for these keys, or the dataset version it ran on was deleted: check --run, or pass --rows all for a new run`                                             | When retrying by run ID, confirm that ID, the API URL, and workspace. To start a fresh run instead, run `python run_and_upload.py --agent agent.py:target --rows all` without `--run`.                                                                                       |
| `No rows to run (--rows all).`                                                                                                                                                       | Add a row to the selected dataset, then rerun the one-row command. No run is created when there are no rows to run.                                                                                                                                                          |

## For administrators

No administrator setting is needed on Standalone, Distributed or Helm. This build opens **Your code (SDK / CLI)** with the panel described above: the frontend constant `SDK_RUN_COMMANDS_PUBLISHED` in `frontend/src/sections/develop-detail/Experiment/sdkRunner.js` is `true`.

`VITE_SDK_PRERELEASE_INSTALL` (a hash-pinned release-candidate wheel, `https://<host>/<file>.whl#sha256=<64 lowercase hex>`) is read only by a build that sets `SDK_RUN_COMMANDS_PUBLISHED` to `false`. While it is `true`, as in this build, the frontend ignores that setting, so do not set it here. The frontend config generator (`frontend/docker-entrypoint.sh`) does not write it to `/config.js` either.
