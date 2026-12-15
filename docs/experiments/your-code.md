# Your code: run a Python agent in a Future AGI experiment

Use **Your code (SDK / CLI)** to run your own Python agent on a Future AGI dataset. You run `run_and_upload.py` in your own Python environment, not on the Future AGI server. It reads the dataset, calls your agent, and uploads the results to the experiment. You do not need `futureagi-py` to use the script.

This guide applies to builds that include the **Your code** runner and its experiment-runs API. If the experiment picker has no **Your code (SDK / CLI)** card, upgrade the stack to a release that includes both. From a checkout that includes both, the commands are `./bin/install --from-source` for Standalone and `./bin/install --distributed --from-source` for Distributed. See [installing from source](../../INSTALLATION.md#installing-a-branch-from-source). There is no switch that adds the script or API to an older build.

## Run your agent and upload the results

1. Open a dataset with at least one row. On the **Experiments** tab, choose **New experiment**, then **Your code (SDK / CLI)**. The panel shows a **Python** / **TypeScript** switch (this guide uses Python), the install command, how the script reads its keys, the generated `run_and_upload.py`, and the command that runs it. To save the file, use the script's download button, or its copy button and paste the whole script into a file with that name. Save it next to your agent file. Get a fresh copy when you change datasets or experiments; the file includes their IDs.
2. Run the panel's install command in the Python environment that runs your agent. With Python 3 available as `python`, you can install into that interpreter explicitly:

   ```bash
   python -m pip install futureagi fi-instrumentation-otel requests
   ```

   `requests` sends results to the API; `fi-instrumentation-otel` provides the script's tracing imports. Install your agent's own requirements in the same environment. If `python --version` does not show Python 3 but `python3 --version` does, use `python3` for both installation and execution. If your system Python refuses package installation, use `python3 -m venv .venv` and `source .venv/bin/activate` in Bash, then repeat the install command.

3. Open **Keys** (`/dashboard/keys`) in the workspace that owns the dataset and choose **Create API key**. Save the API key and its matching secret when you create the key; the secret is shown only once. Set both in the same shell where you will run the script. These Bash commands prompt without displaying either key:

   ```bash
   read -rsp 'Future AGI API key: ' FI_API_KEY; printf '\n'
   read -rsp 'Future AGI secret key: ' FI_SECRET_KEY; printf '\n'
   export FI_API_KEY FI_SECRET_KEY
   export FI_BASE_URL=http://localhost:8000
   curl -fsS "$FI_BASE_URL/health/"
   ```

   `FI_BASE_URL` is the **API address**, without a trailing slash. `http://localhost:8000` is the default when running the script on the Standalone or Distributed Compose host, including a from-source install. On another machine, use the API address that machine can reach: use the address printed in the panel if it is reachable, or ask the deployment operator for the public HTTPS API URL. For a local Helm evaluation install, run `kubectl -n futureagi port-forward svc/futureagi-backend 8000:8000` in a separate terminal and use `http://localhost:8000`. The health check returns HTTP 200 with `{"status":true,"result":"Server is up and running"}`. If it fails, check the [API port and address](../../INSTALLATION.md#ports-reference). Do not use the UI (default port `3000`) or the trace collector (default port `4318`) as the script's API address.

   To also capture a trace for each row, set `FI_TRACES_URL` to the **trace collector** (OTLP/HTTP), for example `export FI_TRACES_URL=http://localhost:4318` on the Standalone or Distributed Compose host, or the `FI_COLLECTOR_PUBLIC_URL` your operator published. The Python SDK posts spans to `$FI_TRACES_URL/tracer/v1/traces`, which the collector serves; the API in `FI_BASE_URL` does not, so spans sent there fail with `404`. When this install has published its collector address (`FI_COLLECTOR_PUBLIC_URL`, the address the Observe setup snippet shows), the panel names it and the downloaded script already uses it as the default. Without either, the script prints one `Skipping span export: ...` line and still uploads results and scores.

4. If your agent does not already expose a callable for dataset rows, create `agent.py` and start with this smoke test. The runner passes it one row at a time as a dictionary keyed by column name; this function returns a simple result without calling a model:

   ```python
   def target(row):
       return {"received_columns": sorted(row)}
   ```

5. From the directory with both files, start with the panel's one-row command. `--agent` is `file.py:function_name`; `--limit 1` runs only the first selected row. Replace `agent.py:target` if your file or function has a different name.

   ```bash
   python run_and_upload.py --agent agent.py:target --limit 1
   ```

   With one trial per row, a successful one-row run prints `run <run-id>` (followed by the label and link if returned by the API), `<row-id> try 1: ok`, and `uploaded batch 1 of 1`. Return to the experiment and refresh its runs to see the result. Remove `--limit 1` to run all rows in a new run:

   ```bash
   python run_and_upload.py --agent agent.py:target
   ```

   **Upload results** is not a separate step for the script; the script already uploads its results. Its Python wrapper does not run the evaluator selections from the CLI panel. To upload a score calculated in your code, define `SCORES` and `score(row, output)` alongside your agent, as shown in the generated script.

## If a command is unavailable or the runner stops

Angle brackets denote a value that varies, such as a run ID. Keep keys out of logs and support requests.

| What you see                                                                                                                                                                         | What to do next                                                                                                                                                                                                                                                              |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Set FI_API_KEY and FI_SECRET_KEY in this shell first.`                                                                                                                              | Export both values in the same shell and repeat `python run_and_upload.py --agent agent.py:target --limit 1`.                                                                                                                                                                |
| `requests.exceptions.HTTPError: 401 Client Error: Unauthorized for url: http://localhost:8000/model-hub/develops/<dataset-id>/get-dataset-table/?page_size=100&current_page_index=0` | The first dataset read was refused. Check `FI_BASE_URL`, then use **Keys** to create a fresh matching key pair in the dataset's workspace, export it, and rerun the one-row command. If it still fails, give the workspace operator the status and dataset ID, not the keys. |
| `the dataset version or experiment was not found for these keys (check FI_BASE_URL and the keys' workspace)`                                                                         | The API returned 404 while creating the run. Correct `FI_BASE_URL` or switch to a key pair for that workspace. Reopen **Your code (SDK / CLI)** in the intended experiment and download a fresh runner.                                                                      |
| `run <run-id> was not found for these keys, or the dataset version it ran on was deleted: check --run, or pass --rows all for a new run`                                             | When retrying by run ID, confirm that ID, the API URL, and workspace. To start a fresh run instead, run `python run_and_upload.py --agent agent.py:target --rows all` without `--run`.                                                                                       |
| `No rows to run (--rows all).`                                                                                                                                                       | Add a row to the selected dataset, then rerun the one-row command. No run is created when there are no rows to run.                                                                                                                                                          |

## For administrators

No administrator setting is needed on Standalone, Distributed or Helm. This build opens **Your code (SDK / CLI)** with the script panel described above: the frontend constant `SDK_RUN_COMMANDS_PUBLISHED` in `frontend/src/sections/develop-detail/Experiment/sdkRunner.js` is `true`, and the generated script installs published packages and calls the experiment-runs API itself.

`VITE_SDK_PRERELEASE_INSTALL` (a hash-pinned release-candidate wheel, `https://<host>/<file>.whl#sha256=<64 lowercase hex>`) is read only by a build that sets `SDK_RUN_COMMANDS_PUBLISHED` to `false`. While it is `true`, as in this build, the frontend ignores that setting, so do not set it here. The frontend config generator (`frontend/docker-entrypoint.sh`) does not write it to `/config.js` either.
