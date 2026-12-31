import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, useLocation, useSearchParams } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const h = vi.hoisted(() => ({
  canRun: true,
  made: {},
  loop: {},
  refetch: vi.fn(),
  refresh: vi.fn(),
  week: 183_736,
  cases: {},
  createDataset: vi.fn(),
  deleteDataset: vi.fn(),
  datasetColumns: vi.fn(),
  deleteTask: vi.fn(),
  replaceTask: vi.fn(),
  cancelRun: vi.fn(),
  resume: vi.fn(),
  estimate: vi.fn(),
  start: vi.fn(),
  create: vi.fn(),
  save: vi.fn(),
  remove: vi.fn(),
  alerts: vi.fn(),
  level: vi.fn(),
  sessions: vi.fn(),
  linked: vi.fn(),
  runner: {},
  project: {},
  agent: {},
  agentRead: null,
  agents: {},
  build: vi.fn(),
  link: vi.fn(),
  setProject: vi.fn(),
  jev: { available: true, isLoading: false, reason: null },
  liveRead: vi.fn(),
}));

vi.mock("notistack", () => ({
  closeSnackbar: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => h.canRun,
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "u1", email: "me@example.com" } }),
}));
vi.mock("src/pages/dashboard/error-feed/store", () => ({
  useErrorFeedStore: {
    getState: () => ({ setSelectedProject: h.setProject }),
  },
}));
vi.mock("../../../TopicsOverview", () => ({ SampleLabel: () => null }));
vi.mock("../loopApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useTopicLoop: () => ({
    isLoading: false,
    isError: false,
    isSuccess: true,
    refetch: h.refetch,
    data: { eval: null, dataset: null, tests: [], ...h.made },
    ...h.loop,
  }),
  useRefreshLoop: () => h.refresh,
  useProjectWeek: (asked) => ({ data: asked.enabled ? h.week : undefined }),
  useTopicCases: () => ({ refetch: vi.fn(), ...h.cases }),
  createTopicDataset: (...args) => h.createDataset(...args),
  deleteDataset: (...args) => h.deleteDataset(...args),
  fetchDatasetColumns: (...args) => h.datasetColumns(...args),
  deleteEvalTask: (...args) => h.deleteTask(...args),
  replaceEvalTask: (...args) => h.replaceTask(...args),
  cancelEvalRun: (...args) => h.cancelRun(...args),
}));
vi.mock("../../closeLoopApi", () => ({
  evalPlan: (estimate) =>
    estimate
      ? {
          population: 120,
          size: null,
          rows: 120,
          credits: 60,
          perAnswer: 0.5,
          allowed: true,
          creditLimited: false,
        }
      : null,
}));
vi.mock(
  "src/sections/projects/LLMTracing/InstantEval/useInstantEval",
  async (importOriginal) => ({
    ...(await importOriginal()),
    estimateAsk: (...args) => h.estimate(...args),
    startAskRun: (...args) => h.start(...args),
    resumeLiveTask: (...args) => h.resume(...args),
  }),
);
vi.mock("../../sessionTasks", () => ({
  UNIT: "sessions",
  createSessionTask: (...args) => h.create(...args),
}));
vi.mock("../../../api/alertsApi", () => ({
  useSaveTopicAlert: () => ({ mutateAsync: h.save }),
  useDeleteTopicAlert: () => ({ mutateAsync: h.remove }),
  useTopicAlerts: (...args) => h.alerts(...args),
  useAlertLevel: (asked, { enabled }) => {
    if (!enabled) return {};
    return h.levelLoading ? { isLoading: true } : { data: h.level(asked) };
  },
}));
vi.mock("../../../api/topicSessionsApi", () => ({
  useTopicSessions: (...args) => h.sessions(...args),
}));
vi.mock("src/api/simulate-environments/evidenceReview", () => ({
  useLinkedEnvironments: (...args) => h.linked(...args),
  linkedEnvironmentsKey: (id) => ["linked", id],
}));
vi.mock("src/api/agents/agentConnect", () => ({
  useConnectAvailability: () => h.runner,
}));
vi.mock("src/api/agents/agentDetail", () => ({
  useAgentDetail: (id, options) => {
    h.agentRead = options;
    return options.enabled ? h.agent : {};
  },
}));
vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: (_, { enabled }) => (enabled ? h.agents : {}),
}));
// A typed line asks the server once it rests; here at once.
vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => h.project,
}));
// What Simulate found when it tried each topic's fix.
vi.mock("../../../live/liveApi", () => ({
  useLiveRead: (...args) => h.liveRead(...args),
}));
vi.mock(
  "src/sections/projects/LLMTracing/InstantEval/useJevAvailability",
  () => ({ useJevAvailability: () => h.jev }),
);
vi.mock(
  "src/sections/agent-playground/connected/detail/BuildEnvironmentDialog",
  () => ({
    default: (props) => {
      h.build(props);
      return <div data-testid="build-dialog" />;
    },
  }),
);
vi.mock("src/sections/projects/ProjectAgentLink", () => ({
  LinkAgentPickerDialog: (props) => {
    h.link(props);
    return <div data-testid="link-dialog" />;
  },
}));

import {
  CONNECTING_AGENT,
  clearReturnToTopic,
  readReturnToTopic,
} from "src/sections/simulate/environments/workspace/returnToTopic";
import LiveCloseLoop from "../LiveCloseLoop";

const theme = createTheme({ palette: palette("light") });
const topic = {
  id: "t1",
  name: "Refund status",
  sessions: 120,
  outcomes: { resolved: 73, unresolved: 40, escalated: 7 },
  root_cause: {
    text: "It says a refund is done when the tool says pending.",
    fix: 'Only confirm a refund after the refund tool returns "issued".',
  },
};
const range = {
  start: "2026-12-07T00:00:00.000Z",
  end: "2026-12-14T00:00:00.000Z",
};
const uuid = (n) => `11111111-1111-4111-8111-${String(n).padStart(12, "0")}`;
const TASK = uuid(900);
const RUN = uuid(901);
const EVAL = {
  id: TASK,
  status: "running",
  question:
    "Did the agent get this right for “Refund status”? Answer Yes if the session is not about it. It passes when: Say pending.",
  run_id: RUN,
  shared: false,
};
const ON = {
  id: "a1",
  measure: "resolution_rate",
  kind: "measure_above",
  status: "on",
};
const DATASET = "Refund status · cases from Dec 14";
const BUILT = {
  id: "d1",
  name: DATASET,
  rows: 250,
  expected_rows: 250,
  filling: false,
  filters: "",
};
const ENV = {
  id: "env-1",
  name: "Support env",
  status: "completed",
  versioned: true,
  sourceKind: "github",
  agent: { id: "ag1", name: "Support agent" },
};
const SENT = {
  environment_id: "env-1",
  environment_name: "Support env",
  import_id: "imp-1",
  sent: 47,
  added: 0,
  to_save: 0,
  to_review: 0,
  drafting: 0,
  waiting: 0,
  held_ids: [],
  left_ids: [],
  epoch: null,
};
const FILTER = {
  column_id: "status",
  display_name: "Status",
  filter_config: { filter_op: "equals", filter_value: "ERROR" },
};
const STEPS = /^(Create eval|Cheaper model|Build tests|Track)$/;

function Where() {
  const { search, pathname, state } = useLocation();
  const [, setParams] = useSearchParams();
  return (
    <>
      <output data-testid="where">{`${pathname}${search}`}</output>
      <output data-testid="state">{JSON.stringify(state)}</output>
      <button type="button" onClick={() => setParams({ action: "watch" })}>
        Ask for the alert
      </button>
    </>
  );
}

function mount(props = {}, url = "/topic") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[url]}>
          <LiveCloseLoop
            projectId="p1"
            topic={topic}
            lens="want"
            window={range}
            goal={0.9}
            goalWhy="just under the 92% of the previous 7 days"
            {...props}
          />
          <Where />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

// An open drawer hides the page behind it, so the card is found even then.
const card = () =>
  screen.getByRole("region", { name: "Close the loop", hidden: true });
const tile = (title) =>
  within(card()).getByText(title).closest("[data-step-done]");
const drawer = (name) => screen.findByRole("dialog", { name });
const where = () => screen.getByTestId("where").textContent;
const routerState = () => JSON.parse(screen.getByTestId("state").textContent);
const lastToast = () => vi.mocked(enqueueSnackbar).mock.calls.at(-1);
const click = (scope, name) =>
  fireEvent.click(within(scope).getByRole("button", { name }));
const environments = (...list) =>
  h.linked.mockReturnValue({ data: list, isSuccess: true });

beforeEach(() => {
  vi.clearAllMocks();
  clearReturnToTopic();
  h.canRun = true;
  h.levelLoading = false;
  h.jev = { available: true, isLoading: false, reason: null };
  h.made = {};
  h.loop = {};
  h.runner = { data: { hostedRunnerReady: true }, isLoading: false };
  h.project = { data: { name: "Support", linked_agent: null } };
  h.agent = { data: { id: "ag1", name: "Support agent" } };
  h.agents = { data: { total: 2, items: [] }, isLoading: false };
  // What the hourly check reads: the page's own 61%, of a day.
  h.level.mockReturnValue({
    value: 0.61,
    level: { judged: true, units: 120, needed: 30, days: 1 },
  });
  h.sessions.mockReturnValue({ data: undefined, isLoading: false });
  environments(ENV);
  h.liveRead.mockReturnValue({ data: undefined });
  h.estimate.mockResolvedValue({ population: 120 });
  h.refetch.mockResolvedValue({ isError: false, data: { eval: null } });
  h.start.mockResolvedValue({
    taskId: "run-1",
    questions: [{ configId: "c1", name: "q", unit: "sessions" }],
  });
  h.create.mockResolvedValue({ id: TASK });
  h.save.mockResolvedValue({ alert: { id: "a1" } });
  h.remove.mockResolvedValue({ deleted: true });
  h.alerts.mockReturnValue({ data: undefined });
  h.cases = {
    isLoading: false,
    isError: false,
    data: {
      wrong: [uuid(1), uuid(2), uuid(3)],
      right: [uuid(4)],
      ids: [uuid(1), uuid(2), uuid(3), uuid(4)],
      failing: [uuid(1), uuid(2), uuid(3)],
    },
  };
  h.createDataset.mockResolvedValue({
    id: "d1",
    name: DATASET,
    existing: false,
  });
  h.deleteDataset.mockResolvedValue(undefined);
  h.datasetColumns.mockResolvedValue(["input", "output", "trace_id"]);
  h.deleteTask.mockResolvedValue(undefined);
  h.cancelRun.mockResolvedValue(true);
  h.resume.mockResolvedValue(undefined);
});
afterEach(() => {
  vi.useRealTimers();
});

