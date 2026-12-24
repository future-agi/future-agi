import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { VIEWER_LEADERBOARD_REASON } from "src/sections/common/Leaderboards/useCanEditLeaderboards";
import { cleanup, render, screen } from "src/utils/test-utils";
import ByDatasetView from "../ByDatasetView";

const h = vi.hoisted(() => ({ shown: true }));
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: (id) => (id === "exp.leaderboards" ? h.shown : true),
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useByDataset: () => ({ data: [], isLoading: false, isError: false }),
}));
vi.mock("../byDatasetModel", async (importOriginal) => ({
  ...(await importOriginal()),
  buildByDataset: () => ({
    rows: [
      {
        dataset: { datasetId: "dataset", name: "Examples" },
        measureKey: "eval:quality",
        cells: {},
      },
    ],
    columns: [],
    ranOn: 1,
    focusCol: null,
  }),
  byDatasetPivot: () => ({ pivot: [], groups: [] }),
  leaderboardDraftOf: () => ({
    name: "Setup",
    dataset_ids: ["dataset"],
    run_filter: 'config_key = "setup"',
    columns: [{ key: "eval:quality", label: null }],
    sort: null,
  }),
  configName: () => "Setup",
}));
vi.mock("../ByDatasetTable", () => ({
  default: ({ compareWith }) => <div data-testid="table">{compareWith}</div>,
}));
vi.mock("../charts/GroupBarsChart", () => ({ default: () => null }));
vi.mock("src/sections/common/Leaderboards/LeaderboardEditor", () => ({
  default: () => <div data-testid="leaderboard-editor" />,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const view = () => (
  <QueryClientProvider client={new QueryClient()}>
    <ByDatasetView
      axis="model"
      configKey="setup"
      extraKeys={[]}
      onExtraKeys={vi.fn()}
      colColors={() => "#000"}
    />
  </QueryClientProvider>
);

beforeEach(() => {
  h.shown = true;
});
afterEach(cleanup);

describe("Save as leaderboard follows the leaderboards surface", () => {
  it("offers the door and the editor while the surface is shown", () => {
    render(view());
    expect(
      screen.getByTestId("by-dataset-save-leaderboard"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("leaderboard-editor")).toBeInTheDocument();
  });

  it("offers neither while the surface is hidden", () => {
    h.shown = false;
    render(view());
    expect(screen.getByTestId("table")).toBeInTheDocument();
    expect(
      screen.queryByTestId("by-dataset-save-leaderboard"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("leaderboard-editor")).not.toBeInTheDocument();
  });

  it.each([
    ["workspace_viewer", false],
    ["workspace_member", true],
  ])("is open to those who can save a board only (%s)", (role, open) => {
    render(
      <AuthContext.Provider
        value={{ authenticated: true, user: { id: "u1" }, role }}
      >
        {view()}
      </AuthContext.Provider>,
    );
    const door = screen.getByTestId("by-dataset-save-leaderboard");
    if (open) expect(door).toBeEnabled();
    else expect(door).toBeDisabled();
    expect(screen.queryAllByLabelText(VIEWER_LEADERBOARD_REASON)).toHaveLength(
      open ? 0 : 1,
    );
  });
});
