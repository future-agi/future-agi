import { describe, it, expect, vi, afterEach, beforeEach } from "vitest";
import PropTypes from "prop-types";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useNavigate, useSearchParams } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import WorkspacePanels from "../WorkspacePanels";
import NextStepsChecklist from "../overview/NextStepsChecklist";
import useWorkspaceTab from "../helpers/useWorkspaceTab";
import { gapsByTab, counts } from "../helpers/workspaceGaps";

// The five tab bodies are exercised in their own suites — here they are markers
// so the switch is what's under test. The Overview echoes the eval names it was
// handed, because which state it gets is the wiring under test: a backed
// environment's real applied evals overlaid on the store, not the raw store.
function echoEvals(label, envState) {
  return `${label}:${(envState?.evals || []).map((e) => e.name || e.id).join(",")}`;
}
// The Overview stub mounts the REAL next-steps checklist, because the
// checklist's "Add evaluations" step and its CTA count are the thing that
// regressed when this panel was handed the raw store: a stub echoing the prop
// would pass against a checklist that read something else entirely.
function OverviewPanelStub({ envState, onGo }) {
  return (
    <div>
      {echoEvals("overview-body", envState)}
      <NextStepsChecklist env={ENV} envState={envState} onGo={onGo} />
    </div>
  );
}
OverviewPanelStub.propTypes = {
  envState: PropTypes.object,
  onGo: PropTypes.func,
};
const rail = vi.hoisted(() => ({ props: null }));
vi.mock("src/components/tabs/tabs", async (importOriginal) => {
  const actual = await importOriginal();
  const { createElement } = await import("react");
  return {
    ...actual,
    CustomTabs: (props) => {
      rail.props = props;
      return createElement(actual.CustomTabs, props);
    },
  };
});
vi.mock("../overview/OverviewPanel", () => ({ default: OverviewPanelStub }));
vi.mock("../contract/RlContractPanel", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ chat, scenarios, coverageReady }) => (
    <>
      <div>{`contract-body:chat=${typeof chat?.send === "function"}`}</div>
      <div>{`contract-coverage:${coverageReady}:${scenarios.length}`}</div>
    </>
  ),
}));
vi.mock("../world/WorldPanel", () => ({
  default: () => <div>world-body</div>,
}));
vi.mock("../actors/ActorsTab", () => ({
  default: () => <div>actors-body</div>,
}));
vi.mock("../scenarios/ScenariosStep", () => ({
  default: () => <div>scenarios-body</div>,
}));
vi.mock("../evals/EvalsStep", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ grading }) => <div>{`evals-body:grading=${grading}`}</div>,
}));
vi.mock("../runs/summary/RunsSummary", () => ({
  default: () => <div>runs-body</div>,
}));
vi.mock("../versions/VersionsPanel", () => ({
  default: () => <div>versions-body</div>,
}));
vi.mock("../improvements/ImprovementsPanel", () => ({
  default: () => <div>improvements-body</div>,
}));
vi.mock("../settings/SettingsPanel", () => ({
  default: () => <div>settings-body</div>,
}));

// No fixes unless an Improvements case says otherwise.
vi.mock("../rl/RlTrainingView", () => ({
  default: () => <div>rl-training-body</div>,
}));
vi.mock("../rl/RlTrainingTabBar", () => ({
  default: () => <div>rl-tab-bar</div>,
}));
const rlAccess = vi.hoisted(() => ({ value: {} }));
vi.mock("src/api/rl-training/rlAccess", () => ({
  useRlAccess: () => rlAccess.value,
}));
const trainingRuns = vi.hoisted(() =>
  vi.fn(() => ({ data: { count: 6, namedCount: 5 } })),
);
vi.mock("src/api/rl-training/trainingRuns", () => ({
  useTrainingRuns: trainingRuns,
  RUNS_PAGE_SIZE: 10,
}));
const earlierLocks = vi.hoisted(() => ({ value: {} }));
vi.mock("src/api/rl-training/support", () => ({
  useEarlierLocks: () => earlierLocks.value,
}));