describe("Close the loop's head", () => {
  it("reads now → goal, the steps done of those read back, and three steps in order", () => {
    mount();
    expect(screen.getByTestId("close-loop-goal")).toHaveTextContent(
      "61% → goal 90%",
    );
    expect(screen.queryByTestId("close-loop-fix")).toBeNull();
    expect(within(card()).getByText("0/3 done")).toBeVisible();
    const titles = within(card()).getAllByText(STEPS);
    expect(titles.map((node) => node.textContent)).toEqual([
      "Create eval",
      "Build tests",
      "Track",
    ]);
  });

  it("shows the same steps where the project has no environment", () => {
    environments();
    mount();
    expect(within(card()).getAllByText(STEPS)).toHaveLength(3);
    expect(tile("Build tests")).toHaveTextContent("Dataset or environment");
    // Nor is Simulate's result read for a project without one.
    const reads = h.liveRead.mock.calls.filter(
      ([kind]) => kind === "simulations",
    );
    expect(reads.some(([, , enabled]) => enabled)).toBe(false);
  });

  it("gives the goal's reason and opens Track from it", async () => {
    mount();
    const goal = screen.getByRole("button", { name: "goal 90%" });
    fireEvent.mouseOver(goal);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Just under the 92% of the previous 7 days. Click to change it.",
    );
    fireEvent.click(goal);
    expect(await drawer("Track")).toBeVisible();
  });

  it("says what the plan means in the ⓘ, with a silent failure", async () => {
    mount({ silent: true });
    fireEvent.mouseOver(
      screen.getByRole("img", { name: "About the fix plan" }),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /Goal 90%: just under the 92%.*Silent failure: little reaches Error Feed, so the eval is the best way to catch it\..*Three steps in any order/,
    );
  });

  it("counts a step done when what it made exists", () => {
    h.made = { eval: EVAL, dataset: BUILT };
    mount({ alert: ON });
    expect(within(card()).getByText("3/3 done")).toBeVisible();
    ["Create eval", "Build tests", "Track"].forEach((title) =>
      expect(tile(title)).toHaveAttribute("data-step-done", "true"),
    );
  });

  it("does not count a paused eval, drafts or a muted alert", () => {
    h.made = {
      eval: { ...EVAL, status: "paused" },
      tests: [{ ...SENT, to_review: 47 }],
    };
    mount({ alert: { ...ON, status: "muted" } });
    expect(within(card()).getByText("0/3 done")).toBeVisible();
    expect(tile("Create eval")).toHaveTextContent("Paused");
    expect(tile("Build tests")).toHaveTextContent("47 drafts to review");
    expect(tile("Track")).toHaveTextContent("Alert off");
  });

  it("lets a click through the hints that open over the steps", async () => {
    mount();
    fireEvent.mouseOver(within(card()).getByText("0/3 done"));
    expect(await screen.findByRole("tooltip")).toHaveStyle({
      pointerEvents: "none",
    });
  });

  it("says what Simulate's finished run found beside the goal", async () => {
    h.liveRead.mockReturnValue({
      data: {
        results: [
          { topic_id: "other", with_fix: 0.5, was: 0.2, cases: 10 },
          {
            topic_id: "t1",
            with_fix: 0.84,
            was: 0.31,
            cases: 50,
            environment_id: "env-1",
            fix_run_id: "fix-1",
          },
        ],
      },
    });
    mount();
    expect(h.liveRead).toHaveBeenCalledWith(
      "simulations",
      { project_id: "p1", lens: "want" },
      true,
    );
    const fix = screen.getByTestId("close-loop-fix");
    expect(screen.getByTestId("close-loop-goal")).toHaveTextContent(
      "61% → goal 90% · fix 84%",
    );
    // A result, not what makes the step done.
    expect(tile("Build tests")).toHaveAttribute("data-step-done", "false");
    fireEvent.mouseOver(fix);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Test run in Simulate, not live: 84% of the 50 cases tried pass with the fix, against 31% without it. They are made from this topic's failing sessions. Click to open it.",
    );
    fireEvent.click(fix);
    expect(where()).toBe(
      "/dashboard/simulate/environments/env-1/improvements/fix-1",
    );
    // Its page leads back here.
    expect(readReturnToTopic()).toMatchObject({
      href: "/topic",
      name: "Refund status",
      environmentId: "env-1",
      waits: false,
    });
  });

  it("says of a fix tried on another topic's cases whose they were", async () => {
    h.liveRead.mockReturnValue({
      data: {
        results: [
          {
            topic_id: "t1",
            with_fix: 0.84,
            was: 0.31,
            cases: 20,
            tried: 20,
            held: 18,
            through: "Prompt generation",
            environment_id: "env-1",
            fix_run_id: "fix-1",
          },
        ],
      },
    });
    mount();
    // It is no result of this topic's, which has none.
    expect(screen.queryByTestId("close-loop-fix")).toBeNull();
    fireEvent.click(tile("Build tests"));
    expect(await drawer("Build tests")).toHaveTextContent(
      "84% pass with it · 31% before · tried on 20 sessions of “Prompt generation”, 18 of them in this topic too",
    );
  });

  const route = {
    model: "claude-haiku-5-5",
    cost: 0.12,
    routed_cost: 0.05,
    saving: 0.58,
    resolution: 0.86,
    model_units: 5394,
    model_resolution: 0.86,
    guard: 0.84,
  };

  it("puts a cheaper model first on a well-served route, with its costs", async () => {
    mount({ route });
    expect(screen.getByTestId("close-loop-goal")).toHaveTextContent(
      "$0.12 → goal $0.05",
    );
    expect(within(card()).queryByText("Create eval")).toBeNull();
    expect(tile("Cheaper model")).toHaveTextContent("−58% cost");
    // A hand-off to Gateway: no number, and the count is of the numbered
    // tiles, so "N/M" matches what the card shows.
    expect(tile("Cheaper model")).not.toHaveTextContent(/^1/);
    expect(tile("Build tests")).toHaveTextContent(/^1Build tests/);
    expect(tile("Track")).toHaveTextContent(/^2Track/);
    expect(within(card()).getByText("0/2 done")).toBeVisible();
    fireEvent.click(tile("Cheaper model"));
    const open = await drawer("Route to a cheaper model");
    expect(
      within(open).getByText("Resolution stays above 84% (step 2 watches it)"),
    ).toBeVisible();
  });

  it("leaves Create eval out without Instant eval", () => {
    mount({ askDenied: true });
    expect(within(card()).queryByText("Create eval")).toBeNull();
    expect(within(card()).getByText("0/2 done")).toBeVisible();
  });

  it("shows nothing to a viewer", () => {
    h.canRun = false;
    mount();
    expect(
      screen.queryByRole("region", { name: "Close the loop", hidden: true }),
    ).toBeNull();
  });

  it("offers to check again when what was made can't be read", () => {
    h.loop = { isError: true, isSuccess: false, data: undefined };
    mount();
    expect(tile("Create eval")).toHaveTextContent("Couldn't check");
    expect(tile("Build tests")).toHaveTextContent("Couldn't check");
    fireEvent.click(tile("Build tests"));
    expect(h.refetch).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  describe("in days without a session", () => {
    const quiet = { ...topic, sessions: 0, outcomes: {} };
    const shown = () =>
      screen.queryByRole("region", { name: "Close the loop", hidden: true });

    it("is not there where nothing was made for the topic", () => {
      mount({ topic: quiet, goal: null });
      expect(shown()).toBeNull();
    });

    it.each([
      ["an eval", () => (h.made = { eval: EVAL })],
      ["a dataset", () => (h.made = { dataset: BUILT })],
      ["tests", () => (h.made = { tests: [{ ...SENT, added: 3 }] })],
      [
        "tests sent from elsewhere",
        () =>
          (h.made = {
            shared: [
              {
                environment_id: "env-1",
                environment_name: "Support env",
                session_ids: [uuid(1)],
                tests: 1,
                covers: true,
              },
            ],
          }),
      ],
      ["an alert", () => h.alerts.mockReturnValue({ data: { alerts: [ON] } })],
    ])("shows %s that is there", (_what, make) => {
      make();
      mount({ topic: quiet, goal: null });
      expect(shown()).toBeInTheDocument();
      expect(within(card()).getByText("1/3 done")).toBeVisible();
    });

    it("opens the step an address asks for, and stays once it is closed", async () => {
      mount({ topic: quiet, goal: null }, "/topic?action=watch");
      const track = await drawer("Track");
      click(track, "Cancel");
      await waitFor(() => expect(where()).toBe("/topic"));
      expect(tile("Create eval")).toHaveTextContent(
        "No sessions in this window",
      );
    });

    it("says that no more tests come from these days", async () => {
      h.made = { tests: [{ ...SENT, added: 3, held_ids: [uuid(1)] }] };
      h.cases = {
        isLoading: false,
        data: { wrong: [], right: [], ids: [], failing: [] },
      };
      mount({ topic: quiet, goal: null });
      fireEvent.click(tile("Build tests"));
      const more = within(await drawer("Build tests")).getByRole("button", {
        name: "Add more",
      });
      expect(more).toBeDisabled();
      fireEvent.mouseOver(more.parentElement);
      expect(
        await screen.findByText(
          "No sessions of this topic went wrong in this window.",
        ),
      ).toBeVisible();
    });
  });

  it("reads a falls-short topic's goal a day", () => {
    mount({
      lens: "short",
      goal: null,
      countGoal: { now: 231, previous: 160, goal: 160, why: "last week" },
    });
    expect(screen.getByTestId("close-loop-goal")).toHaveTextContent(
      "231 a day → goal 160 a day",
    );
  });
});

describe("Error Feed and the silent failure", () => {
  it("counts errors on a falls-short topic and opens Error Feed on the project", () => {
    mount({ lens: "short", errors: 1250 });
    const line = screen.getByTestId("close-loop-errors");
    expect(line).toHaveTextContent("1,250 with errors");
    click(line, "Error Feed");
    expect(h.setProject).toHaveBeenCalledWith("p1");
    expect(where()).toBe("/dashboard/error-feed");
  });

  it("opens the topic's sessions that logged an error from the count", async () => {
    const link = "/sessions?topic=short%3At1%3Berrors%3Dyes";
    mount({ lens: "short", errors: 1250, errorsLink: link });
    const count = screen.getByTestId("close-loop-errors-link");
    fireEvent.mouseOver(count);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Open the 1,250 sessions of this topic that logged an error in Sessions",
    );
    fireEvent.click(count);
    expect(where()).toBe(link);
  });

  it("explains the silent failure when nothing logged an error", () => {
    mount({ lens: "short", errors: 0 });
    expect(screen.queryByTestId("close-loop-errors")).toBeNull();
    const silent = screen.getByTestId("close-loop-silent");
    expect(silent).toHaveTextContent(
      "Few errors: these sessions go wrong with few or no errors logged",
    );
    // What users did makes it silent, not how the sessions ended.
    expect(silent).not.toHaveTextContent("end badly");
  });

  it("explains a silent failure though a few of its sessions logged one", () => {
    // The silent rule allows errors on up to 2% of the topic.
    mount({ lens: "short", errors: 12, silent: true });
    expect(screen.queryByTestId("close-loop-errors")).toBeNull();
    expect(screen.getByTestId("close-loop-silent")).toBeInTheDocument();
  });

  it("says nothing of errors on a request topic that is not silent", () => {
    mount({ errors: 30 });
    expect(screen.queryByTestId("close-loop-errors")).toBeNull();
    expect(screen.queryByTestId("close-loop-silent")).toBeNull();
  });
});

