import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ObserveToolbar from "../ObserveToolbar";

const state = vi.hoisted(() => ({
  isViewer: false,
}));

vi.mock("../../utils/observeAccess", () => ({
  useIsObserveViewer: () => state.isViewer,
}));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: {
    INSIGHTS_HUB: "insights_hub",
    TOPICS: "topics",
  },
  useFeatureDenied: () => false,
}));
vi.mock("src/sections/topics/topicsTabFlag", () => ({
  useTopicsTabEnabled: () => false,
}));
vi.mock("../TraceFilterPanel", () => ({ default: () => null }));
vi.mock("../InputOutputSearch.jsx", () => ({ default: () => null }));
vi.mock("../BulkActionsBar", () => ({ default: () => null }));
vi.mock("../BulkExportButton", () => ({ default: () => null }));
vi.mock("../InstantEval/EvaluateMenu", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));

beforeEach(() => {
  vi.clearAllMocks();
  state.isViewer = false;
});

describe("ObserveToolbar Display panel Save as new view", () => {
  it("hides Save as new view… for Viewers", () => {
    state.isViewer = true;
    const onSaveAsNewView = vi.fn();

    render(
      <ObserveToolbar
        mode="traces"
        projectId="proj-1"
        onSaveAsNewView={onSaveAsNewView}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /^Display$/i }));
    expect(screen.queryByText(/Save as new view/i)).not.toBeInTheDocument();
  });

  it("renders Save as new view… for Members and calls onSaveAsNewView once", () => {
    state.isViewer = false;
    const onSaveAsNewView = vi.fn();

    render(
      <ObserveToolbar
        mode="traces"
        projectId="proj-1"
        onSaveAsNewView={onSaveAsNewView}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /^Display$/i }));
    const item = screen.getByText(/Save as new view/i);
    expect(item).toBeInTheDocument();
    fireEvent.click(item);
    expect(onSaveAsNewView).toHaveBeenCalledTimes(1);
  });
});