const NO_FIXES = { fixes: [], count: 0, isLoading: false };
const fixRuns = vi.hoisted(() => ({ value: null }));
vi.mock("src/api/simulate-environments/fixRuns", () => ({
  useEnvironmentFixRuns: () => fixRuns.value,
}));
beforeEach(() => {
  rlAccess.value = {};
  earlierLocks.value = {};
  fixRuns.value = NO_FIXES;
});

// The real runs hook by default; the loading cases override it.
vi.mock("src/api/simulate-environments/runs", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, useEnvironmentRuns: vi.fn(actual.useEnvironmentRuns) };
});
const runsApi = await import("src/api/simulate-environments/runs");
const { useEnvironmentRuns: realUseEnvironmentRuns } = await vi.importActual(
  "src/api/simulate-environments/runs",
);

const ENV = { id: "env-1", name: "Refund Copilot", surface: "voice" };

const baseEnvState = (overrides = {}) => ({
  agent: { name: "Support agent" },
  scenarios: [{ id: "s1" }, { id: "s2" }],
  evals: [{ id: "e1" }],
  runs: [],
  ...overrides,
});

function renderPanels(props = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const merged = {
    env: ENV,
    envState: baseEnvState(),
    patch: vi.fn(),
    tab: "overview",
    onTabChange: vi.fn(),
    ...props,
  };
  const utils = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <WorkspacePanels {...merged} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...utils, props: merged };
}

