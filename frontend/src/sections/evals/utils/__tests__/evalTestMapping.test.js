import { describe, expect, it } from "vitest";
import {
  buildTestMappingPayload,
  datasetMappingValueFits,
  reconcileMappingToVariables,
  resolveTestMappingSeed,
} from "../evalTestMapping";

const PROJECT = "00000000-0000-4000-8000-000000000001";

describe("resolveTestMappingSeed", () => {
  it("seeds nothing for a version saved before test mappings existed", () => {
    for (const version of [null, {}, { test_mapping: null }]) {
      expect(resolveTestMappingSeed(version)).toEqual({
        tracing: { mapping: {}, projectId: null, rowType: null },
        dataset: { mapping: {} },
      });
    }
  });

  it("keeps the two tabs apart", () => {
    const seed = resolveTestMappingSeed({
      test_mapping: {
        tracing: {
          mapping: { response: "span.output", unmapped: "" },
          project_id: PROJECT,
          row_type: "Trace",
        },
        dataset: { mapping: { response: "answer" } },
      },
    });
    expect(seed).toEqual({
      tracing: {
        mapping: { response: "span.output" },
        projectId: PROJECT,
        rowType: "Trace",
      },
      dataset: { mapping: { response: "answer" } },
    });
  });
});

describe("buildTestMappingPayload", () => {
  it("sends only the tabs that carry something", () => {
    expect(
      buildTestMappingPayload({
        tracing: { mapping: {}, projectId: null, rowType: "Span" },
        dataset: { mapping: { response: "answer" } },
      }),
    ).toEqual({ dataset: { mapping: { response: "answer" } } });
  });

  it("is null when no tab carries anything, so the saved mapping stays", () => {
    expect(buildTestMappingPayload({})).toBeNull();
    expect(
      buildTestMappingPayload({
        tracing: { mapping: { response: "" }, projectId: null },
        dataset: { mapping: {} },
      }),
    ).toBeNull();
  });

  it("keeps the project and row type with the Tracing mapping", () => {
    expect(
      buildTestMappingPayload({
        tracing: {
          mapping: { response: "span.output" },
          projectId: PROJECT,
          rowType: "Span",
        },
      }),
    ).toEqual({
      tracing: {
        mapping: { response: "span.output" },
        project_id: PROJECT,
        row_type: "Span",
      },
    });
  });

  it("falls back to the seed for a tab the user did not open or left empty", () => {
    const seed = resolveTestMappingSeed({
      test_mapping: {
        tracing: { mapping: { response: "span.output" }, row_type: "Span" },
        dataset: { mapping: { response: "answer" } },
      },
    });
    expect(
      buildTestMappingPayload(
        {
          tracing: {
            mapping: { response: "trace.output" },
            projectId: PROJECT,
            rowType: "Trace",
          },
          dataset: { mapping: {} },
        },
        seed,
      ),
    ).toEqual({
      tracing: {
        mapping: { response: "trace.output" },
        project_id: PROJECT,
        row_type: "Trace",
      },
      dataset: { mapping: { response: "answer" } },
    });
  });
});

describe("reconcileMappingToVariables", () => {
  it("drops variables the editor no longer declares", () => {
    expect(
      reconcileMappingToVariables(
        { response: "span.output", removed: "span.input" },
        ["response", "context"],
      ),
    ).toEqual({ response: "span.output" });
  });

  it("keeps everything while the variables are not known yet", () => {
    expect(
      reconcileMappingToVariables({ response: "span.output" }, []),
    ).toEqual({ response: "span.output" });
  });
});

describe("datasetMappingValueFits", () => {
  it("accepts a column or a JSON path inside one", () => {
    expect(datasetMappingValueFits("answer", ["answer"])).toBe(true);
    expect(datasetMappingValueFits("payload.text", ["payload"])).toBe(true);
    expect(datasetMappingValueFits("missing", ["answer"])).toBe(false);
    expect(datasetMappingValueFits("", ["answer"])).toBe(false);
  });
});
