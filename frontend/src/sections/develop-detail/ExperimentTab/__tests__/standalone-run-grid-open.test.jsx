import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import LeaderboardGrid from "../LeaderboardGrid";

const { gridProps, openMenu } = vi.hoisted(() => ({
  gridProps: vi.fn(),
  openMenu: vi.fn(),
}));

vi.mock("ag-grid-react", async () => {
  const { forwardRef } = await import("react");
  return {
    AgGridReact: forwardRef(function GridStub(props, _ref) {
      gridProps(props);
      return null;
    }),
  };
});
vi.mock("src/sections/common/ux/oneview", async (original) => ({
  ...(await original()),
  useContextMenu: () => ({ open: openMenu, menuProps: {} }),
  ContextMenu: () => null,
}));
vi.mock("src/api/develop/r2", async (original) => ({
  ...(await original()),
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("src/sections/experiment-detail/iterate/useQuickTests", () => ({
  default: () => ({ data: [] }),
  QUICK_TESTS_PARAM: "quick",
}));

const datasetId = "d0000000-0000-4000-8000-000000000101";
const experimentId = "e0000000-0000-4000-8000-000000000102";
const run = {
  dataset_id: datasetId,
  run_id: "a0000000-0000-4000-8000-000000000103",
  label: "#12",
  experiment_id: null,
  experiment_name: null,
  target_type: "external",
  status: "completed",
  config: { kind: "code" },
  success_rate: { passed: 4, total: 4 },
};

function openItem(data, grouped) {
  const group = grouped ? "experiment" : "none";
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter>
          <LeaderboardGrid
            runs={[data]}
            catalog={[]}
            layout={{ columns: [], hiddenIds: [] }}
            group={group}
            context={{ group, datasetId, allRuns: [data] }}
            onSelectionChange={vi.fn()}
            onOpenRow={vi.fn()}
          />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  gridProps.mock.lastCall[0].onCellContextMenu({
    node: grouped ? { group: true, allLeafChildren: [{ data }] } : {},
    data: grouped ? undefined : data,
    event: new MouseEvent("contextmenu"),
  });
  return openMenu.mock.lastCall[1].find((item) => item.id === "open");
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("grid context Open", () => {
  it.each([false, true])(
    "for an unlinked row goes to the run page, and a group row has none (group: %s)",
    (grouped) => {
      const open = openItem(run, grouped);
      // Without an experiment there is nothing to delete either.
      expect(
        openMenu.mock.lastCall[1].find((item) => item.id === "delete"),
      ).toMatchObject({ disabled: true, reason: "No linked experiment" });
      if (grouped) {
        expect(open).toMatchObject({
          disabled: true,
          reason: "No linked experiment",
        });
        expect(open.href).toBeUndefined();
        return;
      }
      expect(open.disabled).toBe(false);
      expect(open.href).toBe(
        `/dashboard/develop/${datasetId}?tab=experiments&run=${run.run_id}`,
      );
      expect(open.href).not.toContain("/experiment/null");
    },
  );

  it("links a registered run to its experiment and results", () => {
    expect(openItem({ ...run, experiment_id: experimentId }, false).href).toBe(
      `/dashboard/develop/experiment/${experimentId}/data?datasetId=${datasetId}&run=${run.run_id}`,
    );
  });
});
