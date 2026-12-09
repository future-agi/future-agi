import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import {
  TASK_COMPARE_PATH,
  taskCompareServed,
} from "src/api/develop/taskCompareServed";
import { absentTemplateOf } from "src/launch/absentPathGuard";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealPathTemplates } from "src/launch/madeReal";
import {
  ANALYSIS_ROUTES,
  analysisRouteOffered,
  routeOffered,
} from "src/sections/common/Collab/routeOffer";
import { w5Path } from "src/sections/common/Analysis/workbench/w5Api";
import * as surface from "../api-surface";

const BUILDERS = [
  {
    name: "task comparison",
    build: endpoints.develop.r3.taskCompare,
    template: "/model-hub/datasets/{dataset_id}/task-compare/",
    param: "dataset_id",
    id: "dataset/one",
    expected: "/model-hub/datasets/dataset%2Fone/task-compare/",
  },
  {
    name: "task review",
    build: endpoints.develop.r3.taskReview,
    template: "/model-hub/datasets/{dataset_id}/task-compare/review/",
    param: "dataset_id",
    id: "dataset/one",
    expected: "/model-hub/datasets/dataset%2Fone/task-compare/review/",
  },
  {
    name: "leaderboard detail",
    build: endpoints.develop.w5.leaderboard,
    template: "/model-hub/leaderboards/{leaderboard_id}/",
    param: "leaderboard_id",
    id: "board/one",
    expected: "/model-hub/leaderboards/board%2Fone/",
  },
  {
    name: "expression column",
    build: endpoints.develop.w5.addExpressionColumn,
    template: "/model-hub/develops/{dataset_id}/add_expression_column/",
    param: "dataset_id",
    id: "dataset/one",
    expected: "/model-hub/develops/dataset%2Fone/add_expression_column/",
  },
];

const STATIC_PATHS = [
  {
    name: "leaderboard collection",
    actual: endpoints.develop.w5.leaderboards,
    template: "/model-hub/leaderboards/",
  },
  {
    name: "results matching",
    actual: endpoints.develop.w5.resultsMatch,
    template: "/model-hub/results/match/",
  },
];

beforeEach(() => {
  setLaunchOverrideForTest({ launch: true, showUnreleased: false });
});
afterEach(() => {
  vi.restoreAllMocks();
  setLaunchOverrideForTest(null);
});

describe("served comparison and expression endpoint builders", () => {
  it.each(BUILDERS)(
    "$name resolves through the contracted helper and encodes its id",
    ({ build, template, param, id, expected }) => {
      const contracted = vi.spyOn(surface, "apiPath");
      const uncontracted = vi.spyOn(surface, "uncontractedApiPath");
      expect(build(id)).toBe(expected);
      expect(contracted).toHaveBeenCalledTimes(1);
      expect(contracted).toHaveBeenCalledWith(template, { [param]: id });
      expect(uncontracted).not.toHaveBeenCalled();
    },
  );

  it.each(BUILDERS)(
    "$name refuses a missing required id through the contract",
    ({ build, template, param }) => {
      for (const missing of [undefined, null, ""]) {
        expect(() => build(missing)).toThrow(
          `Missing API path param "${param}" for ${template}`,
        );
      }
    },
  );

  it.each(STATIC_PATHS)(
    "$name resolves at registry initialization without an exception",
    ({ actual, template }) => {
      expect(actual).toBe(template);
      expect(surface.apiPath(template)).toBe(template);
      expect(surface.isApiContractExceptionPath(template)).toBe(false);
    },
  );

  it.each([
    ...BUILDERS,
    ...STATIC_PATHS.map((entry) => ({ ...entry, expected: entry.template })),
  ])(
    "$name is admitted exactly when its route is claimed",
    ({ template, expected }) => {
      const refusal = madeRealPathTemplates().has(template) ? null : template;
      expect(surface.isApiContractExceptionPath(template)).toBe(false);
      expect(absentTemplateOf(expected)).toBe(refusal);
      expect(absentTemplateOf(expected.slice(0, -1))).toBe(refusal);
      expect(absentTemplateOf(`${expected}?page=1`)).toBe(refusal);
    },
  );

  it("keeps backend availability separate from launch route admission", () => {
    expect(taskCompareServed(true)).toBe(true);
    expect(routeOffered(TASK_COMPARE_PATH)).toBe(
      madeRealPathTemplates().has(TASK_COMPARE_PATH),
    );
    expect(analysisRouteOffered("resultsMatch")).toBe(
      madeRealPathTemplates().has(ANALYSIS_ROUTES.resultsMatch),
    );
    expect(w5Path("resultsMatch")).toBe("/model-hub/results/match/");
  });

  it("offers the served comparison reads outside launch", () => {
    setLaunchOverrideForTest({ launch: false });
    expect(taskCompareServed(true)).toBe(true);
    expect(routeOffered(TASK_COMPARE_PATH)).toBe(true);
    expect(analysisRouteOffered("resultsMatch")).toBe(true);
  });
});
