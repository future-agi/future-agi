// A compare-tasks state with no runs (no `runs=` in the URL, so no run
// ids at all) must not crash the workspace actions. Back goes where it
// did before classic lanes had their own way back: the Matrix, labelled so.
import { renderHook } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";
import { matrixHref } from "src/sections/common/Analysis/analysisLinks";
import useWorkspaceActions from "../useWorkspaceActions";
import { boundaryBackHref } from "../TaskCompareBoundary";
import { inAppPath } from "src/sections/experiment-detail-classic/dsxOnlyRoute";
import { legacyCompareBackHref } from "../workspaceModel";

const navigate = vi.hoisted(() => vi.fn());
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => navigate,
}));
vi.mock("src/api/develop/r3", () => ({
  useTaskReviewMutation: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("src/sections/common/ux/useShortcuts", () => ({
  default: () => {},
  openShortcutSheet: vi.fn(),
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/sections/common/ux/toast", () => ({ default: vi.fn() }));
vi.mock("src/sections/common/ux/CopyButton", () => ({
  default: () => null,
  copyText: vi.fn(),
}));

const d = {
  rowId: "row",
  row: { label: "Task" },
  review: { verdicts: [] },
  lanes: [
    { id: "a", label: "A" },
    { id: "b", label: "B" },
  ],
  laneIds: ["a", "b"],
  selection: ["a", "b"],
  baselineId: "a",
  marks: {},
};

const render = (params) =>
  renderHook(() =>
    useWorkspaceActions({
      datasetId: "dataset",
      st: { params, set: vi.fn(), rail: "all" },
      d,
      focusIdx: 1,
      setFocusIdx: vi.fn(),
      ui: { me: "Me" },
    }),
  );

describe("Back with no runs param", () => {
  it("has no classic-experiment way back when there are no run ids", () => {
    expect(legacyCompareBackHref("dataset", undefined)).toBeNull();
    expect(legacyCompareBackHref("dataset", null)).toBeNull();
    expect(legacyCompareBackHref("dataset", [])).toBeNull();
  });

  it("goes back to the Matrix of the selection, as before", () => {
    const matrix = matrixHref({
      mode: "compare",
      datasetId: "dataset",
      runIds: ["a", "b"],
      baselineId: "a",
      row: "row",
    });
    const { result } = render({});
    expect(result.current.backHref).toBe(matrix);
    expect(result.current.backLabel).toBe("Matrix");
    result.current.goBack();
    expect(navigate).toHaveBeenCalledWith(matrix);
  });

  it("still prefers an in-app origin when one is given", () => {
    const { result } = render({ from: "/dashboard/develop/dataset/summary" });
    expect(result.current.backHref).toBe("/dashboard/develop/dataset/summary");
    expect(result.current.backLabel).toBe("Summary");
  });

  it("rejects open-redirect and protocol-relative from values in actions and boundary", () => {
    for (const bad of ["//evil.example/x", "/\\evil.example/x", "https://evil.example/x", "//user@evil.example/x", "ftp://evil.example/x"]) {
      expect(inAppPath(bad)).toBeNull();
      const { result } = render({ from: bad });
      expect(result.current.backHref).not.toBe(bad);
      expect(result.current.backHref.startsWith("/dashboard/develop/dataset/")).toBe(true);
      const bHref = boundaryBackHref("dataset", `?from=${encodeURIComponent(bad)}`);
      expect(bHref).not.toBe(bad);
      expect(bHref.startsWith("/dashboard/develop/dataset/")).toBe(true);
    }
    expect(boundaryBackHref("dataset", "?from=%2Fdashboard%2Fdevelop%2Fdataset%2Fsummary")).toBe(
      "/dashboard/develop/dataset/summary",
    );
  });
});
