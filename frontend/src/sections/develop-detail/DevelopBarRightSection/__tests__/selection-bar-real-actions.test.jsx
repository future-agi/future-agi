// On the real backend the selection bar offers every action the backend serves:
// Assign split and New experiment always, Status & tags once versioned writes
// are on. Download (n) reads the selection through the table read's row-id filter.
import React from "react";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { palette } from "src/theme/palette";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import { withoutSurfaceClaim } from "src/launch/__fixtures__/withoutSurfaceClaim";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import {
  useDevelopSelectedRowsStore,
  useRunExperimentStore,
} from "../../states";

vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    refreshGrid: () => {},
    gridApi: {
      current: {
        getRowNode: (id) => ({ data: { row_id: id, order: 0 } }),
        getGridOption: () => ({ totalRowCount: 2, filteredRowCount: 2 }),
        deselectAll: () => {},
      },
    },
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner", user: {} }),
}));
vi.mock("../../DataTab/Versions/PendingChangesGate", () => ({
  usePendingChangesGate: () => (_kind, proceed) => proceed(true),
}));

const theme = createTheme({ palette: palette("light") });
let Bar = null;
beforeAll(async () => {
  Bar = (await import("../DevelopDataSelectionActive")).default;
}, 180000);

const mount = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/develop/DS"]}>
          <Routes>
            <Route path="/develop/:dataset" element={<Bar />} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
const has = (name) =>
  Boolean(screen.queryByRole("button", { name: new RegExp(name) }));

beforeEach(() => {
  setRealBackendForTests(true);
  useDevelopSelectedRowsStore.setState({
    selectAll: false,
    toggledNodes: ["r1", "r2"],
  });
});
afterEach(() => {
  cleanup();
  setRealBackendForTests(null);
  setLaunchOverrideForTest(null);
});

describe("selection bar on the real backend, versioned writes unclaimed", () => {
  beforeEach(() =>
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: withoutSurfaceClaim("dataset.versions"),
    }),
  );

  it("offers Assign split and New experiment", () => {
    mount();
    expect(has("Assign split")).toBe(true);
    expect(has("New experiment")).toBe(true);
  });

  it("keeps Status & tags off and offers Download", () => {
    mount();
    expect(has("Status & tags")).toBe(false);
    expect(has("Download")).toBe(true);
  });

  it("opens the experiment create on the selected rows", async () => {
    mount();
    fireEvent.click(screen.getByRole("button", { name: /New experiment/ }));
    await waitFor(() =>
      expect(useRunExperimentStore.getState().prefill).toEqual({
        row_ids: ["r1", "r2"],
      }),
    );
  });
});

describe("selection bar on the real backend, versioned writes claimed", () => {
  beforeEach(() =>
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds().add("dataset.versions"),
    }),
  );

  it("offers Status & tags next to Assign split and New experiment", () => {
    mount();
    expect(has("Status & tags")).toBe(true);
    expect(has("Assign split")).toBe(true);
    expect(has("New experiment")).toBe(true);
    expect(has("Download")).toBe(true);
  });
});
