import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

const { stub } = vi.hoisted(() => ({
  stub: (id) => ({
    default: function Stub() {
      return React.createElement("div", { "data-testid": id });
    },
  }),
}));
vi.mock("../Versions/AsOfBanner", () => stub("as-of-banner"));
vi.mock("../Versions/PendingChangesBar", () => stub("pending-changes"));
vi.mock("../Versions/RestoreVersionDialog", () => stub("restore-dialog"));
vi.mock("../Versions/VersionHistoryPanel", () => ({
  default: ({ grid }) => <div data-testid="history-panel">{grid}</div>,
}));
vi.mock("../DatapointDrawerV2/RowViewPanel", () => ({
  default: ({ grid }) => <div data-testid="row-view-panel">{grid}</div>,
}));
vi.mock("../../Review/CorrectionsBlock", () => stub("corrections"));
vi.mock("../../Review/correctionsGate", () => ({
  correctionsEnabled: () => false,
}));
vi.mock(
  "src/sections/develop-detail/_compat/sections/common/AddData/GenerateRowsDialog",
  () => stub("generate-rows"),
);
vi.mock("src/sections/common/Media/DocumentPreviewProvider", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("../DatasetEvalTaskBridge", () => stub("eval-task-bridge-stub"));

import DataTabLayout from "../DataTabLayout";

describe("Data tab layout", () => {
  it("does not offer the eval task bridge, whose attach route is not served", () => {
    render(
      <MemoryRouter
        initialEntries={[
          "/dashboard/develop/0f6c9b8e-6a0e-4b8f-9d6c-2d3c1b0a9e11",
        ]}
      >
        <Routes>
          <Route
            path="/dashboard/develop/:dataset"
            element={
              <DataTabLayout>
                <div data-testid="grid" />
              </DataTabLayout>
            }
          />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByTestId("grid")).toBeTruthy();
    expect(screen.queryByTestId("eval-task-bridge-stub")).toBeNull();
    expect(screen.queryByTestId("dataset-eval-task-bridge-bar")).toBeNull();
  });
});
