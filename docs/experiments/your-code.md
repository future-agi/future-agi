# Your code: run a Python agent in a Future AGI experiment

Use **Your code (SDK / CLI)** to run your own Python agent on a Future AGI dataset. You run `run_and_upload.py` in your own Python environment, not on the Future AGI server. It reads the dataset, calls your agent, and uploads the results to the experiment. You do not need `futureagi-py` to use the script.

This guide applies to builds that include the **Your code** runner and its experiment-runs API. If there is no card, or you see “Running from your own code isn't available on this deployment yet.”, upgrade the stack to a release that includes both. From a checkout that includes both, the commands are `./bin/install --from-source` for Standalone and `./bin/install --distributed --from-source` for Distributed. See [installing from source](../../INSTALLATION.md#installing-a-branch-from-source). There is no switch that adds the script or API to an older build.

## Run your agent and upload the results

1. Open a dataset with at least one row. On the **Experiments** tab, choose **New experiment**, then **Your code (SDK / CLI)**. The runner panel shows **Install**, key setup, **Save the runner: run_and_upload.py**, and **Run it**. To save the file, choose **Download run_and_upload.py**, or choose **Copy run_and_upload.py** and paste the whole script into a file with that name. Save it next to your agent file. Get a fresh copy when you change datasets or experiments; the file includes their IDs.
2. Run the panel's **Install** command in the Python environment that runs your agent. With Python 3 available as `python`, you can install into that interpreter explicitly:

   ```bash
   python -m pip install futureagi fi-instrumentation-otel requests
   ```

   `requests` sends results to the API; `fi-instrumentation-otel` provides the script's tracing imports. Install your agent's own requirements in the same environment. If `python --version` does not show Python 3 but `python3 --version` does, use `python3` for both installation and execution. If your system Python refuses package installation, use `python3 -m venv .venv` and `source .venv/bin/activate` in Bash, then repeat the install command.

3. Follow the panel's **Keys** link. In **API keys**, choose **Add API key** in the workspace that owns the dataset. Save the API key and its matching secret when you create the key; the secret is shown only once. Set both in the same shell where you will run the script. These Bash commands prompt without displaying either key:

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
| The futureagi-py command isn't on PyPI yet, so this card gives you a runner script instead. It needs Python 3 and the packages in its install line.                                  | Save `run_and_upload.py` and follow [the runner steps](#run-your-agent-and-upload-the-results). No deployment setting is needed.                                                                                                                                             |
| Needs the futureagi-py command, which isn't on PyPI yet. To upload from your own code now, pick Your code: its runner script uploads the results itself.                             | This can appear on **Upload results** or in place of a waiting run's CLI command. Choose **Your code (SDK / CLI)** to run your agent and upload its results. This creates a new run; it does not resume the waiting CLI run or import a file of precomputed results.         |
| `Set FI_API_KEY and FI_SECRET_KEY in this shell first.`                                                                                                                              | Export both values in the same shell and repeat `python run_and_upload.py --agent agent.py:target --limit 1`.                                                                                                                                                                |
| `requests.exceptions.HTTPError: 401 Client Error: Unauthorized for url: http://localhost:8000/model-hub/develops/<dataset-id>/get-dataset-table/?page_size=100&current_page_index=0` | The first dataset read was refused. Check `FI_BASE_URL`, then use **Keys** to create a fresh matching key pair in the dataset's workspace, export it, and rerun the one-row command. If it still fails, give the workspace operator the status and dataset ID, not the keys. |
| `the dataset version or experiment was not found for these keys (check FI_BASE_URL and the keys' workspace)`                                                                         | The API returned 404 while creating the run. Correct `FI_BASE_URL` or switch to a key pair for that workspace. Reopen **Your code (SDK / CLI)** in the intended experiment and download a fresh runner.                                                                      |
| `run <run-id> was not found for these keys, or the dataset version it ran on was deleted: check --run, or pass --rows all for a new run`                                             | When retrying by run ID, confirm that ID, the API URL, and workspace. To start a fresh run instead, run `python run_and_upload.py --agent agent.py:target --rows all` without `--run`.                                                                                       |
| `No rows to run (--rows all).`                                                                                                                                                       | Add a row to the selected dataset, then rerun the one-row command. No run is created when there are no rows to run.                                                                                                                                                          |

## For administrators

### Leave the CLI disabled for ordinary installs

