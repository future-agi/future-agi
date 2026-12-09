import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import * as surface from "../api-surface";
import { absentTemplateOf } from "src/launch/absentPathGuard";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealPathTemplates } from "src/launch/madeReal";
import {
  ANALYSIS_ROUTES,
  analysisRouteOffered,
} from "src/sections/common/Collab/routeOffer";

const BUILDERS = [
  {
    name: "assignments",
    build: endpoints.develop.w4.assignments,
    template: "/model-hub/datasets/{dataset_id}/assignments/",
    params: { dataset_id: "dataset one" },
    args: ["dataset one"],
    expected: "/model-hub/datasets/dataset%20one/assignments/",
  },
  {
    name: "assignment",
    build: endpoints.develop.w4.assignment,
    template: "/model-hub/datasets/{dataset_id}/assignments/{assignment_id}/",
    params: { dataset_id: "dataset one", assignment_id: "assignment/one" },
    args: ["dataset one", "assignment/one"],
    expected: "/model-hub/datasets/dataset%20one/assignments/assignment%2Fone/",
  },
  {
    name: "best of N",
    build: endpoints.develop.w5.bestOf,
    template: "/model-hub/datasets/{dataset_id}/best-of/",
    params: { dataset_id: "dataset one" },
    args: ["dataset one"],
    expected: "/model-hub/datasets/dataset%20one/best-of/",
  },
  {
    name: "classification",
    build: endpoints.develop.w5.classification,
    template: "/model-hub/datasets/{dataset_id}/classification/",
    params: { dataset_id: "dataset one" },
    args: ["dataset one"],
    expected: "/model-hub/datasets/dataset%20one/classification/",
  },
  {
    name: "dataset comments",
    build: endpoints.develop.w4.datasetComments,
    template: "/model-hub/datasets/{dataset_id}/comments/",
    params: { dataset_id: "dataset one" },
    args: ["dataset one"],
    expected: "/model-hub/datasets/dataset%20one/comments/",
  },
  {
    name: "derived metrics",
    build: endpoints.develop.w5.derivedMetrics,
    template: "/model-hub/datasets/{dataset_id}/derived-metrics/",
    params: { dataset_id: "dataset one" },
    args: ["dataset one"],
    expected: "/model-hub/datasets/dataset%20one/derived-metrics/",
  },
  {
    name: "row comments",
    build: endpoints.develop.w4.rowComments,
    template: "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/",
    params: { dataset_id: "dataset one", row_id: "row/one" },
    args: ["dataset one", "row/one"],
    expected: "/model-hub/datasets/dataset%20one/rows/row%2Fone/comments/",
  },
  {
    name: "row comment",
    build: endpoints.develop.w4.rowComment,
    template:
      "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/{comment_id}/",
    params: {
      dataset_id: "dataset one",
      row_id: "row/one",
      comment_id: "comment?one",
    },
    args: ["dataset one", "row/one", "comment?one"],
    expected:
      "/model-hub/datasets/dataset%20one/rows/row%2Fone/comments/comment%3Fone/",
  },
  {
    name: "translation",
    build: endpoints.develop.w4.translate,
    template: "/model-hub/datasets/{dataset_id}/translate/",
    params: { dataset_id: "dataset one" },
    args: ["dataset one"],
    expected: "/model-hub/datasets/dataset%20one/translate/",
  },
  {
    name: "voice summary",
    build: endpoints.develop.r4.voiceSummary,
    template: "/model-hub/r4/datasets/{dataset_id}/voice-summary/",
    params: { dataset_id: "dataset one" },
    args: ["dataset one"],
    expected: "/model-hub/r4/datasets/dataset%20one/voice-summary/",
  },
  {
    name: "run paths",
    build: endpoints.develop.r4.runPaths,
    template: "/model-hub/r4/runs/{run_id}/paths/",
    params: { run_id: "run/one" },
    args: ["run/one"],
    expected: "/model-hub/r4/runs/run%2Fone/paths/",
  },
];

beforeEach(() => {
  setLaunchOverrideForTest({ launch: true, showUnreleased: false });
});
afterEach(() => {
  vi.restoreAllMocks();
  setLaunchOverrideForTest(null);
});

describe("served dataset endpoint builders", () => {
  it.each(BUILDERS)(
    "$name resolves through the contracted helper and encodes its ids",
    ({ build, template, params, args, expected }) => {
      const contracted = vi.spyOn(surface, "apiPath");
      const uncontracted = vi.spyOn(surface, "uncontractedApiPath");
      expect(build(...args)).toBe(expected);
      expect(contracted).toHaveBeenCalledTimes(1);
      expect(contracted).toHaveBeenCalledWith(template, params);
      expect(uncontracted).not.toHaveBeenCalled();
    },
  );

  it.each(BUILDERS)(
    "$name refuses each missing required id",
    ({ build, template, params, args }) => {
      Object.keys(params).forEach((param, index) => {
        for (const missing of [undefined, null, ""]) {
          const incomplete = [...args];
          incomplete[index] = missing;
          expect(() => build(...incomplete)).toThrow(
            `Missing API path param "${param}" for ${template}`,
          );
        }
      });
    },
  );

  it.each(BUILDERS)(
    "$name is admitted exactly when its route is claimed",
    ({ template, expected }) => {
      const refusal = madeRealPathTemplates().has(template) ? null : template;
      expect(absentTemplateOf(expected)).toBe(refusal);
      expect(absentTemplateOf(expected.slice(0, -1))).toBe(refusal);
      expect(absentTemplateOf(`${expected}?page=1`)).toBe(refusal);
    },
  );

  it.each(["derivedMetrics", "classification", "bestOf"])(
    "offers the %s analysis route in launch exactly when claimed",
    (name) => {
      expect(analysisRouteOffered(name)).toBe(
        madeRealPathTemplates().has(ANALYSIS_ROUTES[name]),
      );
    },
  );

  it.each(["derivedMetrics", "classification", "bestOf"])(
    "offers the served %s analysis route outside launch",
    (name) => {
      setLaunchOverrideForTest({ launch: false });
      expect(analysisRouteOffered(name)).toBe(true);
    },
  );
});
