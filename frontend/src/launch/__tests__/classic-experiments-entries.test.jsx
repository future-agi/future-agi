/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import {
  experimentsBasicFromEnv,
  isSurfaceShown,
  setLaunchOverrideForTest,
} from "../launchSwitch";
import { madeRealSurfaceIds } from "../madeReal";

const open = vi.hoisted(() => vi.fn());
vi.mock("src/auth/hooks", () => ({
  // Match the app's case-sensitive RolePermission key, not an unknown role.
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {} }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({ can: { run: true }, reason: () => null }),
}));
vi.mock("src/sections/develop-detail/states", () => ({
  useRunExperimentStoreShallow: (select) =>
    select({ initiateCreateMode: open }),
}));
vi.mock(
  "src/sections/develop-detail/DataTab/Versions/PendingChangesGate",
  () => ({
    usePendingChangesGate: () => (_action, callback) => callback(),
  }),
);
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "rows", dataset: { kind: "rows" } }),
}));
vi.mock("src/sections/develop-detail/ExperimentTab/useOpenSource", () => ({
  default: () => open,
}));
vi.mock("src/api/develop/prompt", () => ({
  usePromptExecutions: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock("src/api/experiment/use-get-agents", () => ({
  useGetListOfAgents: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock("src/sections/common/RunSources/graphModels-g2", () => ({
  useGraphModels: () => ({ data: {}, isLoading: false }),
  withGraphModels: (graphs) => graphs,
}));

import DevelopBar from "src/sections/develop-detail/DevelopBar/DevelopBar";
import NewExperimentButton from "src/sections/develop-detail/Experiment/NewExperimentButton";
import { RowMenuList } from "src/sections/develop/DatasetListCells";
import SourceCards from "src/sections/common/RunSources/SourceCards";
import CreateAdmissionNotice from "src/sections/develop-detail/Experiment/CreateAdmissionNotice";
import { recoveryKey } from "src/sections/develop-detail/Experiment/createAdmission";

// Launch-build tests run with the show-unreleased switch off, in the override
// (launchSwitch reads it) and in the export the product modules read.
const unreleased = vi.hoisted(() => ({ shown: false }));
vi.mock("../launchSwitch", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    get SHOW_UNRELEASED_PARTS() {
      return unreleased.shown;
    },
  };
});

const theme = createTheme({ palette: palette("light") });
const clients = [];
const LocationProbe = () => {
  const { pathname, search } = useLocation();
  return (
    <output data-testid="location">
      {pathname}
      {search}
    </output>
  );
};
function mount(ui, seed = () => {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  clients.push(client);
  seed(client);
  return render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/dashboard/develop/d1"]}>
          <LocationProbe />
          <Routes>
            <Route path="/dashboard/develop/:dataset" element={ui} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    experimentsBasic: experimentsBasicFromEnv({
      VITE_EXPERIMENTS_NEW_PAGES: "false",
    }),
    madeReal: madeRealSurfaceIds(),
  });
  open.mockClear();
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  setLaunchOverrideForTest(null);
});

describe("J09 classic experiment entry controls with an explicit false build input", () => {
  it("disables NEW enhancements without hiding the classic creation host", () => {
    expect(
      experimentsBasicFromEnv({ VITE_EXPERIMENTS_NEW_PAGES: "false" }),
    ).toBe(false);
    expect(isSurfaceShown("exp.new")).toBe(false);
    expect(isSurfaceShown("exp.classic")).toBe(true);
    mount(<NewExperimentButton placement="header" />);
    const button = screen.getByRole("button", { name: "New experiment" });
    expect(button).toBeVisible();
    expect(button).toBeEnabled();
    fireEvent.click(button);
    expect(open).toHaveBeenCalledWith({
      prefill: undefined,
      firstRunType: undefined,
    });
    expect(screen.queryByTestId("new-experiment-kinds")).toBeNull();
  });

  it("keeps the NEW durable-recovery notice hidden even with a saved submission", () => {
    mount(<CreateAdmissionNotice datasetId="d1" />, (client) => {
      client.setQueryData(recoveryKey("d1"), { name: "Saved prompt" });
    });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText(/Execution admission is unconfirmed/)).toBeNull();
  });

  it("renders enabled classic Experiments and Summary tabs and activates them", () => {
    const setCurrentTab = vi.fn();
    mount(
      <DevelopBar
        currentTab="data"
        setCurrentTab={setCurrentTab}
        rowSelected={[]}
        setRowSelected={vi.fn()}
        tabRef={{ current: null }}
      />,
    );
    fireEvent.click(screen.getByRole("tab", { name: "Experiments" }));
    expect(setCurrentTab).toHaveBeenCalledWith("experiments");
    // Census §A restores the classic Summary host; only its NEW parts stay off.
    const summary = screen.getByRole("tab", { name: "Summary" });
    expect(summary).toBeVisible();
    expect(summary).toBeEnabled();
    fireEvent.click(summary);
    expect(setCurrentTab).toHaveBeenLastCalledWith("summary");
  });

  it.each(["header", "experiments"])(
    "opens prompt creation from the %s button, without a kinds menu",
    (placement) => {
      mount(<NewExperimentButton placement={placement} />);
      const button = screen.getByRole("button", { name: "New experiment" });
      expect(button).toBeEnabled();
      fireEvent.click(button);
      expect(open).toHaveBeenCalledWith({
        prefill: undefined,
        firstRunType: undefined,
      });
      expect(screen.queryByTestId("new-experiment-kinds")).toBeNull();
      expect(screen.queryByRole("menu")).toBeNull();
    },
  );

  it.each([
    ["Open experiments", "?tab=experiments"],
    ["New experiment…", "?tab=data&new_experiment=1"],
  ])("keeps the list-row %s action wired", (label, query) => {
    mount(
      <RowMenuList
        open
        anchorReference="anchorPosition"
        anchorPosition={{ top: 0, left: 0 }}
        row={{ id: "d1" }}
        actions={{ open: vi.fn() }}
        canEdit
        canDelete
        onClose={vi.fn()}
      />,
    );
    const action = screen.getByRole("menuitem", { name: label });
    expect(action).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(action);
    expect(screen.getByTestId("location").textContent).toBe(
      `/dashboard/develop/d1${query}`,
    );
  });

  it("keeps Agent graph visible but disabled, with a not-available notice", () => {
    const onPick = vi.fn();
    mount(
      <SourceCards
        datasetKind="rows"
        query=""
        onQuery={vi.fn()}
        onPickCard={onPick}
        onPickEntry={onPick}
      />,
    );
    const agent = screen.getByRole("button", { name: "Agent graph" });
    expect(agent).toBeDisabled();
    expect(
      screen.getByText(
        "Agent graph experiments are not available in this release.",
      ),
    ).toBeVisible();
    fireEvent.click(agent);
    expect(onPick).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("source-card-prompt"));
    expect(onPick).toHaveBeenCalledWith("prompt", expect.anything());
    expect(screen.queryByTestId("source-card-running")).toBeNull();
  });
});

