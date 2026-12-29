// Launch switch: no request to an unclaimed prototype path, served or not.
// The DSX prototype endpoints (including templates removed from
// api/contracts/api-contract-exceptions.js after gaining a contract) are
// refused in the browser in a launch build, before any network call, with a
// 404-shaped error the callers already handle as "not there". The r4/connect
// machines poll, the runs list, versions, splits and the W7 evaluator routes
// therefore never leave the page, even from a door a gate missed. A lane
// that backs one of them lists its template in madeReal.js MADE_REAL_PATHS.
// main.jsx installs it once, in non-prototype builds only. Every refusal is
// counted on window.__dsxLaunchAbsent for the launch walk to read.
import { API_CONTRACT_EXCEPTIONS } from "src/api/contracts/api-contract-exceptions";
import { madeRealPathTemplates } from "./madeReal";
import { SHOW_UNRELEASED_PARTS, isLaunchBuild } from "./launchSwitch";
import { LAUNCH_HOLD_ROUTES } from "./launchHoldRoutes";

const DSX_REASON = "dsx prototype (PRODUCT-SPEC §6.2)";

// A public schema is not a launch claim. Retain these formerly uncontracted
// templates in the guard inventory until their slot claims each path. Jury's
// accepted path claim releases it without removing its inventory entry.
export const CONTRACTED_PROTOTYPE_PATHS = Object.freeze([
  "/model-hub/eval-templates/create-dag/",
  "/model-hub/eval-templates/{template_id}/dag/",
  "/model-hub/eval-templates/dag/execute-adhoc/",
  "/model-hub/eval-templates/{template_id}/dag/paths/",
  "/model-hub/eval-templates/{template_id}/composite/jury/",
  // W7 remote scorers: served and published, but evals.remote ships hidden
  // and no slot claims them (main ruling t37: REMOTE-E2E-001 has no walk yet).
  "/model-hub/eval-templates/create-remote/",
  "/model-hub/eval-templates/{template_id}/remote/",
  "/model-hub/eval-templates/remote/test/",
  "/model-hub/eval-templates/{template_id}/remote/score-run/",
  "/model-hub/eval-templates/remote/jobs/{job_id}/",
  // F06 run control: the backend publishes resume; the XP claim backs it.
  "/model-hub/experiments/v2/{experiment_id}/resume/",
  // 708J published these and dropped their exceptions (71c17835b4: versions,
  // version detail, baseline; f2c4e6b0c9: saved views). No slot claims them
  // and their owners (dataset.versions, exp.results.matrix,
  // dataset.savedViews) ship hidden, so a launch build still refuses them.
  "/model-hub/datasets/{dataset_id}/versions/",
  "/model-hub/datasets/{dataset_id}/versions/{version_id}/",
  "/model-hub/datasets/{dataset_id}/baseline/",
  // Row activity and add-results retain their prototype inventory entries;
  // each accepted owner's explicit path claim now releases its route.
  "/model-hub/datasets/{dataset_id}/rows/{row_id}/activity/",
  "/model-hub/datasets/{dataset_id}/rows/from-results/",
  "/model-hub/r3/saved-views/",
  "/model-hub/r3/saved-views/{view_id}/",
  // The backend serves and documents the workspace's decision-model listing
  // (agentcc/urls.py). Its owner (models.decision) ships hidden and no slot
  // claims it, so a launch build with the switch off still refuses it. As
  // shipped the guard is not installed and the listing is requested.
  "/agentcc/decisions/models/",
  // Published rows-line prototypes retain their refusal until a path claim.
  // Contract generation may remove exceptions, but cannot grant launch access.
  // COLLAB: dataset.collab.reviews, corrections and sendToQa.
  "/model-hub/datasets/{dataset_id}/result-reviews/",
  "/model-hub/datasets/{dataset_id}/corrections/",
  "/model-hub/datasets/{dataset_id}/corrections/{correction_id}/",
  "/model-hub/annotation-queues/{queue_id}/invites/",
  "/model-hub/annotation-queues/{queue_id}/invites/{invite_id}/",
  "/model-hub/review-links/{token}/",
  "/model-hub/review-links/{token}/items/{item_id}/",
  // RES: exp.results.iterateDock.
  "/model-hub/experiments/v2/{experiment_id}/runs/",
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/session/",
  // IN: dataset.imports.sources.
  "/model-hub/datasets/imports/",
  "/model-hub/datasets/imports/jobs/{job_id}/",
  // ORG: list.organize.query.
  "/model-hub/datasets/query/",
  "/model-hub/datasets/{dataset_id}/sources/",
  "/model-hub/datasets/{dataset_id}/sources/{source_id}/",
  "/model-hub/datasets/{dataset_id}/sources/{source_id}/refresh/",
  // SRC: runners.connect.
  "/model-hub/r4/connect/machines/",
  "/model-hub/r4/runs/{run_id}/activity/",
  "/model-hub/r4/runs/{run_id}/control/",
  "/model-hub/audit/",
  "/model-hub/datasets/{dataset_id}/access/",
  "/model-hub/datasets/{dataset_id}/assignments/",
  "/model-hub/datasets/{dataset_id}/assignments/{assignment_id}/",
  "/model-hub/datasets/{dataset_id}/best-of/",
  "/model-hub/datasets/{dataset_id}/classification/",
  "/model-hub/datasets/{dataset_id}/comments/",
  "/model-hub/datasets/{dataset_id}/derived-metrics/",
  "/model-hub/datasets/{dataset_id}/result-columns/",
  "/model-hub/datasets/{dataset_id}/result-columns/values/",
  "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/",
  "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/{comment_id}/",
  "/model-hub/datasets/{dataset_id}/task-compare/",
  "/model-hub/datasets/{dataset_id}/task-compare/review/",
  "/model-hub/datasets/{dataset_id}/translate/",
  "/model-hub/datasets/{dataset_id}/versions/{version_id}/changes/",
  "/model-hub/datasets/{dataset_id}/versions/{version_id}/table/",
  "/model-hub/develops/{dataset_id}/add_expression_column/",
  "/model-hub/eval-templates/{template_id}/versions/{version}/preview/",
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/record/",
  "/model-hub/leaderboards/",
  "/model-hub/leaderboards/{leaderboard_id}/",
  "/model-hub/r4/datasets/{dataset_id}/voice-summary/",
  "/model-hub/r4/runs/{run_id}/paths/",
  "/model-hub/results/match/",
  "/model-hub/workspaces/{workspace_id}/sharing-policy/",
]);