The Python runner needs no administrator setting on Standalone, Distributed, or Helm. The command-line program `futureagi-py` is different. On 2026-11-28, the [PyPI `futureagi` wheels](https://pypi.org/project/futureagi/#history) for `0.8.0` (uploaded 2026-11-21) and `0.8.1` (uploaded 2026-11-28; current when checked) had no `futureagi-py` executable or console-script entry point and no `experiments` extra. `pip install "futureagi[experiments]"` does not install the command.

**NEEDS-OWNER-PUBLISH: a `futureagi` release containing `futureagi-py`.** The command is not built in this repository. `SDK_RUN_COMMANDS_PUBLISHED` is a frontend build constant, not an environment variable. Keep it `false` until the maintainers verify that the published install line actually supplies the command.

### Enable the CLI only with a trusted release-candidate wheel

If the SDK maintainer has supplied a staging wheel that contains `futureagi-py`, set `VITE_SDK_PRERELEASE_INSTALL` in the **frontend container's environment**. Do not set this just to use the Python runner. The URL is public to browsers using the UI; never put credentials or a private access token in it.

Use `https://<host>/<file>.whl#sha256=<64 lowercase hex>` with the maintainer's exact wheel URL and digest. A wheel is a Python package file ending in `.whl`. The UI checks the **format only**: absolute HTTPS URL, no username or password, no query string or spaces, exactly 64 lowercase hexadecimal characters (`0-9`, `a-f`) after `#sha256=`. The installer (`pip`) verifies the downloaded file against that digest. The frontend takes a nonblank `window.__FUTURE_AGI_CONFIG__.VITE_SDK_PRERELEASE_INSTALL` from `/config.js` before falling back to the Vite build value of the same name. While `SDK_RUN_COMMANDS_PUBLISHED` is `false`, leaving both values unset or blank keeps the runner panel and gives no warning.

**Standalone, default published image.** The checked `futureagi/standalone:latest` image (`v1.59.1` on 2026-11-28) does not emit the key in `/config.js` even when `app` receives it. If your image omits the key, leave the CLI off or upgrade to a frontend image that emits it. To use a checkout with the supporting frontend generator, run `./bin/install --from-source` from the repository root ([from-source instructions](../../INSTALLATION.md#installing-a-branch-from-source)), then use the `app` override below. A new image is only needed if the current frontend does not support the setting.

**Standalone or Distributed with a supporting frontend.** Run from the installation checkout. In Bash, paste the trusted URL including its hash when prompted:

```bash
read -rp 'Release-candidate wheel URL including #sha256=: ' VITE_SDK_PRERELEASE_INSTALL
export VITE_SDK_PRERELEASE_INSTALL
```

On **Standalone**, create `your-code.compose.yaml` with the following contents:

```yaml
services:
  app:
    environment:
      VITE_SDK_PRERELEASE_INSTALL: ${VITE_SDK_PRERELEASE_INSTALL:?Set the wheel URL first}
```

Apply it with `docker compose -f docker-compose.yml -f your-code.compose.yaml up -d app`.

On **Distributed**, use `frontend` instead of `app` in that file. Apply it with `docker compose -f docker-compose.distributed.yml -f your-code.compose.yaml up -d frontend`. To build a supporting Distributed image from the checkout first, use `./bin/install --distributed --from-source`. For either topology, keep any existing Compose overlays in their original order before `your-code.compose.yaml`, and keep passing the new override whenever you recreate the service. A container restart alone does not apply a changed container environment. Once the service starts, [check `/config.js`](#verify-the-setting-or-restore-the-runner). If Compose can't find the service, use the base file and service name for the topology you installed.

**Helm.** Set `frontend.extraEnv.VITE_SDK_PRERELEASE_INSTALL`, not `config.extraEnv` (which configures backend services). For a registry chart installed as `futureagi` in the `futureagi` namespace, run `helm list -n futureagi`. Set `CHART_VERSION` to the version after `futureagi-` in the `CHART` column. With the wheel URL set as above, run:

```bash
wheel_url_file=$(mktemp)
printf '%s' "$VITE_SDK_PRERELEASE_INSTALL" > "$wheel_url_file"
helm upgrade futureagi oci://ghcr.io/future-agi/charts/futureagi \
  --namespace futureagi --version "$CHART_VERSION" --reuse-values \
  --set-file "frontend.extraEnv.VITE_SDK_PRERELEASE_INSTALL=$wheel_url_file" &&
  kubectl -n futureagi rollout status deployment/futureagi-frontend --timeout=5m
rm -f "$wheel_url_file"
```

`--reuse-values` keeps the release's existing configuration. If you installed the chart from a checkout, use `deploy/helm/futureagi` instead of the OCI reference and omit `--version`. The rollout reports `deployment "futureagi-frontend" successfully rolled out`. If it times out, check `kubectl -n futureagi describe deployment/futureagi-frontend` and confirm the frontend image tag. For a local Helm install without ingress, run `kubectl -n futureagi port-forward svc/futureagi-frontend 3000:80` in a separate terminal before testing the UI.

### Verify the setting or restore the runner

1. For local Compose or a forwarded local Helm UI, run `curl -fsS http://localhost:3000/config.js | grep -F '  VITE_SDK_PRERELEASE_INSTALL:'`. For a remote UI, replace `http://localhost:3000` with the URL you open in your browser. Expect `VITE_SDK_PRERELEASE_INSTALL: "https://…whl#sha256=…",` with the URL you configured. If there is no matching line, verify the frontend image supports the setting and that you applied it to the right service. An empty value (`""`) means the frontend generator did not receive it.
2. Reload the UI and open **New experiment → Your code (SDK / CLI)**. A correctly formatted staging URL shows `Release candidate (0.8.0), staging test build`, the hash-pinned `pip install` command, `SHA-256: <digest>`, and the `futureagi-py run` command instead of the Python runner. The **Upload results** tile offers `futureagi-py upload`. If installation fails or `futureagi-py --help` reports that the command was not found, the UI's format check was not enough: confirm the installed wheel with the SDK maintainer or restore the runner.
3. A nonblank value in the wrong format leaves the runner available and logs this warning once for that value in the browser console:

   ```text
   VITE_SDK_PRERELEASE_INSTALL ignored: it must be an https URL ending in .whl#sha256=<64 lowercase hex>.
   ```

   Correct the value and reapply it, or remove it and reload. On Compose, drop `your-code.compose.yaml` from the options and repeat the same `up -d` for `app` or `frontend` with the original Compose files. On Helm, rerun the same upgrade with `--set-string frontend.extraEnv.VITE_SDK_PRERELEASE_INSTALL=` in place of the URL setting. If a from-source Vite build also defines the variable, remove the build value and rebuild. With neither value set, **Your code (SDK / CLI)** shows the Python runner again.