// The release as shipped: the same build input with the show-unreleased
// switch left on, in the override and in the export the product modules read.
// The menu and the default picker explain when the SDK cannot run here.
describe("classic experiment entry controls with showUnreleased on (unreleased parts shown)", () => {
  // runSourceAvailability.js:48 (NOT_IN_RELEASE_REASON).
  const NOT_IN_RELEASE = "Not available in this release";

  beforeEach(() => {
    unreleased.shown = true;
    setLaunchOverrideForTest({
      launch: true,
      showUnreleased: true,
      experimentsBasic: experimentsBasicFromEnv({
        VITE_EXPERIMENTS_NEW_PAGES: "false",
      }),
      madeReal: madeRealSurfaceIds(),
    });
  });
  afterEach(() => {
    unreleased.shown = false;
  });

  it("shows the NEW enhancements beside the classic creation host", () => {
    expect(
      experimentsBasicFromEnv({ VITE_EXPERIMENTS_NEW_PAGES: "false" }),
    ).toBe(false);
    expect(isSurfaceShown("exp.new")).toBe(true);
    expect(isSurfaceShown("exp.classic")).toBe(true);
    mount(<NewExperimentButton placement="header" />);
    const button = screen.getByRole("button", { name: "New experiment" });
    expect(button).toBeVisible();
    expect(button).toBeEnabled();
    fireEvent.click(button);
    expect(open).toHaveBeenCalledWith({
      prefill: undefined,
      firstRunType: undefined,
    });
    // The kinds arrow sits beside the classic button.
    const arrow = screen.getByTestId("new-experiment-kinds");
    expect(arrow).toHaveAttribute(
      "aria-label",
      "New experiment: pick what to run",
    );
    expect(arrow).toBeVisible();
    expect(arrow).toBeEnabled();
  });

  it("shows the NEW durable-recovery notice with a saved submission", () => {
    mount(<CreateAdmissionNotice datasetId="d1" />, (client) => {
      client.setQueryData(recoveryKey("d1"), { name: "Saved prompt" });
    });
    const notice = screen.getByRole("alert");
    expect(notice).toBeVisible();
    // CreateAdmissionNotice.jsx:40.
    expect(notice).toHaveTextContent(
      "Execution admission is unconfirmed. Retry the saved configuration unchanged to confirm execution.",
    );
  });

  it.each(["header", "experiments"])(
    "opens prompt creation from the %s button and explains why Your code is disabled beside the available harness",
    (placement) => {
      mount(<NewExperimentButton placement={placement} />);
      const button = screen.getByRole("button", { name: "New experiment" });
      expect(button).toBeEnabled();
      fireEvent.click(button);
      expect(open).toHaveBeenCalledWith({
        prefill: undefined,
        firstRunType: undefined,
      });
      expect(screen.queryByRole("menu")).toBeNull();
      const arrow = screen.getByTestId("new-experiment-kinds");
      expect(arrow).toBeEnabled();
      fireEvent.click(arrow);
      const menu = screen.getByRole("menu", { name: "What to run" });
      const code = within(menu).getByRole("menuitem", {
        name: /Your code \(SDK \/ CLI\)/,
      });
      // Your code is offered: it opens its runner panel while the
      // futureagi-py command is not on PyPI.
      expect(code).not.toHaveAttribute("aria-disabled");
      expect(within(code).getByText("Your code (SDK / CLI)")).toBeVisible();
      expect(
        screen.getByRole("menu", { name: "What to run" }),
      ).toBeInTheDocument();
      for (const id of ["code"]) {
        const item = screen.getByTestId(`new-experiment-kind-${id}`);
        expect(item).not.toHaveAttribute("aria-disabled");
        expect(item).not.toHaveTextContent(NOT_IN_RELEASE);
        expect(item).not.toHaveTextContent(/Ask your administrator/);
      }
      // The Voice agent waits for the server's report, like Already running.
      const voice = screen.getByTestId("new-experiment-kind-voice");
      expect(voice).toHaveAttribute("aria-disabled", "true");
      expect(voice).toHaveTextContent("Not available in this deployment");
      expect(voice).not.toHaveTextContent(NOT_IN_RELEASE);
      const harness = screen.getByTestId("new-experiment-kind-harness");
      expect(harness).not.toHaveAttribute("aria-disabled");
      expect(harness).toHaveTextContent("Agent harness");
      expect(harness).not.toHaveTextContent(NOT_IN_RELEASE);
    },
  );

  it("offers Agent graph and harness cards but explains unavailable SDK execution without a code card", () => {
    const onPick = vi.fn();
    mount(
      <SourceCards
        datasetKind="rows"
        query=""
        onQuery={vi.fn()}
        onPickCard={onPick}
        onPickEntry={onPick}
      />,
    );
    expect(
      screen.queryByText(
        "Agent graph experiments are not available in this release.",
      ),
    ).toBeNull();
    const agent = screen.getByTestId("source-card-agent");
    expect(agent).toBeVisible();
    expect(agent).not.toHaveAttribute("aria-disabled");
    fireEvent.click(agent);
    expect(onPick).toHaveBeenCalledWith("agent", expect.anything());
    // Already running waits for the server's report; until it answers, the
    // card says so (runSourceAvailability.js:41, UNREPORTED_REASON).
    const running = screen.getByTestId("source-card-running");
    expect(running).toHaveAttribute("aria-disabled", "true");
    expect(running).toHaveTextContent("Not available in this deployment");
    // So does the Voice agent card.
    const voice = screen.getByTestId("source-card-voice");
    expect(voice).toHaveAttribute("aria-disabled", "true");
    expect(voice).toHaveTextContent("Not available in this deployment");
    // Only the Agent graph click has picked so far.
    expect(onPick).toHaveBeenCalledTimes(1);
    // Your code is offered too: it opens its runner panel, so the quiet
    // "not available" line below the grid is gone.
    expect(
      screen.queryByText(
        "Running from your own code isn't available on this deployment yet.",
      ),
    ).toBeNull();
    for (const id of ["code"]) {
      const card = screen.getByTestId(`source-card-${id}`);
      expect(card).not.toHaveAttribute("aria-disabled");
      expect(card).not.toHaveTextContent(NOT_IN_RELEASE);
    }
    fireEvent.click(screen.getByTestId("source-card-code"));
    expect(onPick).toHaveBeenCalledTimes(2);
    expect(onPick).toHaveBeenLastCalledWith("code", expect.anything());
    // Agent harness is offered, so it opens like Agent graph.
    const harness = screen.getByTestId("source-card-harness");
    expect(harness).not.toHaveAttribute("aria-disabled", "true");
    expect(harness).not.toHaveTextContent(NOT_IN_RELEASE);
    fireEvent.click(harness);
    expect(onPick).toHaveBeenCalledTimes(3);
    expect(onPick).toHaveBeenLastCalledWith("harness", expect.anything());
  });
});
