/* eslint-disable react/prop-types */
import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import AddRowScenario from "src/sections/scenarios/scenario-detail/AddRowScenario";

vi.mock("src/components/iconify", () => ({ default: () => <span /> }));
vi.mock("src/components/svg-color", () => ({ default: () => <span /> }));
vi.mock("src/hooks/use-drawer-stack", () => ({
  coveredDrawerSx: () => ({}),
  useDrawerCovered: () => false,
}));
vi.mock(
  "src/sections/scenarios/scenario-detail/useRefreshScenarioGrid",
  () => ({
    useRefreshScenarioGrid: () => vi.fn(),
  }),
);
vi.mock("src/sections/develop/AddRowDrawer/ExistingDatasetModal", () => ({
  default: ({ open }) =>
    open ? <div data-testid="existing-dataset-modal" /> : null,
}));
vi.mock("src/sections/develop/AddRowDrawer/SetEmptyRow", () => ({
  default: ({ open }) => (open ? <div data-testid="set-empty-row" /> : null),
}));
vi.mock("src/sections/scenarios/scenario-detail/AddRowUsingAi", () => ({
  default: ({ open }) => (open ? <div data-testid="add-row-using-ai" /> : null),
}));

afterEach(cleanup);

describe("AddRowDrawer duplicate DatasetOptions removal", () => {
  it("removes AddRowDrawer/DatasetOptions.jsx and points AddRowScenario at AddDatasetDrawer/DatasetOptions", () => {
    const duplicate = resolve(
      process.cwd(),
      "src/sections/develop/AddRowDrawer/DatasetOptions.jsx",
    );
    expect(existsSync(duplicate)).toBe(false);

    const scenarioSource = readFileSync(
      resolve(
        process.cwd(),
        "src/sections/scenarios/scenario-detail/AddRowScenario.jsx",
      ),
      "utf8",
    );
    expect(scenarioSource).not.toContain("AddRowDrawer/DatasetOptions");
    expect(scenarioSource).toContain("AddDatasetDrawer/DatasetOptions");
  });

  it("renders AddRowScenario options using the shared DatasetOptions component", () => {
    render(
      <AddRowScenario
        open
        onClose={vi.fn()}
        datasetId="dataset-1"
        scenarioType="dataset"
        scenarioId="scenario-1"
      />,
    );

    const existing = screen.getByRole("button", {
      name: /Add from existing model dataset or experiment/,
    });
    const ai = screen.getByRole("button", { name: /Generate using AI/ });
    const empty = screen.getByRole("button", { name: /Add empty row/ });

    fireEvent.click(existing);
    expect(screen.getByTestId("existing-dataset-modal")).toBeInTheDocument();
    fireEvent.click(ai);
    expect(screen.getByTestId("add-row-using-ai")).toBeInTheDocument();
    fireEvent.click(empty);
    expect(screen.getByTestId("set-empty-row")).toBeInTheDocument();
  });
});