const templateRe = (template) =>
  new RegExp(
    `^${template
      .replace(/\/$/, "")
      .split(/\{[^}]+\}/)
      .map((p) => p.replace(/[.+?^${}()|[\]\\]/g, "\\$&"))
      .join("[^/]+")}/?$`,
  );

/** The DSX prototype path templates this build refuses. Pure. */
export function absentTemplates(
  exceptions = API_CONTRACT_EXCEPTIONS,
  backed = madeRealPathTemplates(),
) {
  const uncontracted = Object.entries(exceptions)
    .filter(([, meta]) => meta?.reason === DSX_REASON)
    .map(([template]) => template);
  const absent = [...uncontracted, ...CONTRACTED_PROTOTYPE_PATHS].filter(
    (t) => !backed.has(t),
  );
  return [...new Set([...absent, ...LAUNCH_HOLD_ROUTES])];
}

const ABSENT = absentTemplates().map((t) => ({
  template: t,
  re: templateRe(t),
}));

/** The path part of a request URL (`/model-hub/r4/…`), without the host. */
export function apiPathOf(url, baseURL = "") {
  const raw = String(url ?? "");
  let path = raw;
  try {
    const u = /^https?:\/\//i.test(raw)
      ? new URL(raw)
      : new URL(raw, /^https?:\/\//i.test(baseURL) ? baseURL : "http://x");
    path = u.pathname;
  } catch {
    path = raw.split("?")[0];
  }
  return path.endsWith("/") ? path : `${path}/`;
}

/** The absent template a request path hits, or null. */
export function absentTemplateOf(url, baseURL = "", list = ABSENT) {
  const path = apiPathOf(url, baseURL);
  return list.find((t) => t.re.test(path))?.template ?? null;
}

/** The error a refused request rejects with (axios-shaped, no response). */
export function absentError(template, config) {
  const err = new Error(`Not available yet: ${template}`);
  err.name = "LaunchAbsentPath";
  err.code = "ERR_LAUNCH_ABSENT";
  err.config = config;
  err.launchAbsent = template;
  err.response = {
    status: 404,
    statusText: "Not Found",
    data: { detail: "Not available yet", launch_absent: template },
    headers: {},
    config,
  };
  return err;
}

function record(template, config) {
  try {
    const w = window;
    w.__dsxLaunchAbsent = w.__dsxLaunchAbsent ?? [];
    w.__dsxLaunchAbsent.push({
      template,
      method: String(config?.method ?? "get").toUpperCase(),
      at: Date.now(),
    });
  } catch {
    /* no window */
  }
}

/** The request interceptor: refuse absent paths, pass everything else. */
export function absentPathInterceptor(config) {
  const template = absentTemplateOf(config?.url, config?.baseURL ?? "");
  if (!template) return config;
  record(template, config);
  return Promise.reject(absentError(template, config));
}

let installed = false;

/** Install on an axios instance (once). A no-op outside a launch build. */
export function installAbsentPathGuard(instance) {
  if (
    installed ||
    !instance?.interceptors ||
    !isLaunchBuild() ||
    SHOW_UNRELEASED_PARTS
  )
    return false;
  // Request interceptors run last-registered first: this one runs before
  // the contract guard and the network.
  instance.interceptors.request.use(absentPathInterceptor);
  installed = true;
  return true;
}
