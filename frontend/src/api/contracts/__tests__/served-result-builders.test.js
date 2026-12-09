import { afterEach, describe, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import { absentTemplateOf } from "src/launch/absentPathGuard";
import { madeRealPathTemplates } from "src/launch/madeReal";
import * as surface from "../api-surface";

const BUILDERS = [
  {
    name: "result columns",
    build: endpoints.develop.w5.resultColumns,
    template: "/model-hub/datasets/{dataset_id}/result-columns/",
    params: { dataset_id: "dataset/one" },
    expected: "/model-hub/datasets/dataset%2Fone/result-columns/",
  },
  {
    name: "result column values",
    build: endpoints.develop.w5.resultColumnValues,
    template: "/model-hub/datasets/{dataset_id}/result-columns/values/",
    params: { dataset_id: "dataset/one" },
    expected: "/model-hub/datasets/dataset%2Fone/result-columns/values/",
  },
  {
    name: "version changes",
    build: endpoints.develop.versions.changes,
    template: "/model-hub/datasets/{dataset_id}/versions/{version_id}/changes/",
    params: { dataset_id: "dataset/one", version_id: "version two" },
    expected:
      "/model-hub/datasets/dataset%2Fone/versions/version%20two/changes/",
  },
  {
    name: "run recording",
    build: endpoints.develop.kh.recordRun,
    template: "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/record/",
    params: { experiment_id: "experiment/one", run_id: "run two" },
    expected:
      "/model-hub/experiments/v2/experiment%2Fone/runs/run%20two/record/",
  },
];

afterEach(() => {
  vi.restoreAllMocks();
});

describe("served result, version and recording endpoint builders", () => {
  it.each(BUILDERS)(
    "$name resolves without throwing through the contracted helper",
    ({ build, template, params, expected }) => {
      const contracted = vi.spyOn(surface, "apiPath");
      const uncontracted = vi.spyOn(surface, "uncontractedApiPath");
      let path;
      expect(() => {
        path = build(...Object.values(params));
      }).not.toThrow();
      expect(path).toBe(expected);
      expect(contracted).toHaveBeenCalledTimes(1);
      expect(contracted).toHaveBeenCalledWith(template, params);
      expect(uncontracted).not.toHaveBeenCalled();
    },
  );

  it.each(BUILDERS)(
    "$name refuses each missing required identifier",
    ({ build, template, params }) => {
      const entries = Object.entries(params);
      entries.forEach(([param], index) => {
        for (const missing of [undefined, null, ""]) {
          const args = entries.map(([, value], i) =>
            i === index ? missing : value,
          );
          expect(() => build(...args)).toThrow(
            `Missing API path param "${param}" for ${template}`,
          );
        }
      });
    },
  );

  it.each(BUILDERS)(
    "$name is contracted with claim-aware admission",
    ({ template, expected }) => {
      expect(surface.isContractedApiPath(template)).toBe(true);
      expect(surface.isApiContractExceptionPath(template)).toBe(false);
      const refusal = madeRealPathTemplates().has(template) ? null : template;
      expect(absentTemplateOf(template)).toBe(refusal);
      expect(absentTemplateOf(expected)).toBe(refusal);
      expect(absentTemplateOf(expected.slice(0, -1))).toBe(refusal);
      expect(absentTemplateOf(`${expected}?page=1`)).toBe(refusal);
    },
  );

  it.each(BUILDERS)(
    "$name can still be explicitly absent in a missing-route fixture",
    ({ template, expected }) => {
      const absent = [
        {
          template,
          re: new RegExp(`^${expected.replace(/\/$/, "")}/?$`),
        },
      ];
      expect(absentTemplateOf(expected, "", absent)).toBe(template);
      expect(absentTemplateOf(expected.slice(0, -1), "", absent)).toBe(
        template,
      );
      expect(absentTemplateOf(`${expected}?page=1`, "", absent)).toBe(template);
      expect(absentTemplateOf(expected, "", [])).toBeNull();
    },
  );
});
