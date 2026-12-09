import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import useLaneGraphs from "../useLaneGraphs";

const { detail } = vi.hoisted(() => ({ detail: vi.fn() }));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: detail,
}));
vi.mock("src/api/develop/r2", () => ({
  useRunConfigs: () => ({ data: { results: [] } }),
}));

describe("lane trace scope", () => {
  beforeEach(() => {
    detail.mockReset();
    detail.mockReturnValue({ data: null, isLoading: false });
  });

  it("keeps equal trace IDs in their recorded projects", () => {
    const lanes = ["project-a", "project-b"].map((project, i) => ({
      id: `run-${i}`,
      label: `Run ${i}`,
      trial: { trace_id: "shared-trace", project_id: project },
    }));
    const { result } = renderHook(() =>
      useLaneGraphs({ datasetId: "dataset", lanes, names: new Map() }),
    );
    expect(detail.mock.calls).toEqual([
      ["shared-trace", { projectId: "project-a" }],
      ["shared-trace", { projectId: "project-b" }],
      [null, { projectId: undefined }],
      [null, { projectId: undefined }],
    ]);
    expect(result.current.graphs.map((g) => g.tree)).toEqual([null, null]);
  });
});