describe("WorkspacePanels", () => {
  afterEach(() =>
    runsApi.useEnvironmentRuns.mockImplementation(realUseEnvironmentRuns),
  );

  it("offers scroll arrows when the tab rail is wider than the window", () => {
    renderPanels();
    expect(rail.props.variant).toBe("scrollable");
    expect(rail.props.scrollButtons).toBe("auto");
    expect(rail.props.allowScrollButtonsMobile).toBe(true);
  });

  it("opens the actors tab when the environment says it has one", () => {
    renderPanels({ env: { ...ENV, actorsTab: "edit" }, tab: "actors" });
    expect(screen.getByRole("tab", { name: "Actors" })).toBeInTheDocument();
    expect(screen.getByText("actors-body")).toBeInTheDocument();
  });

  it("falls back to Overview for ?tab=actors when the environment has no cast to show", () => {
    renderPanels({ tab: "actors" });
    expect(screen.queryByRole("tab", { name: "Actors" })).toBeNull();
    expect(screen.getByText(/^overview-body/)).toBeInTheDocument();
  });

  it("groups the rail as Overview, World, Scenarios, Evaluations and Runs once a run exists, with Settings as a gear", () => {
    renderPanels({ envState: baseEnvState({ runs: [{ id: "r1" }] }) });
    expect(
      screen
        .getAllByRole("tab")
        .map((tab) => tab.textContent.replace(/\d+/g, "")),
    ).toEqual(["Overview", "World", "Scenarios", "Evaluations", "Runs"]);
    expect(
      screen.getByRole("button", { name: "Settings" }),
    ).toBeInTheDocument();
  });

  it("lists a group's views in a second row, and only for the open group", () => {
    renderPanels({ tab: "contract" });
    expect(screen.getByRole("tab", { name: "World" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    const views = within(screen.getByRole("tablist", { name: "World views" }));
    expect(views.getAllByRole("tab").map((t) => t.textContent)).toEqual([
      "Tools & data",
      "Contract",
    ]);
    expect(views.getByRole("tab", { name: "Contract" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("shows no second row on a group with one view", () => {
    renderPanels({ tab: "scenarios" });
    expect(screen.queryByRole("tablist", { name: /views$/ })).toBeNull();
  });

  it("opens Settings in a drawer over the open tab, without changing the tab", async () => {
    const user = userEvent.setup();
    const onTabChange = vi.fn();
    renderPanels({ onTabChange, tab: "scenarios" });
    expect(screen.queryByText("settings-body")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Settings" }));
    expect(await screen.findByText("settings-body")).toBeInTheDocument();
    expect(screen.getByText("scenarios-body")).toBeInTheDocument();
    expect(onTabChange).not.toHaveBeenCalled();
    // The open drawer is modal, so the page behind it is hidden from queries.
    expect(
      screen.getByRole("button", { name: "Settings", hidden: true }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("opens an old ?tab=settings link as the drawer over the Overview, and drops it on close", async () => {
    const user = userEvent.setup();
    const onTabChange = vi.fn();
    renderPanels({ onTabChange, tab: "settings" });
    expect(screen.getByText("settings-body")).toBeInTheDocument();
    expect(screen.getByText(/^overview-body:/)).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: "Overview", hidden: true }),
    ).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByTestId("tab-unavailable")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Close" }));
    // Replaces the history entry, so Back doesn't land on ?tab=settings again.
    expect(onTabChange).toHaveBeenCalledWith("overview", {}, { replace: true });
  });

  it("names the Settings drawer as a dialog", async () => {
    const user = userEvent.setup();
    renderPanels();
    await user.click(screen.getByRole("button", { name: "Settings" }));
    expect(
      await screen.findByRole("dialog", { name: "Settings" }),
    ).toBeInTheDocument();
  });

  it("names a waiting view by its second-row label", () => {
    renderPanels({
      tab: "world",
      tabWaits: { world: { phase: "Writing the world", now: true } },
    });
    expect(
      screen.getByText(/Tools & data opens once it's written/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/World & tools opens/)).toBeNull();
  });

  it("keeps the waiting Scenarios search placeholder single-line and clipped so it cannot overlap the build status", () => {
    renderPanels({
      tab: "scenarios",
      tabWaits: {
        scenarios: { phase: "Writing and checking scenarios", now: true },
      },
    });
    expect(
      screen.getByText(
        "Writing and checking scenarios… Scenarios opens once it's written.",
      ),
    ).toBeInTheDocument();
    const placeholder = screen.getByText(
      "Search scenarios by name, task or use case…",
    );
    expect(placeholder).toHaveClass("MuiTypography-noWrap");
    const searchBox = placeholder.parentElement;
    expect(getComputedStyle(searchBox).overflow).toBe("hidden");
    expect(getComputedStyle(searchBox).minWidth).toMatch(/^0(px)?$/);
  });

  it("opens a group on its first view the build has written", async () => {
    const user = userEvent.setup();
    const onTabChange = vi.fn();
    const { unmount } = renderPanels({
      onTabChange,
      tabWaits: { world: { phase: "Writing the world", now: true } },
    });
    await user.click(screen.getByRole("tab", { name: "World" }));
    expect(onTabChange).toHaveBeenLastCalledWith("contract");
    unmount();

    // While every view in the group waits, it opens the first one.
    renderPanels({
      onTabChange,
      tabWaits: {
        world: { phase: "Writing the world", now: true },
        contract: { phase: "Reading your agent", now: false },
      },
    });
    await user.click(screen.getByRole("tab", { name: "World" }));
    expect(onTabChange).toHaveBeenLastCalledWith("world");
  });

  it.each([
    ["while a run is being graded", "Evaluating", true],
    ["while no run is being graded", "Running", false],
  ])("tells the Evaluations tab %s", (_label, status, grading) => {
    runsApi.useEnvironmentRuns.mockReturnValue({
      runs: [
        runsApi.executionToRun({ id: "r1", status: "Completed" }),
        runsApi.executionToRun({ id: "r2", status }),
      ],
      isLoading: false,
    });
    renderPanels({ tab: "evals" });
    expect(
      screen.getByText(`evals-body:grading=${grading}`),
    ).toBeInTheDocument();
  });

  it("hides the Runs tab until the environment has a run", () => {
    renderPanels();
    expect(screen.queryByRole("tab", { name: /Runs/ })).toBeNull();
    ["Overview", "World", "Scenarios", "Evaluations"].forEach((label) => {
      expect(
        screen.getByRole("tab", { name: new RegExp(label) }),
      ).toBeInTheDocument();
    });
  });

  it("falls back to the Overview for ?tab=runs while there are no runs, and says why", () => {
    renderPanels({ tab: "runs" });
    expect(screen.getByText(/^overview-body:/)).toBeInTheDocument();
    expect(screen.queryByText("runs-body")).toBeNull();
    expect(screen.getByTestId("tab-unavailable")).toHaveTextContent(
      "Runs opens once this environment has a run. Showing the Overview.",
    );
  });

  describe("Training runs", () => {
    const RL_ENV = { ...ENV, surface: "chat", buildStatus: "ready" };
    const locked = { data: { locked: true, sessions: [] } };

    it("joins Simulations under Runs once RL is in use, with its own line and a live dot", () => {
      rlAccess.value = {
        data: { locked: true, sessions: [{ status: "running" }] },
      };
      runsApi.useEnvironmentRuns.mockReturnValue({ runs: [{}], count: 2 });
      renderPanels({
        env: RL_ENV,
        rlTraining: true,
        tab: "rl-training",
        counts: { scenarios: 0, evals: 0 },
      });
      const views = screen.getByRole("tablist", { name: "Runs views" });
      expect(
        within(views)
          .getAllByRole("tab")
          .map((tab) => tab.textContent),
      ).toEqual(["Simulations2", "Training runs5"]);
      // The group leaves the counting to its views.
      expect(screen.getByRole("tab", { name: "Runs" })).toBeInTheDocument();
      expect(
        within(views).getByRole("img", { name: "Training run live" }),
      ).toBeInTheDocument();
      expect(screen.getByText("rl-training-body")).toBeInTheDocument();
      expect(screen.getByText("rl-tab-bar")).toBeInTheDocument();
    });

    it("keeps Training runs after Unlock while earlier locks hold runs", () => {
      rlAccess.value = { data: { locked: false, sessions: [] } };
      earlierLocks.value = { data: [{ id: "lock-1" }] };
      renderPanels({ env: RL_ENV, rlTraining: true, tab: "rl-training" });
      expect(screen.getByText("rl-training-body")).toBeInTheDocument();
    });

    it("reads training runs only while the Runs group is open", () => {
      rlAccess.value = locked;
      renderPanels({ env: RL_ENV, rlTraining: true, tab: "overview" });
      expect(trainingRuns).toHaveBeenLastCalledWith(RL_ENV.id, {
        enabled: false,
      });
    });

    it("keeps the Simulations row as it was", () => {
      rlAccess.value = locked;
      runsApi.useEnvironmentRuns.mockReturnValue({ runs: [{}], count: 2 });
      renderPanels({ env: RL_ENV, rlTraining: true, tab: "runs" });
      expect(screen.getByText("runs-body")).toBeInTheDocument();
      expect(screen.queryByText("rl-tab-bar")).toBeNull();
    });

    it("stays hidden until rl-access says locked or has sessions, or where RL is off", () => {
      rlAccess.value = { data: { locked: false, sessions: [] } };
      const { unmount } = renderPanels({
        env: RL_ENV,
        rlTraining: true,
        tab: "rl-training",
      });
      expect(screen.getByTestId("tab-unavailable")).toHaveTextContent(
        "Training runs opens once RL training is set up here.",
      );
      unmount();
      rlAccess.value = locked;
      renderPanels({ env: RL_ENV, tab: "rl-training" });
      expect(screen.queryByText("rl-training-body")).toBeNull();
    });
  });

  it("shows no notice on a tab that is there", () => {
    renderPanels({ tab: "scenarios" });
    expect(screen.queryByTestId("tab-unavailable")).toBeNull();
  });

  // A ?tab=runs deep link lands before the run list does. Keeping the tab
  // while it loads stops the page bouncing to the Overview and back.
  it("keeps the Runs tab for ?tab=runs while the runs are loading", () => {
    runsApi.useEnvironmentRuns.mockReturnValue({ runs: [], isLoading: true });
    renderPanels({ tab: "runs" });
    expect(screen.getByRole("tab", { name: /Runs/ })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByText("runs-body")).toBeInTheDocument();
    expect(screen.queryByText(/^overview-body:/)).toBeNull();
  });

  it.each([undefined, { runs: 4 }])(
    "keeps the requested Runs tab after a cold history failure (%j)",
    (overviewCounts) => {
      runsApi.useEnvironmentRuns.mockReturnValue({
        runs: [],
        count: null,
        error: new Error("offline"),
        isLoading: false,
      });
      renderPanels({ tab: "runs", overviewCounts });
      expect(screen.getByRole("tab", { name: /Runs/ })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(screen.getByText("runs-body")).toBeInTheDocument();
    },
  );

  it("does not show the Runs tab on other tabs while the runs are loading", () => {
    runsApi.useEnvironmentRuns.mockReturnValue({ runs: [], isLoading: true });
    renderPanels({ tab: "overview" });
    expect(screen.queryByRole("tab", { name: /Runs/ })).toBeNull();
  });

  it("badges scenarios/evals from counts and runs from the live executions", () => {
    renderPanels({
      envState: baseEnvState({
        runs: [{ id: "r1" }, { id: "r2" }, { id: "r3" }],
      }),
      counts: { scenarios: 5, evals: 2 },
    });
    expect(
      screen.getByRole("tab", { name: /Scenarios 5/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: /Evaluations 2/ }),
    ).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Runs 3/ })).toBeInTheDocument();
  });

  // The runs list's total is what the tab lists; the environment's own count
  // arrives first and stands in only until the list loads.
  it("badges runs from the runs list's total once it loads, not the first page", () => {
    runsApi.useEnvironmentRuns.mockReturnValue({
      runs: Array.from({ length: 10 }, (_, i) => ({ id: `r${i}` })),
      count: 23,
      isLoading: false,
    });
    renderPanels({
      counts: { scenarios: 5, evals: 2 },
      overviewCounts: { runs: 23 },
    });
    expect(screen.getByRole("tab", { name: /Runs 23/ })).toBeInTheDocument();
  });

  // A deleted run leaves its job behind, so the environment's count can run
  // higher than the runs the tab lists.
  it("follows the runs list over a higher environment count once it loads", () => {
    runsApi.useEnvironmentRuns.mockReturnValue({
      runs: [{ id: "r1" }, { id: "r2" }],
      count: 2,
      isLoading: false,
    });
    renderPanels({
      counts: { scenarios: 5, evals: 2 },
      overviewCounts: { runs: 5 },
    });
    expect(screen.getByRole("tab", { name: /Runs 2/ })).toBeInTheDocument();
  });

  it("hides the Runs tab once every run is deleted, whatever the environment still counts", () => {
    runsApi.useEnvironmentRuns.mockReturnValue({
      runs: [],
      count: 0,
      isLoading: false,
    });
    renderPanels({
      counts: { scenarios: 5, evals: 2 },
      overviewCounts: { runs: 3 },
    });
    expect(screen.queryByRole("tab", { name: /Runs/ })).toBeNull();
  });

  it("shows the Runs tab from the environment's run count while the runs list loads", () => {
    runsApi.useEnvironmentRuns.mockReturnValue({ runs: [], isLoading: true });
    renderPanels({
      counts: { scenarios: 5, evals: 2 },
      overviewCounts: { runs: 4 },
    });
    expect(screen.getByRole("tab", { name: /Runs 4/ })).toBeInTheDocument();
  });

  it("hides the Runs tab when the environment's run count is zero", () => {
    renderPanels({
      counts: { scenarios: 5, evals: 2 },
      overviewCounts: { runs: 0 },
    });
    expect(screen.queryByRole("tab", { name: /Runs/ })).toBeNull();
  });

  it("shows no numeric badges when counts is omitted (builder still streaming)", () => {
    renderPanels({
      envState: baseEnvState({ runs: [{ id: "r1" }] }),
      counts: null,
    });
    expect(screen.getByRole("tab", { name: "Scenarios" })).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /Scenarios \d/ })).toBeNull();
    expect(screen.queryByRole("tab", { name: /Runs \d/ })).toBeNull();
  });

  it("shows neither the hint nor the gap list when a gap tab is hovered", async () => {
    const user = userEvent.setup();
    renderPanels({
      gapsByTab: { evals: [{ id: "no-evals", title: "No evaluations added" }] },
      counts: { scenarios: 2, evals: 0 },
    });
    await user.hover(screen.getByText("Evaluations"));
    // Wait past a tooltip's open delay so one would have shown by now.
    await act(() => new Promise((resolve) => setTimeout(resolve, 500)));
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(
      screen.queryByText(/These decide whether each task passed/),
    ).toBeNull();
    expect(
      screen.queryByText("Needs your input before you can run:"),
    ).toBeNull();
  });

  it("falls back to the Overview body for an unknown tab", () => {
    renderPanels({ tab: "not-a-tab" });
    expect(screen.getByText(/^overview-body:/)).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Overview" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("puts Tools & data before Contract in World", () => {
    renderPanels({ tab: "world" });
    const names = within(screen.getByRole("tablist", { name: "World views" }))
      .getAllByRole("tab")
      .map((tab) => tab.textContent);
    expect(names.slice(0, 2)).toEqual(["Tools & data", "Contract"]);
  });

  it("renders the World & tools body on its tab", () => {
    renderPanels({ tab: "world" });
    expect(screen.getByText("world-body")).toBeInTheDocument();
  });

  // Hover hints fired on every pass of the cursor across the rail.
  it("shows no hover hint on the rail or the second row", async () => {
    const user = userEvent.setup();
    renderPanels({ tab: "world" });
    await user.hover(screen.getByRole("tab", { name: "World" }));
    await user.hover(screen.getByRole("tab", { name: "Tools & data" }));
    await act(() => new Promise((r) => setTimeout(r, 700)));
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("hands the Contract tab the builder chat it was given, and none otherwise", () => {
    const { unmount } = renderPanels({
      tab: "contract",
      contractChat: { send: vi.fn(), busy: false, live: true },
    });
    expect(screen.getByText("contract-body:chat=true")).toBeInTheDocument();
    unmount();
    renderPanels({ tab: "contract" });
    expect(screen.getByText("contract-body:chat=false")).toBeInTheDocument();
  });

  it("hands the Contract tab the detail's scenarios, and no coverage until the scenarios are written", () => {
    const { unmount } = renderPanels({
      tab: "contract",
      contractScenarios: [{ subTasks: [] }, { subTasks: [] }],
    });
    expect(screen.getByText("contract-coverage:true:2")).toBeInTheDocument();
    unmount();
    renderPanels({
      tab: "contract",
      tabWaits: {
        scenarios: { phase: "Writing and checking scenarios", now: true },
      },
    });
    expect(screen.getByText(/^contract-coverage:false:/)).toBeInTheDocument();
  });

  it("renders the body for the active tab", () => {
    renderPanels({ tab: "scenarios" });
    expect(screen.getByText("scenarios-body")).toBeInTheDocument();
    expect(screen.queryByText(/^overview-body:/)).toBeNull();
  });

  it("fires onTabChange with a group's first view, and with a view picked in the second row", async () => {
    const user = userEvent.setup();
    const onTabChange = vi.fn();
    const { unmount } = renderPanels({ onTabChange });

    await user.click(screen.getByRole("tab", { name: "World" }));
    expect(onTabChange).toHaveBeenCalledWith("world");
    unmount();

    renderPanels({ onTabChange, tab: "world" });
    await user.click(screen.getByRole("tab", { name: /Contract/ }));
    expect(onTabChange).toHaveBeenCalledWith("contract");
  });

  // The Overview's next-steps checklist counts applied evals for its "Add
  // evaluations" step. On a backed environment that set is the server's, so
  // handing this panel the raw store let the checklist still ask for
  // evaluations, and count the remaining steps as though there were none,
  // while the Evaluations tab listed the server's two.
  it("hands the Overview the server's eval set too, so its checklist counts what the Evaluations tab lists", () => {
    const serverEvals = [
      { id: "cfg-1", name: "no_misselling" },
      { id: "cfg-2", name: "no_pii_leak" },
    ];
    renderPanels({
      tab: "overview",
      envState: baseEnvState({ evals: [] }),
      serverEnvState: baseEnvState({ evals: serverEvals }),
    });

    expect(
      screen.getByText("overview-body:no_misselling,no_pii_leak"),
    ).toBeInTheDocument();
    // The step is satisfied by the server's evals: no "Add evaluations" ask,
    // and it counts towards the remaining-steps line.
    expect(
      screen.queryByRole("button", { name: "Add evaluations" }),
    ).toBeNull();
    expect(
      screen.getByText("3 of 5 complete, 2 left to run your first simulation"),
    ).toBeInTheDocument();
  });

  // The same render with only the store, to show the case above is a genuine
  // difference and not something the checklist does regardless.
  it("still asks for evaluations when neither the store nor the server has any", () => {
    renderPanels({
      tab: "overview",
      envState: baseEnvState({ evals: [] }),
      serverEnvState: baseEnvState({ evals: [] }),
    });

    expect(
      screen.getByRole("button", { name: "Add evaluations" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("2 of 5 complete, 3 left to run your first simulation"),
    ).toBeInTheDocument();
  });

  it("falls back to envState for the Overview when no server state is passed (the build page)", () => {
    renderPanels({
      tab: "overview",
      envState: baseEnvState({ evals: [{ id: "e1" }] }),
    });
    expect(screen.getByText("overview-body:e1")).toBeInTheDocument();
  });
});

const GAP_ENV = {
  tools: [{ name: "issue_refund", desc: "Issues a refund to a customer." }],
  rules: ["Never refund twice", "Verify identity first"],
};

describe("gapsByTab", () => {
  it("buckets only blocking gaps — missing evals is no longer one, and assumed gaps are dropped", () => {
    const byTab = gapsByTab(GAP_ENV, { evals: [] });
    // "no evaluations" used to be a blocking gap that badged the Evaluations tab;
    // it isn't anymore (a run is allowed without evals), and the remaining gaps
    // (stub/manifest/prompt-only) are all "assumed", which never badge a tab.
    expect(byTab.evals).toBeUndefined();
    expect(byTab.contract).toBeUndefined();
    expect(byTab).toEqual({});
  });

  it("has no gaps once an evaluation is added", () => {
    expect(gapsByTab(GAP_ENV, { evals: [{ id: "e1" }] })).toEqual({});
  });
});

describe("counts", () => {
  it("counts the scenarios and evals slices", () => {
    expect(counts({ scenarios: [1, 2, 3], evals: [1] })).toEqual({
      scenarios: 3,
      evals: 1,
    });
  });

  it("is zero-safe on an empty state", () => {
    expect(counts({})).toEqual({ scenarios: 0, evals: 0 });
  });
});

describe("useWorkspaceTab", () => {
  function Probe() {
    const { tab, setTab } = useWorkspaceTab();
    const [params] = useSearchParams();
    return (
      <>
        <span data-testid="tab">{tab}</span>
        <span data-testid="param">{params.get("tab") || ""}</span>
        <button type="button" onClick={() => setTab("runs")}>
          go runs
        </button>
      </>
    );
  }

  const renderProbe = (entry) =>
    render(
      <MemoryRouter initialEntries={[entry]}>
        <Probe />
      </MemoryRouter>,
    );

  it("reads a valid ?tab=", () => {
    renderProbe("/env?tab=scenarios");
    expect(screen.getByTestId("tab")).toHaveTextContent("scenarios");
  });

  it("falls back to overview for an unknown ?tab=", () => {
    renderProbe("/env?tab=bogus");
    expect(screen.getByTestId("tab")).toHaveTextContent("overview");
  });

  it("adds a history entry per tab, so Back returns to the tab before", async () => {
    const user = userEvent.setup();
    function BackProbe() {
      const { tab, setTab } = useWorkspaceTab();
      const navigate = useNavigate();
      return (
        <>
          <span data-testid="tab">{tab}</span>
          <button type="button" onClick={() => setTab("contract")}>
            go contract
          </button>
          <button type="button" onClick={() => setTab("scenarios")}>
            go scenarios
          </button>
          <button type="button" onClick={() => navigate(-1)}>
            back
          </button>
        </>
      );
    }
    render(
      <MemoryRouter initialEntries={["/env"]}>
        <BackProbe />
      </MemoryRouter>,
    );

    await user.click(screen.getByRole("button", { name: "go contract" }));
    await user.click(screen.getByRole("button", { name: "go scenarios" }));
    await user.click(screen.getByRole("button", { name: "back" }));
    expect(screen.getByTestId("tab")).toHaveTextContent("contract");
    await user.click(screen.getByRole("button", { name: "back" }));
    expect(screen.getByTestId("tab")).toHaveTextContent("overview");
  });

  it("writes the tab into the query on setTab", async () => {
    const user = userEvent.setup();
    renderProbe("/env");
    await user.click(screen.getByRole("button", { name: "go runs" }));
    expect(screen.getByTestId("param")).toHaveTextContent("runs");
  });
});

describe("Versions tab", () => {
  it("is hidden while versioning is off", () => {
    renderPanels();
    expect(screen.queryByRole("tab", { name: /History/ })).toBeNull();
  });

  // History covers environment, agent and scenario versions, so it keeps a
  // rail tab of its own, with no second row.
  it("is shown as its own rail tab and renders the versions body when versioning is on", () => {
    renderPanels({
      env: { ...ENV, versioning: { enabled: true, nudges_enabled: false } },
      tab: "versions",
    });
    expect(screen.getByRole("tab", { name: /History/ })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.queryByRole("tablist", { name: /views$/ })).toBeNull();
    expect(screen.getByText("versions-body")).toBeInTheDocument();
  });

  it("falls back to the Overview when versions is deep-linked with versioning off", () => {
    renderPanels({ tab: "versions" });
    expect(screen.queryByText("versions-body")).toBeNull();
    expect(screen.getByText(/overview-body/)).toBeInTheDocument();
  });
});

describe("Improvements tab", () => {
  it("is hidden until the environment has a fix", () => {
    renderPanels({ tab: "improvements" });
    expect(screen.queryByRole("tab", { name: /Epochs/ })).toBeNull();
    expect(screen.queryByText("improvements-body")).toBeNull();
  });

  it("shows with its count and renders its panel once there are fixes", () => {
    fixRuns.value = { fixes: [{}, {}, {}], count: 3, isLoading: false };
    renderPanels({ tab: "improvements", counts: { scenarios: 0, evals: 0 } });
    const tab = screen.getByRole("tab", { name: /Epochs/ });
    expect(within(tab).getByText("3")).toBeInTheDocument();
    expect(screen.getByText("improvements-body")).toBeInTheDocument();
  });

  it("keeps the tab when the list failed, so its panel says why", () => {
    fixRuns.value = { ...NO_FIXES, error: { statusCode: 500 } };
    renderPanels({ tab: "improvements", backed: true });
    expect(screen.getByRole("tab", { name: /Epochs/ })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByText("improvements-body")).toBeInTheDocument();
  });

  it("shows no tab for a template environment, which has no epochs to read", () => {
    fixRuns.value = { ...NO_FIXES, error: { statusCode: 400 } };
    renderPanels({ tab: "improvements" });
    expect(screen.queryByRole("tab", { name: /Epochs/ })).toBeNull();
  });

  it("keeps the tab for ?tab=improvements while the list loads", () => {
    fixRuns.value = { ...NO_FIXES, isLoading: true };
    renderPanels({ tab: "improvements" });
    expect(screen.getByRole("tab", { name: /Epochs/ })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByText("improvements-body")).toBeInTheDocument();
  });
});

describe("WorkspacePanels scroll clearance", () => {
  it("reserves bottom padding on the scrollable body so trailing content clears the fixed bottom-right assistant", () => {
    renderPanels({ tab: "overview" });
    const scrollContainer = screen.getByTestId("workspace-panel-scroll");
    const styles = window.getComputedStyle(scrollContainer);
    expect(styles.overflow).toBe("auto");
    expect(parseInt(styles.paddingBottom, 10)).toBeGreaterThanOrEqual(124);
  });
});