describe("Create eval", () => {
  const openEval = async (props, url) => {
    mount(props, url);
    fireEvent.click(tile("Create eval"));
    const panel = await drawer("Create eval");
    const create = await within(panel).findByRole("button", {
      name: "Create eval",
    });
    return { panel, create };
  };
  const reword = (panel) =>
    fireEvent.change(within(panel).getByLabelText("Passes when"), {
      target: { value: "Say pending and when the money arrives." },
    });

  it("shows how the sessions went, Passes when, the fix and a preview", async () => {
    h.sessions.mockReturnValue({
      data: {
        rows: [
          { unit_id: "u1", outcome: "unresolved", ask: "Where is my refund?" },
          { unit_id: "u2", outcome: "resolved", ask: "Was RO-1 refunded?" },
        ],
      },
      isLoading: false,
    });
    const { panel } = await openEval({
      topic: {
        ...topic,
        share: 0.1,
        outcomes: { resolved: 73, unresolved: 40 },
      },
    });
    expect(
      await within(panel).findByText("120 sessions in this topic"),
    ).toBeVisible();
    // Seven nobody can tell are apart, not failed.
    expect(
      within(panel).getByRole("img", { name: "Fail 40, Pass 73, Unclear 7" }),
    ).toBeVisible();
    expect(within(panel).getByLabelText("Passes when")).toHaveValue(
      "The request is resolved.",
    );
    expect(panel).toHaveTextContent(
      `Suggested fix for the agent: ${topic.root_cause.fix}`,
    );
    const preview = within(panel).getByTestId("eval-preview");
    expect(preview).toHaveTextContent("FailWhere is my refund?");
    expect(preview).toHaveTextContent("PassWas RO-1 refunded?");
    expect(within(panel).getByText("about 60 credits")).toBeVisible();
    // It answers every new session: the project's 1,200 over 7 days.
    expect(
      within(panel).getByText("Runs on ~171 sessions a day"),
    ).toBeVisible();
  });

  it.each([
    "Greets {{customer_name}} by name.",
    "{% if refund %}Says pending{% endif %}",
    "Says pending {# note #}",
  ])("refuses template code in Passes when: %s", async (value) => {
    const { panel, create } = await openEval();
    // Ready on the topic's own text, so only the braces disable it below.
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.change(within(panel).getByLabelText("Passes when"), {
      target: { value },
    });
    expect(
      await within(panel).findByText(
        "A question can't contain {{ }}, {% %} or {# #}.",
      ),
    ).toBeVisible();
    expect(create).toBeDisabled();
    fireEvent.click(create);
    expect(h.start).not.toHaveBeenCalled();
    // Reworded without braces, it can be created again.
    reword(panel);
    await waitFor(() => expect(create).toBeEnabled());
  });

  it("takes the running rate from the past week where the page shows an hour", async () => {
    const { panel } = await openEval({
      topic: { ...topic, share: 0.1 },
      window: { ...range, start: "2026-12-13T23:00:00.000Z" },
    });
    expect(
      within(panel).getByText("Runs on ~26,248 sessions a day"),
    ).toBeVisible();
  });

  it("asks the topic's question of its sessions, saves a live eval and toasts the way to it", async () => {
    const { panel, create } = await openEval();
    fireEvent.change(within(panel).getByLabelText("Passes when"), {
      target: { value: "Say pending when the tool says pending." },
    });
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    await waitFor(() => expect(h.create).toHaveBeenCalledTimes(1));
    const started = h.start.mock.calls[0][0];
    expect(started).toMatchObject({
      projectId: "p1",
      unit: "sessions",
      topic: { lens: "want", topic_id: "t1" },
      confirm: true,
      confirmedRows: 120,
      reuseExisting: true,
    });
    expect(started.questions[0].question).toBe(
      "Did the agent get this right for “Refund status”? Answer Yes if the session is not about it. It passes when: Say pending when the tool says pending.",
    );
    // Listed by a short name, not by all of that.
    expect(started.questions[0].name).toBe("Refund status: handled right");
    // Yes passes, whatever the topic is called.
    expect(started.questions[0].problemAnswer).toBe("No");
    expect(h.create.mock.calls[0][0]).toMatchObject({
      projectId: "p1",
      scopeFilters: [],
      unit: "sessions",
    });
    expect(lastToast()[0]).toBe(
      "Eval created: “Refund status”. It now answers every new session.",
    );
    // Long enough to be read and its View eval pressed.
    expect(lastToast()[1].autoHideDuration).toBeGreaterThanOrEqual(8000);
    expect(h.refresh).toHaveBeenCalled();
  });

  it("asks each trace on a project that counts runs", async () => {
    const { panel, create } = await openEval({
      unit: "traces",
      units: { one: "run", many: "runs" },
    });
    expect(panel).toHaveTextContent("Asked of each run");
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    await waitFor(() => expect(h.create).toHaveBeenCalledTimes(1));
    expect(h.start.mock.calls[0][0].unit).toBe("traces");
    expect(h.create.mock.calls[0][0].unit).toBe("traces");
  });

  it("reads the sessions once when only saving the eval failed", async () => {
    h.create.mockRejectedValueOnce(new Error("offline"));
    const { panel, create } = await openEval();
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    expect(
      await within(panel).findByText(/nothing is read twice/),
    ).toBeVisible();
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    await waitFor(() => expect(h.create).toHaveBeenCalledTimes(2));
    expect(h.start).toHaveBeenCalledTimes(1);
  });

  it("says that it is creating it, and that other runs come first", async () => {
    let refuse;
    h.start.mockReturnValue(
      new Promise((_, reject) => {
        refuse = reject;
      }),
    );
    const { panel, create } = await openEval();
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    expect(
      await within(panel).findByRole("button", { name: "Creating…" }),
    ).toBeDisabled();
    act(() =>
      refuse(
        Object.assign(new Error("Your organization already has 2 … “Did …”"), {
          name: "AskBusy",
        }),
      ),
    );
    expect(
      await within(panel).findByText(/this topic's eval waits its turn/),
    ).toBeVisible();
    expect(panel).not.toHaveTextContent("already has 2");
    expect(h.create).not.toHaveBeenCalled();
    expect(create).toBeEnabled();
  });

  it("leads from the eval to its answers for the topic", async () => {
    h.made = { eval: { ...EVAL, answers_id: RUN } };
    mount();
    fireEvent.click(tile("Create eval"));
    click(await drawer("Eval “Refund status”"), "See its answers in Ask");
    expect(where()).toBe(`/dashboard/insights/p1/ask?run=${RUN}&unit=sessions`);
  });

  it("says before Create eval that Jev needs the organization's own key", async () => {
    h.jev = {
      available: false,
      isLoading: false,
      reason: "Jev runs on your own TypeSafe key. Add it in Settings.",
      settingsPath: "/dashboard/settings/ai-providers?provider=typesafe",
    };
    const { panel, create } = await openEval();
    expect(
      await within(panel).findByText(
        "Jev runs on your own TypeSafe key. Add it in Settings.",
      ),
    ).toBeVisible();
    expect(create).toBeDisabled();
    click(panel, "Open AI Providers");
    expect(where()).toBe("/dashboard/settings/ai-providers?provider=typesafe");
    expect(h.start).not.toHaveBeenCalled();
  });

  it("starts nothing when somebody just made the topic's eval", async () => {
    h.refetch.mockResolvedValue({ isError: false, data: { eval: EVAL } });
    const { create } = await openEval();
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "This topic already has an eval.",
        expect.objectContaining({ variant: "info" }),
      ),
    );
    expect(h.start).not.toHaveBeenCalled();
  });

  it("opens what it made from the done step, and Undo stops it", async () => {
    h.made = { eval: { ...EVAL, made_by: { id: "u2", name: "Sam Lee" } } };
    h.refetch.mockResolvedValueOnce({ data: h.made });
    mount();
    fireEvent.click(tile("Create eval"));
    const view = await drawer("Eval “Refund status”");
    expect(view).toHaveTextContent("Say pending.");
    click(view, "Undo");
    // Undo asks first, says whose it is and what stays.
    expect(view).toHaveTextContent("Sam Lee made it.");
    expect(view).toHaveTextContent(
      "removes it from Tasks. Its first answers, on this topic, stay in Ask, and stop where they are; the run that gave them stays in Tasks too",
    );
    expect(h.deleteTask).not.toHaveBeenCalled();
    click(view, "Remove");
    await waitFor(() =>
      expect(h.deleteTask).toHaveBeenCalledWith(
        expect.objectContaining({ id: TASK }),
      ),
    );
    // The run it was made with stops too, by its id.
    await waitFor(() => expect(h.cancelRun).toHaveBeenCalledWith("p1", RUN));
    await waitFor(() =>
      expect(lastToast()?.[0]).toBe(
        "Undone. New sessions are no longer answered for “Refund status”.",
      ),
    );
  });

  it.each([
    [20, "20% of new sessions"],
    [null, "some new sessions"],
  ])(
    "keeps an eval whose sampling was lowered in Tasks (%s)",
    async (sampling_rate, words) => {
      h.made = { eval: { ...EVAL, sampling_rate } };
      mount();
      expect(tile("Create eval")).toHaveAttribute("data-step-done", "true");
      expect(tile("Create eval")).toHaveTextContent(`Answers ${words}`);
      fireEvent.click(tile("Create eval"));
      const view = await drawer("Eval “Refund status”");
      expect(view.textContent.toLowerCase()).toContain(`runs on${words}`);
    },
  );

  it("says before Undo which answers and which issue go with it", async () => {
    h.made = { eval: { ...EVAL, answers: 8, issues: ["E-BFBE86BA"] } };
    // The one it had taken the place of is there again.
    h.refetch
      .mockResolvedValue({ data: { eval: { status: "paused" } } })
      .mockResolvedValueOnce({ data: h.made });
    mount();
    fireEvent.click(tile("Create eval"));
    const view = await drawer("Eval “Refund status”");
    click(view, "Undo");
    expect(view).toHaveTextContent(
      "removes it from Tasks, with the 8 answers it gave to new sessions and the Error Feed issue made of them (E-BFBE86BA). Pause it in Tasks to keep them.",
    );
    click(view, "Remove");
    await waitFor(() =>
      expect(lastToast()?.[0]).toBe(
        "Undone. New sessions are no longer answered for “Refund status”. The eval before it is still there, paused.",
      ),
    );
  });

  it("says of a paused one that leaving it is enough to keep its answers", async () => {
    h.made = { eval: { ...EVAL, status: "paused", answers: 8, issues: [] } };
    mount();
    fireEvent.click(tile("Create eval"));
    const view = await drawer("Eval “Refund status”");
    click(view, "Undo");
    expect(view).toHaveTextContent(
      "with the 8 answers it gave to new sessions. Leave it paused to keep them.",
    );
  });

  it("counts all the issues that go, of which it names the first", async () => {
    h.made = {
      eval: { ...EVAL, answers: 60, issues: ["E-1", "E-2"], issue_count: 17 },
    };
    mount();
    fireEvent.click(tile("Create eval"));
    const view = await drawer("Eval “Refund status”");
    click(view, "Undo");
    expect(view).toHaveTextContent(
      "with the 60 answers it gave to new sessions and the 17 Error Feed issues made of them (E-1, E-2 and 15 more).",
    );
  });

  it("says after Undo that another eval of the topic goes on answering", async () => {
    // A merged topic brought its own along.
    h.made = { eval: EVAL };
    h.refetch
      .mockResolvedValue({ data: { eval: { status: "running" } } })
      .mockResolvedValueOnce({ data: h.made });
    mount();
    fireEvent.click(tile("Create eval"));
    const view = await drawer("Eval “Refund status”");
    click(view, "Undo");
    click(view, "Remove");
    await waitFor(() =>
      expect(lastToast()?.[0]).toBe(
        "Undone. Another eval of “Refund status” is still there and goes on answering every new session.",
      ),
    );
  });

  it.each([
    [{ ...EVAL, shared: true }, "its question was asked outside this topic"],
    [{ ...EVAL, id: uuid(902) }, "the topic’s eval has changed"],
    [null, "the topic’s eval has changed"],
  ])(
    "removes no eval that is somebody else's too, or gone, by now (%#)",
    async (now, words) => {
      h.made = { eval: EVAL };
      h.refetch.mockResolvedValue({ data: { eval: now } });
      mount();
      fireEvent.click(tile("Create eval"));
      const view = await drawer("Eval “Refund status”");
      click(view, "Undo");
      click(view, "Remove");
      await waitFor(() =>
        expect(lastToast()?.[0]).toContain(`Not undone: ${words}`),
      );
      expect(h.deleteTask).not.toHaveBeenCalled();
      expect(h.cancelRun).not.toHaveBeenCalled();
    },
  );

  it.each([
    [false, 1],
    [true, 0],
  ])(
    "keeps the answers of the eval a change replaces (shared: %s)",
    async (shared, paused) => {
      const made = { ...EVAL, answers: 8, shared };
      h.made = { eval: made };
      h.refetch.mockResolvedValue({ isError: false, data: { eval: made } });
      h.create.mockResolvedValue({ id: uuid(902) });
      mount();
      fireEvent.click(tile("Create eval"));
      click(await drawer("Eval “Refund status”"), "Change");
      const panel = await drawer("Change eval");
      // What becomes of the old one is said before it is changed.
      expect(panel).toHaveTextContent(
        shared
          ? "Goes on: it was asked outside this topic too"
          : "Stays in Tasks, paused, with the 8 answers it gave to new sessions",
      );
      const change = within(panel).getByRole("button", { name: "Change eval" });
      // It opens on what the eval asks now, which is no change.
      await within(panel).findByText("about 60 credits");
      expect(change).toBeDisabled();
      reword(panel);
      await waitFor(() => expect(change).toBeEnabled());
      fireEvent.click(change);
      await waitFor(() =>
        expect(lastToast()?.[0]).toBe(
          "Eval changed: “Refund status”. The new one answers from now on.",
        ),
      );
      expect(h.replaceTask).toHaveBeenCalledTimes(paused);
      expect(h.deleteTask).not.toHaveBeenCalled();
    },
  );

  describe("when a step of a change fails", () => {
    const old = { ...EVAL, answers: 8 };
    const openChange = async () => {
      h.made = { eval: old };
      h.refetch.mockResolvedValue({ isError: false, data: { eval: old } });
      mount();
      fireEvent.click(tile("Create eval"));
      click(await drawer("Eval “Refund status”"), "Change");
      const panel = await drawer("Change eval");
      reword(panel);
      const change = within(panel).getByRole("button", { name: "Change eval" });
      await waitFor(() => expect(change).toBeEnabled());
      return { panel, change };
    };

    it("saves no second eval while the old one can't be paused", async () => {
      h.replaceTask.mockRejectedValueOnce(new Error("timeout"));
      const { panel, change } = await openChange();
      fireEvent.click(change);
      expect(
        await within(panel).findByText(
          /couldn't be paused, so it goes on answering new ones/,
        ),
      ).toBeVisible();
      expect(h.create).not.toHaveBeenCalled();
      // Trying again pauses it, then saves the new one.
      await waitFor(() => expect(change).toBeEnabled());
      fireEvent.click(change);
      await waitFor(() => expect(h.create).toHaveBeenCalledTimes(1));
      expect(h.replaceTask).toHaveBeenCalledTimes(2);
      expect(h.replaceTask.mock.invocationCallOrder[1]).toBeLessThan(
        h.create.mock.invocationCallOrder[0],
      );
      expect(h.start).toHaveBeenCalledTimes(1);
    });

    it("says that nothing answers when the new one isn't saved, and goes on from there", async () => {
      h.create.mockRejectedValueOnce(new Error("timeout"));
      const { panel, change } = await openChange();
      fireEvent.click(change);
      expect(
        await within(panel).findByText(
          /The old eval is paused, but the new one wasn't saved/,
        ),
      ).toBeVisible();
      // The save may have worked and its answer been lost: what the topic
      // finds now is the new one, which must not be paused.
      h.refetch.mockResolvedValue({
        isError: false,
        data: { eval: { ...EVAL, id: uuid(902) } },
      });
      h.create.mockResolvedValue({
        id: uuid(902),
        matchedStatus: "running",
      });
      await waitFor(() => expect(change).toBeEnabled());
      fireEvent.click(change);
      await waitFor(() => expect(h.create).toHaveBeenCalledTimes(2));
      expect(h.replaceTask).toHaveBeenCalledTimes(1);
      expect(h.replaceTask).toHaveBeenCalledWith(old);
      expect(h.start).toHaveBeenCalledTimes(1);
    });

    it("can be tried again from the paused eval, with what was typed", async () => {
      h.create.mockRejectedValueOnce(new Error("timeout"));
      const { panel, change } = await openChange();
      // What the page reads next: the old eval, paused by then.
      const paused = { ...old, status: "paused" };
      h.made.eval = paused;
      h.refetch.mockResolvedValue({ isError: false, data: { eval: paused } });
      fireEvent.click(change);
      await within(panel).findByText(/the new one wasn't saved/);
      click(panel, "Cancel");

      fireEvent.click(tile("Create eval"));
      const view = await drawer("Eval “Refund status”");
      // Beside Resume of the old question.
      expect(
        within(view).getByRole("button", { name: "Resume" }),
      ).toBeVisible();
      click(view, "Change");
      const again = await drawer("Change eval");
      expect(within(again).getByLabelText("Passes when")).toHaveValue(
        "Say pending and when the money arrives.",
      );
      const retry = within(again).getByRole("button", { name: "Change eval" });
      await waitFor(() => expect(retry).toBeEnabled());
      fireEvent.click(retry);
      await waitFor(() => expect(h.create).toHaveBeenCalledTimes(2));
      expect(lastToast()[0]).toMatch(/^Eval changed/);
    });
  });

  it("has the eval that asked this before answer again", async () => {
    h.create.mockResolvedValue({ id: uuid(903), matchedStatus: "paused" });
    const { create } = await openEval();
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    // As a new one does: not what came while it was stopped.
    await waitFor(() =>
      expect(h.resume).toHaveBeenCalledWith(uuid(903), { fromNow: true }),
    );
    await waitFor(() =>
      expect(lastToast()?.[0]).toBe(
        "Eval created: “Refund status”. It now answers every new session.",
      ),
    );
  });

  it("says that the new eval is saved but paused, and only starts it when tried again", async () => {
    const saved = { id: uuid(903), matchedStatus: "paused" };
    h.create.mockResolvedValue(saved);
    h.resume.mockRejectedValueOnce(new Error("timeout"));
    const { panel, create } = await openEval();
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    expect(
      await within(panel).findByText(/it is paused and couldn't be started/),
    ).toBeVisible();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    // The topic has it by now: that is this press's own, not somebody else's.
    h.refetch.mockResolvedValue({
      isError: false,
      data: { eval: { ...EVAL, id: uuid(903), status: "paused" } },
    });
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    await waitFor(() => expect(h.resume).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(lastToast()?.[0]).toMatch(/^Eval created/));
    expect(h.start).toHaveBeenCalledTimes(1);
  });

  describe("when Undo stops half way", () => {
    const openUndo = async (made = EVAL) => {
      h.made = { eval: made };
      h.refetch.mockResolvedValue({ isError: false, data: { eval: made } });
      mount();
      fireEvent.click(tile("Create eval"));
      return drawer("Eval “Refund status”");
    };
    const remove = async (view) => {
      await waitFor(() =>
        expect(
          within(view).getByRole("button", { name: "Undo" }),
        ).toBeEnabled(),
      );
      click(view, "Undo");
      click(view, "Remove");
    };

    it("says that the eval is paused but still there, and removes it when tried again", async () => {
      const view = await openUndo();
      const paused = { ...EVAL, status: "paused" };
      h.deleteTask.mockImplementationOnce(async () => {
        h.refetch.mockResolvedValue({ isError: false, data: { eval: paused } });
        throw new Error("timeout");
      });
      await remove(view);
      expect(
        await within(view).findByText(/^Undo stopped half way: .*paused/),
      ).toBeVisible();
      expect(enqueueSnackbar).not.toHaveBeenCalled();
      // The run goes on until the eval is gone.
      expect(h.cancelRun).not.toHaveBeenCalled();
      expect(h.refresh).toHaveBeenCalled();

      await remove(view);
      await waitFor(() =>
        expect(h.deleteTask).toHaveBeenLastCalledWith(paused),
      );
      await waitFor(() => expect(h.cancelRun).toHaveBeenCalledWith("p1", RUN));
      await waitFor(() => expect(lastToast()?.[0]).toMatch(/^Undone\./));
    });

    it("says that nothing was undone where the eval goes on", async () => {
      const view = await openUndo();
      h.deleteTask.mockRejectedValueOnce(new Error("timeout"));
      await remove(view);
      expect(
        await within(view).findByText(
          "Nothing was undone: the eval is still in Tasks and answers new sessions. Try again.",
        ),
      ).toBeVisible();
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    });

    it("goes on where the eval was removed and only the answer was lost", async () => {
      const view = await openUndo();
      h.deleteTask.mockImplementationOnce(async () => {
        h.refetch.mockResolvedValue({ isError: false, data: { eval: null } });
        throw new Error("timeout");
      });
      await remove(view);
      await waitFor(() => expect(h.cancelRun).toHaveBeenCalledWith("p1", RUN));
      await waitFor(() =>
        expect(lastToast()?.[0]).toBe(
          "Undone. New sessions are no longer answered for “Refund status”.",
        ),
      );
    });

    it("goes on when tried again, where how far it got could not be read", async () => {
      const view = await openUndo();
      const offline = { isError: true, error: new Error("offline") };
      h.deleteTask.mockImplementationOnce(async () => {
        h.refetch.mockResolvedValue(offline);
        throw new Error("timeout");
      });
      await remove(view);
      expect(
        await within(view).findByText(/^It couldn't be told whether/),
      ).toBeVisible();
      h.refetch.mockResolvedValue({ isError: false, data: { eval: null } });
      await remove(view);
      await waitFor(() => expect(h.cancelRun).toHaveBeenCalledWith("p1", RUN));
      expect(h.deleteTask).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(lastToast()?.[0]).toMatch(/^Undone\./));
    });

    it("closes where the topic has another eval by then, which Undo pressed again would remove", async () => {
      const view = await openUndo();
      h.deleteTask.mockImplementationOnce(async () => {
        h.refetch.mockResolvedValue({
          isError: false,
          data: { eval: { ...EVAL, id: uuid(902), status: "paused" } },
        });
        throw new Error("timeout");
      });
      await remove(view);
      await waitFor(() =>
        expect(lastToast()?.[0]).toMatch(
          /another one now. Look for it in Tasks/,
        ),
      );
      expect(lastToast()[1].variant).toBe("warning");
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(h.deleteTask).toHaveBeenCalledTimes(1);
      expect(h.cancelRun).not.toHaveBeenCalled();
    });

    it("takes the eval it removed for no other one where the topic can't be read again", async () => {
      const view = await openUndo();
      h.deleteTask.mockImplementationOnce(async () => {
        // What a failed read still holds.
        h.refetch.mockResolvedValue({ isError: true, data: { eval: EVAL } });
      });
      await remove(view);
      await waitFor(() =>
        expect(lastToast()?.[0]).toBe(
          "Undone. New sessions are no longer answered for “Refund status”.",
        ),
      );
    });

    it("says that the run goes on where it can't be stopped, with a way to stop it", async () => {
      const view = await openUndo();
      h.cancelRun.mockResolvedValueOnce(false);
      await remove(view);
      await waitFor(() =>
        expect(lastToast()?.[0]).toMatch(/first answers couldn’t be stopped/),
      );
      expect(lastToast()[1].variant).toBe("warning");
      expect(vi.mocked(enqueueSnackbar).mock.calls.at(-2)[0]).toMatch(
        /^Undone\./,
      );
      const { getByRole } = render(lastToast()[1].action("key"));
      fireEvent.click(getByRole("button", { name: "Stop it", hidden: true }));
      await waitFor(() => expect(h.cancelRun).toHaveBeenCalledTimes(2));
      expect(h.cancelRun).toHaveBeenLastCalledWith("p1", RUN);
      expect(closeSnackbar).toHaveBeenCalledWith("key");
      await waitFor(() => expect(lastToast()[0]).toBe("The run was stopped."));
    });
  });

  it("offers no Undo of an eval that was asked outside the topic too", async () => {
    h.made = { eval: { ...EVAL, shared: true } };
    mount();
    fireEvent.click(tile("Create eval"));
    const view = await drawer("Eval “Refund status”");
    expect(within(view).queryByRole("button", { name: "Undo" })).toBeNull();
    expect(view).toHaveTextContent(
      "This question was also asked outside this topic, of another one or in Ask",
    );
  });

  it("resumes a paused eval rather than making a second one", async () => {
    h.made = { eval: { ...EVAL, status: "paused" } };
    mount();
    fireEvent.click(tile("Create eval"));
    const view = await drawer("Eval “Refund status”");
    // What it answers once resumed, what that costs and what it leaves out.
    expect(
      await within(view).findByText(
        "Nothing while paused; then every new session · 0.5 credits each",
      ),
    ).toBeVisible();
    expect(view).toHaveTextContent(
      "it goes on from now: the sessions that came while it was paused stay unanswered. To have it answer those too, resume it in Tasks.",
    );
    click(view, "Resume");
    await waitFor(() =>
      expect(h.resume).toHaveBeenCalledWith(TASK, { fromNow: true }),
    );
    expect(h.start).not.toHaveBeenCalled();
  });

  it("leaves the resume of an eval with a sampling rule to Tasks", async () => {
    h.made = { eval: { ...EVAL, status: "paused", sampling_rate: null } };
    mount();
    fireEvent.click(tile("Create eval"));
    const view = await drawer("Eval “Refund status”");
    expect(within(view).queryByRole("button", { name: "Resume" })).toBeNull();
    expect(view).toHaveTextContent(
      "A sampling rule set in Tasks says what it answers, so it is resumed there, and answers the sessions that came while it was paused too.",
    );
    click(view, "Open in Tasks");
    expect(where()).toBe(`/dashboard/tasks/${TASK}`);
  });

  it("watches the whole topic, so none is created under a filter", () => {
    mount({ window: { ...range, cohort: "c1", filters: [FILTER] } });
    expect(tile("Create eval")).toHaveAttribute("aria-disabled", "true");
    expect(tile("Create eval")).toHaveTextContent("Whole topic only");
  });

  it("opens from Explore by address, outlined for a moment", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mount({}, "/topic?action=eval");
    expect(await drawer("Create eval")).toBeVisible();
    expect(tile("Create eval")).toHaveAttribute("data-flash", "true");
    act(() => {
      vi.advanceTimersByTime(1300);
    });
    expect(tile("Create eval")).not.toHaveAttribute("data-flash");
  });
});

