import { afterEach, describe, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import { absentTemplateOf } from "src/launch/absentPathGuard";
import { madeRealPathTemplates } from "src/launch/madeReal";
import { tableRequestFor } from "src/sections/develop-detail/DataTab/Versions/versionedSource";
import * as surface from "../api-surface";

const BUILDERS = [
  {
    name: "version table",
    build: endpoints.develop.versions.table,
    template: "/model-hub/datasets/{dataset_id}/versions/{version_id}/table/",
    params: { dataset_id: "dataset/one", version_id: "version two" },
    expected: "/model-hub/datasets/dataset%2Fone/versions/version%20two/table/",
  },
  {
    name: "eval version preview",
    build: endpoints.develop.datasetRuns.evalVersionPreview,
    template:
      "/model-hub/eval-templates/{template_id}/versions/{version}/preview/",
    params: { template_id: "eval/one", version: "version two" },
    expected:
      "/model-hub/eval-templates/eval%2Fone/versions/version%20two/preview/",
  },
];

// Audit resolves when the registry initializes. The grid request builder is
// another shipped caller of the version-table route, not a fourth endpoint.
const READS = [
  ...BUILDERS.map((entry) => ({
    ...entry,
    resolve: () => entry.build(...Object.values(entry.params)),
  })),
  {
    name: "audit registry entry",
    resolve: () => endpoints.develop.w4.audit,
    template: "/model-hub/audit/",
    expected: "/model-hub/audit/",
  },
  {
    name: "versioned grid request",
    resolve: () =>
      tableRequestFor({
        datasetId: "dataset/one",
        versionId: "version two",
        versionNumber: 2,
      }).url,
    template: "/model-hub/datasets/{dataset_id}/versions/{version_id}/table/",
    expected: "/model-hub/datasets/dataset%2Fone/versions/version%20two/table/",
  },
];

afterEach(() => {
  vi.restoreAllMocks();
});

describe("served audit and version endpoint builders", () => {
  it.each(READS)(
    "$name resolves through its contract with claim-aware admission",
    ({ resolve, template, expected }) => {
      let path;
      expect(() => {
        path = resolve();
      }).not.toThrow();
      expect(path).toBe(expected);
      expect(surface.isContractedApiPath(template)).toBe(true);
      expect(surface.getContractedApiMethods(template)).toEqual(["get"]);
      expect(surface.isApiContractExceptionPath(template)).toBe(false);
      const refusal = madeRealPathTemplates().has(template) ? null : template;
      expect(absentTemplateOf(template)).toBe(refusal);
      expect(absentTemplateOf(path)).toBe(refusal);
      expect(absentTemplateOf(path.slice(0, -1))).toBe(refusal);
      expect(absentTemplateOf(`${path}?page=1`)).toBe(refusal);
    },
  );

  it.each(BUILDERS)(
    "$name uses the contracted helper and encodes both identifiers",
    ({ build, template, params, expected }) => {
      const contracted = vi.spyOn(surface, "apiPath");
      const uncontracted = vi.spyOn(surface, "uncontractedApiPath");
      expect(build(...Object.values(params))).toBe(expected);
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

  it.each(READS)(
    "$name remains testable as an explicitly missing route",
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
