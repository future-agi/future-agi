import { afterEach, describe, expect, it } from "vitest";
import { setLaunchOverrideForTest } from "../launchSwitch";
import { absentTemplates } from "../absentPathGuard";
import {
  ANALYSIS_ROUTES,
  analysisRouteOffered,
  datasetAccessOffered,
  datasetSourcesOffered,
  prototypeImportOperationOffered,
  routeOffered,
  traceMatchingOffered,
} from "src/sections/common/Collab/routeOffer";
import { runnersConnectAvailable } from "src/api/develop/r4";
import { correctionsEnabled } from "src/sections/develop-detail/Review/correctionsGate";
import { uploadAccepts } from "src/sections/develop/AddDatasetDrawer/uploadBody";

// Every template below has a route in futureagi/model_hub/urls.py (or
// agentcc/urls.py); futureagi/model_hub/tests/test_launch_doors_served.py
// resolves the same list through Django's URL resolver.
export const SERVED_TEMPLATES = [
  "/model-hub/datasets/{dataset_id}/baseline/",
  "/agentcc/decisions/models/",
  "/model-hub/datasets/{dataset_id}/result-reviews/",
  "/model-hub/datasets/{dataset_id}/corrections/",
  "/model-hub/datasets/{dataset_id}/corrections/{correction_id}/",
  "/model-hub/annotation-queues/{queue_id}/invites/",
  "/model-hub/annotation-queues/{queue_id}/invites/{invite_id}/",
  "/model-hub/review-links/{token}/",
  "/model-hub/review-links/{token}/items/{item_id}/",
  "/model-hub/experiments/v2/{experiment_id}/runs/",
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/session/",
  "/model-hub/datasets/imports/",
  "/model-hub/datasets/imports/jobs/{job_id}/",
  "/model-hub/datasets/{dataset_id}/sources/",
  "/model-hub/datasets/{dataset_id}/sources/{source_id}/",
  "/model-hub/datasets/{dataset_id}/sources/{source_id}/refresh/",
  "/model-hub/r4/connect/machines/",
  "/model-hub/r4/runs/{run_id}/activity/",
  "/model-hub/r4/runs/{run_id}/control/",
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
  "/model-hub/develops/{dataset_id}/add_expression_column/",
  "/model-hub/leaderboards/",
  "/model-hub/leaderboards/{leaderboard_id}/",
  "/model-hub/r4/datasets/{dataset_id}/voice-summary/",
  "/model-hub/r4/runs/{run_id}/paths/",
  "/model-hub/results/match/",
  "/model-hub/workspaces/{workspace_id}/sharing-policy/",
];

afterEach(() => setLaunchOverrideForTest(null));

const UNBACKED_IN_LAUNCH = new Set(["/agentcc/decisions/models/"]);
const LAUNCH_SERVED_TEMPLATES = SERVED_TEMPLATES.filter(
  (t) => !UNBACKED_IN_LAUNCH.has(t),
);

describe("a launch build offers every backend-proven path and refuses unbacked ones", () => {
  it("lists 39 served templates (38 claimed for launch + 1 hidden decision route)", () => {
    expect(new Set(SERVED_TEMPLATES).size).toBe(39);
    expect(LAUNCH_SERVED_TEMPLATES).toHaveLength(38);
  });

  it("claims all 38 launch-served templates off the absent list while refusing /agentcc/decisions/models/", () => {
    setLaunchOverrideForTest({ launch: true });
    const absent = new Set(absentTemplates());
    for (const t of LAUNCH_SERVED_TEMPLATES) {
      expect(absent.has(t), t).toBe(false);
      expect(routeOffered(t), t).toBe(true);
    }
    expect(absent.has("/agentcc/decisions/models/")).toBe(true);
    expect(routeOffered("/agentcc/decisions/models/")).toBe(false);
    setLaunchOverrideForTest({ launch: true, showUnreleased: true });
    expect(routeOffered("/agentcc/decisions/models/")).toBe(true);
  });

  it.each(LAUNCH_SERVED_TEMPLATES)(
    "routeOffered is true for %s",
    (template) => {
      setLaunchOverrideForTest({ launch: true });
      expect(routeOffered(template)).toBe(true);
    },
  );

  it("offers the access, sources and analysis doors", () => {
    setLaunchOverrideForTest({ launch: true });
    expect(datasetAccessOffered()).toBe(true);
    expect(datasetSourcesOffered()).toBe(true);
    Object.keys(ANALYSIS_ROUTES).forEach((name) =>
      expect(analysisRouteOffered(name), name).toBe(true),
    );
  });
});

describe("the doors that read a claim offer their served routes", () => {
  it("the corrections door and the upload fields read as offered at launch", () => {
    setLaunchOverrideForTest({ launch: true });
    expect(correctionsEnabled()).toBe(true);
    expect(uploadAccepts("column_roles", false)).toBe(true);
    expect(uploadAccepts("import_options", false)).toBe(true);
  });

  it("the runner connection and the review link route are offered", () => {
    setLaunchOverrideForTest({ launch: true });
    expect(runnersConnectAvailable()).toBe(true);
  });
});

// The imports route serves match_rows, target.new and the kb_refresh mode
// (futureagi/model_hub/serializers/dataset_imports.py; pinned by
// model_hub/tests/test_launch_doors_served.py), so both doors follow the
// route like the others: on wherever the imports route is offered, off
// only where this build's absent list names it.
describe("the import operations follow the imports route", () => {
  it("offers trace matching and the prototype import operations at launch", () => {
    setLaunchOverrideForTest({ launch: true });
    expect(traceMatchingOffered()).toBe(true);
    expect(prototypeImportOperationOffered()).toBe(true);
  });

  it("offers them where the show-unreleased switch is on", () => {
    setLaunchOverrideForTest({ showUnreleased: true, launch: true });
    expect(traceMatchingOffered()).toBe(true);
    expect(prototypeImportOperationOffered()).toBe(true);
  });

  it("offers them in a prototype build", () => {
    setLaunchOverrideForTest(null);
    expect(traceMatchingOffered()).toBe(true);
    expect(prototypeImportOperationOffered()).toBe(true);
  });
});