describe("Build tests", () => {
  const openTests = async (props, url) => {
    mount(props, url);
    if (!url) fireEvent.click(tile("Build tests"));
    return drawer("Build tests");
  };
  const choice = (panel, name) =>
    within(panel).getByRole("radio", { name: new RegExp(`^${name}`) });

  it("offers a dataset and an environment as equals, each with what it needs", async () => {
    const panel = await openTests();
    expect(choice(panel, "Dataset")).not.toBeChecked();
    // One that is ready takes the cases, so it is offered first.
    expect(choice(panel, "Environment")).toBeChecked();
    const group = within(panel).getByRole("radiogroup", {
      name: "Build tests as",
    });
    expect(group).toHaveTextContent(
      "DatasetFreeThe cases as rows, for experiments and prompts.",
    );
    expect(group).toHaveTextContent(
      "EnvironmentUses creditsThe cases as tests your agent is run against.",
    );
  });

  it("starts on the dataset, which needs nothing, where no environment is ready", async () => {
    environments();
    const panel = await openTests();
    expect(choice(panel, "Dataset")).toBeChecked();
    expect(
      within(panel).getByRole("button", { name: "Build dataset" }),
    ).toBeEnabled();
  });

  it.each([
    ["dataset", "Dataset"],
    ["simulate", "Environment"],
  ])("opens on the choice ?action=%s asks for", async (action, name) => {
    environments();
    const panel = await openTests({}, `/topic?action=${action}`);
    expect(choice(panel, name)).toBeChecked();
    expect(tile("Build tests")).toHaveAttribute("data-flash", "true");
    // Closing leaves the address, so it does not open again.
    click(panel, "Close");
    expect(where()).toBe("/topic");
  });

  describe("as a dataset", () => {
    const openDataset = (props) =>
      openTests(props, "/topic?action=dataset").then((panel) => panel);

    it("copies what went wrong and right, and keeps the topic with it", async () => {
      const panel = await openDataset();
      expect(within(panel).getByText("4 cases")).toBeVisible();
      expect(
        within(panel).getByRole("img", { name: "Wrong 3, Right 1" }),
      ).toBeVisible();
      expect(within(panel).getByText(DATASET)).toBeVisible();
      expect(
        within(panel).getByText(
          "3 of 47 that went wrong + 1 of 73 that went right",
        ),
      ).toBeVisible();
      expect(within(panel).getByText("10 columns")).toBeVisible();
      click(panel, "Build dataset");
      expect(
        within(panel).getByRole("button", { name: "Building…" }),
      ).toBeDisabled();
      await waitFor(() => expect(h.createDataset).toHaveBeenCalledTimes(1));
      expect(h.createDataset.mock.calls[0][0]).toMatchObject({
        projectId: "p1",
        topicId: "t1",
        filters: "",
        name: DATASET,
        ids: h.cases.data.ids,
        unit: "sessions",
      });
      expect(lastToast()[0]).toBe(`Dataset built: 4 sessions in “${DATASET}”.`);
      expect(lastToast()[1].autoHideDuration).toBeGreaterThanOrEqual(8000);
      expect(h.refresh).toHaveBeenCalled();
      // On a phone the message would lie over the choice: it goes once the
      // step is opened again.
      vi.mocked(closeSnackbar).mockClear();
      fireEvent.click(tile("Build tests"));
      await drawer("Build tests");
      expect(closeSnackbar).toHaveBeenCalledWith(lastToast()[1].key);
    });

    it("says it holds only what the page's filter shows", async () => {
      const panel = await openDataset({
        window: { ...range, cohort: "c1", filters: [FILTER] },
      });
      expect(panel).toHaveTextContent(`${DATASET} · filtered`);
      expect(within(panel).getByText("Only where")).toBeVisible();
      click(panel, "Build dataset");
      await waitFor(() => expect(h.createDataset).toHaveBeenCalledTimes(1));
      expect(h.createDataset.mock.calls[0][0].filters).toMatch(
        /^Status .*ERROR/,
      );
    });

    it("says so when somebody else just built it", async () => {
      h.createDataset.mockResolvedValue({
        id: "d1",
        name: DATASET,
        existing: true,
      });
      click(await openDataset(), "Build dataset");
      await waitFor(() =>
        expect(lastToast()?.[0]).toBe("This topic already has a dataset."),
      );
    });

    it("shows the dataset there is, its rows still coming in, and opens it", async () => {
      h.made = {
        dataset: { ...BUILT, rows: 851, expected_rows: 1351, filling: true },
      };
      const panel = await openTests();
      expect(choice(panel, "Dataset")).toBeChecked();
      expect(panel).toHaveTextContent("DatasetBeing filled");
      expect(panel).toHaveTextContent("851 of 1,351 so far");
      expect(tile("Build tests")).toHaveAttribute("data-step-done", "false");
      expect(tile("Build tests")).toHaveTextContent(
        "Dataset 851 of 1,351 rows",
      );
      click(panel, "Open in Datasets");
      expect(where()).toBe("/dashboard/develop/d1?tab=data");
    });

    it("builds one that stayed empty again, in its place", async () => {
      h.made = { dataset: { ...BUILT, rows: 0, expected_rows: 412 } };
      h.refetch.mockResolvedValue({ data: h.made });
      const panel = await openTests();
      expect(tile("Build tests")).toHaveAttribute("data-step-done", "false");
      expect(tile("Build tests")).toHaveTextContent("Dataset is empty");
      expect(choice(panel, "Dataset")).toBeChecked();
      expect(panel).toHaveTextContent("DatasetEmpty");
      expect(panel).toHaveTextContent(
        `The dataset built before, “${DATASET}”, is empty: none of its 412 rows could be copied. Building again takes its place.`,
      );
      click(panel, "Build again");
      await waitFor(() => expect(h.createDataset).toHaveBeenCalledTimes(1));
      expect(h.deleteDataset).toHaveBeenCalledWith("d1");
      expect(h.deleteDataset.mock.invocationCallOrder[0]).toBeLessThan(
        h.createDataset.mock.invocationCallOrder[0],
      );
    });

    it("keeps one whose rows came in after the page read it", async () => {
      const read = { ...BUILT, rows: 0, expected_rows: 412 };
      h.made = { dataset: read };
      h.refetch.mockResolvedValue({
        data: { dataset: { ...read, rows: 412 } },
      });
      const panel = await openTests();
      click(panel, "Build again");
      await waitFor(() =>
        expect(lastToast()?.[0]).toBe("This topic already has a dataset."),
      );
      expect(h.deleteDataset).not.toHaveBeenCalled();
      expect(h.createDataset).not.toHaveBeenCalled();
    });

    it("undoes it by its id, once asked", async () => {
      h.made = { dataset: BUILT };
      h.refetch.mockResolvedValue({ isError: false, data: h.made });
      const panel = await openTests();
      click(panel, "Undo");
      expect(panel).toHaveTextContent(
        "This removes it from Datasets with the 250 rows it has, also any that somebody added. If it changes before that, it stays.",
      );
      click(panel, "Keep");
      expect(h.deleteDataset).not.toHaveBeenCalled();
      click(panel, "Undo");
      click(panel, "Remove");
      await waitFor(() => expect(h.deleteDataset).toHaveBeenCalledWith("d1"));
      expect(h.datasetColumns).toHaveBeenCalledWith("d1");
      await waitFor(() =>
        expect(lastToast()?.[0]).toBe(
          `Undone. “${DATASET}” was removed from Datasets.`,
        ),
      );
    });

    it("leaves one alone that rows were added to, also when Undo is pressed again", async () => {
      h.made = { dataset: { ...BUILT } };
      const grown = { dataset: { ...BUILT, rows: 260, expected_rows: 260 } };
      h.refetch.mockImplementation(async () => {
        // The page has the new number from here on.
        h.made.dataset = grown.dataset;
        return { isError: false, data: grown };
      });
      const refused = async (times) => {
        const panel = await drawer("Build tests");
        click(panel, "Undo");
        click(panel, "Remove");
        await waitFor(() =>
          expect(enqueueSnackbar).toHaveBeenCalledTimes(times),
        );
        expect(lastToast()[0]).toMatch(/^Not undone: it had 250 rows.*has 260/);
        expect(lastToast()[1].variant).toBe("warning");
        await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      };
      await openTests();
      await refused(1);
      fireEvent.click(tile("Build tests"));
      await refused(2);
      expect(h.deleteDataset).not.toHaveBeenCalled();
    });

    it("leaves one alone that columns were added to", async () => {
      h.made = { dataset: BUILT };
      h.refetch.mockResolvedValue({ isError: false, data: h.made });
      h.datasetColumns.mockResolvedValue(["input", "Tone"]);
      const panel = await openTests();
      click(panel, "Undo");
      click(panel, "Remove");
      await waitFor(() =>
        expect(lastToast()?.[0]).toMatch(/^Not undone: .*\(Tone\)/),
      );
      expect(h.deleteDataset).not.toHaveBeenCalled();
    });

    it.each([
      [
        "the dataset",
        () =>
          h.refetch.mockResolvedValue({
            isError: true,
            error: new Error("offline"),
          }),
      ],
      [
        "its columns",
        () => h.datasetColumns.mockRejectedValue(new Error("offline")),
      ],
    ])("deletes nothing where %s can't be read again", async (_name, fail) => {
      h.made = { dataset: BUILT };
      h.refetch.mockResolvedValue({ isError: false, data: h.made });
      fail();
      const panel = await openTests();
      click(panel, "Undo");
      click(panel, "Remove");
      expect(
        await within(panel).findByText(
          "Could not undo. Check Datasets and try again.",
        ),
      ).toBeVisible();
      expect(h.deleteDataset).not.toHaveBeenCalled();
    });

    it("has nothing to copy where nobody can tell how they ended", async () => {
      h.cases = { data: { wrong: [], right: [], ids: [] } };
      const panel = await openDataset({
        topic: { ...topic, sessions: 5, outcomes: { unclear: 5 } },
      });
      expect(panel).toHaveTextContent(
        "Nobody can tell how these sessions ended, so there is no case to copy.",
      );
      expect(
        within(panel).getByRole("button", { name: "Build dataset" }),
      ).toBeDisabled();
    });
  });

  describe("as tests in an environment", () => {
    it("hands over those that went wrong, with the topic they are from", async () => {
      const panel = await openTests({}, "/topic?period=7&action=simulate");
      expect(panel).toHaveTextContent("3 of 47 that went wrong");
      expect(panel).toHaveTextContent("Support env");
      expect(panel).toHaveTextContent("None now; used when the tests are");
      click(panel, "Add to environment");
      expect(where()).toBe(
        "/dashboard/simulate/environments/env-1?tab=scenarios&add=production&kind=session",
      );
      expect(routerState()).toEqual({
        source: "observe",
        projectId: "p1",
        kind: "session",
        ids: h.cases.data.wrong,
        topic: { topic_id: "t1", name: "Refund status", filters: "" },
        window: { start: range.start, end: range.end },
      });
      // The environment's page leads back to the topic.
      expect(readReturnToTopic()).toEqual({
        href: "/topic?period=7",
        name: "Refund status",
        environmentId: "env-1",
        waits: false,
        filtered: false,
        units: "sessions",
      });
    });

    it("leads back to the whole topic after a filtered hand-over", async () => {
      const panel = await openTests(
        { window: { ...range, cohort: "c1", filters: [FILTER] } },
        "/topic?period=7&cohort=c1&action=simulate",
      );
      click(panel, "Add to environment");
      expect(routerState().topic.filters).toMatch(/^Status .*ERROR/);
      // The filter lives in the open page alone: its address opens nothing.
      expect(readReturnToTopic()).toMatchObject({
        href: "/topic?period=7",
        filtered: true,
      });
    });

    it("asks which one where several are ready", async () => {
      environments(ENV, { ...ENV, id: "env-2", name: "Staging env" });
      const panel = await openTests();
      fireEvent.mouseDown(within(panel).getByLabelText("Goes to"));
      fireEvent.click(
        await screen.findByRole("option", { name: "Staging env" }),
      );
      click(panel, "Add to environment");
      expect(where()).toMatch(/environments\/env-2\?tab=scenarios/);
    });

    it("shows what became of them, and leads to the drafts that wait", async () => {
      h.made = { tests: [{ ...SENT, added: 28, to_review: 12 }] };
      const panel = await openTests();
      expect(tile("Build tests")).toHaveTextContent(
        "Environment · 12 drafts to review",
      );
      expect(choice(panel, "Environment")).toBeChecked();
      expect(panel).toHaveTextContent(
        "Support env · 28 tests · 12 drafts to review",
      );
      click(panel, "Review drafts");
      expect(where()).toBe(
        "/dashboard/simulate/environments/env-1?tab=scenarios&import=imp-1",
      );
    });

    it("says when nothing came of the ones sent before, and why", async () => {
      h.made = { tests: [{ ...SENT, sent: 50 }] };
      const panel = await openTests();
      expect(tile("Build tests")).toHaveTextContent("Environment ready");
      expect(panel).toHaveTextContent(
        "50 sessions to Support env, none a test now.",
      );
      // They can be sent again.
      expect(
        within(panel).getByRole("button", { name: "Add to environment" }),
      ).toBeEnabled();
      click(panel, "See why");
      expect(where()).toBe(
        "/dashboard/simulate/environments/env-1?tab=scenarios&import=imp-1",
      );
    });

    it("adds the ones that are not there yet, and can come back", async () => {
      h.made = {
        tests: [
          {
            ...SENT,
            sent: 2,
            added: 1,
            held_ids: [uuid(1)],
            left_ids: [uuid(2)],
          },
        ],
      };
      const panel = await openTests();
      click(panel, "Add more");
      expect(panel).toHaveTextContent("1 more of 45 that went wrong");
      click(panel, "Back");
      expect(panel).toHaveTextContent("Support env · 1 test");
      click(panel, "Add more");
      click(panel, "Add to environment");
      expect(routerState().ids).toEqual([uuid(3)]);
    });

    it("has nothing to add once all are there", async () => {
      h.made = {
        tests: [
          { ...SENT, sent: 3, added: 2, held_ids: [uuid(1), uuid(2), uuid(3)] },
        ],
      };
      const panel = await openTests();
      const more = within(panel).getByRole("button", { name: "Add more" });
      expect(more).toBeDisabled();
      fireEvent.mouseOver(more.parentElement);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        "is there already",
      );
      // Two of the three say the same: tests are counted, not sessions.
      expect(panel).toHaveTextContent("Support env · 2 tests, from 3 sessions");
    });

    it("is open again once its tests are archived, and leads to them", async () => {
      const held_ids = [uuid(1), uuid(2), uuid(3)];
      h.made = {
        tests: [{ ...SENT, sent: 3, added: 0, archived: 3, held_ids }],
      };
      const panel = await openTests();
      expect(tile("Build tests")).toHaveAttribute("data-step-done", "false");
      expect(tile("Build tests")).toHaveTextContent("3 tests archived");
      expect(choice(panel, "Environment")).toBeChecked();
      expect(panel).toHaveTextContent(
        "3 sessions to Support env, 3 archived, none a test now.",
      );
      // An environment takes no session twice, one of an archived test neither.
      expect(panel).toHaveTextContent(
        "is in “Support env” already. It takes none of them twice. Archived tests are not run: restore them there to have them back.",
      );
      expect(
        within(panel).queryByRole("button", { name: "Add to environment" }),
      ).toBeNull();
      click(panel, "Open environment");
      expect(where()).toBe(
        "/dashboard/simulate/environments/env-1?tab=scenarios",
      );
    });

    it("says how many of its tests are archived beside those that run", async () => {
      const held_ids = [uuid(1), uuid(2), uuid(3)];
      h.made = {
        tests: [{ ...SENT, sent: 3, added: 2, archived: 1, held_ids }],
      };
      const panel = await openTests();
      expect(tile("Build tests")).toHaveAttribute("data-step-done", "true");
      expect(panel).toHaveTextContent("Support env · 2 tests · 1 archived");
      expect(panel).not.toHaveTextContent("from 3 sessions");
    });

    it("says that a fix is made by hand for an agent an Epoch can't change", async () => {
      const words = "an Epoch can't change it, so a fix is made by hand";
      const first = mount({}, "/topic?action=simulate");
      expect(await drawer("Build tests")).not.toHaveTextContent(words);
      first.unmount();

      environments({ ...ENV, sourceKind: "provider" });
      const second = mount({}, "/topic?action=simulate");
      expect(await drawer("Build tests")).toHaveTextContent(words);
      second.unmount();

      h.made = { tests: [{ ...SENT, added: 3, held_ids: [uuid(1)] }] };
      expect(await openTests()).toHaveTextContent(words);
    });

    describe("where another topic sent some of them", () => {
      const others = (...ids) => [
        {
          environment_id: "env-1",
          environment_name: "Support env",
          session_ids: ids,
          tests: ids.length,
          covers: false,
        },
      ];

      it("offers the rest, and says how many are there", async () => {
        // Two of its 47: the topic is not tested by them.
        h.made = { shared: others(uuid(1), uuid(2)) };
        const panel = await openTests();
        expect(tile("Build tests")).toHaveAttribute("data-step-done", "false");
        expect(tile("Build tests")).toHaveTextContent(
          "2 already in an environment",
        );
        expect(within(card()).getByText("0/3 done")).toBeVisible();
        expect(choice(panel, "Environment")).toBeChecked();
        expect(panel).toHaveTextContent("1 more of 45 that went wrong");
        // Who sent them is not known: another topic, a report or Observe.
        expect(panel).toHaveTextContent("2 sessions, not sent from here");
        click(panel, "Add to environment");
        expect(routerState().ids).toEqual([uuid(3)]);
      });

      it("names those archived there apart, and never offers them", async () => {
        const [some] = others(uuid(1));
        h.made = { shared: [{ ...some, archived_ids: [uuid(2)] }] };
        const panel = await openTests();
        expect(panel).toHaveTextContent("1 session, not sent from here");
        expect(panel).toHaveTextContent(
          "Archived there1 session, not sent from here",
        );
        click(panel, "Add to environment");
        expect(routerState().ids).toEqual([uuid(3)]);
      });

      it("counts them beside its own, and never offers them", async () => {
        h.made = {
          tests: [{ ...SENT, sent: 1, added: 1, held_ids: [uuid(1)] }],
          shared: others(uuid(2), uuid(3)),
        };
        const panel = await openTests();
        expect(panel).toHaveTextContent(
          "Support env · 1 test · 2 sessions there already, not sent from here",
        );
        expect(
          within(panel).getByRole("button", { name: "Add more" }),
        ).toBeDisabled();
      });

      it("says so when they are all there, and leads to them", async () => {
        const [all] = others(uuid(1), uuid(2), uuid(3));
        h.made = { shared: [{ ...all, covers: true }] };
        const props = {
          topic: { ...topic, outcomes: { resolved: 73, unresolved: 3 } },
        };
        const panel = await openTests(props);
        expect(tile("Build tests")).toHaveAttribute("data-step-done", "true");
        expect(tile("Build tests")).toHaveTextContent(
          "Environment · 3 tests there already",
        );
        expect(panel).toHaveTextContent(
          "is in “Support env” already, sent from another topic, a report or Observe.",
        );
        expect(panel).not.toHaveTextContent("Choose more days");
        click(panel, "Open environment");
        expect(where()).toBe(
          "/dashboard/simulate/environments/env-1?tab=scenarios",
        );
      });

      it("leads to more days where they are all there, but few of the topic's", async () => {
        h.made = { shared: others(uuid(1), uuid(2), uuid(3)) };
        const panel = await openTests({
          topic: { ...topic, outcomes: { resolved: 73, unresolved: 3 } },
        });
        expect(tile("Build tests")).toHaveAttribute("data-step-done", "false");
        expect(panel).toHaveTextContent("Choose more days to add others.");
      });
    });

    it.each([
      [
        { to_save: 11 },
        "11 tests to save",
        "a run leaves them out until you save them",
        "Save in environment",
        "/dashboard/simulate/environments/env-1?tab=scenarios&reviewChanges=1",
      ],
      [
        { waiting: 50 },
        "50 not drafted yet",
        "nothing is written yet",
        "Draft them",
        "/dashboard/simulate/environments/env-1?tab=scenarios&import=imp-1",
      ],
    ])(
      "is not done while the tests can't run, and leads to what is missing (%o)",
      async (state, said, why, button, target) => {
        h.made = { tests: [{ ...SENT, ...state }] };
        const panel = await openTests();
        expect(tile("Build tests")).toHaveAttribute("data-step-done", "false");
        expect(tile("Build tests")).toHaveTextContent(said);
        expect(panel).toHaveTextContent(why);
        expect(panel).not.toHaveTextContent("They run against your agent");
        click(panel, button);
        expect(where()).toBe(target);
      },
    );

    it.each([{ to_review: 1 }, { to_save: 1 }, { waiting: 45 }])(
      "opens on what waits for the person, though a dataset is built (%o)",
      async (state) => {
        h.made = { dataset: BUILT, tests: [{ ...SENT, ...state }] };
        const panel = await openTests();
        expect(choice(panel, "Environment")).toBeChecked();
      },
    );

    it.each([
      [{ unclear: 5 }, 5, "Nobody can tell how these sessions ended"],
      [
        { resolved: 1, unclear: 2 },
        3,
        "No sessions of this topic went wrong in this window. 2 have an unclear end.",
      ],
      [
        { resolved: 4 },
        4,
        "No sessions of this topic went wrong in this window.",
      ],
    ])(
      "says why there is no case to test (%o)",
      async (outcomes, sessions, words) => {
        h.cases = { data: { wrong: [], right: [], ids: [], failing: [] } };
        const panel = await openTests(
          { topic: { ...topic, sessions, outcomes } },
          "/topic?action=simulate",
        );
        expect(panel).toHaveTextContent(words);
        expect(
          within(panel).getByRole("button", { name: "Add to environment" }),
        ).toBeDisabled();
      },
    );

    it.each([
      ["running", "Running"],
      ["no_fix", "No fix found"],
    ])("says how the Epoch on them stands (%s)", async (state, words) => {
      h.made = {
        tests: [{ ...SENT, added: 47, epoch: { state, fix_run_id: "fix-1" } }],
      };
      const panel = await openTests();
      click(panel, words);
      expect(where()).toBe(
        "/dashboard/simulate/environments/env-1/improvements/fix-1",
      );
      // The way back is kept for the Epoch's page too.
      expect(readReturnToTopic()).toMatchObject({ environmentId: "env-1" });
    });

    it.each([
      ["running", "Running"],
      ["ended", "Ended without a result"],
    ])(
      "leads to the review of its hand-over before it has a fix run (%s)",
      async (state, words) => {
        h.made = {
          tests: [
            {
              ...SENT,
              added: 47,
              epoch: { state, fix_run_id: null, import_id: "imp-7" },
            },
          ],
        };
        const panel = await openTests();
        click(panel, words);
        expect(where()).toBe(
          "/dashboard/simulate/environments/env-1?tab=scenarios&import=imp-7",
        );
      },
    );

    it.each([
      ["building", "Environment being built"],
      ["needs_input", "Environment waits for you"],
      ["failed", "Environment build stopped"],
    ])(
      "tells on the tile that one is %s, and opens on it",
      async (status, said) => {
        environments({ ...ENV, status, versioned: false });
        const panel = await openTests();
        expect(tile("Build tests")).toHaveTextContent(said);
        expect(choice(panel, "Environment")).toBeChecked();
      },
    );

    it("builds one for the project's agent, with the topic filled in", async () => {
      environments();
      h.project = { data: { linked_agent: ENV.agent } };
      const panel = await openTests({}, "/topic?action=simulate");
      expect(panel).toHaveTextContent("Support agent");
      expect(panel).toHaveTextContent("Requests about “Refund status”");
      click(panel, "Build environment");
      expect(await screen.findByTestId("build-dialog")).toBeInTheDocument();
      const props = h.build.mock.calls.at(-1)[0];
      expect(props.agent).toEqual(h.agent.data);
      expect(props.initialTestFocus).toMatch(/^Requests about “Refund status”/);
      // Once it is being built, its page leads back here to add them.
      act(() => props.onBuilding("env-9"));
      expect(readReturnToTopic()).toMatchObject({
        environmentId: "env-9",
        waits: true,
      });
    });

    it.each([
      ["reading", "Support agent is still being read."],
      ["checking", "Support agent is still being checked."],
    ])("waits for an agent's first check (%s)", async (step, words) => {
      environments();
      h.project = { data: { linked_agent: ENV.agent } };
      h.agent = { data: { id: "ag1", initialCheckStep: step } };
      const panel = await openTests({}, "/topic?action=simulate");
      click(panel, "Build environment");
      expect(panel).toHaveTextContent(words);
      expect(h.build).not.toHaveBeenCalled();
      // It is looked at again until then, and the build that was asked for
      // opens.
      expect(h.agentRead).toMatchObject({ enabled: true, pollCheck: true });
      h.agent = { data: { id: "ag1", name: "Support agent" } };
      fireEvent.click(choice(panel, "Dataset"));
      fireEvent.click(choice(panel, "Environment"));
      expect(await screen.findByTestId("build-dialog")).toBeInTheDocument();
    });

    it("asks which agent has the sessions where none is linked", async () => {
      environments();
      const panel = await openTests({}, "/topic?action=simulate");
      expect(panel).toHaveTextContent("no agent here is linked");
      click(panel, "Choose the agent");
      expect(await screen.findByTestId("link-dialog")).toBeInTheDocument();
      expect(h.link.mock.calls.at(-1)[0]).toMatchObject({
        projectId: "p1",
        projectName: "Support",
      });
      // Leaving to connect one keeps a way back to this step.
      act(() => h.link.mock.calls.at(-1)[0].onConnect());
      expect(readReturnToTopic()).toMatchObject({
        environmentId: CONNECTING_AGENT,
        name: "Refund status",
      });
    });

    it("sends to connect an agent at once where there is none to choose", async () => {
      environments();
      h.agents = { data: { total: 0, items: [] }, isLoading: false };
      h.runner = { data: { hostedRunnerReady: true, readingEnabled: true } };
      const panel = await openTests({}, "/topic?action=simulate");
      expect(panel).toHaveTextContent("no agent is connected here yet");
      click(panel, "Connect the agent");
      expect(where()).toBe(
        "/dashboard/agents/connect?projectId=p1&projectName=Support",
      );
      expect(readReturnToTopic()).toMatchObject({
        environmentId: CONNECTING_AGENT,
        href: "/topic",
      });
    });

    it.each([
      ["building", "is being built. You can leave"],
      ["needs_input", "waits for an answer from you"],
      ["failed", "stopped, so it takes no sessions yet"],
    ])(
      "says where one that is %s stands, and opens it",
      async (status, said) => {
        environments({ ...ENV, status, versioned: false });
        const panel = await openTests({}, "/topic?action=simulate");
        expect(panel).toHaveTextContent(said);
        click(panel, "Open environment");
        expect(where()).toBe("/dashboard/simulate/environments/env-1");
      },
    );

    it("says why where this installation runs none, and keeps the dataset", async () => {
      h.runner = {
        data: {
          hostedRunnerReady: false,
          hostedRunnerBlockers: [{ message: "Add a sandbox key." }],
        },
      };
      const panel = await openTests({}, "/topic?action=simulate");
      expect(panel).toHaveTextContent("Not available here");
      expect(panel).toHaveTextContent("Add a sandbox key.");
      fireEvent.click(choice(panel, "Dataset"));
      expect(
        within(panel).getByRole("button", { name: "Build dataset" }),
      ).toBeEnabled();
    });

    it("opens on the dataset where environments can't be run", async () => {
      h.runner = { data: { hostedRunnerReady: false } };
      const first = mount({}, "/topic?action=tests");
      expect(choice(await drawer("Build tests"), "Dataset")).toBeChecked();
      first.unmount();

      // Also with sessions there that were sent from elsewhere: nothing of
      // them can be done from here.
      h.made = {
        shared: [
          {
            environment_id: "env-1",
            environment_name: "Support env",
            session_ids: [uuid(1)],
            tests: 1,
            covers: false,
          },
        ],
      };
      expect(choice(await openTests(), "Dataset")).toBeChecked();
    });

    it("offers a retry when the environments can't be read", async () => {
      const refetch = vi.fn();
      h.linked.mockReturnValue({ isError: true, refetch });
      const panel = await openTests({}, "/topic?action=simulate");
      expect(panel).toHaveTextContent(
        "This project's environments couldn't be read.",
      );
      click(panel, /retry|try again/i);
      expect(refetch).toHaveBeenCalled();
    });
  });
});

