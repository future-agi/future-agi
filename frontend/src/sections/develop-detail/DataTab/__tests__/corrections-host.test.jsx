/* eslint-disable react/prop-types */
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import DataTabLayout from "../DataTabLayout";

const gate = vi.hoisted(() => ({
  launch: true,
  madeReal: new Set(),
  shown: true,
}));
vi.mock("src/launch/launchSwitch", () => ({
  showUnreleasedParts: () => false,
  launchState: () => gate,
  isSurfaceShown: () => gate.shown,
}));
vi.mock("../../Review/CorrectionsBlock", () => ({
  default: ({ datasetId }) => (
    <div role="region" aria-label="Corrections">
      {datasetId}
    </div>
  ),
}));
vi.mock("../Versions/VersionHistoryPanel", () => ({
  default: ({ grid }) => grid,
}));
vi.mock("../DatapointDrawerV2/RowViewPanel", () => ({
  default: ({ grid }) => grid,
}));
vi.mock("../Versions/AsOfBanner", () => ({ default: () => null }));
vi.mock("../Versions/PendingChangesBar", () => ({ default: () => null }));
vi.mock("../Versions/RestoreVersionDialog", () => ({ default: () => null }));
vi.mock("src/sections/common/AddData/GenerateRowsDialog", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Media/DocumentPreviewProvider", () => ({
  default: ({ children }) => children,
}));

afterEach(cleanup);
beforeEach(() => {
  gate.launch = true;
  gate.madeReal = new Set();
  gate.shown = true;
});
const mount = () =>
  render(
    <MemoryRouter initialEntries={["/dashboard/develop/dataset-one?tab=data"]}>
      <Routes>
        <Route
          path="/dashboard/develop/:dataset"
          element={
            <DataTabLayout>
              <div role="grid" />
            </DataTabLayout>
          }
        />
      </Routes>
    </MemoryRouter>,
  );

describe("dataset Data tab", () => {
  it("does not offer to run an eval task on the dataset", () => {
    mount();
    expect(screen.getAllByRole("grid")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Run Eval Task" })).toBeNull();
    expect(screen.queryByTestId("dataset-eval-task-bridge-bar")).toBeNull();
  });
});

describe("dataset corrections host", () => {
  it("keeps the grid but does not mount unclaimed corrections even with all surfaces shown", () => {
    mount();
    expect(screen.getAllByRole("grid")).toHaveLength(1);
    expect(screen.queryByRole("region", { name: "Corrections" })).toBeNull();
  });

  it("passes the route dataset to the existing corrections block after a visible claim", () => {
    gate.madeReal.add("dataset.collab.corrections");
    mount();
    expect(
      screen.getByRole("region", { name: "Corrections" }).textContent,
    ).toBe("dataset-one");
    expect(screen.getAllByRole("grid")).toHaveLength(1);
    const region = screen.getByRole("region", { name: "Dataset corrections" });
    expect(getComputedStyle(region).maxHeight).toBe("40%");
    expect(getComputedStyle(region).overflowY).toBe("auto");
    expect(
      getComputedStyle(screen.getByRole("grid").parentElement).flexBasis,
    ).toBe("50%");
  });

  it("does not mount a claimed surface when its launch visibility is off", () => {
    gate.madeReal.add("dataset.collab.corrections");
    gate.shown = false;
    mount();
    expect(screen.queryByRole("region", { name: "Corrections" })).toBeNull();
  });

  it("allows direct prototype use outside launch mode", () => {
    gate.launch = false;
    mount();
    expect(
      screen.getByRole("region", { name: "Corrections" }).textContent,
    ).toBe("dataset-one");
  });
});
