# OME-597 reach: what gates "Your code (SDK / CLI)" and where `futureagi-py` comes from

BASE is `4233b06153c9d33dd0a24475e8b5ff4bdd5df23b`. Line numbers refer to BASE.

## 1. The gate on the card

| What                                                                                                                                                                                                                                                                      | Where (BASE)                                                                   |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| The card is a held card with `door: "code"`                                                                                                                                                                                                                               | `frontend/src/sections/common/RunSources/catalog.js:474-496`                   |
| A door opens only when `sdkCommandsAvailable()`; otherwise the card is held and its reason is `SDK_UNAVAILABLE_LINE`                                                                                                                                                      | `catalog.js:225-237`                                                           |
| `sdkCommandsAvailable()` = `SDK_RUN_COMMANDS_PUBLISHED` (a build constant, `false`) OR a valid `VITE_SDK_PRERELEASE_INSTALL`                                                                                                                                              | `frontend/src/sections/develop-detail/Experiment/sdkRunner.js:13-14`, `:37-65` |
| `VITE_SDK_PRERELEASE_INSTALL` is read from `window.__FUTURE_AGI_CONFIG__` (runtime `/config.js`) first, then the build env; only a credential-free `https://….whl#sha256=<64 lowercase hex>` counts                                                                       | `sdkRunner.js:25-56`                                                           |
| Step 1 draws no card; it shows "Running from your own code isn't available on this deployment yet."                                                                                                                                                                       | `SourceCards.jsx:415-422`, `:607-616`                                          |
| Search shows the card disabled with "Not available on this deployment yet. Ask your administrator." and picking is refused                                                                                                                                                | `sdkRunner.js:18-20`, `SourceCards.jsx:524-532`, `SourcePicker.jsx:204-213`    |
| Runtime config: `frontend/index.html:404-425` loads `/config.js`; `frontend/docker-entrypoint.sh` writes the allow-listed container env into it; Standalone runs it from `deploy/standalone/bin/start:324-329` and nginx serves it (`deploy/standalone/nginx.conf:74-81`) | as listed                                                                      |

**Who can set it on Standalone.** Nobody, in practice. The published `futureagi/standalone:latest` (v1.59.1, rev `1cca6b23`, digest `sha256:9fb56deb…63e88`) leaves the key out of both its allow-list and its served `/config.js`, and the app has no admin UI control for it. A source install of this tree would pass the key through. Even then there is no wheel to point it at (section 2).

**Live stack (published Standalone v1.59.1, this VM).** `GET /health/` returned 200. `POST /model-hub/experiment-runs/` returned **404**: the published API predates the external-run routes the runner uses. The published UI opens the old experiment wizard, with no Your code option at all. The BASE frontend served against it shows the quiet line above and the greyed search hit. Evidence is on the VM in `/srv/fleet/work/ome597reach-shared/` (`stock-route-status.txt`, `stock-*.png`, `stock-config-keys.txt`).

## 2. Where `futureagi-py` comes from

- **PyPI.** `futureagi` 0.8.0 (uploaded 2026-11-21 04:42Z, wheel SHA-256 `f247809a…ba0f4`) and 0.8.1 (2026-11-28 00:24Z, `886c6d36…ecaf0`, the latest) both lack `entry_points.txt` and contain no script. Their only extras are `gateway-otel` and `gateway-tokens`, so `pip install "futureagi[experiments]"` installs no command. Checked 2026-11-28 with `python3 -I -m zipfile -l` on the downloaded wheels.
- **This repo.** It does not build the command. `git grep -F futureagi-py` (allowed paths) finds only frontend strings, tests and earlier UX notes, with no CLI source or entry point.
- **Result.** **NEEDS-OWNER-PUBLISH**: no package contains `futureagi-py`, and a release that does is a publish for the owner. Nothing was published.

## 3. What works today

The generated runner `run_and_upload.py` (`frontend/src/sections/common/RunSources/snippets/python.js`, `traceUploadScript`):

- It reads `FI_BASE_URL`, `FI_API_KEY` and `FI_SECRET_KEY`.
- It creates its run with `POST /model-hub/experiment-runs/`, uploads to `…/{run_id}/results/`, and lists the run in an experiment with `…/experiments/v2/{experiment_id}/runs/{run_id}/record/` when it has an experiment id.
- It imports `requests` plus `fi_instrumentation` (tracing). Its install line is therefore `pip install futureagi fi-instrumentation-otel requests`, not `requests` alone.

## 4. Decision

While `sdkCommandsAvailable()` is false, the Your code card is offered and opens a runner panel. The panel shows, in order: the missing piece, the install line, the keys, the generated file (Copy and Download) and the run command. Upload results stays held, and its reason names the missing command and points to Your code. With a valid release-candidate wheel, the old SDK panel opens as before. Every blocked line links to `docs/experiments/your-code.md`, whose `#for-administrators` section explains the key.