describe("Track", () => {
  it("saves a back-above alert at the goal and toasts the way to it", async () => {
    mount();
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    expect(panel).toHaveTextContent(
      "Tell me when Refund status is back above 90%",
    );
    expect(panel).toHaveTextContent("Resolution, hourly");
    expect(within(panel).getByTestId("goal-bullet")).toBeVisible();
    click(panel, "Save alert");
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    expect(h.save.mock.calls[0][0]).toEqual({
      body: {
        project_id: "p1",
        topic_id: "t1",
        lens: "want",
        kind: "measure_above",
        measure: "resolution_rate",
        threshold: 0.9,
        emails: ["me@example.com"],
      },
    });
    const [text, options] = lastToast();
    expect(options.autoHideDuration).toBeGreaterThanOrEqual(8000);
    expect(text).toBe(
      "Alert saved: we will tell me@example.com when Refund status is back above 90%.",
    );
    expect(options.variant).toBe("success");
  });

  it("says before saving that a rate has too few sessions to be judged", async () => {
    h.level.mockReturnValue({
      value: null,
      level: { judged: false, units: 28, needed: 30, days: 14 },
    });
    mount({ topic: { ...topic, sessions: 14, outcomes: { resolved: 4 } } });
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    expect(panel).toHaveTextContent(
      "A rate needs 30 sessions within 14 days to be judged. This topic has 28,",
    );
    // It may be saved: it speaks up once there are enough.
    expect(
      within(panel).getByRole("button", { name: "Save alert" }),
    ).toBeEnabled();
  });

  it("starts from the goal of the check's days on a page of a few sessions", async () => {
    // Three sessions said "goal 95%"; the 14 days of the check say 45%.
    h.level.mockImplementation(({ threshold }) => ({
      value: 0.41,
      level: {
        judged: true,
        units: 210,
        days: 14,
        margin_over: threshold ? 0.103 : null,
        margin_under: threshold ? 0.103 : null,
      },
      ...(threshold ? {} : { goal: 0.45, behind: true }),
    }));
    const few = { ...topic, sessions: 3, outcomes: { resolved: 1 } };
    mount({ topic: few, goal: 0.95 });
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    expect(
      within(panel).getByLabelText("Resolution back above (%)"),
    ).toHaveValue(45);
    // Not the goal the card shows, and why.
    expect(panel).toHaveTextContent(
      "The card’s goal, 95%, is of the days this page shows. The alert reads the last 14 days: their goal is 45%.",
    );
    expect(panel).toHaveTextContent("41% resolved over the last 14 days.");
    expect(panel).toHaveTextContent(
      "It tells you from 56% on: with 210 sessions over the last 14 days, a rate closer to 45% could be chance.",
    );
  });

  it("says from which rate on it tells, whatever line is set", async () => {
    h.level.mockImplementation(({ threshold }) => ({
      value: 0.61,
      level: {
        judged: true,
        units: 420,
        days: 14,
        margin_over: 0.07 * threshold,
        margin_under: 0.09 * threshold,
      },
    }));
    mount({ goal: 0.65 });
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    expect(panel).toHaveTextContent(
      "It tells you from 70% on: with 420 sessions over the last 14 days, a rate closer to 65% could be chance.",
    );
    const field = within(panel).getByLabelText("Resolution back above (%)");
    fireEvent.change(field, { target: { value: "50" } });
    expect(panel).toHaveTextContent("Refund status drops below 50%");
    expect(panel).toHaveTextContent(
      "It tells you from 45% down: with 420 sessions over the last 14 days, a rate closer to 50% could be chance.",
    );
    // The message says it too, beside the line the alert is named by.
    fireEvent.change(field, { target: { value: "65" } });
    click(panel, "Save alert");
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    expect(lastToast()[0]).toBe(
      "Alert saved: we will tell me@example.com when Refund status is back above 65%, from 70% on.",
    );
  });

  it("names no other rate where chance hardly moves so many sessions", async () => {
    h.level.mockReturnValue({
      value: 0.61,
      level: {
        judged: true,
        units: 90000,
        days: 1,
        margin_over: 0.005,
        margin_under: 0.005,
      },
    });
    mount({ goal: 0.65 });
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    expect(panel).toHaveTextContent(
      "61% resolved over the last 24 hours. The alert sends when it is back above this, and again each time it drops and comes back.",
    );
    expect(panel).not.toHaveTextContent("It tells you from");
  });

  it("says when no rate of so few sessions can be told from the line", async () => {
    h.level.mockReturnValue({
      value: 0.61,
      level: {
        judged: true,
        units: 40,
        days: 14,
        margin_over: 0.103,
        margin_under: 0.103,
      },
    });
    mount({ goal: 0.95 });
    fireEvent.click(tile("Track"));
    expect(await drawer("Track")).toHaveTextContent(
      "40 sessions over the last 14 days are too few to tell a rate above 95% from chance. Pick a lower line, or the alert stays quiet until there are more.",
    );
  });

  it("starts from what the check reads, not from the page's own days", async () => {
    // The page says 61%; over the 3 days the check judges it is 72%.
    h.level.mockReturnValue({
      value: 0.72,
      level: { judged: true, units: 34, needed: 30, days: 3 },
    });
    mount();
    // A small page window is no reason to say too few: only the check knows.
    expect(tile("Track")).toHaveTextContent("Resolution, hourly");
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    expect(h.level).toHaveBeenCalledWith({
      projectId: "p1",
      topicId: "t1",
      kind: "measure_above",
      measure: "resolution_rate",
      // How far a rate must be from its line depends on the line.
      threshold: 0.9,
    });
    expect(panel).toHaveTextContent("Resolution, hourly, over the last 3 days");
    expect(panel).toHaveTextContent("72% resolved over the last 3 days.");
    expect(panel).not.toHaveTextContent("too few");
    // "Back above 65%" would be met already: under it, it is a drop.
    fireEvent.change(
      within(panel).getByLabelText("Resolution back above (%)"),
      { target: { value: "65" } },
    );
    expect(panel).toHaveTextContent("Refund status drops below 65%");
  });

  it("takes a line from 1 to 99 and whole addresses, and says so", async () => {
    mount();
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    const field = within(panel).getByLabelText("Resolution back above (%)");
    const save = within(panel).getByRole("button", { name: "Save alert" });
    fireEvent.change(field, { target: { value: "140" } });
    expect(panel).toHaveTextContent("From 1 to 99.");
    expect(panel).toHaveTextContent("Tell me about Refund status");
    expect(panel).not.toHaveTextContent("140%");
    expect(save).toBeDisabled();
    fireEvent.change(field, { target: { value: "88" } });
    expect(panel).toHaveTextContent(
      "Tell me when Refund status is back above 88%",
    );
    expect(within(panel).getByText("Alert at 88%")).toHaveStyle({
      transform: "translateX(-50%)",
    });
    // Near the end of the scale its name stays inside the drawer.
    fireEvent.change(field, { target: { value: "97" } });
    expect(within(panel).getByText("Alert at 97%")).toHaveStyle({
      transform: "translateX(-100%)",
    });
    const email = within(panel).getByLabelText("Email recipient");
    fireEvent.change(email, { target: { value: "me@example" } });
    expect(panel).toHaveTextContent("Use a full address");
    expect(save).toBeDisabled();
    fireEvent.change(email, { target: { value: "me@example.com, b@c.io" } });
    expect(save).toBeEnabled();
    fireEvent.change(email, { target: { value: "" } });
    expect(panel).toHaveTextContent("Add an email or a Slack webhook");

    // Closed without saving, it opens as it was at first.
    click(panel, "Cancel");
    fireEvent.click(tile("Track"));
    const again = await drawer("Track");
    expect(
      within(again).getByLabelText("Resolution back above (%)"),
    ).toHaveValue(90);
    expect(within(again).getByLabelText("Email recipient")).toHaveValue(
      "me@example.com",
    );
  });

  it("keeps showing its alert when the page is read without a model", async () => {
    // The page shows errors then; the alert on resolution goes on.
    h.alerts.mockReturnValue({
      data: {
        alerts: [
          {
            ...ON,
            threshold: 0.85,
            last_value: 0.61,
            level: { judged: true, units: 50, needed: 30, days: 1 },
          },
        ],
      },
    });
    mount({ basic: true });
    expect(tile("Track")).toHaveAttribute("data-step-done", "true");
    fireEvent.click(tile("Track"));
    const view = await drawer("Alert: Refund status is back above 85%");
    expect(view).toHaveTextContent("Resolution, hourly");
    click(view, "Change alert");
    const panel = await drawer("Track");
    click(panel, "Save alert");
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    // It is changed as what it is: no second one beside it.
    expect(h.save.mock.calls[0][0]).toMatchObject({
      alertId: "a1",
      body: { kind: "measure_above", measure: "resolution_rate" },
    });
  });

  it("offers a line over the errors there are, and says what a lower one waits for", async () => {
    h.level.mockImplementation(({ threshold }) => ({
      value: 0.11,
      level: {
        judged: true,
        units: 400,
        days: 3,
        margin_over: threshold ? 0.033 : null,
        margin_under: threshold ? 0.033 : null,
      },
      ...(threshold ? {} : { goal: 0.05, behind: false }),
    }));
    mount({ basic: true });
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    const field = within(panel).getByLabelText("Error rate above (%)");
    expect(field).toHaveValue(15);
    expect(panel).toHaveTextContent("It tells you from 19% on");
    // As the check takes it: a rise it can't have seen is none.
    fireEvent.change(field, { target: { value: "5" } });
    expect(panel).toHaveTextContent(
      "It is over 5% already, so it tells you once it was under that and rises above it again. To be told of a rise from here, set a line above 11%.",
    );
    expect(panel).not.toHaveTextContent("It tells you from");
    expect(panel).not.toHaveTextContent("The alert sends");
  });

  it("keeps saying so once saved, as the check itself reads it", () => {
    h.alerts.mockReturnValue({
      data: {
        alerts: [
          {
            ...ON,
            threshold: 0.9,
            level: { judged: false, units: 12, needed: 30, days: 14 },
          },
        ],
      },
    });
    mount();
    expect(tile("Track")).toHaveAttribute("data-step-done", "true");
    expect(tile("Track")).toHaveTextContent("On · too few to judge yet");
  });

  it("is not taken for done, or changed, by another alert on the topic", async () => {
    h.alerts.mockReturnValue({
      data: {
        alerts: [
          { id: "g", kind: "volume_jump", status: "on" },
          { id: "l", kind: "measure_above", measure: "latency", status: "on" },
        ],
      },
    });
    mount({ alert: { id: "l", kind: "measure_above", measure: "latency" } });
    expect(tile("Track")).toHaveAttribute("data-step-done", "false");
    fireEvent.click(tile("Track"));
    click(await drawer("Track"), "Save alert");
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    expect(h.save.mock.calls[0][0]).not.toHaveProperty("alertId");
  });

  describe("opened on the alert an address names", () => {
    const send_to = { slack: false, emails: ["ops@example.com"] };
    // Both conditions of one goal, newest first, as the page's Alert me saves
    // them.
    const back = { ...ON, id: "back", threshold: 0.9, send_to };
    const drop = {
      ...ON,
      id: "drop",
      kind: "measure_below",
      threshold: 0.56,
      send_to,
    };
    const line = (panel) => within(panel).getByRole("spinbutton");

    it("changes that one, and goes on showing it", async () => {
      h.alerts.mockReturnValue({ data: { alerts: [back, drop] } });
      mount({}, "/topic?action=watch&alert=drop");
      const panel = await drawer("Track");
      expect(line(panel)).toHaveValue(56);
      fireEvent.change(line(panel), { target: { value: "50" } });
      click(panel, "Save alert");
      await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
      expect(h.save.mock.calls[0][0]).toMatchObject({
        alertId: "drop",
        body: { kind: "measure_below", threshold: 0.5 },
      });
      await waitFor(() => expect(where()).toBe("/topic"));
      fireEvent.click(tile("Track"));
      expect(
        await drawer("Alert: Refund status drops below 56%"),
      ).toBeVisible();
    });

    it("does not make it the other one's double", async () => {
      h.alerts.mockReturnValue({ data: { alerts: [drop, back] } });
      mount({}, "/topic?action=watch&alert=back");
      const panel = await drawer("Track");
      fireEvent.change(line(panel), { target: { value: "50" } });
      expect(panel).toHaveTextContent(
        "It is at 61% now, and another alert tells you when it drops. Keep this one above 61%.",
      );
      expect(
        within(panel).getByRole("button", { name: "Save alert" }),
      ).toBeDisabled();
      fireEvent.change(line(panel), { target: { value: "80" } });
      click(panel, "Save alert");
      await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
      expect(h.save.mock.calls[0][0]).toMatchObject({
        alertId: "back",
        body: { kind: "measure_above", threshold: 0.8 },
      });
    });

    it("opens none in its place while it is read, or once it is gone", () => {
      h.alerts.mockReturnValue({ data: undefined, isFetching: true });
      const url = "/topic?action=watch&alert=drop";
      const { unmount } = mount({ alert: back }, url);
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(card()).not.toHaveTextContent("no longer on this topic");
      unmount();
      h.alerts.mockReturnValue({ data: { alerts: [back] } });
      mount({ alert: back }, url);
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(card()).toHaveTextContent(
        "The alert you came to change is no longer on this topic.",
      );
    });
  });

  it("is not done by an alert with nobody left to tell, and asks for somebody", async () => {
    const nobody = { slack: false, emails: [], other: false };
    const alert = { ...ON, threshold: 0.9, send_to: nobody };
    h.alerts.mockReturnValue({ data: { alerts: [alert] } });
    const { unmount } = mount();
    expect(tile("Track")).toHaveAttribute("data-step-done", "false");
    expect(tile("Track")).toHaveTextContent("Sends to nobody");
    expect(card()).toHaveTextContent("0/3 done");
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    const save = within(panel).getByRole("button", { name: "Save alert" });
    expect(save).toBeDisabled();
    expect(panel).toHaveTextContent(
      "Add an email or a Slack webhook to send it to.",
    );
    fireEvent.change(within(panel).getByLabelText("Email recipient"), {
      target: { value: "ops@example.com" },
    });
    fireEvent.click(save);
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    expect(h.save.mock.calls[0][0]).toMatchObject({
      alertId: "a1",
      body: { emails: ["ops@example.com"] },
    });
    unmount();
    // One that goes elsewhere, as only the API sets it, is heard.
    h.alerts.mockReturnValue({
      data: { alerts: [{ ...alert, send_to: { ...nobody, other: true } }] },
    });
    mount();
    expect(tile("Track")).toHaveAttribute("data-step-done", "true");
  });

  it("keeps a saved alert's recipients when it is changed", async () => {
    const saved = {
      ...ON,
      threshold: 0.85,
      send_to: { slack: true, emails: ["ops@example.com"] },
    };
    h.alerts.mockReturnValue({ data: { alerts: [saved] } });
    mount({ alert: { ...ON, threshold: 0.85 } });
    fireEvent.click(tile("Track"));
    const view = await drawer("Alert: Refund status is back above 85%");
    // Its line is where the person set it, not the goal.
    expect(
      within(view).getByRole("img", {
        name: "Resolution now 61%, alert at 85%",
      }),
    ).toBeVisible();
    click(view, "Change alert");
    const panel = await drawer("Track");
    // Where it goes now, not the person signed in.
    expect(within(panel).getByLabelText("Email recipient")).toHaveValue(
      "ops@example.com",
    );
    click(panel, "Save alert");
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    const { alertId, body } = h.save.mock.calls[0][0];
    expect(alertId).toBe("a1");
    // Untouched, the recipients stay as they are: no emails are sent over.
    expect(body).not.toHaveProperty("emails");
    expect(lastToast()[0]).toBe(
      "Alert saved: we will tell ops@example.com and Slack when Refund status is back above 85%.",
    );
  });

  it("names an alert of the topic's that is muted beside a new one", async () => {
    // Muted while the project's pages show errors in place of resolution.
    h.alerts.mockReturnValue({
      data: { alerts: [{ ...ON, status: "muted", threshold: 0.45 }] },
    });
    mount({ basic: true });
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    expect(panel).toHaveTextContent(
      "This topic has an alert that is muted: Refund status is back above 45%.",
    );
    click(panel, "Turn it on in Alerts");
    expect(where()).toBe("/dashboard/alerts");
  });

  it("says how a Slack webhook starts when the server refuses one", async () => {
    h.save.mockRejectedValue({
      response: {
        data: {
          message: "slack_webhook_url: Enter a valid Slack webhook URL.",
        },
      },
    });
    mount();
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    click(panel, "Save alert");
    expect(
      await within(panel).findByText(
        /that is no Slack webhook. It starts with https:\/\/hooks\.slack\.com\/services\//,
      ),
    ).toBeVisible();
    // It goes once the field is corrected, before the next save.
    fireEvent.change(within(panel).getByLabelText("Slack webhook URL"), {
      target: { value: "https://hooks.slack.com/services/T0/B0/x" },
    });
    expect(panel).not.toHaveTextContent("that is no Slack webhook");
  });

  it("goes back to the step once a drawer the message opened is closed", async () => {
    mount();
    fireEvent.click(tile("Track"));
    click(await drawer("Track"), "Save alert");
    await waitFor(() => expect(lastToast()).toBeDefined());
    // The message is gone by the time its drawer closes.
    const toast = render(lastToast()[1].action());
    const open = within(toast.container).getByRole("button", {
      name: "View alert",
    });
    open.focus();
    fireEvent.click(open);
    toast.unmount();
    const view = await drawer(/^Alert: /);
    click(view, "Undo");
    click(view, "Remove");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(tile("Track")).toHaveFocus();
  });

  it("says in the server's words why an alert wasn't saved", async () => {
    h.save.mockRejectedValue({
      response: { data: { message: "That webhook is not Slack's" } },
    });
    mount();
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    click(panel, "Save alert");
    expect(
      await within(panel).findByText(
        "The alert wasn't saved: That webhook is not Slack's.",
      ),
    ).toBeVisible();
  });

  it("opens by address when Alert me asks for it", async () => {
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Ask for the alert" }));
    expect(await drawer("Track")).toBeVisible();
  });

  it("opens the alert it made from the done step, leads to Alerts, and undoes it", async () => {
    mount({ alert: { ...ON, threshold: 0.85 } });
    fireEvent.click(tile("Track"));
    const view = await drawer("Alert: Refund status is back above 85%");
    click(view, "Undo");
    expect(view).toHaveTextContent("This removes it from Alerts.");
    click(view, "Remove");
    await waitFor(() =>
      expect(h.remove).toHaveBeenCalledWith({
        alertId: "a1",
        project_id: "p1",
      }),
    );
  });

  it.each([
    [
      [
        { id: "a2", kind: "volume_jump", status: "on" },
        { id: "a3", kind: "measure_below", status: "muted" },
      ],
      "This removes this alert from Alerts. 1 other alert on “Refund status” stays on.",
    ],
    [
      [],
      "This removes it from Alerts. Nobody is told about “Refund status” any more.",
    ],
  ])("says before Undo who is still told (%#)", async (others, words) => {
    const alert = { ...ON, threshold: 0.85 };
    h.alerts.mockReturnValue({ data: { alerts: [alert, ...others] } });
    mount();
    fireEvent.click(tile("Track"));
    const view = await drawer("Alert: Refund status is back above 85%");
    click(view, "Undo");
    expect(view).toHaveTextContent(words);
  });

  it("leads from the alert to Alerts", async () => {
    mount({ alert: { ...ON, threshold: 0.85 } });
    fireEvent.click(tile("Track"));
    click(
      await drawer("Alert: Refund status is back above 85%"),
      "Open in Alerts",
    );
    expect(where()).toBe("/dashboard/alerts");
  });

  it("watches the whole topic only, so not with filters on", () => {
    mount({ window: { ...range, cohort: "c1", filters: [FILTER] } });
    expect(tile("Track")).toHaveAttribute("aria-disabled", "true");
    expect(tile("Track")).toHaveTextContent("Whole topic only");
  });

  it("shows an alert that is on under a filter, and closes one that is off", async () => {
    const narrowed = { ...range, cohort: "c1", filters: [FILTER] };
    const { unmount } = mount({ window: narrowed, alert: ON });
    fireEvent.click(tile("Track"));
    const view = await drawer(/^Alert: Refund status/);
    expect(
      within(view).queryByRole("button", { name: "Change alert" }),
    ).toBeNull();
    unmount();
    // Its form is closed under a filter, so the step is too.
    mount({ window: narrowed, alert: { ...ON, status: "muted" } });
    expect(tile("Track")).toHaveAttribute("aria-disabled", "true");
    expect(tile("Track")).toHaveTextContent("Whole topic only");
  });

  // A falls-short topic's goal is fewer units a day, so its alert counts.
  const short = {
    lens: "short",
    goal: null,
    countGoal: {
      now: 1268,
      goal: 640,
      why: "the level of the previous 7 days",
    },
  };

  it("says when a line is too low to be judged", async () => {
    h.level.mockReturnValue({
      value: null,
      level: { judged: false, units: 9, needed: 30, days: 14 },
    });
    mount({ ...short, countGoal: { now: 1.4, goal: 1, why: "w" } });
    fireEvent.click(tile("Track"));
    expect(await drawer("Track")).toHaveTextContent(
      "one quiet day would cross it. The alert stays quiet; from about 3 a day it tells you.",
    );
  });

  it("saves a back-under alert from a falls-short topic's count goal", async () => {
    h.level.mockReturnValue({
      value: 1268,
      level: { judged: true, units: 1268, needed: 30, days: 1 },
    });
    mount(short);
    fireEvent.click(screen.getByRole("button", { name: "goal 640 a day" }));
    const panel = await drawer("Track");
    expect(panel).toHaveTextContent(
      "Tell me when Refund status is back under 640 sessions a day",
    );
    expect(panel).toHaveTextContent("Sessions a day, hourly");
    expect(within(panel).queryByTestId("goal-bullet")).toBeNull();
    const field = within(panel).getByLabelText("Sessions a day back under");
    expect(field).toHaveValue(640);
    // A count is judged by its line, so the line is part of the question.
    expect(h.level).toHaveBeenLastCalledWith(
      expect.objectContaining({ kind: "volume_below", threshold: 640 }),
    );
    expect(panel).toHaveTextContent("1,268 a day over the last 24 hours.");
    expect(panel).toHaveTextContent(
      "The alert sends when it stayed under this for a day, and again each time it goes over and comes back.",
    );
    click(panel, "Save alert");
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    expect(h.save.mock.calls[0][0].body).toMatchObject({
      lens: "short",
      kind: "volume_below",
      // A count alert is stored on the topic's volume, not a rate.
      measure: "topic_volume",
      threshold: 640,
    });
  });

  it("says what a count's line is taken for on days quiet for every topic", async () => {
    h.level.mockReturnValue({
      value: 404,
      level: { judged: true, units: 5656, needed: 30, days: 14, line: 320 },
    });
    mount(short);
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    expect(panel).toHaveTextContent(
      "404 a day over the last 14 days. All sessions are down, so the line counts as 320 now. The alert sends when it stayed under this for a day, and again each time it goes over and comes back.",
    );
  });

  it("starts a count from the goal of the check's days, and says why it is another", async () => {
    // The page counts 58 a day; over the 14 days of the check it is 27.
    h.level.mockImplementation(({ threshold }) => ({
      value: 27,
      level: { judged: true, units: 378, days: 14, line: threshold },
      goal: 15,
    }));
    mount({ ...short, countGoal: { now: 58, goal: 45, why: "a third less" } });
    expect(screen.getByTestId("close-loop-goal")).toHaveTextContent(
      "58 a day → goal 45 a day",
    );
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    const field = within(panel).getByLabelText("Sessions a day back under");
    // Not 45, which 27 is under already.
    expect(field).toHaveValue(15);
    expect(panel).toHaveTextContent(
      "The card’s goal, 45 a day, is of the days this page shows. The alert reads the last 14 days: their goal is 15 a day.",
    );
    expect(panel).toHaveTextContent("27 a day over the last 14 days.");
    // A line it is under from the first look sends nothing at first.
    fireEvent.change(field, { target: { value: "45" } });
    expect(panel).toHaveTextContent(
      "It is under this already, so the alert sends after it went over this and then stayed under it for a day.",
    );
  });

  it("shows no number of other days while a count is read", async () => {
    h.levelLoading = true;
    mount(short);
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    expect(panel).toHaveTextContent("Reading how many a day there are now…");
    expect(panel).not.toHaveTextContent("1,268 a day");
    expect(
      within(panel).getByRole("button", { name: "Save alert" }),
    ).toBeDisabled();
  });

  it("takes an alert it is just making for none that was there before", async () => {
    h.save.mockReturnValue(new Promise(() => {}));
    mount(short);
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    click(panel, "Save alert");
    // The topic is read back with it before the save is through.
    h.alerts.mockReturnValue({
      data: {
        alerts: [
          { id: "a2", kind: "volume_below", threshold: 640, status: "on" },
        ],
      },
    });
    fireEvent.click(screen.getByText("Ask for the alert"));
    await waitFor(() =>
      expect(tile("Track")).toHaveAttribute("data-step-done", "true"),
    );
    expect(panel).toHaveTextContent("Saving…");
    // Nor does the browser's own tooltip lie over the button meanwhile.
    expect(panel.querySelector("[title]")).toBeNull();
    expect(panel).not.toHaveTextContent("already on this topic");
    expect(
      within(panel).queryByRole("button", { name: "Remove alert" }),
    ).toBeNull();
  });

  it("says so of the alert that is on, and of another line for it", async () => {
    h.alerts.mockReturnValue({
      data: {
        alerts: [
          {
            id: "a2",
            kind: "volume_below",
            threshold: 640,
            status: "on",
            last_value: 404,
            level: { judged: true, units: 5656, days: 14, line: 320 },
          },
        ],
      },
    });
    mount(short);
    fireEvent.click(tile("Track"));
    const view = await screen.findByRole("dialog", { name: /back under 640/ });
    expect(view).toHaveTextContent("so the line counts as 320 now.");
    // The server is asked about the other line; the saved one's row says its own.
    expect(h.level).not.toHaveBeenCalled();
    h.level.mockReturnValue({
      value: 404,
      level: { judged: true, units: 5656, days: 14, line: 250 },
    });
    click(view, "Change alert");
    const panel = await drawer("Track");
    fireEvent.change(
      within(panel).getByLabelText("Sessions a day back under"),
      { target: { value: "500" } },
    );
    expect(panel).toHaveTextContent("so the line counts as 250 now.");
  });

  it("counts a falls-short topic too small for a goal as well", async () => {
    // 70 a week and no goal from the server: a fifth fewer than now.
    mount({
      lens: "short",
      goal: null,
      topic: { ...topic, sessions: 70 },
    });
    fireEvent.click(tile("Track"));
    expect(await drawer("Track")).toHaveTextContent(
      "Tell me when Refund status is back under 8 sessions a day",
    );
  });

  it("counts the step done while a back-under alert is on", () => {
    mount({
      ...short,
      alert: { id: "a2", kind: "volume_below", threshold: 640, status: "on" },
    });
    expect(tile("Track")).toHaveAttribute("data-step-done", "true");
  });

  it("watches a topic doing well for a drop, though its goal is ahead", async () => {
    h.level.mockReturnValue({
      value: 0.85,
      level: { judged: true, units: 120, needed: 30, days: 1 },
    });
    mount({
      // 85% resolved, goal 90%: a step on for a healthy topic.
      topic: { ...topic, outcomes: { resolved: 102, unresolved: 18 } },
      behind: false,
    });
    fireEvent.click(tile("Track"));
    const panel = await drawer("Track");
    expect(
      within(panel).getByLabelText("Resolution drops below (%)"),
    ).toHaveValue(80);
    click(panel, "Save alert");
    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(1));
    expect(h.save.mock.calls[0][0].body).toMatchObject({
      kind: "measure_below",
      threshold: 0.8,
    });
  });
});
